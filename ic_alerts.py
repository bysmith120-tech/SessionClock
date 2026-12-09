"""
ic_alerts.py - SPX 0DTE iron condor entry/exit alerts.
One-shot: run every 5 min on a cron (GitHub Actions). Rules inferred from the tastytrade trade log.

Env: TT_PROVIDER_SECRET, TT_REFRESH_TOKEN, NTFY_TOPIC (or TG_TOKEN + TG_CHAT)
"""
import asyncio, json, os, urllib.parse, urllib.request
from datetime import datetime, time
from decimal import Decimal
from zoneinfo import ZoneInfo

from tastytrade import Session, Account, DXLinkStreamer
from tastytrade.dxfeed import Greeks, Quote
from tastytrade.instruments import Option, get_option_chain
from tastytrade.metrics import get_market_metrics

# ---------------- RULES (edit here) ----------------
ET = ZoneInfo("America/New_York")
ENTRY_WINDOW = (time(10, 15), time(11, 15))   # log: ~90% of entries 10:15-11:20 ET
EXIT_WINDOW  = (time(10, 30), time(13, 30))   # log: median close ~11:30 ET same day
TIME_STOP    = time(12, 15)                   # nag if still open past this
MIN_IVR      = 35.0                           # lowest IVR entered in log: 36
MIN_CREDIT   = 2.00                           # 27/28 entries >= 2.00
MIN_POP      = 0.75                           # entries mostly 75-93%
SHORT_DELTA  = 0.10                           # ~80-85% POP => ~8-10 delta per side
WING         = 10                             # wing width in points - set to your width
TAKE_PROFIT  = 0.50                           # close when debit <= 50% of credit (log avg ~49%)
STOP_MULT    = 2.0                            # alert when debit >= 2x credit
STATE_FILE   = "ic_state.json"
# ---------------------------------------------------


def notify(msg: str):
    print(msg)
    topic = os.getenv("NTFY_TOPIC")
    if topic:
        urllib.request.urlopen(urllib.request.Request(
            f"https://ntfy.sh/{topic}", data=msg.encode(), headers={"Title": "IC Alert"}))
    if os.getenv("TG_TOKEN"):
        urllib.request.urlopen(
            f"https://api.telegram.org/bot{os.environ['TG_TOKEN']}/sendMessage",
            data=urllib.parse.urlencode({"chat_id": os.environ["TG_CHAT"], "text": msg}).encode())


def load_state():
    try:
        return json.load(open(STATE_FILE))
    except Exception:
        return {}


def once(state, key, msg):
    if key in state:
        return
    state[key] = True
    notify(msg)


async def snapshot(symbols, secs=6):
    """Collect latest Quote mid + Greeks delta for streamer symbols."""
    quotes, deltas = {}, {}
    async with DXLinkStreamer(SESSION) as s:
        await s.subscribe(Quote, symbols)
        await s.subscribe(Greeks, symbols)

        async def q():
            async for e in s.listen(Quote):
                if e.bid_price is not None and e.ask_price is not None:
                    quotes[e.event_symbol] = float((e.bid_price + e.ask_price) / 2)

        async def g():
            async for e in s.listen(Greeks):
                deltas[e.event_symbol] = float(e.delta)

        tasks = [asyncio.create_task(q()), asyncio.create_task(g())]
        await asyncio.sleep(secs)
        for t in tasks:
            t.cancel()
    return quotes, deltas


def check_entry(state, now):
    today = now.date().isoformat()
    if f"entry-{today}" in state:
        return
    ivr = float(get_market_metrics(SESSION, ["SPX"])[0].implied_volatility_index_rank)
    ivr = ivr * 100 if ivr <= 1 else ivr
    if ivr < MIN_IVR:
        return
    chain = get_option_chain(SESSION, "SPX")
    exp = now.date()                                               # 0DTE: expires today
    if exp not in chain:
        return
    opts = [o for o in chain[exp] if o.root_symbol == "SPXW"]
    spot_q, _ = asyncio.run(snapshot(["SPX"], 3))
    spot = spot_q["SPX"]
    opts = [o for o in opts if abs(float(o.strike_price) - spot) <= 250]
    quotes, deltas = asyncio.run(snapshot([o.streamer_symbol for o in opts]))
    by = {(float(o.strike_price), o.option_type.value): o for o in opts}

    def pick(kind, sign):
        cands = [(abs(abs(deltas[o.streamer_symbol]) - SHORT_DELTA), k, o)
                 for k, o in by.items() if k[1] == kind and o.streamer_symbol in deltas]
        return min(cands, key=lambda x: x[0])[2]

    sp, sc = pick("P", -1), pick("C", 1)
    lp = by.get((float(sp.strike_price) - WING, "P"))
    lc = by.get((float(sc.strike_price) + WING, "C"))
    if not (lp and lc):
        return
    m = lambda o: quotes[o.streamer_symbol]
    credit = m(sp) + m(sc) - m(lp) - m(lc)
    pop = 1 - abs(deltas[sp.streamer_symbol]) - abs(deltas[sc.streamer_symbol])
    if credit >= MIN_CREDIT and pop >= MIN_POP:
        once(state, f"entry-{today}",
             f"ENTRY: SPX {spot:.0f} | IVR {ivr:.0f} | {exp} 0DTE IC "
             f"{lp.strike_price}/{sp.strike_price}-{sc.strike_price}/{lc.strike_price} "
             f"| credit {credit:.2f} | POP ~{pop:.0%}")


def check_exits(state, now):
    today = now.date().isoformat()
    acct = Account.get(SESSION)[0]
    legs = [p for p in acct.get_positions(SESSION, underlying_symbols=["SPX"])
            if p.instrument_type.value == "Equity Option"]
    if not legs:
        return
    opts = {o.symbol: o for o in Option.get(SESSION, [p.symbol for p in legs])}
    quotes, _ = asyncio.run(snapshot([o.streamer_symbol for o in opts.values()]))
    groups = {}
    for p in legs:
        groups.setdefault(opts[p.symbol].expiration_date, []).append(p)
    for exp, ps in groups.items():
        if len(ps) != 4:
            continue
        sign = lambda p: 1 if p.quantity_direction == "Short" else -1
        credit = sum(sign(p) * float(p.average_open_price) for p in ps)
        debit = sum(sign(p) * quotes[opts[p.symbol].streamer_symbol] for p in ps)
        tag = f"{exp} IC | credit {credit:.2f} | now {debit:.2f} ({debit / credit:.0%})"
        if debit <= TAKE_PROFIT * credit:
            once(state, f"tp-{exp}-{today}", f"TAKE PROFIT: {tag}")
        elif debit >= STOP_MULT * credit:
            once(state, f"stop-{exp}-{today}", f"STOP: {tag}")
        elif now.time() >= TIME_STOP:
            once(state, f"time-{exp}-{today}", f"TIME STOP: {tag}")


if __name__ == "__main__":
    now = datetime.now(ET)
    if now.weekday() < 5:
        SESSION = Session(os.environ["TT_PROVIDER_SECRET"], os.environ["TT_REFRESH_TOKEN"])
        state = load_state()
        if ENTRY_WINDOW[0] <= now.time() <= ENTRY_WINDOW[1]:
            check_entry(state, now)
        if EXIT_WINDOW[0] <= now.time() <= EXIT_WINDOW[1]:
            check_exits(state, now)
        json.dump(state, open(STATE_FILE, "w"))
