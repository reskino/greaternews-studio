"""Real footage of the news, from newsrooms that let anyone reuse their videos.

Owner, Dec 24 2026: "try to get some videos mostly people show these videos online and if not we check
our footage to get similar to show". Footage people post belongs to them, and reusing it without leave can
get the page's posts blocked, so this only takes videos whose owner licensed them for reuse: YouTube videos
marked Creative Commons Attribution (CC BY 3.0) from an allowlist of real newsrooms and official channels
(news_footage_channels.json). 3News marks its YouTube uploads CC BY (checked 2026-12-24); JoyNews, Citi,
GBC, UTV, TV3 Ghana and Adom don't, so their footage is never used.

Per video card:
  1. search YouTube's Creative Commons filter (this week) with words from the story; keep allowlisted channels
  2. open each candidate: its licence must say Creative Commons, uploaded within 7 days, not live right now
  3. a model reads titles and descriptions: a report about THIS story ("package"), a programme that covers
     it among others ("bulletin"), or neither
  4. download, video only: a package's first 5 minutes; for a bulletin only the 2 minutes where the story is
     talked about (found in its captions, or with Groq's speech-to-text)
  5. a vision model looks at a frame every 3 seconds and picks stretches of real footage of the story for
     the slides: never the studio, presenters, graphics, adverts, other stories or graphic injuries
  6. each stretch becomes a silent, seekable clip of up to 16 s in content/.cache/stock (the renderer's clip
     folder, served by the voice helper) and the card gets newsFootage: [{file, beat, credit, shows, source}]

The post text credits the footage (news_run.footage_credits) and Facebook's copyright scan is checked after
scheduling (news_run.copyright_watch): a match pulls the Reel before it goes live and blocks that channel.
Off switch: secrets.json "news_footage": {"enabled": false}, or GN_NO_NEWS_FOOTAGE=1.

  python scripts/news_footage.py 2026-12-24-pm [--slug SLUG] [--redo] [--dry-run]
  python scripts/news_footage.py --selftest
"""
import argparse
import base64
import difflib
import glob
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)
CONTENT = os.path.join(ROOT, "content")
WORK = os.path.join(CONTENT, ".cache", "newsfootage")   # downloads (deleted once cut) and the blocked list
STOCK_DIR = os.path.join(CONTENT, ".cache", "stock")    # the renderer's clip folder (resolver.py /stockfile/)
CHANNELS_FILE = os.path.join(HERE, "news_footage_channels.json")
BLOCKED_FILE = os.path.join(WORK, "blocked.json")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# YouTube search filters ("sp"): upload date + Creative Commons.
CC_FILTER = {"day": "EgQIAjAB", "week": "EgQIAzAB", "month": "EgQIBDAB"}
LICENCE = "CC BY 3.0"     # what YouTube's "Creative Commons Attribution license (reuse allowed)" is
FRAME_STEP = 3            # seconds between the frames the vision model sees
PACKAGE_SECONDS = 300     # how much of a package is downloaded and looked at
WINDOW_SECONDS = 150      # how much of a bulletin, around the story
CLIP_MIN, CLIP_MAX = 6, 16
MAX_SLIDES = 6

GENERIC = set("""ghana ghanaian ghanaians news update updates breaking developing says said new the and for with
from into over after amid about against gh ghs cedi cedis million billion year years day days week today tonight
more not his her their its this that what why how who when where will would could should has have had been
being are was were also just than then there here fresh latest to of in on at by as is an it be or
january february march april may june july august september october november december""".split())
# Capitalised words that are not names of the story's people or places.
NAME_SKIP = set("""north south east west northern southern eastern western region regional district municipal
metropolitan central upper lower greater national council court supreme high building buildings city town village
house office ministry minister president former acting chief street road market""".split())


def log_default(msg):
    print(msg, flush=True)


def enabled():
    if os.environ.get("GN_NO_NEWS_FOOTAGE") == "1":
        return False
    try:
        conf = json.load(open(os.path.join(ROOT, "secrets.json"), encoding="utf-8")).get("news_footage") or {}
    except (OSError, ValueError):
        conf = {}
    return conf.get("enabled", True) is not False


def channels():
    """The allowlisted channels, minus any Facebook's copyright scan has caught (blocked.json)."""
    try:
        data = json.load(open(CHANNELS_FILE, encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    blocked = blocked_channels()
    return {k: v for k, v in data.items() if not k.startswith("_") and isinstance(v, dict) and k not in blocked}


def blocked_channels():
    try:
        return json.load(open(BLOCKED_FILE, encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def block_channel(channel_id, why):
    """Stop using a channel (a Reel with its footage matched someone's protected video on Facebook)."""
    data = blocked_channels()
    data[channel_id] = {"at": datetime.now().isoformat(timespec="seconds"), "why": why[:300]}
    os.makedirs(WORK, exist_ok=True)
    with open(BLOCKED_FILE, "w", encoding="utf-8") as h:
        json.dump(data, h, indent=1, ensure_ascii=False)


# ---- YouTube, through yt-dlp -------------------------------------------------------------------------

def _ytdlp(args, timeout=150):
    exe = shutil.which("yt-dlp")
    base = [exe] if exe else [sys.executable, "-m", "yt_dlp"]
    try:
        return subprocess.run(base + ["--ignore-config", "--no-warnings", "--js-runtimes", "node"] + args,
                              capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=timeout, creationflags=NO_WINDOW)
    except (OSError, subprocess.SubprocessError) as e:
        return subprocess.CompletedProcess(args, 1, "", str(e))


def watch_url(video_id):
    return f"https://www.youtube.com/watch?v={video_id}"


def search(query, period="week", limit=15):
    """Creative Commons videos for `query` uploaded in `period`: [{id, channel_id, duration, title}]."""
    url = ("https://www.youtube.com/results?search_query=" + urllib.parse.quote(query)
           + "&sp=" + urllib.parse.quote(CC_FILTER[period]))
    p = _ytdlp(["--flat-playlist", "--playlist-end", str(limit), "--print",
                "%(id)s\t%(channel_id)s\t%(duration)s\t%(title)s", url])
    out = []
    for line in (p.stdout or "").splitlines():
        parts = line.split("\t")
        if len(parts) != 4 or not re.fullmatch(r"[\w-]{11}", parts[0]):
            continue
        try:
            dur = float(parts[2])
        except ValueError:
            dur = None
        out.append({"id": parts[0], "channel_id": parts[1], "duration": dur, "title": parts[3]})
    return out


def details(video_id):
    """The video's own page: licence, channel, upload date, length, live state, description, captions."""
    p = _ytdlp(["--skip-download", "-J", "--no-playlist", watch_url(video_id)], timeout=150)
    try:
        d = json.loads(p.stdout or "")
    except ValueError:
        return None
    subs = set((d.get("subtitles") or {}).keys())
    auto = set((d.get("automatic_captions") or {}).keys())
    return {"id": video_id, "title": d.get("title") or "", "channel": d.get("channel") or d.get("uploader") or "",
            "channel_id": d.get("channel_id") or "", "license": d.get("license") or "",
            "upload_date": d.get("upload_date") or "", "duration": float(d.get("duration") or 0),
            "live_status": d.get("live_status") or "", "description": (d.get("description") or "")[:1500],
            "english_captions": any(k == "en" or k.startswith("en-") for k in subs | auto)}


def licence_ok(info):
    return "creative commons" in (info.get("license") or "").lower()


def date_ok(info, since, until):
    try:
        up = datetime.strptime(info.get("upload_date") or "", "%Y%m%d").date()
    except ValueError:
        return False
    return since <= up <= until + timedelta(days=1)


def label_day(label):
    m = re.match(r"(\d{4}-\d{2}-\d{2})", label or "")
    return date.fromisoformat(m.group(1)) if m else date.today()


# ---- what the story is about ---------------------------------------------------------------------------

def clean_scene(text):
    return re.sub(r"^\s*\[[^\]]*\]\s*", "", text or "").strip()


def story_names(card):
    """Names and places in the story (capitalised words), most specific first: the headline's, then the
    photo subjects'. 'Bunkpurugu', 'Akpaloo', 'Alibiiri'..."""
    out = []
    texts = [card.get("headline") or "", card.get("photoQuery") or ""] + [q or "" for q in card.get("photoQueries") or []]
    for text in texts:
        for w in re.findall(r"\b[A-Z][A-Za-z'’-]{3,}\b", text):
            lw = w.lower().strip("'’-")
            if lw not in GENERIC and lw not in NAME_SKIP and lw not in out:
                out.append(lw)
    return out


def queries_for(card):
    """At most 3 YouTube searches: the slug's words (the writer made them descriptive), the first two names,
    the first name alone."""
    slug = [w for w in (card.get("slug") or "").lower().split("-") if w and not re.search(r"\d", w) and w not in GENERIC]
    names = story_names(card)
    qs = []
    for q in (" ".join(slug[:5]), " ".join(names[:2]), names[0] if names else ""):
        q = q.strip()
        if q and q not in qs:
            qs.append(q)
    return qs[:3]


def speech_terms(card):
    """Words that show the story is being talked about: names, plus the slug's longer words."""
    terms = story_names(card)
    for w in (card.get("slug") or "").lower().split("-"):
        if len(w) >= 6 and not re.search(r"\d", w) and w not in GENERIC and w not in terms:
            terms.append(w)
    return terms[:8]


def mentions(text, terms):
    """Does this caption/speech line mention the story? Names come back respelt ("Bunkpurgu"), so close counts."""
    words = re.findall(r"[a-z']+", (text or "").lower())
    for t in terms:
        if t in words:
            return True
        if len(t) >= 6 and difflib.get_close_matches(t, [w for w in words if len(w) >= 5], n=1, cutoff=0.8):
            return True
    return False


def story_text(card):
    lines = [f"Story headline: {card.get('headline', '')}"]
    if card.get("subline"):
        lines.append(f"Subline: {card['subline']}")
    narr = [n for n in card.get("narration") or [] if n][:3]
    if narr:
        lines.append("What the video says: " + " ".join(narr)[:700])
    return "\n".join(lines)


def slides_text(card):
    scenes = [clean_scene(s) for s in card.get("scenes") or []][:MAX_SLIDES]
    narr = card.get("narration") or []
    out = []
    for i, s in enumerate(scenes):
        said = narr[i] if i < len(narr) else ""
        out.append(f"Slide {i + 1}: on screen \"{s}\"" + (f"; the narrator says \"{said[:220]}\"" if said else ""))
    return "\n".join(out)


# ---- models --------------------------------------------------------------------------------------------

def _model_json(system, content, schema, *, vision=False, max_tokens=1500, effort="low", timeout=120):
    """Claude first, Groq when Claude is unavailable (same pattern as the rest of the pipeline)."""
    from claude_client import ClaudeUnavailable, claude_json
    try:
        return claude_json(system, content, schema, max_tokens=max_tokens, effort=effort, timeout=timeout)
    except ClaudeUnavailable as e:
        why = str(e)[:80]
    try:
        from groq_client import GroqUnavailable, groq_json
    except ImportError:
        raise RuntimeError(f"Claude unavailable ({why}) and no Groq client")
    if vision and isinstance(content, list):   # Groq takes at most 5 images in one request
        kept, n = [], 0
        for part in content:
            if isinstance(part, dict) and part.get("type") == "image":
                n += 1
                if n > 5:
                    continue
            kept.append(part)
        content = kept
    try:
        return groq_json(system, content, schema, vision=vision, max_tokens=max_tokens, patience=180)
    except GroqUnavailable as e:
        raise RuntimeError(f"Claude unavailable ({why}); Groq failed ({str(e)[:80]})")


RELEVANCE_SYSTEM = """You match YouTube news videos to one news story. For each video (title, channel, upload
date, length, start of its description) answer with exactly one kind:
"package" - a news report about THIS story: the same event, place and people;
"bulletin" - a news programme, bulletin or discussion that includes this story among other things;
"no" - anything else: a different story, an older event, opinion or commentary only.
Reply as JSON."""
RELEVANCE_SCHEMA = {"type": "object", "properties": {"videos": {"type": "array", "items": {
    "type": "object", "properties": {"id": {"type": "string"}, "kind": {"type": "string", "enum": ["package", "bulletin", "no"]},
                                     "why": {"type": "string"}}, "required": ["id", "kind", "why"]}}},
    "required": ["videos"]}


def judge_relevance(card, infos):
    """[(info, 'package'|'bulletin')] for the videos about this story, packages first, newest first."""
    listing = []
    for i in infos:
        d = int(i.get("duration") or 0)
        desc = re.sub(r"\s+", " ", i.get("description") or "")[:300]
        listing.append(f"{i['id']}: \"{i['title']}\" | {i['channel']} | uploaded {i.get('upload_date')} | "
                       f"{d // 60}m{d % 60:02d}s | {desc}")
    user = story_text(card) + "\n\nVideos:\n" + "\n".join(listing)
    data = _model_json(RELEVANCE_SYSTEM, user, RELEVANCE_SCHEMA, max_tokens=1200)
    kinds = {v.get("id"): v.get("kind") for v in data.get("videos") or [] if isinstance(v, dict)}
    picked = [(i, kinds.get(i["id"])) for i in infos if kinds.get(i["id"]) in ("package", "bulletin")]
    picked.sort(key=lambda p: (p[1] != "package", -(int(p[0].get("upload_date") or 0))))
    return picked


PICK_SYSTEM = """You choose real news footage for the slides of a short GreaterNews video (a Facebook Reel).
The frames come from ONE licensed news video (Creative Commons, free to reuse with credit); each frame is
labelled with its time in seconds. Find the stretches that show THIS story for real: its place, the damage,
the event itself, or the people and officials named in it.
Never pick: a TV studio, news anchor or presenter; a panel discussion, phone-in or video-call interview; a
reporter talking to the camera; full-screen graphics, charts, maps, text slates or screenshots; adverts,
promos, channel idents or sponsor slates; footage of a different story; archive footage that is plainly
older or from somewhere else; dead or badly injured people, blood or gore; close-ups of children in distress.
The channel's small logo in a corner is fine.
A stretch runs from one labelled frame to a later one (6 to 16 seconds) and every frame inside it must be
acceptable and on this story. For each stretch give its start and end (seconds, read from the labels), what
it shows in a few words, the number of the slide it fits best (0 if it fits the story in general), and the
box of the real camera picture as fractions of the frame (left, top, width, height): leave out the
channel's graphics - lower-third caption bars, news tickers, "LIVE" tags, and the blurred side panels TV
puts around an upright phone video. Use 0, 0, 1, 1 when the camera picture fills the whole frame.
Prefer movement and a clear view, and different shots for different slides. Fewer sure picks beat many
doubtful ones: return an empty list when nothing qualifies."""
PICK_SCHEMA = {"type": "object", "properties": {"stretches": {"type": "array", "items": {
    "type": "object", "properties": {"start": {"type": "number"}, "end": {"type": "number"},
                                     "shows": {"type": "string"}, "slide": {"type": "integer"},
                                     "left": {"type": "number"}, "top": {"type": "number"},
                                     "width": {"type": "number"}, "height": {"type": "number"}},
    "required": ["start", "end", "shows", "slide", "left", "top", "width", "height"]}}}, "required": ["stretches"]}


def pick_stretches(card, info, sheets, span):
    """The vision model's picks for one downloaded video: [{start, end, shows, slide}] in file seconds."""
    content = [{"type": "text", "text": story_text(card) + "\n\nThe video's slides:\n" + slides_text(card)
                + f"\n\nFootage source: \"{info['title']}\" by {info['channel']} (YouTube, Creative Commons)."}]
    for label, data in sheets:
        content.append({"type": "text", "text": f"[frames {label}]"})
        content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                    "data": base64.b64encode(data).decode()}})
    content.append({"type": "text", "text": "Pick the stretches of real footage of this story."})
    data = _model_json(PICK_SYSTEM, content, PICK_SCHEMA, vision=True, max_tokens=2000, effort="medium", timeout=240)
    return clean_stretches(data.get("stretches") or [], span)


def clean_stretches(raw, span):
    """Valid, non-overlapping stretches inside the file (0..span seconds), each 6-16 s, earliest first."""
    out = []
    for s in raw:
        if not isinstance(s, dict):
            continue
        try:
            a, b = float(s.get("start")), float(s.get("end"))
        except (TypeError, ValueError):
            continue
        a, b = max(0.0, a), min(float(span), b + 1.0)   # the stretch runs a moment past its last frame
        if b - a < CLIP_MIN:
            continue
        b = min(b, a + CLIP_MAX)
        if any(a < o["end"] and o["start"] < b for o in out):
            continue
        slide = s.get("slide")
        out.append({"start": round(a, 1), "end": round(b, 1), "shows": str(s.get("shows") or "")[:80],
                    "slide": slide if isinstance(slide, int) else 0, "crop": crop_box(s)})
    return sorted(out, key=lambda s: s["start"])


def crop_box(s):
    """(left, top, width, height) of the camera picture as fractions, sanity-checked; the whole frame when
    the model's box is missing or implausible (smaller than a third of the frame either way)."""
    try:
        x, y, w, h = (float(s.get(k)) for k in ("left", "top", "width", "height"))
    except (TypeError, ValueError):
        return (0.0, 0.0, 1.0, 1.0)
    x, y = min(max(x, 0.0), 0.9), min(max(y, 0.0), 0.9)
    w, h = min(w, 1.0 - x), min(h, 1.0 - y)
    if w < 0.3 or h < 0.3:
        return (0.0, 0.0, 1.0, 1.0)
    return (round(x, 3), round(y, 3), round(w, 3), round(h, 3))


def assign(stretches, n):
    """{beat index: stretch}: a stretch goes to the slide it was picked for, else to the first free slide."""
    beats = {}
    for s in sorted(stretches, key=lambda s: (not 1 <= s["slide"] <= n, s["start"])):
        want = s["slide"] - 1 if 1 <= s["slide"] <= n else None
        if want is not None and want not in beats:
            beats[want] = s
            continue
        free = [i for i in range(n) if i not in beats]
        if free:
            beats[free[0]] = s
    return beats


# ---- downloads, frames, cuts ------------------------------------------------------------------------------

def download(video_id, base, section=None):
    """The video stream only, at most 720p (H.264 first: every ffmpeg reads it), optionally just a section
    (seconds). Returns the file path or None. YouTube refuses a format now and then (HTTP 403), so others
    are tried."""
    for fmt in ("bv*[height<=720][vcodec^=avc1]", "bv*[height<=720]", "b[height<=720]", "18"):
        for f in glob.glob(base + ".*"):
            os.remove(f)
        args = ["-f", fmt, "--no-playlist", "--no-part", "-o", base + ".%(ext)s"]
        if section:
            args += ["--download-sections", f"*{section[0]:.0f}-{section[1]:.0f}"]
        p = _ytdlp(args + [watch_url(video_id)], timeout=900)
        files = [f for f in glob.glob(base + ".*") if not f.endswith((".part", ".ytdl", ".json"))]
        if p.returncode == 0 and files and os.path.getsize(files[0]) > 100_000:
            return files[0]
    for f in glob.glob(base + ".*"):
        os.remove(f)
    return None


def duration_of(path):
    try:
        p = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                           capture_output=True, text=True, timeout=60, creationflags=NO_WINDOW)
        return float(p.stdout.strip())
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0.0


def frame_sheets(path, limit, step=FRAME_STEP, cols=5, rows=4, width=288):
    """A frame every `step` seconds of the first `limit` seconds, labelled with its time, 20 to a sheet.
    Returns [(label, jpeg bytes)]."""
    from PIL import Image, ImageDraw, ImageFont
    tmp = tempfile.mkdtemp(dir=WORK)
    try:
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-t", f"{limit:.0f}", "-i", path, "-vf",
                        f"fps=1/{step},scale={width}:-2", "-q:v", "4", os.path.join(tmp, "f%04d.jpg")],
                       timeout=300, creationflags=NO_WINDOW)
        names = sorted(n for n in os.listdir(tmp) if n.endswith(".jpg"))
        frames = []
        for i, name in enumerate(names):
            with Image.open(os.path.join(tmp, name)) as im:
                frames.append((i * step, im.convert("RGB")))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if not frames:
        return []
    try:
        font = ImageFont.truetype("arial.ttf", 22)
    except OSError:
        font = ImageFont.load_default()
    per = cols * rows
    sheets = []
    for k in range(0, len(frames), per):
        chunk = frames[k:k + per]
        w, h = chunk[0][1].size
        sheet = Image.new("RGB", (cols * w + (cols - 1) * 4, rows * h + (rows - 1) * 4), (30, 30, 30))
        draw = ImageDraw.Draw(sheet)
        for j, (t, img) in enumerate(chunk):
            x, y = (j % cols) * (w + 4), (j // cols) * (h + 4)
            sheet.paste(img.resize((w, h)), (x, y))
            draw.rectangle([x, y, x + 74, y + 30], fill=(0, 0, 0))
            draw.text((x + 6, y + 3), f"{t}s", fill=(255, 220, 0), font=font)
        buf = io.BytesIO()
        sheet.save(buf, "JPEG", quality=78)
        sheets.append((f"{chunk[0][0]}s-{chunk[-1][0]}s", buf.getvalue()))
    return sheets


def cut(src, start, end, name, crop=(0.0, 0.0, 1.0, 1.0), deep=False):
    """A silent copy cropped to the camera picture (no TV caption bars or blurred side panels). For the
    Reels renderer: 900 px, 15 fps, every frame a keyframe (the exporter seeks clips 15 times a second),
    in its clip folder. For Deep Dives (deep=True): up to 1280 px at 30 fps in WORK/deep, for ffmpeg.
    Returns the file name (Reels) or full path (Deep Dives), or None."""
    folder = os.path.join(WORK, "deep") if deep else STOCK_DIR
    os.makedirs(folder, exist_ok=True)
    dst = os.path.join(folder, name)
    if os.path.exists(dst) and os.path.getsize(dst) > 50_000:
        return dst if deep else name
    tmp = dst + ".part.mp4"
    x, y, w, h = crop
    vf = "scale='min(1280,iw)':-2,fps=30" if deep else "scale=900:-2,fps=15"
    if (x, y, w, h) != (0.0, 0.0, 1.0, 1.0):
        vf = f"crop=trunc(iw*{w}/2)*2:trunc(ih*{h}/2)*2:trunc(iw*{x}):trunc(ih*{y})," + vf
    gop = ["-g", "30"] if deep else ["-g", "1"]
    try:
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{start:.2f}", "-i", src, "-t", f"{end - start:.2f}",
                        "-an", "-vf", vf, "-c:v", "libx264", "-preset", "veryfast", "-crf", "20" if deep else "23"]
                       + gop + ["-pix_fmt", "yuv420p", "-movflags", "+faststart", tmp],
                       check=True, timeout=240, creationflags=NO_WINDOW)
        if os.path.getsize(tmp) < 50_000:
            return None
        os.replace(tmp, dst)
        return dst if deep else name
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


# ---- where a bulletin talks about the story ------------------------------------------------------------

def _vtt_cues(path):
    cues, start = [], None
    for line in open(path, encoding="utf-8", errors="replace"):
        m = re.match(r"(\d+):(\d\d):(\d\d)\.\d+\s+-->", line) or re.match(r"(\d\d):(\d\d)\.\d+\s+-->", line)
        if m:
            g = [int(x) for x in m.groups()]
            start = g[0] * 3600 + g[1] * 60 + g[2] if len(g) == 3 else g[0] * 60 + g[1]
            continue
        text = re.sub(r"<[^>]+>", "", line).strip()
        if start is not None and text and not text.startswith(("WEBVTT", "Kind:", "Language:")):
            cues.append((start, text))
    return cues


def caption_cues(info, base):
    """[(seconds, text)] from YouTube's English captions, or []."""
    if not info.get("english_captions"):
        return []
    _ytdlp(["--skip-download", "--write-subs", "--write-auto-subs", "--sub-langs", "en.*,en", "--sub-format", "vtt",
            "--no-playlist", "-o", base + ".%(ext)s", watch_url(info["id"])], timeout=180)
    files = glob.glob(base + "*.vtt")
    cues = _vtt_cues(files[0]) if files else []
    for f in files:
        os.remove(f)
    return cues


def speech_cues(info, base):
    """[(seconds, text)] from Groq's speech-to-text of the audio (the first 100 minutes), or []."""
    import requests
    from groq_client import keys as groq_keys
    p = _ytdlp(["-f", "wa/ba", "--no-playlist", "--no-part", "-o", base + "-a.%(ext)s", watch_url(info["id"])], timeout=900)
    got = [f for f in glob.glob(base + "-a.*") if not f.endswith(".mp3")]
    if p.returncode != 0 or not got:
        return []
    mp3 = base + "-a.mp3"
    try:
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-t", "6000", "-i", got[0], "-ac", "1", "-ar", "16000",
                        "-b:a", "24k", mp3], check=True, timeout=600, creationflags=NO_WINDOW)
        audio = open(mp3, "rb").read()
    except (OSError, subprocess.SubprocessError):
        return []
    finally:
        for f in got:
            os.remove(f)
        if os.path.exists(mp3):
            os.remove(mp3)
    for key in groq_keys()[:3]:
        try:
            r = requests.post("https://api.groq.com/openai/v1/audio/transcriptions", timeout=420,
                              headers={"Authorization": f"Bearer {key}"},
                              files={"file": ("audio.mp3", audio, "audio/mpeg")},
                              data={"model": "whisper-large-v3-turbo", "response_format": "verbose_json", "language": "en"})
        except requests.RequestException:
            continue
        if r.ok:
            try:
                return [(float(s.get("start") or 0), str(s.get("text") or "")) for s in r.json().get("segments") or []]
            except ValueError:
                return []
    return []


LOCATE_SYSTEM = """You find one news story inside the transcript of a TV news programme. The transcript comes
in 20-second pieces, each starting with its time in seconds. Find where THIS story is actually reported: the
reporter's report or the main discussion of it, not a one-line mention in the headlines at the top of the show.
Speech-to-text garbles Ghanaian names ("Bunkpurugu" can come out as "bunker"), so go by what is being said.
Give the start and end in seconds (at most 180 seconds apart), or found=false. Reply as JSON."""
LOCATE_SCHEMA = {"type": "object", "properties": {"found": {"type": "boolean"}, "start": {"type": "number"},
                                                  "end": {"type": "number"}, "why": {"type": "string"}},
                 "required": ["found", "start", "end", "why"]}


def transcript_chunks(cues, size=20, limit=3600):
    """The transcript in `size`-second pieces [(start, text)], repeated caption lines dropped."""
    chunks, last = {}, None
    for t, text in cues:
        if t > limit:
            break
        if text == last:
            continue
        last = text
        chunks.setdefault(int(t // size) * size, []).append(text)
    return [(k, " ".join(v)) for k, v in sorted(chunks.items())]


def keyword_window(cues, terms):
    """Backup for locate_story: the 2-minute stretch with the most mentions of the story's words."""
    hits = [t for t, text in cues if mentions(text, terms)]
    if not hits:
        return None
    lead = 15
    best = max(hits, key=lambda t0: (sum(1 for t in hits if t0 - lead <= t <= t0 - lead + WINDOW_SECONDS), -t0))
    return max(0.0, best - lead), best - lead + WINDOW_SECONDS


def story_window(info, card, base, log=log_default):
    """(start, end) seconds of a bulletin where the story is reported, or None. A model reads the timed
    transcript (YouTube's captions, else Groq's speech-to-text); word matching is the backup."""
    cues = caption_cues(info, base)
    how = "captions"
    if not cues:
        cues, how = speech_cues(info, base), "speech"
    if not cues:
        log("    no captions or speech to search")
        return None
    window = None
    chunks = transcript_chunks(cues)
    text = "\n".join(f"{k}s: {t}" for k, t in chunks)[:60000]
    try:
        data = _model_json(LOCATE_SYSTEM, story_text(card) + "\n\nTranscript:\n" + text, LOCATE_SCHEMA,
                           max_tokens=500, effort="low", timeout=150)
        if data.get("found"):
            a, b = float(data.get("start") or 0), float(data.get("end") or 0)
            if b > a:
                window = (max(0.0, a - 5), min(b + 5, a - 5 + WINDOW_SECONDS))
                log(f"    story found in its {how} at {int(a) // 60}:{int(a) % 60:02d}-{int(b) // 60}:{int(b) % 60:02d} "
                    f"({str(data.get('why') or '')[:80]})")
        else:
            log(f"    the {how} don't report this story ({str(data.get('why') or '')[:80]})")
            return None
    except Exception as e:
        log(f"    transcript reader unavailable ({str(e)[:60]}); matching words instead")
        window = keyword_window(cues, speech_terms(card))
    if not window:
        return None
    dur = info.get("duration") or window[1]
    return window[0], min(dur, window[1])


# ---- one card ------------------------------------------------------------------------------------------

def credit_for(info, allow):
    name = (allow.get(info.get("channel_id")) or {}).get("credit") or info.get("channel") or "YouTube"
    return f"{name} · YouTube · {LICENCE} · youtu.be/{info['id']}"


def footage_for_card(card, label, log=log_default, period="week", deep=False):
    """Real licensed footage for a card's video slides: [{file, beat, credit, shows, source}] (often []).
    period: how recent the videos may be ("week" for the daily news, "month" for Deep Dives)."""
    n = min(MAX_SLIDES, len([s for s in card.get("scenes") or [] if clean_scene(s)]))
    if not card.get("video") or n == 0:
        return []
    allow = channels()
    if not allow:
        return []
    slug = card.get("slug") or "card"
    day = label_day(label)
    since = day - timedelta(days=31 if period == "month" else 7)
    seen, cands = set(), []
    for q in queries_for(card):
        for e in search(q, period):
            if e["id"] in seen or e["channel_id"] not in allow:
                continue
            seen.add(e["id"])
            if e["duration"] and e["duration"] > 4 * 3600:
                continue
            cands.append(e)
    if not cands:
        log(f"  news footage: {slug}: no Creative Commons video from a trusted newsroom this {period}")
        return []
    infos = []
    for e in cands[:5]:
        info = details(e["id"])
        if not info or info["channel_id"] not in allow:
            continue
        if not licence_ok(info):
            log(f"    skipped \"{info['title'][:50]}\": licence is {info['license'] or 'standard YouTube'}")
            continue
        if not date_ok(info, since, day) or info["live_status"] in ("is_live", "is_upcoming", "post_live"):
            continue
        infos.append(info)
    if not infos:
        log(f"  news footage: {slug}: {len(cands)} trusted video(s) found, none licensed and recent")
        return []
    picks = judge_relevance(card, infos)
    if not picks:
        log(f"  news footage: {slug}: {len(infos)} licensed video(s), none about this story")
        return []
    os.makedirs(WORK, exist_ok=True)
    stretches = []
    for info, kind in picks[:2]:
        base = os.path.join(WORK, f"{info['id']}-{int(time.time())}")
        log(f"  news footage: {slug}: {info['channel']} \"{info['title'][:60]}\" ({kind})")
        try:
            if kind == "package" or (info.get("duration") or 0) <= PACKAGE_SECONDS:
                span = min(info.get("duration") or PACKAGE_SECONDS, PACKAGE_SECONDS)
                section = (0, span) if (info.get("duration") or 0) > PACKAGE_SECONDS else None
                path = download(info["id"], base, section)
            else:
                window = story_window(info, card, base, log)
                if not window:
                    continue
                path = download(info["id"], base, window)
            if not path:
                log("    download failed")
                continue
            span = duration_of(path)
            sheets = frame_sheets(path, min(span, PACKAGE_SECONDS))
            if not sheets:
                continue
            picked = pick_stretches(card, info, sheets, span)
            log(f"    vision picked {len(picked)} stretch(es)" + (": " + "; ".join(f"{s['start']:.0f}-{s['end']:.0f}s {s['shows']}" for s in picked[:5]) if picked else ""))
            for s in picked:
                name = cut(path, s["start"], s["end"], f"yt-{info['id']}-{int(s['start'])}-{'d30' if deep else 's15'}.mp4",
                           s["crop"], deep=deep)
                if name:
                    stretches.append({**s, "file": name, "credit": credit_for(info, allow),
                                      "source": watch_url(info["id"])})
        except Exception as e:   # one video failing must never stop the run
            log(f"    skipped: {str(e)[:120]}")
        finally:
            for f in glob.glob(base + "*"):
                try:
                    os.remove(f)
                except OSError:
                    pass
        if len(stretches) >= n:
            break
    beats = assign(stretches, n)
    return [{"file": s["file"], "beat": b, "credit": s["credit"], "shows": s["shows"], "source": s["source"]}
            for b, s in sorted(beats.items())]


def footage_for_deep_dive(spec, log=log_default):
    """Real licensed footage for a Deep Dive's chapters (the first six): {chapter index: {path, by,
    license, url, shows}}. The chapters are read like slides: their picture subject and what is said."""
    if not enabled():
        return {}
    chapters = spec.get("chapters") or []
    card = {"slug": spec.get("slug") or "deep-dive", "video": True,
            "headline": spec.get("title") or (spec.get("post") or {}).get("caption", "").split("\n")[0][:120],
            "scenes": [(c.get("visual") or {}).get("query") or c.get("title") or f"Chapter {i + 1}"
                       for i, c in enumerate(chapters[:MAX_SLIDES])],
            "narration": [c.get("say") or "" for c in chapters[:MAX_SLIDES]],
            "photoQueries": [(c.get("visual") or {}).get("query") or "" for c in chapters[:MAX_SLIDES]]}
    try:
        found = footage_for_card(card, date.today().isoformat(), log, period="month", deep=True)
    except Exception as e:
        log(f"  news footage: Deep Dive skipped ({str(e)[:120]})")
        return {}
    out = {}
    for f in found:
        name, site, lic, where = (f["credit"].split(" · ") + ["", "", "", ""])[:4]
        out[f["beat"]] = {"path": f["file"], "by": f"{name} ({site})", "license": lic,
                          "url": f.get("source") or "", "shows": f.get("shows") or ""}
    return out


def add_to_cards(label, log=log_default, slug=None, redo=False, dry_run=False):
    """Find licensed news footage for every video card of a run that hasn't been searched yet and save it
    into cards_<label>.json (newsFootage; [] means searched, nothing usable). Returns report lines."""
    notes = []
    if not enabled():
        return notes
    path = os.path.join(CONTENT, f"cards_{label}.json")
    try:
        spec = json.load(open(path, encoding="utf-8"))
    except (OSError, ValueError):
        return notes
    todo = [c for c in spec.get("cards", []) if c.get("video") and c.get("scenes")
            and (slug is None or c.get("slug") == slug) and (redo or "newsFootage" not in c)]
    if not todo:
        return notes
    started = time.time()
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda c: _safe(c, label, log), todo))
    for card, found in zip(todo, results):
        if found is None:
            continue
        card["newsFootage"] = found
        if found:
            who = sorted({f["credit"].split(" · ")[0] for f in found})
            notes.append(f"Real footage ({', '.join(who)}, Creative Commons) on {len(found)} slide(s) of "
                         f"'{(card.get('headline') or card.get('slug'))[:60]}'.")
    log(f"  news footage: {sum(1 for r in results if r)} of {len(todo)} video(s) got real footage "
        f"({time.time() - started:.0f}s)")
    if not dry_run:
        with open(path, "w", encoding="utf-8", newline="\n") as h:
            json.dump(spec, h, indent=2, ensure_ascii=False)
    return notes


def _safe(card, label, log):
    try:
        return footage_for_card(card, label, log)
    except Exception as e:
        log(f"  news footage: {card.get('slug')}: failed ({str(e)[:120]})")
        return None


# ---- checks --------------------------------------------------------------------------------------------

def selftest():
    card = {"slug": "bunkpurugu-fresh-gunfire", "headline": "Fresh gunfire in Bunkpurugu as residents flee",
            "photoQuery": "Bunkpurugu, North East Region Ghana", "photoQueries": ["Bunkpurugu, North East Region Ghana", "", "National Peace Council Ghana"],
            "scenes": ["[THE STORY] Gunfire again in Bunkpurugu", "[THE DAMAGE] More than 20 houses burned"]}
    assert queries_for(card) == ["bunkpurugu gunfire", "bunkpurugu peace", "bunkpurugu"], queries_for(card)
    assert "bunkpurugu" in speech_terms(card)
    assert mentions("violence in Bunkpurgu district today", ["bunkpurugu"])
    assert not mentions("prices rise in Accra", ["bunkpurugu"])
    akp = {"slug": "akpaloo-not-guilty-gh15m-bail", "headline": "Akpaloo pleads not guilty, gets GH¢15m bail"}
    assert queries_for(akp)[0] == "akpaloo guilty bail", queries_for(akp)
    oil = {"slug": "brent-crude-surge-to-94-december-2026-ta"}
    assert queries_for(oil)[0] == "brent crude surge ta", queries_for(oil)
    raw = [{"start": 10, "end": 19, "shows": "a", "slide": 2}, {"start": 12, "end": 30, "shows": "overlap", "slide": 1},
           {"start": 40, "end": 41, "shows": "too short", "slide": 0}, {"start": 50, "end": 80, "shows": "long", "slide": 0}]
    got = clean_stretches(raw, 70)
    assert [(s["start"], s["end"]) for s in got] == [(10.0, 20.0), (50.0, 66.0)], got
    assert crop_box({"left": 0.3, "top": 0, "width": 0.4, "height": 0.78}) == (0.3, 0.0, 0.4, 0.78)
    assert crop_box({"left": 0.2, "top": 0.1, "width": 0.1, "height": 0.9}) == (0.0, 0.0, 1.0, 1.0)
    assert crop_box({}) == (0.0, 0.0, 1.0, 1.0)
    beats = assign(got + [{"start": 90, "end": 99, "shows": "b", "slide": 2}], 3)
    assert beats[1]["start"] == 10.0 and beats[0]["start"] == 90 and beats[2]["start"] == 50.0, beats
    assert date_ok({"upload_date": "20261220"}, date(2026, 12, 17), date(2026, 12, 24))
    assert not date_ok({"upload_date": "20261201"}, date(2026, 12, 17), date(2026, 12, 24))
    assert licence_ok({"license": "Creative Commons Attribution license (reuse allowed)"})
    assert not licence_ok({"license": ""})
    print("news_footage selftest: ok")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("label", nargs="?")
    ap.add_argument("--slug")
    ap.add_argument("--redo", action="store_true", help="search again even where a card was searched before")
    ap.add_argument("--dry-run", action="store_true", help="don't save the cards file")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest or not a.label:
        selftest()
        return
    for line in add_to_cards(a.label, slug=a.slug, redo=a.redo, dry_run=a.dry_run):
        print(line)


if __name__ == "__main__":
    main()
