"""GreaterNews auto-publisher.

Reads content/queue_<date>.json and posts approved items to Facebook (Graph API)
and X (API v2 + v1.1 media). Credentials live in C:\\GreaterNews\\secrets.json
(git-ignored) — see PUBLISHING_SETUP.md for how to create them.

Usage:
  python scripts/publish.py --dry-run          preview everything without posting
  python scripts/publish.py --next             post the single next pending item
  python scripts/publish.py --all              post every pending item now
  python scripts/publish.py --date 2026-07-06  target a specific day's queue

Scheduling (Facebook only): give a queue item a "scheduleAt" field and --all/--next will
schedule it with Facebook instead of posting immediately. "scheduleAt" accepts an ISO time
in Ghana/UTC ("2026-07-18T17:00:00") or an offset from now ("+3h", "+90m", "+2d").
Facebook requires the time to be 10 minutes to 75 days in the future.
"""

import argparse
import base64
import hashlib
import hmac
import json
import os
import secrets as pysecrets
import sys
import time
import urllib.parse
from datetime import date

import requests

# Windows consoles default to cp1252, which can't print the emoji in post text.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SECRETS_PATH = os.path.join(ROOT, "secrets.json")
GRAPH = "https://graph.facebook.com/v21.0"
GRAPH_VIDEO = "https://graph-video.facebook.com/v21.0"  # video uploads use the video host


def load_secrets():
    if not os.path.exists(SECRETS_PATH):
        return None
    with open(SECRETS_PATH, encoding="utf-8") as handle:
        return json.load(handle)


def load_queue(run_date):
    path = os.path.join(ROOT, "content", f"queue_{run_date}.json")
    if not os.path.exists(path):
        print(f"No queue at {path} — nothing to publish.")
        sys.exit(0)
    with open(path, encoding="utf-8") as handle:
        return path, json.load(handle)


def save_queue(path, queue):
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(queue, handle, indent=2, ensure_ascii=False)


def log_to_posted_log(item, run_date):
    """Append the published headline to posted_log.md so the morning run's no-repeat check sees it."""
    path = os.path.join(ROOT, "posted_log.md")
    headline = item["text"].split("\n")[0][:120]
    line = f"- {run_date} - [{item['platform']}] {headline}\n"
    try:
        existing = open(path, encoding="utf-8").read() if os.path.exists(path) else "# posted_log\n\n"
        if "No stories logged yet" in existing:
            existing = "# posted_log\n\n"
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(existing.rstrip("\n") + "\n" + line)
    except Exception as error:
        print(f"  (posted_log.md update failed: {error})")


# ---------- scheduling ----------

def parse_duration(value):
    """Seconds for an offset like '45m', '2h', '+3h', '1d'."""
    text = str(value).strip().lstrip("+")
    unit = text[-1].lower()
    mult = {"m": 60, "h": 3600, "d": 86400}.get(unit)
    if mult is None:
        raise ValueError(f"bad duration '{value}' (use 45m, 2h, 1d)")
    return float(text[:-1]) * mult


def plan_times(at, count, min_lead_s=5400, gap_s=2700, now=None):
    """Unix times for `count` posts at Ghana (= UTC) clock times today, e.g. "07:30,08:15,09:00" — the
    hours most Ghanaians are on Facebook. Never sooner than `min_lead_s` from now (the editor's review
    time) and at least `gap_s` apart; posts beyond the list follow `gap_s` after the last one."""
    from datetime import datetime, timedelta, timezone
    now = now or time.time()
    today = datetime.fromtimestamp(now, timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    wanted = []
    for part in str(at or "").split(","):
        if ":" in part:
            h, m = part.strip().split(":")[:2]
            wanted.append(int((today + timedelta(hours=int(h), minutes=int(m))).timestamp()))
    out = []
    for i in range(count):
        t = wanted[i] if i < len(wanted) else (out[-1] + gap_s if out else now + min_lead_s)
        t = max(t, now + min_lead_s)
        if out:
            t = max(t, out[-1] + gap_s)
        out.append(int(t))
    return out


def resolve_schedule(value):
    """Validate a scheduleAt value and return a future Unix timestamp.

    Accepts an ISO datetime (treated as Ghana/UTC, e.g. "2026-07-18T17:00:00")
    or an offset from now ("+3h", "+90m", "+2d"). Raises ValueError if the time
    is outside Facebook's allowed window (10 minutes to 75 days ahead).
    """
    from datetime import datetime, timezone

    now = time.time()
    text = str(value).strip()

    if text.startswith("+"):
        unit = text[-1].lower()
        mult = {"m": 60, "h": 3600, "d": 86400}.get(unit)
        if mult is None:
            raise ValueError(f"bad offset '{value}' (use +90m, +3h, +2d)")
        ts = int(now + float(text[1:-1]) * mult)
    else:
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        ts = int(dt.timestamp())

    if ts < now + 600:
        raise ValueError("scheduled time must be at least 10 minutes ahead")
    if ts > now + 75 * 86400:
        raise ValueError("scheduled time must be within 75 days")
    return ts


# ---------- Facebook ----------

# Reels are what Facebook shows to people who don't follow the page yet; an ordinary page video
# mostly reaches existing followers (2026-12-07: 8 followers, videos at 0-10 views; 2026-12-25: a Deep Dive
# sent the ordinary way had 8 views after 11 hours, that week's Reels about 200 in a day). Meta's limit for
# Reels sent through the API is 90 seconds; anything longer stays an ordinary video.
REEL_MAX_SECONDS = 89
RUPLOAD = "https://rupload.facebook.com/video-upload/v21.0"


def video_seconds(path):
    try:
        import subprocess
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                             capture_output=True, text=True, timeout=30,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip()
        return float(out)
    except (OSError, ValueError):
        return None


def reel_state(video_id, token):
    """Facebook's own record of the reel: 'published', 'scheduled', 'draft', 'error' or ''."""
    try:
        r = requests.get(f"{GRAPH}/{video_id}", params={"fields": "status", "access_token": token}, timeout=30)
        return (((r.json().get("status") or {}).get("publishing_phase") or {}).get("publish_status") or "").lower()
    except (requests.RequestException, ValueError):
        return ""


def publish_reel(page_id, token, video_path, description, scheduled_ts=None, state=None):
    """Reels Publishing API: start a session, upload the file to rupload.facebook.com, finish as
    PUBLISHED or SCHEDULED (Facebook publishes it at that time, like the 2h review-window posts).
    Returns the reel's video id. Raises on failure — but only after checking Facebook didn't accept
    it anyway, so a fallback can never post the story twice."""
    start = requests.post(f"{GRAPH}/{page_id}/video_reels", data={"upload_phase": "start", "access_token": token}, timeout=60)
    start.raise_for_status()
    video_id = start.json()["video_id"]
    with open(video_path, "rb") as handle:
        upload = requests.post(f"{RUPLOAD}/{video_id}", data=handle, timeout=600,
                               headers={"Authorization": f"OAuth {token}", "offset": "0",
                                        "file_size": str(os.path.getsize(video_path)),
                                        "Content-Type": "application/octet-stream"})
    upload.raise_for_status()
    finish = {"upload_phase": "finish", "video_id": video_id, "description": description, "access_token": token,
              "video_state": state or ("SCHEDULED" if scheduled_ts else "PUBLISHED")}
    if scheduled_ts and finish["video_state"] == "SCHEDULED":
        finish["scheduled_publish_time"] = str(scheduled_ts)
    try:
        done = requests.post(f"{GRAPH}/{page_id}/video_reels", data=finish, timeout=180)
        done.raise_for_status()
        if done.json().get("success"):
            return video_id
        problem = f"finish returned {done.text[:200]}"
    except requests.RequestException as e:
        problem = str(e)[:200]
    for _ in range(6):   # did Facebook take it anyway? (then it must not be posted again)
        if reel_state(video_id, token) in ("published", "scheduled", "draft"):
            return video_id
        time.sleep(10)
    raise RuntimeError(f"reel {video_id} not published: {problem}")


def cover_path(item):
    """The picture a video gets as its cover: a Deep Dive's cover card, or the story's own 9:16 card, which is
    made next to its video. None when there is no such picture."""
    video = item.get("video") or ""
    for name in (item.get("thumb"), f"{os.path.splitext(video)[0]}.png" if video else None):
        path = os.path.join(ROOT, "content", name) if name else None
        if path and os.path.exists(path):
            return path
    return None


def set_covers(items, token, patience=360, pause=20):
    """Give each Reel its headline card as the cover (owner, Dec 26). Left alone, Facebook picks a frame of the
    video, often with half a caption across it. The Reels call takes no cover, so it is added to the uploaded
    video, which Facebook may still be preparing: hence the rounds. item["coverSet"] says whether it was taken."""
    waiting = [item for item in items if cover_path(item)]
    until, problems = time.time() + patience, {}
    while waiting:
        for item in list(waiting):
            path = cover_path(item)
            try:
                with open(path, "rb") as handle:
                    r = requests.post(f"{GRAPH}/{item['postId']}/thumbnails", timeout=60,
                                      data={"is_preferred": "true", "access_token": token},
                                      files={"source": (os.path.basename(path), handle, "image/png")})
                item["coverSet"] = bool(r.ok and r.json().get("success", True))
                problems[item["postId"]] = r.text[:160]
            except (OSError, ValueError, requests.RequestException) as e:
                item["coverSet"] = False
                problems[item["postId"]] = str(e).replace(token, "…")[:160]
            if item["coverSet"]:
                print(f"  cover set: {os.path.basename(path)}")
                waiting.remove(item)
        if waiting and time.time() + pause > until:
            for item in waiting:
                print(f"  cover not set for {item['postId']}: {problems[item['postId']]}")
            return
        if waiting:
            time.sleep(pause)


def publish_facebook(item, creds, scheduled_ts=None):
    page_id = creds["page_id"]
    token = creds["page_token"]
    video = item.get("video")
    image = item.get("image")

    # A scheduled post is created unpublished with a future publish time; Facebook
    # then publishes it server-side, so this machine need not be running at that time.

    # Video story → upload the clip as a video post (the text becomes the description).
    if video:
        video_path = os.path.join(ROOT, "content", video)
        if not os.path.exists(video_path):
            raise FileNotFoundError(f"video not found: {video_path}")
        seconds = video_seconds(video_path)
        if not item.get("asVideo") and seconds and 3 <= seconds <= REEL_MAX_SECONDS:
            try:
                reel_id = publish_reel(page_id, token, video_path, item["text"], scheduled_ts)
                item["format"] = "reel"   # its cover is added once every post is in (set_covers)
                return reel_id
            except Exception as e:   # the story still goes out, as an ordinary video
                print(f"  reel failed ({str(e)[:160]}) — posting as an ordinary video instead")
        vdata = {"description": item["text"], "access_token": token}
        if scheduled_ts:
            vdata["published"] = "false"
            vdata["scheduled_publish_time"] = str(scheduled_ts)
        thumb_path = cover_path(item)
        with open(video_path, "rb") as handle:
            files = {"source": handle}
            thumb_handle = open(thumb_path, "rb") if thumb_path else None
            try:
                if thumb_handle:
                    files["thumb"] = (os.path.basename(thumb_path), thumb_handle, "image/png")
                response = requests.post(
                    f"{GRAPH_VIDEO}/{page_id}/videos",
                    data=vdata,
                    files=files,
                    timeout=300,
                )
            finally:
                if thumb_handle:
                    thumb_handle.close()
        response.raise_for_status()
        return response.json().get("id", "")

    data = {"message": item["text"], "access_token": token}
    if scheduled_ts:
        data["published"] = "false"
        data["scheduled_publish_time"] = str(scheduled_ts)

    if image:
        image_path = os.path.join(ROOT, "content", image)
        if not os.path.exists(image_path):
            raise FileNotFoundError(f"image not found: {image_path}")
        with open(image_path, "rb") as handle:
            response = requests.post(
                f"{GRAPH}/{page_id}/photos",
                data=data,
                files={"source": handle},
                timeout=60,
            )
    else:
        response = requests.post(
            f"{GRAPH}/{page_id}/feed",
            data=data,
            timeout=60,
        )

    response.raise_for_status()
    result = response.json()
    return result.get("post_id") or result.get("id", "")


# ---------- X (OAuth 1.0a signing) ----------

def oauth1_header(method, url, creds, extra_params=None):
    oauth = {
        "oauth_consumer_key": creds["api_key"],
        "oauth_nonce": pysecrets.token_hex(16),
        "oauth_signature_method": "HMAC-SHA1",
        "oauth_timestamp": str(int(time.time())),
        "oauth_token": creds["access_token"],
        "oauth_version": "1.0",
    }
    params = {**oauth, **(extra_params or {})}
    encoded = "&".join(
        f"{urllib.parse.quote(key, safe='')}={urllib.parse.quote(str(value), safe='')}"
        for key, value in sorted(params.items())
    )
    base = "&".join([method.upper(), urllib.parse.quote(url, safe=""), urllib.parse.quote(encoded, safe="")])
    signing_key = f"{urllib.parse.quote(creds['api_secret'], safe='')}&{urllib.parse.quote(creds['access_secret'], safe='')}"
    signature = base64.b64encode(hmac.new(signing_key.encode(), base.encode(), hashlib.sha1).digest()).decode()
    oauth["oauth_signature"] = signature
    header = ", ".join(f'{key}="{urllib.parse.quote(str(value), safe="")}"' for key, value in sorted(oauth.items()))
    return f"OAuth {header}"


def publish_x(item, creds):
    media_ids = []
    image = item.get("image")

    if image:
        image_path = os.path.join(ROOT, "content", image)
        if not os.path.exists(image_path):
            raise FileNotFoundError(f"image not found: {image_path}")
        upload_url = "https://upload.twitter.com/1.1/media/upload.json"
        with open(image_path, "rb") as handle:
            response = requests.post(
                upload_url,
                headers={"Authorization": oauth1_header("POST", upload_url, creds)},
                files={"media": handle},
                timeout=120,
            )
        response.raise_for_status()
        media_ids.append(response.json()["media_id_string"])

    tweet_url = "https://api.x.com/2/tweets"
    payload = {"text": item["text"]}
    if media_ids:
        payload["media"] = {"media_ids": media_ids}

    response = requests.post(
        tweet_url,
        headers={"Authorization": oauth1_header("POST", tweet_url, creds), "Content-Type": "application/json"},
        json=payload,
        timeout=60,
    )
    response.raise_for_status()
    return response.json().get("data", {}).get("id", "")


# ---------- main ----------

def check_credentials(creds):
    """Read-only validation of both platforms — never posts anything."""
    ok = True

    fb = creds.get("facebook", {})
    if fb.get("page_id") and fb.get("page_token"):
        try:
            response = requests.get(
                f"{GRAPH}/{fb['page_id']}",
                params={"fields": "name,followers_count", "access_token": fb["page_token"]},
                timeout=30,
            )
            response.raise_for_status()
            data = response.json()
            print(f"  Facebook OK — page: {data.get('name')} ({data.get('followers_count', '?')} followers)")
        except Exception as error:
            ok = False
            print(f"  Facebook FAILED: {error}")
    else:
        ok = False
        print("  Facebook: page_id/page_token missing from secrets.json")

    x = creds.get("x", {})
    if all(x.get(key) for key in ("api_key", "api_secret", "access_token", "access_secret")):
        try:
            url = "https://api.x.com/2/users/me"
            response = requests.get(url, headers={"Authorization": oauth1_header("GET", url, x)}, timeout=30)
            response.raise_for_status()
            data = response.json().get("data", {})
            print(f"  X OK — account: @{data.get('username')} ({data.get('name')})")
        except Exception as error:
            ok = False
            print(f"  X FAILED: {error}")
    else:
        ok = False
        print("  X: one or more keys missing from secrets.json")

    return ok


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--date", default=date.today().isoformat())
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--check", action="store_true", help="validate credentials read-only, post nothing")
    parser.add_argument("--next", action="store_true", help="post only the next pending item")
    parser.add_argument("--all", action="store_true", help="post every pending item")
    parser.add_argument("--schedule", metavar="OFFSET", help="auto-schedule pending items (Facebook) starting this far ahead, e.g. +2h — they land in Facebook's scheduled queue for review before going live")
    parser.add_argument("--stagger", default="45m", help="gap between auto-scheduled items (default 45m)")
    parser.add_argument("--at", metavar="HH:MM,...", help="schedule pending items at these Ghana clock times today "
                        "(best-time slots), never sooner than --min-lead from now")
    parser.add_argument("--min-lead", default="90m", help="with --at: the least review time before a post goes live")
    args = parser.parse_args()

    if args.check:
        creds = load_secrets()
        if creds is None:
            print("No secrets.json found at C:\\GreaterNews\\secrets.json — see PUBLISHING_SETUP.md")
            sys.exit(1)
        print("Checking credentials (read-only)...")
        sys.exit(0 if check_credentials(creds) else 1)

    queue_path, queue = load_queue(args.date)
    pending = [item for item in queue.get("items", []) if item.get("status", "pending") == "pending"]

    if not pending:
        print("Queue is empty — everything already posted.")
        return

    creds = load_secrets()
    if args.dry_run or creds is None:
        if creds is None and not args.dry_run:
            print("No secrets.json found — running as dry-run. See PUBLISHING_SETUP.md to go live.\n")
        from datetime import datetime, timezone

        base = int(time.time() + parse_duration(args.schedule)) if args.schedule else None
        stagger = int(parse_duration(args.stagger)) if (base and args.stagger) else 0
        for index, item in enumerate(pending):
            if item.get("scheduleAt"):
                when = f" @ {item['scheduleAt']}"
            elif base:
                when = " @ " + datetime.fromtimestamp(base + index * stagger, timezone.utc).isoformat() + " (auto)"
            else:
                when = ""
            media = f"VIDEO {item['video']}" if item.get("video") else (item.get("image") or "(no media)")
            print(f"[would post to {item['platform']}{when}] {media}")
            print(f"  {item['text'][:160]}{'…' if len(item['text']) > 160 else ''}\n")
        print(f"{len(pending)} item(s) pending.")
        return

    def platform_configured(platform):
        if platform == "facebook":
            fb = creds.get("facebook", {})
            return bool(fb.get("page_id") and fb.get("page_token"))
        if platform == "x":
            x = creds.get("x", {})
            return all(x.get(key) for key in ("api_key", "api_secret", "access_token", "access_secret"))
        return False

    # Only attempt platforms with stored credentials — an unconfigured platform's items
    # stay pending (ready for when its keys arrive) without blocking the others.
    postable = [item for item in pending if platform_configured(item["platform"])]
    skipped = len(pending) - len(postable)
    if skipped:
        print(f"({skipped} item(s) for unconfigured platforms left pending)")
    if not postable:
        print("No pending items for configured platforms.")
        return

    to_post = postable[:1] if args.next else postable if args.all else postable[:1]
    posted = 0
    scheduled = 0

    # --schedule auto-schedules items that don't already carry a scheduleAt, starting `--schedule`
    # ahead and spaced by `--stagger` so a day's posts spread out instead of firing together.
    from datetime import datetime, timezone

    schedule_base = int(time.time() + parse_duration(args.schedule)) if args.schedule else None
    stagger_sec = int(parse_duration(args.stagger)) if (schedule_base and args.stagger) else 0
    planned = plan_times(args.at, len(to_post), parse_duration(args.min_lead), parse_duration(args.stagger or "45m")) \
        if args.at else None

    for index, item in enumerate(to_post):
        platform = item["platform"]
        scheduled_ts = None
        try:
            if item.get("scheduleAt"):
                scheduled_ts = resolve_schedule(item["scheduleAt"])
            elif planned:
                scheduled_ts = planned[index]
            elif schedule_base:
                scheduled_ts = schedule_base + index * stagger_sec
            if platform == "facebook":
                post_id = publish_facebook(item, creds["facebook"], scheduled_ts)
            elif platform == "x":
                if scheduled_ts:
                    raise RuntimeError("X scheduling is not supported")
                post_id = publish_x(item, creds["x"])
            else:
                print(f"Unknown platform '{platform}' — skipped.")
                continue
            item["postId"] = post_id
            if scheduled_ts:
                item["status"] = "scheduled"
                item["scheduledFor"] = datetime.fromtimestamp(scheduled_ts, timezone.utc).isoformat()
                scheduled += 1
                print(f"SCHEDULED on {platform} for {item['scheduledFor']}: {post_id} — {item['text'][:50]}…")
            else:
                item["status"] = "posted"
                item["postedAt"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                posted += 1
                print(f"POSTED to {platform}: {post_id} — {item['text'][:60]}…")
            log_to_posted_log(item, args.date)
        except Exception as error:  # keep the queue moving; failures stay pending
            item["status"] = "pending"
            item["lastError"] = str(error)[:300]
            print(f"FAILED on {platform}: {error}")

    save_queue(queue_path, queue)
    reels = [item for item in to_post if item.get("format") == "reel" and item.get("status") in ("scheduled", "posted")]
    if reels:
        set_covers(reels, creds["facebook"]["page_token"])
        save_queue(queue_path, queue)
    remaining = len([item for item in queue.get("items", []) if item.get("status", "pending") == "pending"])
    print(f"Done: {posted} posted, {scheduled} scheduled, {remaining} still pending.")


if __name__ == "__main__":
    main()
