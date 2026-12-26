"""Is this PC about to run out of memory?

Windows can give programs its RAM plus the page file (about 48 GB here) and not a byte more. At that limit new
programs don't start, so a news run, a video or a Stories slot fails for a reason nobody sees. (Dec 26: other
programs had 45 of the 48 GB, Windows logged "Out of Virtual Memory", and two Stories slots had been skipped.)

news_run.py puts the warning in its report; publish_stories.py (every 30 minutes) sends it to Telegram, at most
once a day. Nothing here closes a program.

  python scripts/pc_health.py      # print what is left
"""

import ctypes
import json
import os
from datetime import date, datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE = os.path.join(ROOT, "content", ".runs", "memory_alert.json")
LOW_GB = 3          # about what a run needs at its busiest: a browser, ffmpeg, the voice and the writer
AWAKE = (6, 22)     # Telegram only between these hours


def memory_left():
    """(GB programs can still get, GB in all), or None when Windows doesn't say."""
    if os.name != "nt":
        return None

    class Status(ctypes.Structure):
        _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [
            (name, ctypes.c_ulonglong) for name in
            ("ram", "ram_free", "all", "all_free", "virtual", "virtual_free", "extended")]

    s = Status()
    s.length = ctypes.sizeof(s)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(s)):
        return None
    return s.all_free / 2 ** 30, s.all / 2 ** 30


def memory_warning(low=LOW_GB):
    """What to tell the owner when memory is nearly gone, else ''."""
    m = memory_left()
    if not m or m[0] >= low:
        return ""
    return (f"The PC is almost out of memory: {m[0]:.1f} of {m[1]:.0f} GB left. When it reaches zero, news runs and "
            "videos fail. Restart the PC, or close browser tabs and VS Code windows you don't need.")


def alert_once_a_day(log=print):
    """Send the warning to Telegram, at most once a day and not at night. True when it was sent."""
    text = memory_warning()
    if not text or not AWAKE[0] <= datetime.now().hour < AWAKE[1]:
        return False
    today = date.today().isoformat()
    try:
        with open(STATE, encoding="utf-8") as h:
            if json.load(h).get("sent") == today:
                return False
    except (OSError, ValueError):
        pass
    from notify import _secrets, send_telegram
    if send_telegram("💻 The PC needs a restart", text, _secrets().get("telegram")) is not True:
        return False
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    with open(STATE, "w", encoding="utf-8") as h:
        json.dump({"sent": today}, h)
    log("low-memory warning sent")
    return True


if __name__ == "__main__":
    left = memory_left()
    print(f"{left[0]:.1f} of {left[1]:.0f} GB left" if left else "unknown")
    print(memory_warning() or "enough for a news run")
