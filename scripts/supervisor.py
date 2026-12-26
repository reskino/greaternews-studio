"""GreaterNews supervisor: the duty editor that checks every post before it is scheduled.

news_run.py calls review() after rendering and before publish.py. Nothing reaches Facebook unless
it passes here:

  1. HARD CHECKS (free, always run):
     - the card has a real photo (the renderer's report AND a pixel check of the photo area);
     - the media files exist and aren't empty;
     - videos have a sane length and audible narration;
     - the caption is complete (no placeholders or instructions; X posts are 280 characters or fewer);
     - the card and its caption tell the same story;
     - the story wasn't already posted in the last few days.
  2. REPAIR: a photo-less card gets new photo subjects (from Claude, else a keyword guess) and is
     re-rendered. A broken video falls back to its card image.
  3. EDITOR REVIEW: Claude looks at every card (and a strip of frames from each video) next to its
     caption. It checks that the photo matches the story, nothing is cut off, the facts agree and
     nothing is unsafe. A wrong photo gets one repair round as well.
  4. Anything still wrong is HELD: the queue item gets status "held" plus a "heldReason". publish.py
     only posts "pending" items. The run report says what was held and why.

Usage (manual): python scripts/supervisor.py <label> [--no-fix] [--no-ai] [--dry-run]
  --dry-run   check and report only: no re-render, no queue changes.
"""

import argparse
import base64
import io
import json
import os
import re
import socket
import subprocess
import sys
import time
from datetime import date, datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONTENT = os.path.join(ROOT, "content")
PY = sys.executable
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

HOLD, WARN = "hold", "warn"


# ---- loading ------------------------------------------------------------------------------------

def _load_json(path, default):
    try:
        with open(path, encoding="utf-8") as h:
            return json.load(h)
    except (OSError, ValueError):
        return default


def _save_json(path, data):
    with open(path, "w", encoding="utf-8", newline="\n") as h:
        json.dump(data, h, indent=2, ensure_ascii=False)


def slug_of(item):
    media = item.get("video") or item.get("image") or ""
    base = os.path.basename(media)
    return re.sub(r"_(?:4x5|1x1|9x16)\.(?:png|mp4|webm)$", "", base) or None


def headline_of(item):
    first = (item.get("text") or "").strip().splitlines()
    return (first[0] if first else "")[:110]


# ---- pixel and media checks ---------------------------------------------------------------------

def photo_detail(img, top=0.05, bottom=0.45):
    """How much picture detail the card's photo area has. The placeholder (a smooth glow) scores about
    0.3; every real photo in 2026-11/12 scored 1.2 or more."""
    from PIL import Image, ImageChops, ImageStat
    im = img.convert("L")
    w, h = im.size
    im = im.crop((int(w * 0.04), int(h * top), int(w * 0.8), int(h * bottom)))
    im = im.resize((240, max(8, int(240 * im.size[1] / im.size[0]))))
    dx = ImageChops.difference(im, im.transform(im.size, Image.AFFINE, (1, 0, 1, 0, 1, 0)))
    dy = ImageChops.difference(im, im.transform(im.size, Image.AFFINE, (1, 0, 0, 0, 1, 1)))
    return (ImageStat.Stat(dx).mean[0] + ImageStat.Stat(dy).mean[0]) / 2, ImageStat.Stat(im).stddev[0]


def looks_photo_less(path):
    from PIL import Image
    try:
        detail, spread = photo_detail(Image.open(path))
    except Exception:
        return False
    return detail < 0.8 and spread < 14


def probe_video(path):
    """Duration, whether there's an audio track, and how loud it is (mean dB) — via ffprobe/ffmpeg."""
    out = {"duration": 0.0, "audio": False, "mean_db": None}
    try:
        p = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type",
                            "-of", "json", path], capture_output=True, text=True, timeout=60, creationflags=NO_WINDOW)
        info = json.loads(p.stdout or "{}")
        out["duration"] = float((info.get("format") or {}).get("duration") or 0)
        out["audio"] = any(s.get("codec_type") == "audio" for s in info.get("streams", []))
        if out["audio"]:
            p = subprocess.run(["ffmpeg", "-v", "info", "-i", path, "-vn", "-af", "volumedetect", "-f", "null", "-"],
                               capture_output=True, text=True, timeout=120, creationflags=NO_WINDOW)
            m = re.search(r"mean_volume:\s*(-?[\d.]+) dB", p.stderr or "")
            out["mean_db"] = float(m.group(1)) if m else None
    except Exception:
        pass
    return out


def slide_indices(card, captions):
    """Which of the card's video slides the editor meant, from the caption text it read off the frames."""
    scenes = [re.sub(r"^\s*\[[^\]]*\]\s*", "", s) for s in (card.get("scenes") or [])]
    out = []
    for cap in captions:
        ct = tokens(cap)
        if not ct:
            continue
        scores = [jaccard(ct, tokens(s)) for s in scenes]
        if scores and max(scores) >= 0.34:
            i = scores.index(max(scores))
            if i not in out:
                out.append(i)
    return out


def video_frames(path, duration, count=10, width=170, times=None):
    """`count` frames spread through the video (or one at each of `times`), side by side in one image (for the
    editor review)."""
    from PIL import Image
    frames = []
    for t in times or [max(0.5, duration * (i + 0.5) / count) for i in range(count)]:
        frame = None
        try:
            p = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t:.2f}", "-i", path, "-frames:v", "1",
                                "-vf", f"scale={width}:-2", "-f", "image2pipe", "-vcodec", "png", "-"],
                               capture_output=True, timeout=60, creationflags=NO_WINDOW)
            if p.stdout:
                frame = Image.open(io.BytesIO(p.stdout)).convert("RGB")
        except Exception:
            pass
        if frame or times:   # with `times` a failed frame leaves a gap, so the rest keep their numbers
            frames.append(frame)
    if not any(frames):
        return None
    h = max(f.size[1] for f in frames if f)
    sheet = Image.new("RGB", (width * len(frames) + 6 * (len(frames) - 1), h), (40, 40, 40))
    for i, f in enumerate(frames):
        if f:
            sheet.paste(f, (i * (width + 6), 0))
    return sheet


# ---- text checks --------------------------------------------------------------------------------

PLACEHOLDER = re.compile(
    r"\{[A-Za-z_ ]{2,30}\}|\bTODO\b|\bTBD\b|\bSLUG\b|YYYY-MM-DD|lorem ipsum|\bundefined\b|\bNaN\b|"
    r"\[(?:insert|link|source|photo|image|name|date)[^\]]*\]|<(?:insert|link)[^>]*>", re.I)
STOP = set("""a an the and or but for nor with from into onto over under about after before this that these
those there their they them then than what when where which while who whom whose will would could should
have has had been being were was are is its it's his her hers our ours your yours also just more most very
says said say new news ghana ghanas ghanaian greaternews today follow update updates developing breaking
chale says amid after says over year years week first last next""".split())


def tokens(text):
    words = re.findall(r"[\w¢₵$%.-]+", (text or "").lower())
    out = set()
    for w in words:
        w = w.strip(".-")
        if not w:
            continue
        if re.search(r"\d", w) or (len(w) >= 4 and w not in STOP):
            out.add(w[:-2] if w.endswith("'s") else w)
    return out


def jaccard(a, b):
    return len(a & b) / len(a | b) if a and b else 0.0


def x_length(text):
    """X's weighted length: links count 23, most emoji / CJK count 2, everything else 1."""
    text = re.sub(r"https?://\S+", "x" * 23, text or "")
    return sum(2 if ord(ch) > 0x10FF else 1 for ch in text)


def recent_posts(label, days=4):
    """Headlines posted in the last `days` days (from posted_log.md), excluding this run."""
    out = []
    try:
        lines = open(os.path.join(ROOT, "posted_log.md"), encoding="utf-8").read().splitlines()
    except OSError:
        return out
    cutoff = date.today() - timedelta(days=days)
    for line in lines:
        m = re.match(r"-\s*(\d{4}-\d{2}-\d{2})(\S*)\s*-\s*\[(\w+)\]\s*(.+)", line)
        if not m or f"{m.group(1)}{m.group(2)}" == label:
            continue
        try:
            when = date.fromisoformat(m.group(1))
        except ValueError:
            continue
        if when >= cutoff and m.group(3) == "facebook":
            out.append((f"{m.group(1)}{m.group(2)}", m.group(4).strip()))
    return out


# ---- the checks ---------------------------------------------------------------------------------

class Findings:
    """Problems per story (slug) and per queue item (index)."""

    def __init__(self):
        self.story = {}
        self.item = {}

    def add_story(self, slug, level, msg):
        self.story.setdefault(slug, []).append((level, msg))

    def add_item(self, idx, level, msg):
        self.item.setdefault(idx, []).append((level, msg))

    def clear_story(self, slug, prefixes):
        self.story[slug] = [f for f in self.story.get(slug, []) if not f[1].startswith(prefixes)]

    def for_item(self, idx, slug):
        return self.story.get(slug, []) + self.item.get(idx, [])


def check_card(label, slug, card, f, voice_wanted):
    """Story-level checks: photo, files, video. Returns the render report (or {})."""
    assets = os.path.join(CONTENT, label, "assets")
    report = _load_json(os.path.join(assets, f"{slug}.render.json"), {})
    png = os.path.join(assets, f"{slug}_4x5.png")
    if not card:
        f.add_story(slug, WARN, "no card in the spec for this post (can't cross-check it)")
    if os.path.exists(png):
        if os.path.getsize(png) < 30_000:
            f.add_story(slug, HOLD, "card image is broken (file too small)")
        elif (report.get("photo") or {}).get("source") == "none" or looks_photo_less(png):
            f.add_story(slug, HOLD, "NO PHOTO: the card has only the placeholder background")
    for err in report.get("errors", [])[:2]:
        f.add_story(slug, WARN, f"render error: {err[:120]}")
    repeats = [b for b in report.get("beats", []) if b.get("repeat") and b.get("kind") == "photo"]
    if repeats:
        f.add_story(slug, WARN, f"video repeats a photo in {len(repeats)} beat(s)")
    return report


def check_video(path, card, voice_wanted):
    """Problems with a video file (they make the post fall back to its card image)."""
    problems = []
    if not os.path.exists(path):
        return ["video file missing"]
    if os.path.getsize(path) < 300_000:
        problems.append("video file is too small to be a real video")
    info = probe_video(path)
    if not 12 <= info["duration"] <= 240:
        problems.append(f"video is {info['duration']:.0f}s long (expected 12-240s)")
    # The music edition (the voice failed; read-along captions over music) has no voice to check, but
    # it must still have sound: never a silent video.
    music_edition = _load_json(re.sub(r"_9x16\.\w+$", ".render.json", path), {}).get("edition") == "music"
    if music_edition:
        if not info["audio"]:
            problems.append("music edition has no sound track")
        elif info["mean_db"] is not None and info["mean_db"] < -45:
            problems.append(f"music edition is silent (mean {info['mean_db']:.0f} dB)")
    elif voice_wanted:
        if not info["audio"]:
            problems.append("video has no sound track (narration missing)")
        elif info["mean_db"] is not None and info["mean_db"] < -45:
            problems.append(f"video is silent (mean {info['mean_db']:.0f} dB): narration missing")
        elif card and card.get("narration"):
            problems += voice_problems(path, card)
    return problems


def voice_problems(path, card):
    """Listen to the finished video: did the voice say the whole script, and did it get to the end?
    (Dec 2026: narrations were cut off at ~71s and the voice dropped amounts.) Any problem posts the
    card image instead of the video."""
    try:
        from groq_client import keys
        from speakable import coverage, transcribe
        audio = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-vn", "-ac", "1", "-ar", "16000", "-b:a", "48k",
                                "-f", "mp3", "-"], capture_output=True, timeout=120, creationflags=NO_WINDOW).stdout
        heard = transcribe(audio, keys(), "video.mp3", "audio/mpeg") if audio else None
    except Exception:
        return []   # can't check: don't block on the checker itself
    if heard is None:
        return []
    out = []
    script = " ".join(card.get("narration") or [])
    share = coverage(script, heard)
    if share < 0.85:
        out.append(f"the voice dropped words: only {share:.0%} of the script was heard")
    if not re.search(r"news\s+you\s+can\s+trust|follow\s+greater\s*news", heard[-160:], re.I):
        out.append("the video stops before the narration ends (no sign-off heard)")
    return out


def check_item(idx, item, card, f, label, others, recent):
    text = item.get("text") or ""
    platform = item.get("platform")
    if not text.strip():
        f.add_item(idx, HOLD, "empty post text")
        return
    m = PLACEHOLDER.search(text)
    if m:
        f.add_item(idx, HOLD, f"leftover placeholder in the text: '{m.group(0)[:40]}'")
    if platform == "x" and x_length(text) > 280:
        f.add_item(idx, HOLD, f"X post is {x_length(text)} characters (limit 280)")
    if platform == "facebook":
        if not (item.get("image") or item.get("video")):
            f.add_item(idx, HOLD, "no image or video attached")
        if len(text) < 120:
            f.add_item(idx, WARN, "very short Facebook caption")
        if not re.search(r"source|sources|via |according to|reports?|said|told|announced|confirmed|statement", text, re.I):
            f.add_item(idx, WARN, "no source attribution in the caption")
    if card and platform == "facebook":
        card_words = tokens(" ".join(str(card.get(k) or "") for k in ("headline", "subline", "statValue", "attribution")))
        shared = card_words & tokens(text)
        if card_words and not shared:
            f.add_item(idx, HOLD, "the card and the caption look like DIFFERENT stories (no names or numbers in common)")
        elif card_words and len(shared) == 1 and len(card_words) >= 4:
            f.add_item(idx, WARN, "card and caption share only one key word; check they match")
    if platform == "facebook":
        mine = tokens(headline_of(item))
        for other_label, old in recent:
            score = jaccard(mine, tokens(old))
            if score >= 0.85:
                f.add_item(idx, HOLD, f"REPEAT: already posted in {other_label}: \"{old[:70]}\"")
                break
            if score >= 0.55:
                f.add_item(idx, WARN, f"similar to a post from {other_label}: \"{old[:70]}\"")
                break
        for j, other in others:
            if j < idx and jaccard(mine, tokens(headline_of(other))) >= 0.85:
                f.add_item(idx, HOLD, "same story twice in this run")
                break


# ---- repair -------------------------------------------------------------------------------------

PHOTO_SUBJECTS_SCHEMA = {"type": "object", "properties": {"subjects": {"type": "array", "items": {"type": "string"}}},
                         "required": ["subjects"]}

KEYWORD_SUBJECTS = [  # last resort when no Claude is available: a fair, generic picture of the topic
    (r"black queens|women'?s (football|national team)", ["Ghana women's national football team", "Black Queens Ghana", "Women's football Ghana"]),
    (r"black stars|football|soccer|match|cup|league|goal", ["Ghana national football team", "Accra Sports Stadium", "Baba Yara Stadium"]),
    (r"parliament|speaker|mp\b|minority|majority", ["Parliament House of Ghana", "Alban Bagbin"]),
    (r"bank of ghana|\bbog\b|cedi|inflation|interest|rate", ["Bank of Ghana", "Ghanaian cedi"]),
    (r"president|mahama|jubilee", ["John Mahama", "Jubilee House"]),
    (r"court|judge|trial|convict|sentence|police|arrest", ["Supreme Court of Ghana", "Ghana Police Service"]),
]


def suggest_photo_subjects(card, why, log):
    """New photo subjects for a card whose photo is missing or wrong. Claude first, else keywords."""
    from claude_client import ClaudeUnavailable, claude_json
    headline = card.get("headline") or ""
    tried = [q for q in [card.get("photoQuery")] + list(card.get("photoFallbacks") or []) if q]
    system = ("You are the photo editor of GreaterNews, a news page for Ghanaians and Africans at home and abroad. Suggest photo SUBJECTS a "
              "Wikipedia/Wikimedia Commons or news image search will find for a news card: a named person, team, "
              "building, place or organisation that the story is actually about. Most specific first. Never "
              "suggest victims, the injured, children in crime stories or private individuals; for those stories "
              "give a neutral subject (the court, the police service, the town). An acronym must be spelled out "
              "as what it is in Ghana (NPP = New Patriotic Party, GNPC = Ghana National Petroleum Corporation).")
    user = (f"Headline: {headline}\nContext: {card.get('subline') or ''}\nProblem: {why}\n"
            f"Already tried (found nothing usable): {', '.join(tried) or 'none'}\nGive 3 to 5 subjects.")
    try:
        data = claude_json(system, user, PHOTO_SUBJECTS_SCHEMA, max_tokens=1000, effort="low", timeout=60)
        subjects = [s.strip() for s in data.get("subjects", []) if isinstance(s, str) and s.strip()]
        if subjects:
            log(f"  supervisor: Claude suggests photo subjects {subjects}")
            return subjects[:5], "Claude"
    except ClaudeUnavailable as e:
        log(f"  supervisor: Claude API unavailable for photo subjects ({str(e)[:80]}) — asking Groq")
    try:
        from groq_client import GroqUnavailable, groq_json
        try:
            data = groq_json(system, user, PHOTO_SUBJECTS_SCHEMA, max_tokens=1200, patience=180)
            subjects = [s.strip() for s in data.get("subjects", []) if isinstance(s, str) and s.strip()]
            if subjects:
                log(f"  supervisor: Groq suggests photo subjects {subjects}")
                return subjects[:5], "Groq"
        except GroqUnavailable as e:
            log(f"  supervisor: Groq unavailable for photo subjects ({str(e)[:80]}) — using keyword subjects")
    except ImportError:
        pass
    text = f"{headline} {card.get('subline') or ''}".lower()
    for pattern, subjects in KEYWORD_SUBJECTS:
        if re.search(pattern, text):
            fresh = [s for s in subjects if s.lower() not in {t.lower() for t in tried}]
            if fresh:
                return fresh, "keywords"
    return ["Accra skyline", "Flag of Ghana"], "keywords"


def _port_open(port):
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def rerender(label, slugs, log):
    """Re-render just these cards (render_assets.py --only), starting the voice helper if needed."""
    resolver = None
    if not _port_open(5199):
        resolver = subprocess.Popen([PY, os.path.join(ROOT, "scripts", "resolver.py")], cwd=ROOT,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)
        for _ in range(40):
            if _port_open(5199):
                break
            time.sleep(0.5)
    try:
        p = subprocess.run([PY, os.path.join(ROOT, "scripts", "render_assets.py"), label, "--only", ",".join(slugs)],
                           cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=3300, creationflags=NO_WINDOW)
        for line in (p.stdout or "").splitlines():
            if "photo via" in line or "NO PHOTO" in line or "✗" in line:
                log(f"  {line.strip()[:160]}")
        return p.returncode == 0
    except Exception as e:
        log(f"  supervisor: re-render failed: {e}")
        return False
    finally:
        if resolver:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(resolver.pid)], capture_output=True)


# ---- the editor review (Claude looks at the posts) ----------------------------------------------

REVIEW_SYSTEM = """You are the duty editor of GreaterNews, a Facebook news page for Ghana, Africa and the world ("News You Can Trust"). Nothing reaches the page until you pass it. For each post you get its rendered card image (or a strip of frames from its video) and its caption. The news itself was verified against sources earlier: do NOT judge whether the events are true or recent (your knowledge may be out of date); judge the presentation and its consistency.

Check each post:
1. PHOTO: is there a real photo? Does it show the story's actual subject (the right person, team, place or institution), or at least a fair, non-misleading illustration of it? Flag a wrong subject (e.g. a power station for a story about the NPP political party; a men's team for a women's team story; a different person), an outlet logo or generic site banner used as the photo, watermarks, and anything unsafe (victims, bodies, injured people, children in crime stories). Be strict: a stock-style photo of random, identifiable members of the public (e.g. two people holding cash for a salaries story) is NOT acceptable: set photo_wrong and suggest the institution, place or named person instead.
2. CARD TEXT: readable, not cut off or overlapping, spelled right, consistent with the caption (names, numbers, scores, dates).
3. CAPTION: complete, no leftover placeholders or instructions to the editor, no contradictions with the card, a source is credited.
4. VIDEO FRAMES (when given): text readable, no blank or broken frames. The small gold chip above each caption (THE STORY, THE REASON, WHAT'S NEXT...) is a section label by design, not placeholder text. The live captions of the voice come in three designs that take turns: words on a dark panel, a gold box on the word being said, or a two-line phrase whose words light up as they are said (the ones still to come are grey). All three are by design.
5. VIDEO SLIDE PHOTOS (when frames are given): each slide's framed photo must show that slide's subject, or a fair illustration of it. Put in bad_slides the caption text (as you read it on the frame) of every slide whose picture is unrelated or misleading, and in slide_reasons, in the same order, a few words on what that picture shows instead (e.g. 'US dollars, not cedis'): random people or a stock photo that doesn't fit, the wrong person, a different country's scene, another outlet's logo or watermark, an infographic or screenshot from another outlet. Slides with no picture (text over a blurred background) are not wrong pictures: never list them. Slides listed in the post details as reused pictures (the story's own main photo or other slide pictures shown again as a split screen, zoom or pan) are by design: never list them either. Generic stock footage (no label) is fine when it literally shows what that slide's line describes (a fire, a laboratory, fuel pumps, a stadium crowd); flag it when it shows something else, the wrong country, or random people who would be taken for the people in the story. Licensed news footage (listed in the post details as real footage from a named newsroom, e.g. 3News, Creative Commons) is real footage of the story: that newsroom's small logo is allowed. Flag it only when it shows something other than the slide's subject, or dead or injured people.

Verdicts: "ok" = publish. "warn" = publish, but tell the editor about a small issue. "hold" = do NOT publish. Use hold only for problems that would embarrass the page or mislead readers: no photo; a wrong-subject or unsafe photo; text cut off or unreadable; card and caption about different stories or contradicting each other; placeholder or instruction text.
If the photo is missing or wrong, set photo_wrong true and give 2-4 better photo subjects that a Wikipedia/Commons or news image search would find (most specific first). Keep each problem to one short sentence."""

REVIEW_SCHEMA = {
    "type": "object",
    "properties": {"posts": {"type": "array", "items": {"type": "object", "properties": {
        "id": {"type": "string"},
        "verdict": {"type": "string", "enum": ["ok", "warn", "hold"]},
        "problems": {"type": "array", "items": {"type": "string"}},
        "photo_wrong": {"type": "boolean"},
        "photo_subjects": {"type": "array", "items": {"type": "string"}},
        "bad_slides": {"type": "array", "items": {"type": "string"}},
        "slide_reasons": {"type": "array", "items": {"type": "string"}},
    }, "required": ["id", "verdict", "problems", "photo_wrong", "photo_subjects", "bad_slides", "slide_reasons"]}}},
    "required": ["posts"],
}


def _jpeg(img, width):
    img = img.convert("RGB")
    if img.size[0] > width:
        img = img.resize((width, int(img.size[1] * width / img.size[0])))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=82)
    return buf.getvalue()


def licensed_footage_line(report):
    """'Real footage on slides 1, 3: 3News (YouTube, Creative Commons)' for the editor, or ''."""
    slides, who = [], []
    for i, b in enumerate((report or {}).get("beats") or []):
        if b.get("kind") == "news":
            slides.append(str(i + 1))
            name = str(b.get("credit") or "").split(" · ")[0]
            if name and name not in who:
                who.append(name)
    if not slides:
        return ""
    return (f"Licensed news footage on slide(s) {', '.join(slides)}: real footage of this story from "
            f"{', '.join(who) or 'a newsroom'} (YouTube, Creative Commons, credited in the caption).")


def reused_slides_line(report):
    """'Slides 3, 4 show this story's own pictures again ...' for the editor, or ''."""
    slides = [str(i + 1) for i, b in enumerate((report or {}).get("beats") or []) if b.get("kind") in ("main", "reuse")]
    if not slides:
        return ""
    return (f"Reused pictures on slide(s) {', '.join(slides)}: this story's own main photo or other slide "
            f"pictures shown again (split screen, zoom or pan) because nothing new fitted - by design.")


def build_review_packet(label, stories):
    """Per story: the text block for Claude and one image (card, or the video's frame strip)."""
    from PIL import Image
    review_dir = os.path.join(CONTENT, label, "review")
    os.makedirs(review_dir, exist_ok=True)
    packet = []
    for slug, s in stories.items():
        card, fb, xi, report = s["card"] or {}, s["fb"], s["x"], s["report"] or {}
        photo = report.get("photo") or {}
        lines = [f"POST id={slug}",
                 f"Card ({card.get('template', 'headline')}): headline \"{card.get('headline', '')}\"",
                 f"Card subline: \"{card.get('subline', '')}\"" if card.get("subline") else "",
                 f"Card footer/credits: \"{card.get('footer', '')}\"",
                 f"Photo came from: {photo.get('source', 'unknown')}"
                 + (f" (search \"{photo.get('query')}\")" if photo.get("query") else "")
                 + (f", {photo.get('credit')}" if photo.get("credit") else ""),
                 licensed_footage_line(report),
                 reused_slides_line(report),
                 "Facebook caption:", (fb.get("text") or "").strip() if fb else "(none)"]
        if xi:
            lines += ["X post:", (xi.get("text") or "").strip()]
        images = []
        png = os.path.join(CONTENT, label, "assets", f"{slug}_4x5.png")
        if os.path.exists(png):
            data = _jpeg(Image.open(png), 540)
            path = os.path.join(review_dir, f"{slug}_card.jpg")
            open(path, "wb").write(data)
            images.append(("card image", path, data))
        vid = (fb or {}).get("video")
        if vid and os.path.exists(os.path.join(CONTENT, vid)):
            dur = probe_video(os.path.join(CONTENT, vid))["duration"]
            sheet = video_frames(os.path.join(CONTENT, vid), dur) if dur else None
            if sheet:
                data = _jpeg(sheet, 1300)
                path = os.path.join(review_dir, f"{slug}_video.jpg")
                open(path, "wb").write(data)
                images.append(("video frames, start to end", path, data))
        packet.append({"id": slug, "text": "\n".join(ln for ln in lines if ln), "images": images})
    return packet


def ai_review(label, packet, log):
    """Claude's verdict per post: API first, the Claude Code login as the fallback. Returns
    ({id: verdict}, engine) or ({}, reason it couldn't run)."""
    if not packet:
        return {}, "nothing to review"
    from claude_client import ClaudeUnavailable, claude_json
    content = []
    for p in packet:
        content.append({"type": "text", "text": p["text"]})
        for caption, _path, data in p["images"]:
            content.append({"type": "text", "text": f"[{p['id']}: {caption}]"})
            content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                        "data": base64.b64encode(data).decode()}})
    content.append({"type": "text", "text": "Review every post above. Return one entry per post id."})
    try:
        data = claude_json(REVIEW_SYSTEM, content, REVIEW_SCHEMA, max_tokens=6000, effort="medium", timeout=240)
        return {p["id"]: p for p in data.get("posts", [])}, "Claude API"
    except ClaudeUnavailable as e:
        api_error = str(e)[:100]
        log(f"  supervisor: Claude API review unavailable ({api_error}) — trying the Claude Code login")

    # Fallback: the claude CLI on its login. It reads the images with its Read tool and writes the verdict.
    from claude_client import run_claude_cli
    out_path = os.path.join(CONTENT, label, "review", "verdict.json").replace("\\", "/")
    try:
        os.remove(out_path)
    except OSError:
        pass
    posts = []
    for p in packet:
        posts.append(p["text"])
        for caption, path, _data in p["images"]:
            posts.append(f"Image ({caption}): {path.replace(chr(92), '/')}")
        posts.append("")
    shape = ('{"posts":[{"id":"<post id>","verdict":"ok|warn|hold","problems":["..."],'
             '"photo_wrong":false,"photo_subjects":[],"bad_slides":[],"slide_reasons":[]}]}')
    prompt = (REVIEW_SYSTEM + "\n\nUse the Read tool to look at EVERY image file listed below. Then use the Write tool "
              f"to write ONLY your verdict JSON to {out_path} in exactly this shape: {shape}\n\n" + "\n".join(posts))

    def wrote_verdict():
        return bool(_load_json(out_path, {}).get("posts"))

    ok, engine, cli_log = run_claude_cli(prompt, check=wrote_verdict, allowed_tools="Read,Write", timeout=900)
    if ok:
        return {p["id"]: p for p in _load_json(out_path, {}).get("posts", [])}, f"{engine}"
    tail = " ".join((cli_log or "").split())[-160:]
    log(f"  supervisor: Claude Code login review unavailable ({tail[-80:]}) — trying Groq vision")
    verdicts, groq_engine = groq_review(packet, log)
    if verdicts:
        return verdicts, groq_engine
    return {}, f"unavailable (API: {api_error}; CLI: {tail}; Groq: {groq_engine})"


def groq_review(packet, log):
    """Last-resort editor review on Groq's vision model, one post per request (Groq takes at most 5
    images per request and ~8k tokens a minute per key). Same instructions and verdict shape as Claude's."""
    try:
        from groq_client import GroqUnavailable, groq_json, pick, VISION_MODELS
    except ImportError as e:
        return {}, f"no groq client ({e})"
    models = pick(VISION_MODELS, pattern=r"vision|-vl\b|llama-4")
    if not models:
        return {}, "no Groq vision model available"
    verdicts, failed = {}, []
    for p in packet:
        content = [{"type": "text", "text": p["text"]}]
        for caption, _path, data in p["images"][:4]:
            content.append({"type": "text", "text": f"[{p['id']}: {caption}]"})
            content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                        "data": base64.b64encode(data).decode()}})
        content.append({"type": "text", "text": f"Review this post. Return exactly one entry, with id \"{p['id']}\"."})
        try:
            data = groq_json(REVIEW_SYSTEM, content, REVIEW_SCHEMA, vision=True, max_tokens=2500, patience=240)
        except GroqUnavailable as e:
            failed.append(p["id"])
            log(f"  supervisor: Groq review of {p['id']} failed ({str(e)[:100]})")
            continue
        entries = [e for e in data.get("posts", []) if isinstance(e, dict)]
        entry = next((e for e in entries if e.get("id") == p["id"]), entries[0] if len(entries) == 1 else None)
        if entry and entry.get("verdict") in ("ok", "warn", "hold"):
            entry["id"] = p["id"]
            verdicts[p["id"]] = entry
        else:
            failed.append(p["id"])
    if not verdicts:
        return {}, f"Groq review failed for every post ({', '.join(failed)[:120]})"
    return verdicts, f"Groq vision ({models[0]})" + (f", {len(failed)} post(s) not reviewed" if failed else "")


# ---- the run ------------------------------------------------------------------------------------

def beat_entries(label, slug):
    """Each video slide's entry in the render report: kind ('clip', 'news', 'photo', 'broll', 'none'),
    query, url, credit and key (the picture's id, which rejectedPictures takes)."""
    try:
        return list(json.load(open(os.path.join(CONTENT, label, "assets", f"{slug}.render.json"),
                                   encoding="utf-8")).get("beats", []))
    except (OSError, ValueError):
        return []


def beat_kinds(label, slug):
    """What each video slide showed, from the render report: 'clip', 'news', 'photo', 'broll', 'main' (the
    card's main photo), 'reuse' (the story's pictures again with an effect) or 'none' (text)."""
    return [b.get("kind") for b in beat_entries(label, slug)]


def picture_slides(label, slug):
    """Slides that show a picture or clip. A flag on a text slide (or on the opening/closing card, which
    no slide repair can change) clears nothing."""
    return {i for i, k in enumerate(beat_kinds(label, slug)) if k in ("clip", "news", "photo", "broll")}


def _photo_key(url):
    """The renderer's photoKey(): the photo's own address (proxies unwrapped), no scheme, lower case."""
    import urllib.parse
    try:
        inner = urllib.parse.parse_qs(urllib.parse.urlparse(url).query).get("url", [""])[0]
    except ValueError:
        inner = ""
    return re.sub(r"^https?://", "", inner or url or "").lower()


def _alternatives(q):
    return [x.strip() for x in str(q or "").split("|") if x.strip()]


def replace_slides(label, card, idx, reasons, log):
    """Give these video slides a NEW picture (owner, Dec 24: "every card should at least have a good
    corresponding image or footage"): what each showed is never used again (rejectedPictures), a rejected
    newsroom clip is dropped, and each slide gets fresh subjects from a model told what was wrong with
    the old picture. The renderer then fills it from those (licensed photo, stock footage, stock photo)."""
    import resolver
    slug = card.get("slug")
    beats = beat_entries(label, slug)
    scenes = list(card.get("scenes") or [])
    narration = list(card.get("narration") or [])
    n = max(len(scenes), len(card.get("photoQueries") or []))
    queries = (list(card.get("photoQueries") or []) + [""] * n)[:n]
    brolls = (list(card.get("brollQueries") or []) + [""] * n)[:n]
    rejected = list(card.get("rejectedPictures") or [])
    names = [x for x in [card.get("photoQuery")] + list(card.get("photoFallbacks") or []) if x]
    for i, why in zip(idx, list(reasons) + [""] * len(idx)):
        b = beats[i] if i < len(beats) else {}
        key = b.get("key") or (f"photo:{_photo_key(b['url'])}" if b.get("url") else "")
        if key and key not in rejected:
            rejected.append(key)
        if b.get("kind") == "news":
            card["newsFootage"] = [e for e in (card.get("newsFootage") or []) if e.get("beat") != i]
        line = " — ".join(x for x in [scenes[i] if i < len(scenes) else "", narration[i] if i < len(narration) else ""] if x)
        elsewhere = [x.get("query") for j, x in enumerate(beats) if j != i and x.get("kind") != "none" and x.get("query")]
        avoid = _alternatives(queries[i]) + _alternatives(brolls[i]) + ([b["query"]] if b.get("query") else []) + elsewhere
        fresh = resolver.suggest_slide_pictures(card.get("headline") or "", line, avoid,
                                                why=f"the picture showed {why}" if why else "the editor said the picture didn't fit",
                                                names=names)
        # In the model's order of fit: named photos only when one ranks above every stock subject.
        ranked = fresh.get("best") or ([{"kind": "photo", "subject": x} for x in fresh.get("photo") or []] +
                                       [{"kind": "broll", "subject": x} for x in fresh.get("broll") or []])
        first_stock = next((n for n, r in enumerate(ranked) if r.get("kind") == "broll"), len(ranked))
        queries[i] = " | ".join(r["subject"] for r in ranked[:first_stock] if r.get("kind") == "photo")
        brolls[i] = " | ".join(r["subject"] for r in ranked if r.get("kind") == "broll")
        log(f"  supervisor: {slug}: slide {i + 1} gets a new picture ({why or 'did not fit'}): "
            f"{' / '.join((fresh.get('photo') or []) + (fresh.get('broll') or [])) or 'nothing new'}")
    card["photoQueries"], card["brollQueries"], card["rejectedPictures"] = queries, brolls, rejected



def pin_slides(label, card, skip=()):
    """Keep every slide's picture when the video is made again: the subject each slide used (in the render
    report) goes into the card, so only the slides being replaced (`skip`) change. Without this a re-render
    picked fresh stand-in subjects for the good slides too (Dec 24 test: an approved bulldozer clip became
    a text slide). Newsroom footage and the owner's own clips stay pinned by file already."""
    beats = beat_entries(label, card.get("slug"))
    n = max(len(card.get("scenes") or []), len(card.get("photoQueries") or []))
    queries = (list(card.get("photoQueries") or []) + [""] * n)[:n]
    brolls = (list(card.get("brollQueries") or []) + [""] * n)[:n]
    def first(query, old):   # the subject shown, then the writer's other options as backups
        return " | ".join([query] + [x for x in _alternatives(old) if x.lower() != query.lower()])
    for i, b in enumerate(beats[:n]):
        query, key = str(b.get("query") or "").strip(), str(b.get("key") or "")
        if i in skip or not query or key.startswith(("own:", "news:")):
            continue
        if b.get("kind") == "broll" or key.startswith("pxp:"):   # stock: no named photo before it
            queries[i], brolls[i] = "", first(query, brolls[i])
        elif b.get("kind") in ("photo", "clip"):
            queries[i] = first(query, queries[i])
    card["photoQueries"], card["brollQueries"] = queries, brolls
    # The main photo too, when it was the renderer's stock last try: a re-render keeps it (Dec 25 the
    # Pakistan card lost its stock photo on a re-render and the story was held for having none).
    shown = (_load_json(os.path.join(CONTENT, label, "assets", f"{card.get('slug')}.render.json"), {}).get("photo") or {})
    if shown.get("source") == "stock" and shown.get("query"):
        card["photoStock"] = shown["query"]

def text_slides(label, card, idx):
    """The last resort for slides whose pictures kept failing: no new search for them; they show the main
    photo or the story's other pictures again with an effect (videoScenes.planBeats; text only when the
    video has no picture at all), and what they showed is never used again."""
    beats = beat_entries(label, card.get("slug"))
    rejected = list(card.get("rejectedPictures") or [])
    for i in idx:
        key = (beats[i].get("key") if i < len(beats) else "") or ""
        if key and key not in rejected:
            rejected.append(key)
    card["rejectedPictures"] = rejected
    card["textSlides"] = sorted(set(card.get("textSlides") or []) | set(idx))


def flagged_slides(label, card, v, log, again=False):
    """(slide indices, reasons) of the flagged slides that show a picture. A flag that matches no picture
    slide (a text slide, the opening or closing card) is kept as a note, not acted on."""
    slug = card.get("slug")
    caps = list(v.get("bad_slides") or [])
    if not caps:
        return [], []
    log(f"  supervisor: {slug}: {'still flagged' if again else 'slides flagged'}: {'; '.join(caps)[:200]}")
    why = dict(zip(caps, list(v.get("slide_reasons") or []) + [""] * len(caps)))
    pics = picture_slides(label, slug)
    idx, reasons = [], []
    for cap in caps:
        for i in slide_indices(card, [cap]):
            if i in pics and i not in idx:
                idx.append(i)
                reasons.append(str(why.get(cap) or "")[:120])
    if not idx:
        v.setdefault("problems", []).append("Slide flag matched no slide picture: " + "; ".join(caps)[:120])
        v["bad_slides"] = []
    return idx, reasons


def empty_slides(label, card):
    """Video slides with no picture of their own (text, the main photo again, or a reused picture with an
    effect) although nothing forced that: no picture was found for them."""
    forced = set(card.get("textSlides") or [])
    n = len([s for s in card.get("scenes") or [] if str(s).strip()])
    return [i for i, k in enumerate(beat_kinds(label, card.get("slug"))[:n])
            if k in ("none", "main", "reuse") and i not in forced]


def review(label, *, fix=True, ai=True, dry_run=False, include_done=False, log=print):
    """Check every pending post of this run; repair what can be repaired; hold the rest.
    Returns a summary dict for the run report."""
    cards_path = os.path.join(CONTENT, f"cards_{label}.json")
    queue_path = os.path.join(CONTENT, f"queue_{label}.json")
    spec = _load_json(cards_path, {"cards": []})
    queue = _load_json(queue_path, {"items": []})
    cards = {c.get("slug"): c for c in spec.get("cards", []) if c.get("slug")}
    items = queue.get("items", [])
    pending = [(i, it) for i, it in enumerate(items)
               if it.get("status", "pending") == "pending" or (include_done and dry_run)]
    summary = {"checked": 0, "ok": 0, "held": [], "warnings": [], "repaired": [], "ai": "not run", "notes": []}
    if not pending:
        summary["notes"].append("nothing pending to check")
        return summary

    recent = recent_posts(label)

    def run_checks():
        f = Findings()
        stories = {}
        for idx, it in pending:
            slug = slug_of(it)
            card = cards.get(slug) if slug else None
            if slug and slug not in stories:
                voice = bool(card and card.get("voice") not in (None, "", "none"))
                stories[slug] = {"card": card, "fb": None, "x": None,
                                 "report": check_card(label, slug, card, f, voice), "voice": voice}
            if slug:
                stories[slug]["fb" if it.get("platform") == "facebook" else "x"] = it
            check_item(idx, it, card, f, label, pending, recent)
        return f, stories

    f, stories = run_checks()

    # Videos that fail their checks go out as the card image instead (like a missing video).
    for idx, it in pending:
        vid = it.get("video")
        if it.get("platform") == "facebook" and vid:
            slug = slug_of(it)
            problems = check_video(os.path.join(CONTENT, vid), cards.get(slug), stories.get(slug, {}).get("voice"))
            if problems:
                if it.get("image") and os.path.exists(os.path.join(CONTENT, it["image"])):
                    summary["notes"].append(f"Video for '{headline_of(it)[:50]}' failed checks ({'; '.join(problems)}) — posting the card image instead.")
                    if not dry_run:
                        it["video"] = None
                else:
                    f.add_item(idx, HOLD, "video broken and no card image: " + "; ".join(problems))

    # REPAIR 1: photo-less cards get new subjects and one re-render.
    repaired = set()
    if fix and not dry_run:
        need = [s for s, fs in f.story.items() if any(m.startswith("NO PHOTO") for _l, m in fs) and cards.get(s)]
        for slug in need:
            subjects, source = suggest_photo_subjects(cards[slug], "no photo was found", log)
            cards[slug]["photoFallbacks"] = subjects
            summary["repaired"].append(f"{cards[slug].get('headline', slug)[:60]}: new photo subjects ({source})")
        if need:
            for slug in need:
                pin_slides(label, cards[slug])
            _save_json(cards_path, spec)
            log(f"  supervisor: re-rendering {len(need)} photo-less card(s): {', '.join(need)}")
            rerender(label, need, log)
            repaired |= set(need)
            f, stories = run_checks()

    # EDITOR REVIEW: Claude looks at every story.
    verdicts = {}
    if ai and stories:
        packet = build_review_packet(label, stories)
        verdicts, engine = ai_review(label, packet, log)
        summary["ai"] = engine
        # REPAIR 2: a wrong photo the editor spotted gets its suggested subjects and one re-render.
        wrong = [s for s, v in verdicts.items() if v.get("photo_wrong") and s in cards and s not in repaired]
        if wrong and fix and not dry_run:
            for slug in wrong:
                card = cards[slug]
                subjects = [x for x in verdicts[slug].get("photo_subjects", []) if x] or \
                    suggest_photo_subjects(card, "the editor said the photo is wrong", log)[0]
                card["supervisor"] = {"replacedPhoto": {k: card.get(k) for k in ("photoUrl", "articleUrl", "photoQuery")},
                                      "reason": "; ".join(verdicts[slug].get("problems", []))[:300]}
                shown = (_load_json(os.path.join(CONTENT, label, "assets", f"{slug}.render.json"), {}).get("photo") or {})
                card["photoUrl"] = None
                ours = shown.get("source") in ("search", "fallback")
                if not ours:   # when it was ours that was wrong, the outlet's own photo is still to try
                    card["articleUrl"] = None
                card["photoQuery"], card["photoFallbacks"] = subjects[0], subjects[1:]
                # The rejected photo never comes back for this card, whatever the new search words are.
                key = ""
                if shown.get("source") == "stock" and shown.get("id"):
                    key = f"pxp:{shown['id']}"
                elif (ours or shown.get("source") == "justice") and shown.get("url"):   # as photoKey in src/imageSearch.ts writes it
                    key = "photo:" + re.sub(r"[?&]utm_[^#]*", "", re.sub(r"^https?://", "", shown["url"])).lower()
                if key and key not in card.setdefault("rejectedPictures", []):
                    card["rejectedPictures"].append(key)
                summary["repaired"].append(f"{card.get('headline', slug)[:60]}: wrong photo replaced (new subjects: {', '.join(subjects[:3])})")
            for slug in wrong:
                pin_slides(label, cards[slug])
            _save_json(cards_path, spec)
            log(f"  supervisor: re-rendering {len(wrong)} card(s) with a wrong photo: {', '.join(wrong)}")
            rerender(label, wrong, log)
            repaired |= set(wrong)
            f, stories = run_checks()
            again, _engine = ai_review(label, build_review_packet(label, {s: stories[s] for s in wrong if s in stories}), log)
            verdicts.update(again)
        # REPAIR 3: every slide should show a picture that fits (owner, Dec 24: "every card should at least
        # have a good corresponding image or footage"). A slide whose picture the editor flagged gets a NEW
        # one - the flagged picture is never used again and a model picks fresh subjects, told what was
        # wrong - and the video is made and looked at again, at most twice. Only the flagged slides change.
        # A slide still flagged after that becomes a text slide (a wrong picture is worse than none).
        def flagged(vs, again=False):
            out = {}
            for slug, v in vs.items():
                card = cards.get(slug)
                if not card or not card.get("scenes") or not card.get("video"):
                    continue
                idx, reasons = flagged_slides(label, card, v, log, again=again)
                if idx:
                    out[slug] = (idx, reasons)
            return out

        bad = flagged(verdicts)
        if bad and fix and not dry_run:
            again = {}
            for round_no in (1, 2):
                for slug, (idx, reasons) in bad.items():
                    # It is made again anyway, so its empty slides get a new try as well.
                    gaps = [i for i in empty_slides(label, cards[slug]) if i not in idx]
                    pin_slides(label, cards[slug], skip=set(idx) | set(gaps))
                    replace_slides(label, cards[slug], idx + gaps, reasons + ["no picture was found"] * len(gaps), log)
                    summary["repaired"].append(f"{cards[slug].get('headline', slug)[:60]}: {len(idx)} slide picture(s) that "
                                               f"didn't fit replaced with new ones")
                _save_json(cards_path, spec)
                log(f"  supervisor: re-rendering {len(bad)} video(s) with new slide pictures (round {round_no}): {', '.join(bad)}")
                rerender(label, list(bad), log)
                repaired |= set(bad)
                f, stories = run_checks()
                looked, _engine = ai_review(label, build_review_packet(label, {s: stories[s] for s in bad if s in stories}), log)
                again.update(looked)
                bad = flagged(looked, again=True)
                if not bad:
                    break
            if bad:
                # LAST RESORT for the slides that still don't fit: text slides (only those slides), made and
                # looked at once more. Only if that still fails does the card image go out instead.
                for slug, (idx, _reasons) in bad.items():
                    pin_slides(label, cards[slug], skip=set(idx))
                    text_slides(label, cards[slug], idx)
                    summary["repaired"].append(f"{cards[slug].get('headline', slug)[:60]}: {len(idx)} slide(s) made text slides "
                                               "after two new pictures didn't fit")
                _save_json(cards_path, spec)
                log(f"  supervisor: making the still-flagged slides text slides: {', '.join(bad)}")
                rerender(label, list(bad), log)
                f, stories = run_checks()
                last, _engine = ai_review(label, build_review_packet(label, {s: stories[s] for s in bad if s in stories}), log)
                flagged(last, again=True)   # flags on the new text slides match no picture: they become notes
                again.update(last)
            for slug, v in again.items():
                verdicts[slug] = v
                if v.get("bad_slides"):
                    still = "; ".join(v["bad_slides"])[:120]
                    f.add_story(slug, WARN, f"slide pictures still don't fit after a repair ({still}) - posting the card image")
                    for idx, it in pending:
                        if slug_of(it) == slug and it.get("video"):
                            it["video"] = None   # the card image goes out instead of the flawed video
        for slug, card in cards.items():
            if card.get("video") and any(slug_of(it) == slug for _i, it in pending):
                kinds = beat_kinds(label, slug)
                text_only = [i for i, k in enumerate(kinds) if k == "none"]
                if text_only:
                    f.add_story(slug, WARN, f"{len(text_only)} slide(s) show text only: the video has no picture "
                                            f"to reuse (slide {', '.join(str(i + 1) for i in text_only)})")
        for slug, v in verdicts.items():
            for msg in v.get("problems", [])[:3]:
                f.add_story(slug, HOLD if v.get("verdict") == "hold" else WARN, f"editor: {msg}")
            if v.get("verdict") == "hold" and not v.get("problems"):
                f.add_story(slug, HOLD, "editor: held without a reason given")

    # DECIDE: hold what still has a blocking problem.
    for idx, it in pending:
        slug = slug_of(it)
        found = f.for_item(idx, slug)
        holds = [m for lvl, m in found if lvl == HOLD]
        warns = [m for lvl, m in found if lvl == WARN]
        if it.get("platform") == "facebook":
            summary["checked"] += 1
            for w in warns if not holds else []:   # notes only for posts that do go out
                summary["warnings"].append(f"{headline_of(it)[:60]}: {w}")
        if holds:
            reason = "; ".join(dict.fromkeys(holds))[:400]
            if it.get("platform") == "facebook":
                summary["held"].append(f"{headline_of(it)[:80]} — {reason}")
            if not dry_run:
                it["status"] = "held"
                it["heldReason"] = reason
                it["heldAt"] = datetime.now().isoformat(timespec="seconds")
        elif it.get("platform") == "facebook":
            summary["ok"] += 1
    if not dry_run:
        _save_json(queue_path, queue)
    review_dir = os.path.join(CONTENT, label, "review")
    os.makedirs(review_dir, exist_ok=True)
    _save_json(os.path.join(review_dir, "supervisor.json"),
               {"label": label, "at": datetime.now().isoformat(timespec="seconds"), "dry_run": dry_run, **summary,
                "verdicts": verdicts})
    return summary


def review_deep_dive(slug, *, ai=True, log=print):
    """The same duty-editor check for a Deep Dive before it is scheduled (deep_dive_auto.py calls it
    after its own build gate). A failing Deep Dive is marked held in its queue.
    Returns (held_reasons, warnings, engine, repairs): repairs = {chapter number (0 = the cover): the
    editor's reason} for pictures that are wrong, which deep_dive_auto.py replaces and rebuilds once."""
    label = f"deepdive_{slug}"
    qpath = os.path.join(CONTENT, f"queue_{label}.json")
    queue = _load_json(qpath, {"items": []})
    pending = [it for it in queue.get("items", []) if it.get("status", "pending") == "pending"]
    if not pending:
        return [], [], "nothing pending", {}
    holds, warns, engine, repairs = [], [], "not run", {}
    item = pending[0]
    text = item.get("text") or ""
    video = os.path.join(CONTENT, item.get("video") or "")
    holds += check_video(video, None, True) if item.get("video") else ["no video attached"]
    if not text.strip():
        holds.append("empty post text")
    m = PLACEHOLDER.search(text)
    if m:
        holds.append(f"leftover placeholder in the text: '{m.group(0)[:40]}'")
    if ai and not holds:
        from PIL import Image
        review_dir = os.path.join(CONTENT, label, "review")
        os.makedirs(review_dir, exist_ok=True)
        images = []
        cover = os.path.join(CONTENT, "deep-dive", f"{slug}_cover.png")
        if os.path.exists(cover):
            data = _jpeg(Image.open(cover), 540)
            path = os.path.join(review_dir, f"{slug}_cover.jpg")
            open(path, "wb").write(data)
            images.append(("cover card (the video's thumbnail)", path, data))
        chapters = _load_json(os.path.join(CONTENT, "deep-dive", f"{slug}_credits.json"), {}).get("chapters") or []
        # Five chapters to a strip, so each frame is big enough to see who or what is in it.
        for first in range(0, len(chapters[:15]) or 1, 5):
            group = chapters[first:first + 5]
            sheet = video_frames(video, probe_video(video)["duration"], count=8, width=250 if group else 170,
                                 times=[c["t"] for c in group] or None)
            if sheet:
                data = _jpeg(sheet, 1400)
                path = os.path.join(review_dir, f"{slug}_video{first // 5 + 1}.jpg")
                open(path, "wb").write(data)
                images.append((f"chapters {first + 1} to {first + len(group)}, left to right" if group
                               else "video frames, start to end", path, data))
        listing = "\n".join(f"{n}. {c.get('line')} [picture asked for: {c.get('query')}]" for n, c in enumerate(chapters[:15], 1))
        packet = [{"id": slug, "images": images,
                   "text": f"POST id={slug}\nA longer explainer video (Deep Dive) with narration and chapter "
                           f"pictures.\nFacebook caption:\n{text.strip()}"
                           + (f"\n\nThe strips show one frame of each of these chapters, in order:\n{listing}\nFor this video, put the "
                              "chapter NUMBERS (such as \"4\") of wrong pictures in bad_slides, each with its reason in "
                              "slide_reasons in the same order: the wrong person or place, a map, chart or logo of another "
                              "outlet, a picture that has nothing to do with the chapter's line, or the same scene as an "
                              "earlier chapter (name the later one)." if listing else "")}]
        verdicts, engine = ai_review(label, packet, log)
        v = verdicts.get(slug) or {}
        for msg in v.get("problems", [])[:4]:
            (holds if v.get("verdict") == "hold" else warns).append(f"editor: {msg}")
        reasons = v.get("slide_reasons") or []
        for k, said in enumerate(v.get("bad_slides") or []):
            n = re.search(r"\d+", str(said))
            if n and 1 <= int(n.group(0)) <= len(chapters):
                repairs[int(n.group(0))] = str(reasons[k]).strip()[:200] if k < len(reasons) else "wrong picture for this line"
        if v.get("photo_wrong"):
            repairs[0] = "; ".join(v.get("photo_subjects") or [])[:200]
    if holds:
        item["status"] = "held"
        item["heldReason"] = "; ".join(holds)[:400]
        item["heldAt"] = datetime.now().isoformat(timespec="seconds")
        _save_json(qpath, queue)
    return holds, warns, engine, repairs


def summary_lines(s, include_held=True):
    """The supervisor's part of the run report (the run report lists held posts itself)."""
    fb_held = len(s.get("held", []))
    lines = [f"Supervisor: checked {s.get('checked', 0)} post(s) — {fb_held} held"
             + (f", {len(s['repaired'])} repaired" if s.get("repaired") else "")
             + f". Editor review: {s.get('ai')}"]
    if s.get("held") and include_held:
        lines.append("HELD (not posted — fix and post by hand from the studio if you still want them):")
        lines += [f"• {h}" for h in s["held"]]
    if s.get("repaired"):
        lines += [f"• repaired: {r}" for r in s["repaired"]]
    if s.get("warnings"):
        lines.append("Supervisor notes (posted anyway):")
        lines += [f"• {w}" for w in s["warnings"][:8]]
    lines += s.get("notes", [])
    return lines


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("label")
    ap.add_argument("--no-fix", action="store_true")
    ap.add_argument("--no-ai", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--recheck", action="store_true", help="with --dry-run: also check items already scheduled/posted")
    a = ap.parse_args()
    result = review(a.label, fix=not a.no_fix, ai=not a.no_ai, dry_run=a.dry_run, include_done=a.recheck)
    print("\n".join(summary_lines(result)))
