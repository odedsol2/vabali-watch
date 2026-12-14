#!/usr/bin/env python3
"""
Vabali Berlin slot watcher - READ-ONLY.

Only calls Vabali's public "getPossibleUhrzeiten" (list possible entry times)
endpoint. It never books, reserves or adds anything to a cart.
Pushes alerts to ntfy. Standard library only.

Environment variables (set by the GitHub workflow):
  NTFY_TOPIC  secret ntfy topic name (required)
  MODE        normal | test-open | test-fail   (default: normal)
  EVENT       GitHub event name: schedule | workflow_dispatch
  STATE_FILE  memory file kept between runs via GitHub cache (default state.json)
"""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

# ---------------------------------------------------------------- settings
WATCH_DATE = "2026-12-15"      # the day you want to go
TEST_DATE = "2027-01-12"       # a date known to have openings (test-open mode)
PEOPLE = 2
ARTIKEL_ID = 2948
SLOT_FROM, SLOT_TO = "08:00", "15:00"   # entry times to watch, inclusive
ACTIVE_FROM, ACTIVE_TO = "08:00", "02:00"  # Berlin hours to check; may run past midnight
STOP_AFTER = "2026-12-15 09:00"         # Berlin time; nothing runs after this
STEP_MIN = 1                            # minutes between checks
CHECKS_PER_RUN = 14                      # GitHub starts a run every 15 min

API_URL = (
    "https://ecom.vs.sparkleapp.sparkle.plus//proxy.php"
    "?apikey=dbfb1dd7832f0e7f71f71d03bb2b9f33&modul=uebersicht"
    "&file=/responder/Ticketing.responder.php?action=getPossibleUhrzeiten"
)
BOOKING_URL = (
    "https://www.vabali.de/berlin/buchung-shop/?bereich=&datum={date}"
    "#!selectTicketingAnzahlUndZeit"
)
NTFY_SERVER = "https://ntfy.sh"
TIMEOUT_S = 20
RETRY_WAIT_S = 10

BERLIN = ZoneInfo("Europe/Berlin")
STOP_AT = datetime.strptime(STOP_AFTER, "%Y-%m-%d %H:%M").replace(tzinfo=BERLIN)
TIME_RE = re.compile(r"^\d{2}:\d{2}$")


# ---------------------------------------------------------------- helpers
def now_berlin() -> datetime:
    return datetime.now(BERLIN)


def fmt(dt: datetime) -> str:
    return dt.strftime("%a %d %b %H:%M") + " (Berlin)"


def allowed(mark: datetime) -> bool:
    """Is a check at this Berlin time inside the active window and before the stop?"""
    hhmm = mark.strftime("%H:%M")
    if ACTIVE_FROM <= ACTIVE_TO:
        in_window = ACTIVE_FROM <= hhmm <= ACTIVE_TO
    else:                                  # window runs past midnight
        in_window = hhmm >= ACTIVE_FROM or hhmm <= ACTIVE_TO
    return mark <= STOP_AT and in_window


def push(topic: str, title: str, body: str, priority: str, tags: str,
         click: str | None = None) -> None:
    headers = {"Title": title, "Priority": priority, "Tags": tags}
    if click:
        headers["Click"] = click
    req = urllib.request.Request(
        f"{NTFY_SERVER}/{urllib.parse.quote(topic)}",
        data=body.encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
        if resp.status >= 300:
            raise RuntimeError(f"ntfy returned HTTP {resp.status}")
    print(f"Pushed: {title}")


def fetch_times(date: str) -> dict:
    """Return data.uhrzeiten, or raise with a short error message."""
    form = urllib.parse.urlencode({
        "Datum": date, "Bereich": "", "Artikel_ID": ARTIKEL_ID,
        "Personenanzahl": PEOPLE,
    }).encode()
    req = urllib.request.Request(API_URL, data=form, method="POST", headers={
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": "Mozilla/5.0 (vabali-slot-watch; read-only)",
    })
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code} from Vabali API") from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        reason = getattr(e, "reason", e)
        raise RuntimeError(f"request failed: {reason}") from None
    try:
        payload = json.loads(raw)
    except ValueError:
        raise RuntimeError(f"response is not JSON: {raw[:120]!r}") from None
    if not isinstance(payload, dict) or payload.get("success") is not True:
        raise RuntimeError(f"success is not true: {str(payload)[:160]}")
    times = (payload.get("data") or {}).get("uhrzeiten")
    if not isinstance(times, dict):
        raise RuntimeError("data.uhrzeiten missing in response")
    return times


def open_slots(times: dict) -> list[tuple[str, int]]:
    result = []
    for t, v in times.items():
        if not TIME_RE.match(str(t)) or not (SLOT_FROM <= t <= SLOT_TO):
            continue
        try:
            n = int(float(v))
        except (TypeError, ValueError):
            continue
        if n > 0:
            result.append((t, n))
    return sorted(result)


# ---------------------------------------------------------------- messages
FIRST_MSG = "Earlier Vabali slot open: {date}, {time}. Tap to book."
FOLLOW_MSG = FIRST_MSG
REMIND_EVERY = timedelta(minutes=29)   # ~30 min; 1 min slack for timing jitter
MAX_PUSHES_PER_CHECK = 5               # the rest follow on the next check
STATE_FILE = os.environ.get("STATE_FILE", "state.json")


def load_state() -> dict:
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            st = json.load(f)
        if isinstance(st, dict):
            st.setdefault("first_sent", False)
            st.setdefault("last_alert", {})
            return st
    except (OSError, ValueError):
        pass
    return {"first_sent": False, "last_alert": {}}


def save_state(st: dict) -> None:
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(st, f, indent=1)


def dmy(iso: str) -> str:
    d = datetime.strptime(iso, "%Y-%m-%d")
    return f"{d.day:02d}/{d.month:02d}"


# ---------------------------------------------------------------- one check
def check(topic: str, date: str, state: dict, test: bool) -> None:
    """state: {"first_sent": bool, "last_alert": {"HH:MM": iso-time}} - updated in place."""
    prefix = "[TEST] " if test else ""
    checked_at = now_berlin()
    print(f"Checking {date} for {PEOPLE} people at {fmt(checked_at)}")

    times, error = None, None
    for attempt in (1, 2):
        try:
            times = fetch_times(date)
            break
        except RuntimeError as e:
            error = str(e)
            print(f"Attempt {attempt} failed: {error}")
            if attempt == 1:
                time.sleep(RETRY_WAIT_S)

    if times is None:
        push(topic, f"{prefix}Vabali watch FAILED",
             f"{error}\nChecked: {fmt(checked_at)}",
             priority="default", tags="warning")
        return

    slots = open_slots(times)
    link = BOOKING_URL.format(date=date)
    last = state["last_alert"]

    # Times that closed are forgotten, so a reopening alerts right away.
    for t in list(last):
        if t not in dict(slots):
            del last[t]

    if not slots:
        print(f"No open slots {SLOT_FROM}-{SLOT_TO}. No push.")
        if test:
            push(topic, "[TEST] Vabali watch OK - no slots on test date",
                 f"The API answered, but {date} had no open {SLOT_FROM}-{SLOT_TO} "
                 f"slots for {PEOPLE}.\nChecked: {fmt(checked_at)}",
                 priority="default", tags="white_check_mark")
        return

    pushed = 0
    for t, n in slots:
        prev = last.get(t)
        if prev and checked_at - datetime.fromisoformat(prev) < REMIND_EVERY:
            print(f"{t} still open ({n}), alerted at {prev[11:16]} - no repeat yet")
            continue
        if pushed >= MAX_PUSHES_PER_CHECK:
            print(f"{t} open ({n}) - over {MAX_PUSHES_PER_CHECK} pushes, next check")
            continue
        template = FOLLOW_MSG if state["first_sent"] else FIRST_MSG
        body = template.format(date=dmy(date), time=t, link=link)
        places = "1 place" if n == 1 else f"{n} places"
        title = (f"{prefix}Vabali {dmy(date)} {t} \u00b7 {places} "
                 f"\u00b7 checked {checked_at.strftime('%H:%M')}")
        push(topic, title, body, priority="high", tags="hot_springs", click=link)
        state["first_sent"] = True
        last[t] = checked_at.isoformat()
        pushed += 1


# ---------------------------------------------------------------- main
def main() -> int:
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    mode = (os.environ.get("MODE") or "normal").strip()
    event = os.environ.get("EVENT", "workflow_dispatch").strip()
    if not topic:
        print("ERROR: NTFY_TOPIC secret is not set.")
        return 1

    try:
        if mode == "test-fail":
            push(topic, "[TEST] Vabali watch FAILED",
                 f"Simulated failure (test-fail mode).\nChecked: {fmt(now_berlin())}",
                 priority="default", tags="warning")
            return 0
        if mode == "test-open":           # fresh, unsaved memory for tests
            check(topic, TEST_DATE, {"first_sent": False, "last_alert": {}}, test=True)
            return 0

        now = now_berlin()
        if now > STOP_AT:
            print(f"After {STOP_AFTER} Berlin - watch is over, doing nothing.")
            return 0

        state = load_state()
        print(f"Memory: first_sent={state['first_sent']}, open alerts={state['last_alert']}")

        def do_check():
            try:
                check(topic, WATCH_DATE, state, test=False)
            finally:
                save_state(state)

        if event != "schedule" and mode != "timer":   # manual run: one check now
            do_check()
            return 0

        # Scheduled run: check on the round 5-minute marks of this quarter-hour.
        block = now.replace(minute=now.minute - now.minute % 15, second=0, microsecond=0)
        marks = [block + timedelta(minutes=STEP_MIN * i) for i in range(CHECKS_PER_RUN)]
        latest_passed = max(m for m in marks if m <= now)

        if allowed(latest_passed):
            do_check()                                 # check right away
        for mark in marks:
            if mark <= now or not allowed(mark):
                continue
            wait = (mark - now_berlin()).total_seconds()
            if wait > 0:
                print(f"Waiting {int(wait)} s until {mark.strftime('%H:%M')}")
                time.sleep(wait)
            do_check()
        return 0

    except Exception as e:                 # ntfy itself failed, etc.
        print(f"ERROR: {e}")
        return 1                           # red run in GitHub -> GitHub emails you


if __name__ == "__main__":
    sys.exit(main())
