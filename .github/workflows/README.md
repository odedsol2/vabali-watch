# Vabali Berlin slot watch (read-only)

Checks Vabali Berlin for open entry slots on **15 Dec 2026, 2 people, 08:00–15:00**
and pushes an alert to ntfy. It only reads the public time list; it never books anything.

- Checks every 5 minutes, 08:00–23:00 Berlin, 12–15 Dec; stops after 15 Dec 09:00.
- Slot open → high-priority push with times, counts and a tappable booking link.
- API error → "Vabali watch FAILED" push. All zero → no push.
- Secret `NTFY_TOPIC` holds the ntfy topic name.

Manual run: **Actions → Vabali watch → Run workflow**, mode:
- `normal` – one real check now
- `test-open` – checks 12 Jan 2027 (should have openings) to test the push
- `test-fail` – sends a fake FAILED push

Files: `watch.py` (the script), `.github/workflows/vabali-watch.yml` (schedule).
