"""What people actually watch: every post's numbers at the same age, and what they say.

Runs inside the half-hourly Stories job (publish_stories.py). Each Facebook post from the news runs and Deep
Dives is measured once near 3 hours, 24 hours, 3 days and 7 days after it goes live, so posts are compared at
the same age (a total read when the report is written favours whatever has been up longest).

- Morning report: typical views, best and weakest videos, and views per voice, slide layout, length and
  region (report_lines).
- Writers: the best and weakest headlines go into the research prompt (audience_note), so story choice and
  hooks learn from what viewers did.
- New comments: a Telegram message with the link, so someone can answer while people are still there.

Data: content/scoreboard.json (local). Reads only; posts nothing on Facebook.

  python scripts/scoreboard.py            # measure now and print the summary
"""

import json
import os
import re
import statistics
import sys
from datetime import datetime, timedelta, timezone

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONTENT = os.path.join(ROOT, "content")
PATH = os.path.join(CONTENT, "scoreboard.json")
GRAPH = "https://graph.facebook.com/"
PUBLIC_SINCE = "2026-12-24"   # the publishing app went Live: older posts were invisible, so don't count them
# Hours after going live -> how many hours late the reading may still be taken (PC off, Facebook down).
MARKS = {3: 3, 24: 18, 72: 24, 168: 72}
TRACK_DAYS = 10
ENOUGH = 8                    # videos with a 24-hour number before the writers are told anything
AWAKE = (6, 22)               # comment alerts only between these hours
QUIET_AFTER_ALERT = 3         # hours: the owner's own replies raise the count too, so don't alert on them

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def _load(path, default):
    try:
        return json.load(open(path, encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _save(board):
    tmp = PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as h:
        json.dump(board, h, indent=1, ensure_ascii=False)
    os.replace(tmp, PATH)


def _when(value):
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _headline(text):
    """The post's first line without its emoji lead."""
    line = next((ln for ln in str(text or "").splitlines() if ln.strip()), "")
    return re.sub(r"^[^\w\"'“‘]+", "", line).strip()[:110]


def _details(label, item, card, report):
    """What we want to compare posts by, read once from the card and its render report."""
    look = report.get("look") or ""
    beats = [b.get("kind") for b in report.get("beats") or []]
    layout = re.search(r"slides (\w+)", look)
    captions = re.search(r"captions (\w+)", look)
    tags = {t.lower() for t in re.findall(r"#(\w+)", item.get("text") or "")}
    voice = ("music only" if report.get("edition") == "music"
             else "backup voice (Kokoro)" if report.get("backupVoice") else card.get("voiceName"))
    return {
        "label": label,
        "headline": card.get("headline") or _headline(item.get("text")),
        "hook": card.get("hook") or "",
        "kind": "video" if item.get("video") else "image",
        "voice": voice if item.get("video") else None,
        # Text-only videos (Dec 24 evening) say nothing about a picture layout.
        "layout": layout.group(1) if layout and any(k and k != "none" for k in beats) else None,
        # The live captions' design; every video before Dec 26 had the dark panel.
        "captions": (captions.group(1) if captions else "panel") if item.get("video") and layout else None,
        "footage": any(k in ("own", "newsFootage", "news", "clip") for k in beats),
        "region": "Ghana" if "ghana" in tags else "World" if tags & {"worldnews", "africa"} else "Other",
    }


def recent_posts(now):
    """(postId, live since, details) for everything that went live in the last TRACK_DAYS."""
    for back in range(TRACK_DAYS + 1):
        day = (now - timedelta(days=back)).date().isoformat()
        if day < PUBLIC_SINCE:
            break
        for label in (day, f"{day}-pm"):
            cards = None
            for item in _load(os.path.join(CONTENT, f"queue_{label}.json"), {}).get("items", []):
                if item.get("platform") != "facebook" or not item.get("postId") \
                        or item.get("status") not in ("scheduled", "posted"):
                    continue
                live = _when(item.get("scheduledFor") or item.get("postedAt"))
                if not live or live > now:
                    continue
                if cards is None:
                    cards = {c.get("slug"): c for c in
                             _load(os.path.join(CONTENT, f"cards_{label}.json"), {}).get("cards", [])}
                media = os.path.basename(item.get("video") or item.get("image") or "")
                slug = re.sub(r"_(9x16|4x5|1x1)$", "", os.path.splitext(media)[0])
                report = _load(os.path.join(CONTENT, label, "assets", f"{slug}.render.json"), {})
                details = _details(label, item, cards.get(slug, {}), report)
                if item.get("video"):
                    details["file"] = item["video"]
                yield item["postId"], live, details
        dive = _load(os.path.join(CONTENT, ".runs", f"deepdive_{day}.done.json"), {})
        live = _when(dive.get("scheduledFor")) if dive.get("postId") else None
        if live and live <= now:
            yield dive["postId"], live, {"label": day, "headline": dive.get("title") or "", "hook": "",
                                         "kind": "deep dive", "voice": dive.get("anchor"), "layout": None, "footage": False,
                                         "region": "Other", "seconds": dive.get("duration")}


def _read_numbers(posts, token):
    """{postId: {"views", "likes", "comments"}}; a removed post gives {"gone": True}; no answer = missing."""
    out = {}
    ids = list(posts)
    for i in range(0, len(ids), 40):
        chunk = ids[i:i + 40]
        batch = []
        for pid in chunk:
            fields = "likes.limit(0).summary(true),comments.limit(0).summary(true)"
            if posts[pid]["kind"] != "image":
                fields = "views," + fields
            batch.append({"method": "GET", "relative_url": f"v21.0/{pid}?fields={fields}"})
        try:
            replies = requests.post(GRAPH, timeout=60, data={"batch": json.dumps(batch), "access_token": token,
                                                             "include_headers": "false"}).json()
        except (requests.RequestException, ValueError):
            continue
        if not isinstance(replies, list):
            continue
        for pid, reply in zip(chunk, replies):
            try:
                body = json.loads((reply or {}).get("body") or "{}")
            except ValueError:
                continue
            error = body.get("error") or {}
            if error:
                if "does not exist" in str(error.get("message")):
                    out[pid] = {"gone": True}
                continue
            count = lambda key: ((body.get(key) or {}).get("summary") or {}).get("total_count")  # noqa: E731
            out[pid] = {"views": body.get("views"), "likes": count("likes"), "comments": count("comments")}
    return out


def _seconds(rec):
    if rec.get("seconds") or not rec.get("file"):
        return rec.get("seconds")
    import publish
    path = os.path.join(CONTENT, rec["file"])
    return round(publish.video_seconds(path) or 0, 1) or None if os.path.exists(path) else None


def update(log=print, now=None, alert=True):
    """Measure every recent post, keep the readings that are due, and tell the owner about new comments."""
    token = (_load(os.path.join(ROOT, "secrets.json"), {}).get("facebook") or {}).get("page_token")
    if not token:
        return {}
    now = now or datetime.now(timezone.utc)
    board = _load(PATH, {})
    live = {}
    for pid, since, details in recent_posts(now):
        rec = board.setdefault(pid, {"since": since.isoformat(), "at": {}})
        rec.update({k: v for k, v in details.items() if v is not None or k not in rec})
        if not rec.get("gone"):
            live[pid] = rec
    numbers = _read_numbers(live, token)
    news = []
    for pid, got in numbers.items():
        rec = live[pid]
        if got.get("gone"):
            rec["gone"] = True
            continue
        age = (now - _when(rec["since"])).total_seconds() / 3600
        rec["now"] = {**got, "h": round(age, 1)}
        for mark, late in MARKS.items():
            if mark <= age <= mark + late and str(mark) not in rec["at"]:
                rec["at"][str(mark)] = rec["now"]
        if rec.get("seconds") is None and rec["kind"] == "video":
            rec["seconds"] = _seconds(rec)
        total = got.get("comments") or 0
        if "told" not in rec:   # first look at this post: comments that are hours old aren't news
            rec["told"] = total if age > 1.5 else 0
        fresh = total - rec["told"]
        alerted = _when(rec.get("alerted")) if rec.get("alerted") else None
        if alerted and now - alerted < timedelta(hours=QUIET_AFTER_ALERT):
            rec["told"] = total
        elif fresh > 0 and AWAKE[0] <= datetime.now().hour < AWAKE[1]:
            news.append((pid, rec, fresh, total))
    if news and alert:
        lines = []
        for pid, rec, fresh, total in news:
            link = f"https://www.facebook.com/{'' if rec['kind'] == 'image' else 'reel/'}{pid}"
            lines.append(f"• {rec['headline']}: {fresh} new ({total} in all)\n  {link}")
        try:
            from notify import _secrets, send_telegram
            sent = send_telegram("💬 New comments: a quick reply helps the post",
                                 "\n".join(lines), _secrets().get("telegram"))
        except Exception as e:   # an alert must never stop the job
            sent = str(e)[:80]
        if sent is True:
            for _pid, rec, _fresh, total in news:
                rec["told"], rec["alerted"] = total, now.isoformat(timespec="seconds")
            log(f"comment alert sent for {len(news)} post(s)")
    _save(board)
    return board


def _day_one(board, days, now, kind="video"):
    """The news videos (or Deep Dives) of the last `days` that have a 24-hour reading: [(views, record)], best first."""
    out = []
    for rec in board.values():
        reading = (rec.get("at") or {}).get("24")
        if rec.get("kind") == kind and reading and isinstance(reading.get("views"), int) and not rec.get("gone") \
                and now - _when(rec["since"]) <= timedelta(days=days):
            out.append((reading["views"], rec))
    return sorted(out, key=lambda x: -x[0])


def _length_band(rec):
    s = rec.get("seconds")
    return None if not s else "up to 55 s" if s <= 55 else "55-60 s" if s <= 60 else "over 60 s"


def report_lines(days=14, board=None, now=None):
    """The morning report's audience section. "Typical" = the median, so one freak video can't decide."""
    now = now or datetime.now(timezone.utc)
    board = board if board is not None else _load(PATH, {})
    rows = _day_one(board, days, now)
    if len(rows) < 3:
        return []
    typical = lambda ns: f"{statistics.median(ns):.0f}"  # noqa: E731
    name = lambda r: f"{r[1]['headline'][:52]} ({r[0]})"  # noqa: E731
    lines = [f"Views after 24 hours, last {days} days: typical {typical([v for v, _ in rows])} over {len(rows)} videos.",
             "  Best: " + " · ".join(name(r) for r in rows[:3])]
    if len(rows) >= 6:
        lines.append("  Weakest: " + " · ".join(name(r) for r in rows[-2:][::-1]))
    for title, key in (("Voice", lambda r: r.get("voice")), ("Slides", lambda r: r.get("layout")),
                       ("Captions", lambda r: r.get("captions")),
                       ("Length", _length_band), ("Stories", lambda r: r.get("region"))):
        groups = {}
        for views, rec in rows:
            if key(rec):
                groups.setdefault(key(rec), []).append(views)
        if len(groups) > 1:
            lines.append(f"  {title}: " + " · ".join(
                f"{k} {typical(ns)} (over {len(ns)})" for k, ns in sorted(groups.items(), key=lambda g: -statistics.median(g[1]))))
    dives = _day_one(board, days, now, kind="deep dive")
    if dives:
        dives.sort(key=lambda r: r[1]["since"], reverse=True)
        lines.append("  Deep Dives, newest first: " + " · ".join(name(r) for r in dives[:3]))
    return lines


def audience_note(days=14, board=None, now=None):
    """For the writers' prompts: what viewers did with the latest videos. Empty until there's enough to learn from."""
    now = now or datetime.now(timezone.utc)
    rows = _day_one(board if board is not None else _load(PATH, {}), days, now)
    if len(rows) < ENOUGH:
        return ""
    show = lambda r: f"- {r[0]} views, {((r[1]['at']['24']).get('comments') or 0)} comments: {r[1]['headline']}" \
        + (f" | hook: {r[1]['hook']}" if r[1].get("hook") else "")  # noqa: E731
    return ("WHAT OUR VIEWERS WATCHED (Facebook views in each video's first 24 hours, last two weeks):\n"
            "Most watched:\n" + "\n".join(show(r) for r in rows[:5]) +
            "\nLeast watched:\n" + "\n".join(show(r) for r in rows[-4:]) +
            "\nLearn from it when you choose between equally newsworthy stories and when you write hooks, headlines "
            "and closing questions. Never drop an important story, and never exaggerate, because of these numbers.")


if __name__ == "__main__":
    b = update(alert=False)
    print(f"{len(b)} post(s) tracked")
    print("\n".join(report_lines(board=b)) or "(not enough 24-hour readings yet)")
    print(audience_note(board=b) or "(nothing for the writers yet)")
