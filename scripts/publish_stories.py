"""Post GreaterNews news posts to the Page's Stories too (Facebook's weekly goal: 14 stories).

Runs every 30 minutes (Task Scheduler "GreaterNews Stories", see install_news_schedule.py). A story is
posted only after its Facebook post has gone live, at the end of the 2-hour review window, and only if
that post still exists: a post deleted during the review window never becomes a story.

- A video of 60 seconds or less goes up as a video story (the API's limit for stories).
- Anything else goes up as its card image (the 9:16 card when rendered, else the 4:5 one).
- At most MAX_PER_DAY stories a day (one per news post); each queue item gets "storyId" so it is never
  posted twice.
- Only while the news is fresh and people are up: within FRESH_HOURS of the post going live, and between
  AWAKE hours. (Until Dec 25 the limit was 4 a day and any post under 20 hours old counted, so the day's
  stories were used up at 00:05 on yesterday's posts and today's news got none.)

The same job measures every recent post and reports new comments (scoreboard.py), and warns the owner when the
PC is almost out of memory (pc_health.py).

  python scripts/publish_stories.py            # post what's due
  python scripts/publish_stories.py --dry-run  # list what would be posted
"""

import argparse
import json
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import publish  # noqa: E402  (secrets, Graph URL, video length)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONTENT = os.path.join(ROOT, "content")
RUNS = os.path.join(CONTENT, ".runs")
LOG = os.path.join(CONTENT, "stories.log")
MAX_PER_DAY = 6
FRESH_HOURS = 4
AWAKE = (6, 22)   # local hours; Ghana is on GMT
STORY_VIDEO_MAX = 60

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def log(msg):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line)
    with open(LOG, "a", encoding="utf-8") as h:
        h.write(line + "\n")


def _when(item):
    value = item.get("scheduledFor") or item.get("postedAt")
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def due_items(now):
    """Live Facebook posts from today's and yesterday's runs that have no story yet."""
    today = now.date()
    labels = []
    for d in (today, today - timedelta(days=1)):
        labels += [d.isoformat(), f"{d.isoformat()}-pm"]
    for label in labels:
        path = os.path.join(CONTENT, f"queue_{label}.json")
        try:
            queue = json.load(open(path, encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for item in queue.get("items", []):
            if item.get("platform") != "facebook" or item.get("status") not in ("scheduled", "posted"):
                continue
            if not item.get("postId") or item.get("storyId") or item.get("storySkip"):
                continue
            when = _when(item)
            if not when or when > now or when < now - timedelta(hours=FRESH_HOURS):
                continue   # not live yet, or no longer news
            yield label, path, queue, item


def still_there(post_id, token):
    """True = on the page, False = removed, None = no clear answer (ask again at the next run)."""
    try:
        r = requests.get(f"{publish.GRAPH}/{post_id}", params={"fields": "id", "access_token": token}, timeout=30)
        body = r.json() or {}
    except (requests.RequestException, ValueError):
        return None
    if r.ok and "id" in body:
        return True
    return False if "does not exist" in str((body.get("error") or {}).get("message")) else None


def video_story(page_id, token, path):
    start = requests.post(f"{publish.GRAPH}/{page_id}/video_stories", data={"upload_phase": "start", "access_token": token},
                          timeout=60)
    start.raise_for_status()
    info = start.json()
    with open(path, "rb") as handle:
        up = requests.post(info.get("upload_url") or f"{publish.RUPLOAD}/{info['video_id']}", data=handle, timeout=600,
                           headers={"Authorization": f"OAuth {token}", "offset": "0", "file_size": str(os.path.getsize(path)),
                                    "Content-Type": "application/octet-stream"})
    up.raise_for_status()
    done = requests.post(f"{publish.GRAPH}/{page_id}/video_stories", timeout=180,
                         data={"upload_phase": "finish", "video_id": info["video_id"], "access_token": token})
    done.raise_for_status()
    body = done.json()
    if not body.get("success"):
        raise RuntimeError(f"video story not published: {done.text[:200]}")
    return str(body.get("post_id") or info["video_id"])


def photo_story(page_id, token, path):
    with open(path, "rb") as handle:
        up = requests.post(f"{publish.GRAPH}/{page_id}/photos", timeout=120,
                           data={"published": "false", "access_token": token}, files={"source": handle})
    up.raise_for_status()
    done = requests.post(f"{publish.GRAPH}/{page_id}/photo_stories", timeout=60,
                         data={"photo_id": up.json()["id"], "access_token": token})
    done.raise_for_status()
    body = done.json()
    if not body.get("success"):
        raise RuntimeError(f"photo story not published: {done.text[:200]}")
    return str(body.get("post_id") or "")


def story_media(item):
    """(kind, path): the clip when it fits a story, else the best card image."""
    video = item.get("video")
    if video:
        vpath = os.path.join(CONTENT, video)
        secs = publish.video_seconds(vpath) if os.path.exists(vpath) else None
        if secs and 3 <= secs <= STORY_VIDEO_MAX:
            return "video", vpath
    image = item.get("image") or ""
    for candidate in (image.replace("_4x5.png", "_9x16.png"), image):
        if candidate and os.path.exists(os.path.join(CONTENT, candidate)):
            return "photo", os.path.join(CONTENT, candidate)
    return None, None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    fb = publish.load_secrets()["facebook"]
    page_id, token = fb["page_id"], fb["page_token"]
    now = datetime.now(timezone.utc)
    if not a.dry_run:
        try:
            import scoreboard
            scoreboard.update(log=log)
        except Exception as e:   # the numbers must never stop the stories
            log(f"scoreboard: skipped ({str(e)[:160]})")
        try:
            import pc_health
            pc_health.alert_once_a_day(log=log)
        except Exception as e:
            log(f"memory check: skipped ({str(e)[:120]})")
    if not AWAKE[0] <= datetime.now().hour < AWAKE[1] and not a.dry_run:
        return 0
    os.makedirs(RUNS, exist_ok=True)
    state_path = os.path.join(RUNS, f"stories_{date.today().isoformat()}.json")
    state = json.load(open(state_path, encoding="utf-8")) if os.path.exists(state_path) else {"posted": []}
    posted_today = len(state["posted"])
    for label, path, queue, item in sorted(due_items(now), key=lambda x: _when(x[3])):
        if posted_today >= MAX_PER_DAY:
            break
        head = (item.get("text") or "").strip().splitlines()[0][:70]
        kind, media = story_media(item)
        if not media:
            item["storySkip"] = "no media"
        elif a.dry_run:
            print(f"would post {kind} story: {head}")
            continue
        elif (there := still_there(item["postId"], token)) is None:
            log(f"Facebook gave no clear answer, trying again next time: {head}")
            continue
        elif not there:
            item["storySkip"] = "post no longer on the page"
            log(f"skip (post was removed): {head}")
        else:
            try:
                sid = video_story(page_id, token, media) if kind == "video" else photo_story(page_id, token, media)
                item["storyId"], item["storyAt"] = sid, now.isoformat(timespec="seconds")
                state["posted"].append(sid)
                posted_today += 1
                log(f"story posted ({kind}): {head}")
            except Exception as e:   # one failure must not block the rest; retried next run
                item["storyFail"] = int(item.get("storyFail") or 0) + 1
                if item["storyFail"] >= 3:
                    item["storySkip"] = f"failed 3 times: {str(e)[:120]}"
                log(f"story failed ({kind}): {head}: {str(e)[:200]}")
        if not a.dry_run:
            publish.save_queue(path, queue)
            with open(state_path, "w", encoding="utf-8") as h:
                json.dump(state, h)
        time.sleep(2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
