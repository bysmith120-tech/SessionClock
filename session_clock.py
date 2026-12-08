"""Session Clock: time-window alerts for the 3-trade plan.

All times are US Eastern. Each alert also shows Athens time.

Commands:
    python session_clock.py --test         send a test alert, show next alert
    python session_clock.py --schedule     print today's full alert list
    python session_clock.py --until 11:45  run until that ET time, then exit
    python session_clock.py                run forever

Env vars: TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID (or TG_TOKEN + TG_CHAT),
else falls back to ntfy with NTFY_TOPIC.
"""
import os
import sys
import time
from datetime import datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
import requests

NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "change-me-to-a-private-topic")
TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN") or os.environ.get("TG_TOKEN")
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID") or os.environ.get("TG_CHAT")

ET = ZoneInfo("America/New_York")
ATHENS = ZoneInfo("Europe/Athens")
NYSE = xcals.get_calendar("XNYS")

# No-trade-day events (source: federalreserve.gov, bls.gov). Dates as "YYYY-MM-DD".
FOMC = ["2026-12-09", "2027-01-27", "2027-03-17", "2027-04-28", "2027-06-09",
        "2027-07-28", "2027-09-15", "2027-11-17"]
CPI = ["2026-12-10", "2027-01-13", "2027-02-11", "2027-03-10", "2027-04-13",
       "2027-05-12", "2027-06-10", "2027-07-14", "2027-08-11", "2027-09-14",
       "2027-10-14", "2027-11-10", "2027-12-10"]
JOBS = ["2027-01-08", "2027-02-05", "2027-03-05", "2027-04-02", "2027-05-07",
        "2027-06-04", "2027-07-02", "2027-08-06", "2027-09-03", "2027-10-08",
        "2027-11-05", "2027-12-03"]

# (event name, release time ET, dates). Add more lines for other events.
EVENT_TYPES = [
    ("FOMC decision", dtime(14, 0), FOMC),
    ("FOMC press conference", dtime(14, 30), FOMC),
    ("CPI", dtime(8, 30), CPI),
    ("Jobs report", dtime(8, 30), JOBS),
]
EVENTS = {}  # day -> [(name, time), ...]
for _name, _t, _days in EVENT_TYPES:
    for _d in _days:
        EVENTS.setdefault(_d, []).append((_name, _t))

# (name, entry opens, entry closes, HARD OUT) in ET. Edit freely.
WINDOWS = [
    ("Trade 1 ORB", dtime(9, 45), dtime(10, 0), dtime(10, 30)),
    ("Trade 2 0DTE SPX", dtime(10, 30), dtime(11, 0), dtime(11, 30)),
    ("Trade 3 scalp", dtime(14, 0), dtime(15, 0), dtime(15, 30)),
]
NAG_MINUTES = (2, 4, 6)


def shift(t: dtime, minutes: int) -> dtime:
    return (datetime.combine(datetime.min, t) + timedelta(minutes=minutes)).time()


def impacted(t: dtime):
    """Trades whose entry-to-hard-out window contains time t."""
    return [w[0] for w in WINDOWS if w[1] <= t <= w[3]]


def build_alerts():
    """(time, message, priority 1-5)"""
    a = [
        (dtime(9, 25), "Open in 5 min. Get ready to mark the 9:30-9:45 range.", 3),
        (dtime(11, 31), "LULL 11:30-2:00 ET. No new trades until 2:00.", 3),
    ]
    for name, open_, close_, out in WINDOWS:
        a += [
            (open_, f"{name}: ENTRY WINDOW OPEN until {close_:%H:%M} ET.", 4),
            (close_, f"{name}: ENTRY CLOSED. No new entries. Manage and exit only.", 4),
            (shift(out, -5), f"{name}: HARD OUT in 5 min ({out:%H:%M} ET). Get ready to close.", 4),
            (out, f"{name}: HARD OUT NOW. Close everything.", 5),
        ]
        for n in NAG_MINUTES:
            a.append((shift(out, n), f"{name}: PAST HARD OUT by {n} min. CLOSE IT NOW.", 5))
    return a


ALERTS = build_alerts()


def event_alerts(day: str):
    """Morning calendar at 9:00 plus 5-min-before and release alerts."""
    ev = sorted(EVENTS.get(day, []), key=lambda e: e[1])
    if not ev:
        return []
    parts = []
    for n, t in ev:
        s = f"{n} {t:%H:%M}"
        if t < dtime(9, 0):
            s += " (already out)"
        hit = impacted(t)
        if hit:
            s += " -> hits " + ", ".join(hit)
        parts.append(s)
    a = [(dtime(9, 0),
          "NO-TRADE DAY. Releases today (ET): " + "; ".join(parts) + ". Sit out or cut size.", 5)]
    for n, t in ev:
        a.append((shift(t, -5), f"{n} in 5 min ({t:%H:%M} ET). No trades.", 5))
        a.append((t, f"{n} OUT NOW ({t:%H:%M} ET). Expect a volatility spike.", 5))
    return a


def alerts_for(day: str):
    """All alerts for a day: normal ones (tagged on event days) plus event alerts."""
    ev = EVENTS.get(day, [])
    tag = ""
    if ev:
        tag = "[" + "+".join(sorted({n.split()[0].upper() for n, _ in ev})) + " DAY] "
    return [(t, tag + m, p) for t, m, p in ALERTS] + event_alerts(day)


def send(msg: str, priority: int = 3) -> bool:
    now = datetime.now(ET)
    athens = now.astimezone(ATHENS).strftime("%H:%M")
    text = f"[SESSION CLOCK] {msg} (ET {now:%H:%M} / Athens {athens})"
    try:
        if TG_TOKEN and TG_CHAT:
            prefix = {5: "\U0001F6A8 ", 4: "\u26A0\uFE0F "}.get(priority, "")
            r = requests.post(
                f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                json={"chat_id": TG_CHAT, "text": prefix + text},
                timeout=10,
            )
        else:
            r = requests.post(
                f"https://ntfy.sh/{NTFY_TOPIC}",
                data=text.encode("utf-8"),
                headers={"Priority": str(priority), "Title": "Session Clock"},
                timeout=10,
            )
        r.raise_for_status()
        return True
    except requests.RequestException as e:
        err = str(e)
        if TG_TOKEN:
            err = err.replace(TG_TOKEN, "***")
        print("send failed:", err)
        return False


def due(now: datetime):
    """Alerts whose time fell in the last 60 seconds."""
    day = now.strftime("%Y-%m-%d")
    if not NYSE.is_session(day):
        return []
    close = NYSE.session_close(day).tz_convert(ET)
    out = []
    for t, msg, prio in alerts_for(day):
        at = now.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
        if at < close and 0 <= (now - at).total_seconds() < 60:
            out.append((at.isoformat() + msg, msg, prio))
    return out


def next_alert(now: datetime):
    day = now.strftime("%Y-%m-%d")
    if not NYSE.is_session(day):
        return None
    close = NYSE.session_close(day).tz_convert(ET)
    future = []
    for t, msg, prio in alerts_for(day):
        at = now.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
        if now < at < close:
            future.append((at, msg))
    return min(future) if future else None


def test() -> None:
    ok = send("TEST alert - if you see this, alerts work.", 5)
    print("Test notification:", "SENT" if ok else "FAILED (check env vars / internet)")
    nxt = next_alert(datetime.now(ET))
    if nxt:
        at, msg = nxt
        print(f"Next alert: {at:%H:%M} ET / {at.astimezone(ATHENS):%H:%M} Athens - {msg}")
    else:
        print("No more alerts today (or market closed).")


def schedule() -> None:
    now = datetime.now(ET)
    day = now.strftime("%Y-%m-%d")
    if not NYSE.is_session(day):
        print("Not a trading day.")
        return
    for t, msg, prio in sorted(alerts_for(day), key=lambda x: x[0]):
        at = now.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
        print(f"{at:%H:%M} ET / {at.astimezone(ATHENS):%H:%M} Athens  {msg}")


def main(until=None) -> None:
    if not NYSE.is_session(datetime.now(ET).strftime("%Y-%m-%d")):
        print("Not a trading day.")
        return
    send("Session Clock started.", 3)
    if datetime.now(ET).strftime("%Y-%m-%d") > max(EVENTS):
        send("Event calendar has run out. Update EVENT dates in session_clock.py.", 4)
    fired = set()
    while True:
        now = datetime.now(ET)
        if until and now.time() >= until:
            break
        try:
            for key, msg, prio in due(now):
                if key not in fired:
                    fired.add(key)
                    send(msg, prio)
        except Exception as e:
            print("loop error:", e)
            send(f"Session Clock error: {e}", 5)
        time.sleep(15)


if __name__ == "__main__":
    if "--test" in sys.argv:
        test()
    elif "--schedule" in sys.argv:
        schedule()
    elif "--until" in sys.argv:
        h, m = sys.argv[sys.argv.index("--until") + 1].split(":")
        main(dtime(int(h), int(m)))
    else:
        main()
