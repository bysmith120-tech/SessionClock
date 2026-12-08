"""Session Clock: time-window alerts for the 3-trade plan.

All times are US Eastern. Each alert also shows Athens time.

Commands:
    python session_clock.py --test   send a test alert, show next alert
    python session_clock.py --out    mark current trade flat (silences exit alerts)
    python session_clock.py          run the clock (leave on an always-on machine)

Env vars: TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID (or TG_TOKEN + TG_CHAT),
else falls back to ntfy with NTFY_TOPIC.
"""
import os
import sys
import time
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
import requests

NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "change-me-to-a-private-topic")
TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN") or os.environ.get("TG_TOKEN")
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID") or os.environ.get("TG_CHAT")

ET = ZoneInfo("America/New_York")
ATHENS = ZoneInfo("Europe/Athens")
NYSE = xcals.get_calendar("XNYS")
FLAG_FILE = Path.home() / ".session_clock_flat.txt"

# (name, entry opens, entry closes, HARD OUT) in ET. Edit freely.
WINDOWS = [
    ("Trade 1 ORB", dtime(9, 45), dtime(10, 0), dtime(10, 30)),
    ("Trade 2 0DTE SPX", dtime(10, 30), dtime(11, 0), dtime(11, 30)),
    ("Trade 3 scalp", dtime(14, 0), dtime(15, 0), dtime(15, 30)),
]
NAG_MINUTES = (2, 4, 6)


def shift(t: dtime, minutes: int) -> dtime:
    return (datetime.combine(datetime.min, t) + timedelta(minutes=minutes)).time()


def build_alerts():
    """(time, message, priority 1-5, window name or None, kind)
    kind: 'info' always fires; 'out' and 'nag' are silenced by --out."""
    a = [
        (dtime(9, 25), "Open in 5 min. Get ready to mark the 9:30-9:45 range.", 3, None, "info"),
        (dtime(11, 31), "LULL 11:30-2:00 ET. No new trades until 2:00.", 3, None, "info"),
    ]
    for name, open_, close_, out in WINDOWS:
        a += [
            (open_, f"{name}: ENTRY WINDOW OPEN until {close_:%H:%M} ET.", 4, name, "info"),
            (close_, f"{name}: ENTRY CLOSED. No new entries. Manage and exit only.", 4, name, "info"),
            (shift(out, -5), f"{name}: HARD OUT in 5 min ({out:%H:%M} ET). Get ready to close.", 4, name, "out"),
            (out, f"{name}: HARD OUT NOW. Close everything.", 5, name, "out"),
        ]
        for n in NAG_MINUTES:
            a.append((shift(out, n), f"{name}: PAST HARD OUT by {n} min. CLOSE IT NOW.", 5, name, "nag"))
    return a


ALERTS = build_alerts()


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


def flagged(day: str) -> set:
    try:
        lines = FLAG_FILE.read_text().splitlines()
    except FileNotFoundError:
        return set()
    return {l.split("|", 1)[1] for l in lines if l.startswith(day + "|")}


def due(now: datetime):
    """Alerts whose time fell in the last 60 seconds."""
    day = now.strftime("%Y-%m-%d")
    if not NYSE.is_session(day):
        return []
    close = NYSE.session_close(day).tz_convert(ET)
    flat = flagged(day)
    out = []
    for t, msg, prio, win, kind in ALERTS:
        if kind in ("out", "nag") and win in flat:
            continue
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
    for t, msg, prio, win, kind in ALERTS:
        at = now.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
        if now < at < close and kind != "nag":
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


def mark_flat() -> None:
    now = datetime.now(ET)
    started = [w for w in WINDOWS if w[1] <= now.time()]
    if not started:
        print("No trade window has started yet.")
        return
    name = started[-1][0]
    with FLAG_FILE.open("a") as f:
        f.write(f"{now:%Y-%m-%d}|{name}\n")
    print(f"Marked flat: {name}. Its exit alerts are silenced for today.")


def main() -> None:
    send("Session Clock started.", 3)
    fired = set()
    while True:
        try:
            for key, msg, prio in due(datetime.now(ET)):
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
    elif "--out" in sys.argv:
        mark_flat()
    else:
        main()
