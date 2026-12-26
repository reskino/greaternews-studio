"""Automatic Deep Dive: hottest story -> cited research -> video -> scheduled Facebook post.

Called by news_run.py on Mon/Wed/Fri mornings (or: python scripts/deep_dive_auto.py [--no-publish]).
  1. Rank today's headlines (Claude first, Groq fallback — deep_dive_studio.curate) and take the
     strongest one (score 7+) that isn't a story we've done a Deep Dive on in the last 3 weeks.
  2. Research it (cited brief + script; deep_dive_studio.run_research — Claude API credit first).
  3. Build the video (deep_dive_build.py) and run a quality gate: it must build, last 40-240s,
     have a cover card, and miss at most one chapter's visual. Fails the gate -> NOT posted.
  4. Schedule it on Facebook 2h30m out (after the daily posts' slots), cover card as thumbnail.
The editor gets the result in the run report and can delete it in Facebook before it goes live.
"""

import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DD = os.path.join(ROOT, "content", "deep-dive")
SPEC = os.path.join(DD, "spec.json")
PY = sys.executable
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
STOP = {"the", "and", "for", "with", "from", "after", "over", "into", "amid", "says", "said", "news", "new",
        "ghana", "africa", "world", "global", "impact", "update", "latest", "today", "how", "why", "what"}


def _words(text):
    return {w for w in re.findall(r"[a-z]{3,}", (text or "").lower()) if w not in STOP}


def recent_topics(days=21):
    """Word sets of Deep Dives made in the last `days` days (their specs + queued posts)."""
    cutoff = time.time() - days * 86400
    out = []
    for p in glob.glob(os.path.join(DD, "specs", "*.json")) + glob.glob(os.path.join(ROOT, "content", "queue_deepdive_*.json")):
        if os.path.getmtime(p) >= cutoff:
            out.append(_words(os.path.basename(p).replace("queue_deepdive_", "").replace("-", " ")))
    return out


def already_done(topic, recent):
    w = _words(topic)
    return any(w and len(w & r) / max(1, min(len(w), len(r))) >= 0.5 for r in recent)


def _run(cmd, timeout):
    p = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=timeout, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def repair_pictures(slug, repairs, log=print):
    """Swap the pictures the editor turned down and build the video again (the voice comes from disk).
    `repairs`: {chapter number, 0 = the cover: reason}. The finished video is kept if the rebuild fails."""
    try:
        shown = json.load(open(os.path.join(DD, f"{slug}_credits.json"), encoding="utf-8"))
        spec = json.load(open(SPEC, encoding="utf-8"))
        if spec.get("slug") != slug:
            return False
        for n, why in repairs.items():
            if n == 0:
                cover, better = spec.setdefault("cover", {}), [x.strip() for x in why.split(";") if x.strip()]
                cover["reject"] = sorted({*(cover.get("reject") or []), (shown.get("cover") or {}).get("source") or ""} - {""})
                if better:
                    cover["query"] = better[0]
            elif n <= min(len(spec["chapters"]), len(shown.get("chapters") or [])):
                vis = spec["chapters"][n - 1]["visual"]
                vis["reject"] = sorted({*(vis.get("reject") or []), shown["chapters"][n - 1].get("source") or ""} - {""})
                vis["why"] = why
                vis.pop("file", None)
            log(f"deep dive: new picture for {'the cover' if n == 0 else f'chapter {n}'} ({why[:120]})")
        json.dump(spec, open(SPEC, "w", encoding="utf-8"), indent=2, ensure_ascii=False)
    except (OSError, ValueError, KeyError) as e:
        log(f"deep dive: picture repair skipped ({e})")
        return False
    files = [os.path.join(DD, f"{slug}{end}") for end in ("_9x16.mp4", "_cover.png", "_credits.json")]
    for f in files:
        if os.path.exists(f):
            shutil.copy(f, f + ".before")
    code, out = _run([PY, os.path.join(ROOT, "scripts", "deep_dive_build.py"), SPEC], timeout=2400)
    ok = code == 0 and "Done: " in out and out.count("NO ASSET") <= 1
    for f in files:
        if os.path.exists(f + ".before"):
            if ok:
                os.remove(f + ".before")
            else:
                os.replace(f + ".before", f)
    if not ok:
        log("deep dive: the rebuild failed, the first version is kept: " + out.strip()[-160:])
        return False
    _run([PY, os.path.join(ROOT, "scripts", "deep_dive_publish.py"), SPEC], timeout=120)   # credits changed
    return True


def run(publish=True, log=print):
    from deep_dive_studio import curate, run_research, trending_stories

    stories = trending_stories()
    picks, engine = curate(stories)
    recent = recent_topics()
    pick = next((p for p in picks if (p.get("score") or 0) >= 7 and not already_done(p.get("topic") or p["title"], recent)), None)
    if not pick:
        return {"ok": False, "error": "no fresh story scored 7+ today — skipped (nothing posted)"}
    topic = pick.get("topic") or pick["title"]
    log(f"deep dive: picked '{topic}' (score {pick.get('score')}, ranked by {engine})")

    # Keep whatever the Studio had open: save the current spec under its slug before research replaces it.
    try:
        current = json.load(open(SPEC, encoding="utf-8"))
        if current.get("slug"):
            os.makedirs(os.path.join(DD, "specs"), exist_ok=True)
            keep = os.path.join(DD, "specs", f"{current['slug']}.json")
            if not os.path.exists(keep):
                shutil.copy(SPEC, keep)
    except (OSError, ValueError):
        pass

    res = run_research(topic, "short")   # under 90 seconds, so it can go out as a Reel (publish.REEL_MAX_SECONDS)
    if not res.get("ok"):
        return {"ok": False, "error": f"research failed for '{topic}'", "topic": topic}
    slug = res["slug"]
    log(f"deep dive: researched ({res.get('engine')}) -> {slug}")
    try:   # always the lead voice, a woman's (owner, Dec 26: "the male voice should be out")
        import news_run
        s = json.load(open(SPEC, encoding="utf-8"))
        s["groq_voice"] = news_run.anchor_voices()[0]
        json.dump(s, open(SPEC, "w", encoding="utf-8"), indent=2, ensure_ascii=False)
        log(f"deep dive: voice {s['groq_voice']}")
    except (OSError, ValueError, ImportError) as e:
        log(f"deep dive: voice left as is ({e})")

    code, out = _run([PY, os.path.join(ROOT, "scripts", "deep_dive_build.py"), SPEC], timeout=2400)
    m = re.search(r"Done: .*\((\d+(?:\.\d+)?)s\)", out)
    duration = float(m.group(1)) if m else 0.0
    missing = out.count("NO ASSET")
    has_cover = os.path.exists(os.path.join(DD, f"{slug}_cover.png"))
    spec = json.load(open(SPEC, encoding="utf-8"))
    result = {"topic": topic, "slug": slug, "title": (spec.get("cover") or {}).get("headline") or topic,
              "duration": duration, "caption": (spec.get("post") or {}).get("caption", ""),
              "anchor": spec.get("groq_voice")}   # for the scoreboard
    used = re.search(r"voice: every chapter read by the (\w+) voice", out)   # deep_dive_build's fallback line
    if used:
        result["voice"] = {"kokoro": "the usual voice failed, so the PC's own voice (Kokoro Heart) read it",
                           "groq": "ElevenLabs failed, so the Groq voice read it",
                           "windows": "every other voice failed, so the built-in Windows voice read it: listen before it goes live",
                           }.get(used.group(1), f"read by the {used.group(1)} voice")
    gate = []
    if code != 0 or not m:
        gate.append("the video did not build")
    if m and not (40 <= duration <= 240):
        gate.append(f"length {duration:.0f}s is outside 40-240s")
    if missing > 1:
        gate.append(f"{missing} chapters have no picture")
    if not has_cover:
        gate.append("no cover card")
    if gate:
        return {**result, "ok": False, "error": "quality check failed (" + "; ".join(gate) + ") — NOT posted; open the Studio to fix"}

    if not publish:
        return {**result, "ok": True}
    _run([PY, os.path.join(ROOT, "scripts", "deep_dive_publish.py"), SPEC], timeout=120)
    # The duty editor (scripts/supervisor.py) looks at the cover, the frames and the caption first.
    try:
        import supervisor
        held, warns, engine, repairs = supervisor.review_deep_dive(slug, log=log)
        if repairs and repair_pictures(slug, repairs, log):   # one round: new pictures, same voice, looked at again
            result["repaired"] = len(repairs)
            result["duration"] = supervisor.probe_video(os.path.join(DD, f"{slug}_9x16.mp4")).get("duration") or duration
            held, warns, engine, _left = supervisor.review_deep_dive(slug, log=log)
        result["review"] = engine
        if warns:
            result["notes"] = warns
        if held:
            return {**result, "ok": False, "error": "held by the supervisor (" + "; ".join(held)[:300] + ") — NOT posted; open the Studio to fix"}
    except Exception as e:
        log(f"deep dive: supervisor check crashed ({e}) — posting with the build gate only")
    code, out = _run([PY, os.path.join(ROOT, "scripts", "publish.py"), "--date", f"deepdive_{slug}", "--all",
                      "--at", "12:30", "--min-lead", "90m"], timeout=1200)   # lunch break (news_run.DEEP_DIVE_TIME)
    try:
        item = json.load(open(os.path.join(ROOT, "content", f"queue_deepdive_{slug}.json"), encoding="utf-8"))["items"][0]
    except (OSError, ValueError, KeyError, IndexError):
        item = {}
    if item.get("status") not in ("scheduled", "posted"):
        return {**result, "ok": False, "error": "built fine but scheduling on Facebook failed: " + out.strip()[-200:]}
    said = ""
    if item.get("format") != "reel":
        said = f"Not a Reel ({result['duration']:.0f}s; the limit is 90s), so it mostly reaches followers."
    elif item.get("coverSet") is False:
        said = "Facebook didn't take the cover card: it shows a frame of the video instead."
    if said:
        result["notes"] = [said, *result.get("notes", [])]
    return {**result, "ok": True, "scheduledFor": item.get("scheduledFor"), "postId": item.get("postId"),
            "reel": item.get("format") == "reel"}


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    print(json.dumps(run(publish="--no-publish" not in sys.argv), indent=2, ensure_ascii=False))
