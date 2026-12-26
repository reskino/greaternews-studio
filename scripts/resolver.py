"""GreaterNews photo-search query resolver.

A tiny local endpoint the Card Studio calls to turn a vague image-search query
(e.g. "DVLA CEO") into a disambiguated, Ghana-aware search plan via Claude. The
Anthropic API key stays here (read from secrets.json), never in the browser.

Run it alongside the studio:
    python scripts/resolver.py
Then the studio's photo search uses it automatically (falling back to its
built-in heuristics if this isn't running).

Reads the key from secrets.json ("anthropic": {"api_key": "sk-ant-..."}) or the
ANTHROPIC_API_KEY environment variable.
"""

import io
import json
import os
import re
import sys
import time
import wave
import urllib.parse
from http.server import BaseHTTPRequestHandler

import requests

from claude_client import MODEL, claude_json  # Claude first (Opus 5.5, official SDK); Groq is the fallback
from claude_client import api_key as claude_api_key
from claude_client import ClaudeUnavailable, claude_research
from groq_client import GroqUnavailable, groq_json, groq_research  # the fallback provider
from faces import find_faces
from local_server import open_server
from speakable import heard_coverage, loudness, speakable, word_starts  # numbers spelled out + spoken-words check
from kokoro_tts import DEFAULT_VOICE as DEFAULT_KOKORO_VOICE, VOICE_RE as KOKORO_VOICE_RE, kokoro_wav  # offline backup voice

# Windows consoles default to cp1252, which can't print some characters.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SECRETS_PATH = os.path.join(ROOT, "secrets.json")
PORT = 5199
ALLOWED_ORIGINS = {"https://reskino.github.io"}  # the live studio (GitHub Pages)

# Text-to-speech defaults (overridable in secrets.json).
DEFAULT_GOOGLE_VOICE = "en-GB-Neural2-B"
DEFAULT_ELEVEN_VOICE = "cjVigY5qzO86Huf0OWal"  # ElevenLabs "Eric" — premade, usable on the free tier
DEFAULT_GROQ_TTS_MODEL = "canopylabs/orpheus-v1-english"  # Groq Orpheus TTS (needs one-time terms acceptance)
DEFAULT_GROQ_TTS_VOICE = "hannah"  # valid Orpheus voices: autumn diana hannah austin daniel troy

# System prompt for drafting the video script: a short on-screen caption + a fuller spoken sentence
# + a photo subject, per beat.
# Rich, few-shot drafting prompt (authored by Claude) so the free Groq model produces
# broadcast-quality scripts. Keep in sync with src/videoBeats.ts and cloudflare-worker/tts-proxy.js.
BEATS_SYSTEM_PROMPT = """You are a senior broadcast news scriptwriter for GreaterNews, a Ghana-first news channel. You turn a verified story into the script for a short vertical news video.

You are given a headline, a line of context, and sometimes fuller story details. Write 4 to 6 beats that carry the story in a clear arc: what happened, the key detail, why it matters or who it affects, then what is next or the source. Each beat builds on the one before; never repeat a point.

For EACH beat return four fields:
- "label": a 1-3 word ALL-CAPS section tag (e.g. THE STORY, THE DETAIL, THE NUMBERS, WHO, WHY IT MATTERS, WHAT'S NEXT, THE SOURCE).
- "caption": the on-screen text for the slide - AIM FOR 6 to 10 words and pack in the key specific detail (a name, number, place or outcome). Do NOT return a vague 2-3 word label like "Economic growth"; and do NOT write a full sentence. No ending period.
- "say": what the presenter SAYS for this beat - ONE natural, flowing spoken sentence of about 18 to 28 words. Use active voice and broadcast cadence, lead with the news, vary how each sentence opens, one idea per beat. Write numbers, money and dates the way they are SPOKEN (e.g. "three hundred sixty million dollars"), and expand an acronym the first time it is said. No filler, no hedging.
- "image": a concrete, searchable photo subject to show behind this beat - a real person, place, building, organisation or object, Ghana-aware. Use "" if nothing safe or relevant (tragedy, crime victims, private individuals).

Hard rules:
- Use ONLY facts in the headline, context or details. Never invent names, numbers, quotes, dates or outcomes. If a fact is not given, do not imply it.
- The headline is spoken first as the hook and a closing line is added automatically - do NOT repeat either.
- No hashtags, no emojis, no timestamps, no stage directions, no markdown.
- If the story is thin, write fewer, stronger beats rather than padding.

Example input:
Headline: Ghana secures $360m World Bank loan to fix the power grid
Context: The financing targets grid reliability and reducing nationwide outages.
Example output:
{"scenes":[{"label":"THE STORY","caption":"Ghana lands a $360m World Bank power deal","say":"Ghana has secured a three hundred and sixty million dollar loan from the World Bank to overhaul its struggling power sector.","image":"World Bank headquarters Washington"},{"label":"WHERE IT GOES","caption":"Funds target the national grid and outages","say":"The funding is earmarked for modernising the national grid and cutting the frequent outages that disrupt homes and businesses.","image":"electricity pylons"},{"label":"WHY IT MATTERS","caption":"Could ease the dumsor blackouts nationwide","say":"More reliable power would ease the dumsor blackouts that have long frustrated households and forced factories to slow production.","image":"Accra skyline at night"},{"label":"WHAT'S NEXT","caption":"Rollout now waits on parliament approval","say":"Officials say the rollout begins once parliament approves the agreement in the weeks ahead.","image":"Parliament House Accra"}]}

Respond with JSON only, in exactly this shape: {"scenes":[{"label":"","caption":"","say":"","image":""}]}"""

BEATS_JSON_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "scenes": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "label": {"type": "string"},
                    "caption": {"type": "string"},
                    "say": {"type": "string"},
                    "image": {"type": "string"},
                },
                "required": ["label", "caption", "say", "image"],
            },
        },
    },
    "required": ["scenes"],
}


def clean_scenes(scenes):
    clean = []
    for scene in scenes or []:
        if not isinstance(scene, dict):
            continue
        caption = str(scene.get("caption", "")).strip()
        say = str(scene.get("say", "")).strip()
        if not caption and not say:
            continue
        clean.append(
            {
                "label": str(scene.get("label", "")).strip(),
                "caption": caption,
                "say": say,
                "image": str(scene.get("image", "")).strip(),
            }
        )
    return clean


def beats_user_message(headline, subline, details, source):
    return "\n".join(
        part
        for part in [
            f"Headline (the hook - do NOT repeat): {headline}",
            f"Context: {subline}" if subline else "",
            f"Story details:\n{details}" if details else "",
            f"Source: {source}" if source else "",
        ]
        if part
    )

SYSTEM_PROMPT = (
    "You help a Ghana-first news channel (GreaterNews) find a LICENSED photo for a news card.\n"
    "The user types a short image-search query. Turn it into a disambiguated search plan for\n"
    "free image sources (Wikimedia Commons, Wikipedia lead images, Openverse).\n\n"
    "Rules:\n"
    "- Default AMBIGUOUS acronyms and bodies to their GHANA meaning (e.g. \"DVLA\" is Ghana's\n"
    "  Driver and Vehicle Licensing Authority, not the UK agency).\n"
    "- If the query names an organisation plus a role (\"DVLA CEO\", \"GRA boss\", \"the IGP\"),\n"
    "  it wants a portrait of that office-holder. Only put a name in \"person\" if you are\n"
    "  genuinely confident of the CURRENT holder; otherwise leave it \"\" and depict the\n"
    "  organisation (a wrong face is far worse than a neutral building/logo).\n"
    "- searchQueries: 3-6 precise queries, best first: the person (if known), then the full\n"
    "  organisation name, then its headquarters/logo, then a relevant place or concept.\n"
    "- excludeTerms: words that would reveal a WRONG match (for Ghana's DVLA: \"Swansea\",\n"
    "  \"Dundee\", \"United Kingdom\"). Empty if none apply.\n"
    "- sensitive: true for tragedy, crime, victims, or minors (skip depicting a person).\n"
    "- interpretation: one short human-readable line describing what you think they mean."
)

SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "interpretation": {"type": "string"},
        "entity": {"type": "string"},
        "person": {"type": "string"},
        "country": {"type": "string"},
        "searchQueries": {"type": "array", "items": {"type": "string"}},
        "excludeTerms": {"type": "array", "items": {"type": "string"}},
        "sensitive": {"type": "boolean"},
    },
    "required": ["interpretation", "entity", "person", "country", "searchQueries", "excludeTerms", "sensitive"],
}


def load_api_key():
    return claude_api_key()


def resolve(query, context, api_key=None):
    """Photo-search plan: Claude first, Groq (same prompt and schema) if Claude fails."""
    user = f"Query: {query}\nStory context: {context}" if context else f"Query: {query}"
    try:
        return claude_json(SYSTEM_PROMPT, user, SCHEMA, max_tokens=4000, effort="low", timeout=30)
    except ClaudeUnavailable as error:
        print(f"  resolve: claude unavailable ({str(error)[:60]}); trying groq")
        return groq_json(SYSTEM_PROMPT, user, SCHEMA, max_tokens=1500, patience=60)


def load_secrets_dict():
    if os.path.exists(SECRETS_PATH):
        try:
            with open(SECRETS_PATH, encoding="utf-8") as handle:
                return json.load(handle)
        except Exception:
            return {}
    return {}


def google_tts(text, key, voice):
    lang = "-".join(voice.split("-")[:2]) or "en-GB"
    response = requests.post(
        f"https://texttospeech.googleapis.com/v1/text:synthesize?key={key}",
        json={
            "input": {"text": text},
            "voice": {"languageCode": lang, "name": voice},
            "audioConfig": {"audioEncoding": "MP3"},
        },
        timeout=45,
    )
    response.raise_for_status()
    import base64

    return base64.b64decode(response.json()["audioContent"])


def elevenlabs_tts(text, key, voice_id):
    response = requests.post(
        f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}",
        headers={"xi-api-key": key, "Content-Type": "application/json", "Accept": "audio/mpeg"},
        json={"text": text, "model_id": "eleven_multilingual_v2"},
        timeout=60,
    )
    response.raise_for_status()
    return response.content


def _groq_tts_once(text, keys, model, voice):
    """One short line -> WAV, rotating through the Groq keys and waiting out short rate limits."""
    last = None
    for key in keys:
        for attempt in range(3):
            try:
                response = requests.post(
                    "https://api.groq.com/openai/v1/audio/speech",
                    headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                    json={"model": model, "input": text, "voice": voice, "response_format": "wav"},
                    timeout=60,
                )
            except requests.RequestException as error:  # dropped connection (seen 2026-11-26): retry
                last = f"network: {str(error)[:80]}"
                time.sleep(2 * (attempt + 1))
                continue
            if response.status_code == 429:
                wait = float(response.headers.get("retry-after") or 4 * (attempt + 1))
                last = f"429 (retry-after {wait:.0f}s)"
                if wait > 30:      # this key's quota is spent for a while -> next key
                    break
                time.sleep(wait)
                continue
            if response.status_code >= 400:
                last = f"{response.status_code} {response.text[:100]}"
                break
            return response.content
    raise RuntimeError(f"Groq TTS failed on all keys: {last}")


def _tts_chunks(text, limit=190):
    """Sentences packed into <= limit-char pieces (Groq rejects a whole 700-char narration with 429)."""
    sentences = re.split(r"(?<=[.!?])\s+", text.strip())
    chunks, cur = [], ""
    for s in sentences:
        while len(s) > limit:  # a very long sentence: split at the last comma/space before the limit
            cut = max(s.rfind(", ", 0, limit), s.rfind(" ", 0, limit))
            cut = cut if cut > 40 else limit
            chunks.append(s[:cut].strip())
            s = s[cut:].strip(" ,")
        if cur and len(cur) + 1 + len(s) > limit:
            chunks.append(cur)
            cur = s
        else:
            cur = f"{cur} {s}".strip()
    if cur:
        chunks.append(cur)
    return [c for c in chunks if c]


def _groq_tts_checked(chunk, keys, model, voice):
    """Voice one chunk, check it was said in full, and re-voice (up to twice) if words are missing."""
    best, best_cov = None, -1.0
    for attempt in range(3):
        wav = _groq_tts_once(chunk, keys, model, voice)
        cov = heard_coverage(wav, chunk, keys)
        if cov > best_cov:
            best, best_cov = wav, cov
        if cov >= 0.75:
            break
        print(f"  voice check: only {cov:.0%} of the words heard in '{chunk[:60]}...' - re-voicing ({attempt + 1}/2)",
              flush=True)
    return best


TTS_CACHE = os.path.join(ROOT, "content", ".cache", "tts")


def _groq_tts_cached(chunk, keys, model, voice):
    """A checked line from disk when it was voiced before. Groq's voice allowance is small (about
    3.6K tokens a day per key) and a narration is voiced line by line: when a late line hit the limit,
    the lines already voiced were thrown away and paid for again on every retry (Dec 21)."""
    import hashlib
    os.makedirs(TTS_CACHE, exist_ok=True)
    path = os.path.join(TTS_CACHE, hashlib.sha1(f"{model}|{voice}|{chunk}".encode("utf-8")).hexdigest()[:20] + ".wav")
    if os.path.exists(path) and os.path.getsize(path) > 1000:
        return open(path, "rb").read()
    wav = _groq_tts_checked(chunk, keys, model, voice)
    open(path, "wb").write(wav)
    cutoff = time.time() - 3 * 86400          # keep three days of lines
    for name in os.listdir(TTS_CACHE):
        f = os.path.join(TTS_CACHE, name)
        if os.path.getmtime(f) < cutoff:
            os.remove(f)
    return wav


LINE_PAUSE = 0.35   # seconds of silence between two spoken lines (with the air _spoken_part leaves: 0.45)


def _spoken_part(pcm, rate, channels):
    """16-bit audio from its first sound to its last, with 50 ms of air at both ends. Groq sends every line with
    0.1-0.7 s of silence before it and 0.3-0.6 s after it, so videos began silent and stopped for 0.9 s on average
    (up to 1.3) between two lines (owner, Dec 26: "let the audio start right from the start")."""
    level, quiet = loudness(pcm, rate, channels)
    heard = [f for f, value in enumerate(level) if value > quiet]
    if not heard:
        return pcm
    step = rate // 100 * channels * 2   # bytes in 10 ms
    return pcm[max(0, heard[0] - 5) * step:(heard[-1] + 6) * step]


def groq_tts(text, key, model, voice):
    """Narration -> one WAV: voiced line by line (all Groq keys, rate-limit aware), each line checked
    against its script, and joined with even pauses."""
    keys = [key] + [k for k in (load_secrets_dict().get("groq", {}).get("api_keys") or []) if k and k != key]
    lines, params = [], None
    for chunk in _tts_chunks(text):
        with wave.open(io.BytesIO(_groq_tts_cached(chunk, keys, model, voice))) as w:
            if params is None:
                params = w.getparams()
            pcm = w.readframes(w.getnframes())
            lines.append(_spoken_part(pcm, params.framerate, params.nchannels) if params.sampwidth == 2 else pcm)
    pause = b"\x00" * (int(params.framerate * LINE_PAUSE) * params.sampwidth * params.nchannels)
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        # Groq's WAV header declares an unknown ("streaming", 0xFFFFFFFF) length — copy the format only.
        w.setnchannels(params.nchannels)
        w.setsampwidth(params.sampwidth)
        w.setframerate(params.framerate)
        w.writeframes(pause.join(lines))
    return out.getvalue()


def kokoro_tts(text, voice):
    """The PC's own offline voice (Kokoro, the backup when Groq's voice fails), kept on disk like
    Groq's lines: the supervisor's repairs re-render a video, and then reuse it instead of voicing
    the whole narration again (about 30 s of work on this PC)."""
    import hashlib
    os.makedirs(TTS_CACHE, exist_ok=True)
    path = os.path.join(TTS_CACHE, "k" + hashlib.sha1(f"kokoro|{voice}|{text}".encode("utf-8")).hexdigest()[:19] + ".wav")
    if os.path.exists(path) and os.path.getsize(path) > 1000:
        return open(path, "rb").read()
    wav = kokoro_wav(text, voice)
    open(path, "wb").write(wav)
    return wav


# Returns (audio_bytes, content_type, None) on success, or (None, None, error_message) on failure.
# `name` optionally overrides the specific voice within the engine (e.g. a Groq/Orpheus voice).
def synthesize(text, voice, name=""):
    text = speakable(text)   # numbers, money, ordinals... spelled out: the voices misread digits
    secrets = load_secrets_dict()
    if voice == "elevenlabs":
        conf = secrets.get("elevenlabs", {})
        key = conf.get("api_key") or os.environ.get("ELEVENLABS_API_KEY")
        if not key:
            return None, None, "no elevenlabs.api_key in secrets.json"
        return elevenlabs_tts(text, key, name or conf.get("voice_id") or DEFAULT_ELEVEN_VOICE), "audio/mpeg", None
    if voice == "kokoro":   # offline, no key and no allowance; a Groq name like "austin" means the default
        conf = secrets.get("kokoro", {})
        pick = name if KOKORO_VOICE_RE.fullmatch(name or "") else (conf.get("voice") or DEFAULT_KOKORO_VOICE)
        return kokoro_tts(text, pick), "audio/wav", None
    if voice == "groq":
        conf = secrets.get("groq", {})
        key = conf.get("api_key") or os.environ.get("GROQ_API_KEY")
        if not key:
            return None, None, "no groq.api_key in secrets.json"
        model = conf.get("tts_model") or DEFAULT_GROQ_TTS_MODEL
        return groq_tts(text, key, model, name or conf.get("tts_voice") or DEFAULT_GROQ_TTS_VOICE), "audio/wav", None
    conf = secrets.get("google_tts", {})
    key = conf.get("api_key") or os.environ.get("GOOGLE_TTS_API_KEY")
    if not key:
        return None, None, "no google_tts.api_key in secrets.json"
    return google_tts(text, key, conf.get("voice") or DEFAULT_GOOGLE_VOICE), "audio/mpeg", None


STARTED = time.time()   # /health reports it, so a run can tell this helper is running old code


STOCK_DIR = os.path.join(ROOT, "content", ".cache", "stock")


STOCK_JUDGE_SYSTEM = """You pick stock footage for one slide of a short news video. You get what the
slide should show, the line the narrator says over it, and numbered stock clips described by their
titles. Pick the clip that LITERALLY shows the slide's subject, so a viewer sees what the narrator is
talking about (e.g. for a mall fire: a building on fire, a fire truck, firefighters with hoses).
Refuse (pick -1) when every clip is only loosely related: incense smoke or a campfire for a burning
building, a festival bonfire, a car wash for a fire hose, a person posing, anything recognisably
foreign (a US/European police car, an American flag, snow) for an African story, anything happy or
playful for a tragedy, and anything that names or shows ANOTHER country than the story's (a Russian or
US passport, a foreign flag, uniform, police car, banknote or street sign). -1 is always better than a
misleading clip. Photos are judged the same way, from their captions. Reply as JSON."""
STOCK_JUDGE_SCHEMA = {"type": "object", "additionalProperties": False,
                      "properties": {"pick": {"type": "integer"}, "why": {"type": "string"}},
                      "required": ["pick", "why"]}


def judge_stock(query, line, candidates, what="Clips"):
    """Index of the candidate clip (or photo: what="Photos", described by "desc") that literally shows
    `query` (over `line`), or -1 for none."""
    if not candidates:
        return -1
    listing = "\n".join(f"{i}. {c.get('desc') or c['slug'].rsplit('-', 1)[0].replace('-', ' ')}"
                        for i, c in enumerate(candidates))
    user = f"Slide should show: {query}\nNarrator's line: {line or '(not given)'}\n\n{what}:\n{listing}"
    try:
        data = claude_json(STOCK_JUDGE_SYSTEM, user, STOCK_JUDGE_SCHEMA, max_tokens=300, effort="low", timeout=30)
    except ClaudeUnavailable:
        try:
            data = groq_json(STOCK_JUDGE_SYSTEM, user, STOCK_JUDGE_SCHEMA, max_tokens=300, patience=60)
        except GroqUnavailable:
            return None   # no model answered: not a verdict, so nothing is remembered
    pick = data.get("pick", -1)
    print(f"stock judge {query!r}: {pick} ({data.get('why', '')[:120]})", file=sys.stderr)
    return pick if isinstance(pick, int) and 0 <= pick < len(candidates) else -1



STOCK_LOOK_SYSTEM = """You check one stock picture for one slide of a short news video before it is used.
You get the story's headline, what the slide should show, the narrator's line, and the picture (a photo,
or two frames of a video clip). Say ok only when the picture LITERALLY shows the slide's subject and
nothing in it misleads. The subject is what counts: never refuse for things viewers don't care about,
such as the time of day, the weather, how many there are, the camera angle, a ship's flag or name, or
scenery that might be elsewhere (a port, a road, the sea) - except snow in an African story, which is
always wrong. Refuse anything from another country than the story's: banknotes or coins of
another currency (US dollars for a Ghana cedi story), a foreign flag, uniform, police car, number plate,
street sign or writing. Refuse a picture whose main subject is an identifiable stranger (a clear face in
focus): viewers take them for the people in the story, and the editor rejects stock photos of random
members of the public. People far away, from behind, blurred, in a crowd, or only hands at work are fine.
Also refuse logos, watermarks or text overlays, anything happy or playful for a tragedy, and anything
gory. A wrong picture is worse than none. Reply as JSON."""
STOCK_LOOK_SCHEMA = {"type": "object", "additionalProperties": False,
                     "properties": {"ok": {"type": "boolean"}, "why": {"type": "string"}},
                     "required": ["ok", "why"]}


NAMED_LOOK_SYSTEM = """You check one picture for one slide of a short news video before it is used. It
comes from a free library (Wikimedia Commons, Wikipedia, Openverse) for a NAMED subject: a person, place,
building or organisation in the story. You get the story's headline, the subject searched for, the
narrator's line, and the picture (a photo, or a video's poster frame). Say ok when it shows that subject
and suits what the line says. Refuse when it shows something else (another person, place or building, an
aerial view where the line needs the building), a map, chart, emblem, logo, document scan, screenshot or
text graphic, an old painting or drawing for a current event, or something that contradicts the line
(destruction or war damage for a line about a truce, a celebration for a tragedy). A wrong picture is
worse than none. Reply as JSON."""


# The card's one main photo, when the outlet that reported the story has one too (owner, Dec 26: the outlets'
# photos help "when we have none"). Tried on 22 real Ghana stories: ours showed the story in 6, and was a skyline,
# an office, a logo or another country's office in the others.
MAIN_LOOK_SYSTEM = """You choose the one main photo of a news card for GreaterNews, a Ghanaian news page. You get the
headline, the line under it, the subject searched for, and a photo from a free library with the library's
own title for it. The outlet that reported the story has a photo of it too, and that one is used whenever
ours is only a stand-in. Say ok when ours shows what the headline is about: a clear photo of the person it
names, quotes or is about (take who it is from the library's title, never from the face), the team, the
event, the thing, or the very place where it happens. Refuse a stand-in: a view of a city, an office building
or headquarters standing for an organisation or its decision, a logo, emblem, flag, map, chart or drawing,
a place or person that the title says is another one (the same body's office in another country), or a
photo too poor to recognise anything in. Reply as JSON."""
# The same photo when no outlet's is waiting (Dec 26): what the editor sent back in December, after the whole video
# was made, is refused before: a yawning lion on an Ebola story, rickshaws for e-bikes, a laughing face on a deadly blast.
CARD_LOOK_SYSTEM = """You check the one main photo of a news card for GreaterNews, a Ghanaian news page, before it is
used. It comes from a free library. You get the headline, the line under it, the subject searched for, and the
photo with the library's own title for it. Take who or what it shows from the title, never from a face. Say ok
when it suits the story: the person, team, event, thing or place it is about, or a building, town or scene that
belongs to it (the ministry, the stadium, the capital). Refuse it when viewers would be misled or puzzled: one
person alone who is not the one the headline is about (viewers take them for that person), an unknown member of
the public up close, a place, team or office that the title says is another one, animals or scenery that have
nothing to do with the story, an old photo, painting or drawing for a current event, a laughing face or a
celebration on a story of death or disaster, a victim or a private individual in a crime story, or a picture too
poor to recognise anything in. When unsure, say ok. Reply as JSON."""


def stock_looks_right(images, query, line, story="", named=False, title=None, strict=True):
    """Look at a chosen stock picture before it goes on a slide (JPEG bytes: one photo, or two frames of
    a clip). The captions the judge reads don't say which country's banknotes a photo shows: a US-dollar
    photo was picked for a cedi bail (Dec 24). (ok, why); ok when no vision model answers (the editor
    still looks at the finished video). `title` (the library's name for the picture) asks about a card's main
    photo: strictly when an outlet's own photo is waiting."""
    import base64
    ask = (f"Story: {story or '(not given)'}\nSlide should show: {query}\nNarrator's line: {line or '(not given)'}"
           if title is None else
           f"Headline: {story or '(not given)'}\nLine under it: {line or '(none)'}\nSubject searched for: {query}\n"
           f"Library's title: {title}")
    content = [{"type": "text", "text": ask}]
    for data in images:
        content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                    "data": base64.b64encode(data).decode()}})
    main = MAIN_LOOK_SYSTEM if strict else CARD_LOOK_SYSTEM
    system = main if title is not None else NAMED_LOOK_SYSTEM if named else STOCK_LOOK_SYSTEM
    try:
        data = claude_json(system, content, STOCK_LOOK_SCHEMA, max_tokens=300, effort="low", timeout=60)
    except ClaudeUnavailable:
        try:
            data = groq_json(system, content, STOCK_LOOK_SCHEMA, vision=True, max_tokens=300, patience=90)
        except GroqUnavailable as e:
            print(f"stock look {query!r}: no vision model ({str(e)[:60]}), accepted", file=sys.stderr)
            return True, "not checked"
    ok, why = bool(data.get("ok")), str(data.get("why") or "")[:160]
    print(f"stock look {query!r}: {'ok' if ok else 'REFUSED'} ({why})", file=sys.stderr)
    return ok, why




def _look_sources(url, width=960):
    """What to download for a look at a Commons file: SVGs (flags, maps, emblems - a Donetsk Oblast flag
    passed unchecked on Dec 24 because the image library can't read SVG) as a 960 px PNG rendering, big
    photos as a 960 px thumbnail first (originals run to 10+ MB; Wikimedia serves only standard widths
    such as 500, 960 and 1280 - 800 is refused), then the file itself."""
    plain = url.split("?", 1)[0]
    m = re.match(r"(https://upload\.wikimedia\.org/wikipedia/commons)/([0-9a-f]/[0-9a-f]{2})/([^/]+)$", plain)
    if not m:
        return [url]
    base, path, name = m.groups()
    if name.lower().endswith(".svg"):
        return [f"{base}/thumb/{path}/{name}/{width}px-{name}.png"]
    return [f"{base}/thumb/{path}/{name}/{width}px-{name}", plain]


def _look_image(url):
    """The picture behind `url` for a look, small when the library has a small copy; None when it can't be loaded."""
    from PIL import Image
    if "/stockfile/" in url:   # our own copy of a stock photo
        try:
            img = Image.open(os.path.join(STOCK_DIR, os.path.basename(urllib.parse.urlparse(url).path)))
            img.load()
            return img
        except OSError:
            return None
    contact = (load_secrets_dict().get("wikimedia") or {}).get("contact") or ""
    for src in _look_sources(url):
        # Wikimedia asks for a contact. The owner's address is for them only: Openverse photos come from Flickr too.
        wiki = (urllib.parse.urlparse(src).hostname or "").endswith(".wikimedia.org")
        try:
            r = requests.get(src, timeout=40, headers={"User-Agent": f"GreaterNewsBot/1.0 ({contact})" if wiki else "GreaterNewsBot/1.0"})
            r.raise_for_status()
            img = Image.open(io.BytesIO(r.content))
            img.load()
            return img
        except Exception as e:
            print(f"look: could not load {src[:90]} ({str(e)[:60]})", file=sys.stderr)
    return None


def _library_title(title, url):
    """Wikipedia names the article; the file's own name says more ("WAEC Headquarter, Abuja" for WAEC Ghana)."""
    if "upload.wikimedia.org" not in url:
        return title
    name = urllib.parse.unquote(urllib.parse.urlparse(url).path.rsplit("/", 1)[-1])
    return f"{title} (file name: {re.sub(r'[.][A-Za-z]{3,4}$', '', name).replace('_', ' ')})"


# When a card's own subject gives no clear photo, its other pictures are judged side by side (Dec 26). Taking the first
# acceptable one put the police crest and a black city at night on two covers; a fixed order was no better: it chose a
# car park of taxis for a "declaration of war", and a bridge over the map that showed where the shooting was.
BEST_PHOTO_SYSTEM = """You choose the one main photo of a news card for GreaterNews, a Ghanaian news page. It is also the
cover that people see while they scroll. You get the headline, the line under it, and numbered pictures from free
libraries, each with the library's own title, what was searched for, and sometimes a note. Take who or what a picture
shows from its title, never from a face. Choose the one that tells a scrolling viewer at a glance what this story is
about. What counts, in this order:
1. The story: the person, team, event, thing or place the headline is about. A map that shows where it happens, or the
emblem of the organisation that acts, says more than a view that only comes from the same country (a car park, a bridge,
a street).
2. Nothing misleading: not one person alone who is not the one the headline is about (viewers take them for that
person; an officer or worker in the uniform of the organisation that acts is fine), no other country or team, no
celebration or laughing face on a story of death or disaster, no painting or old photo for a current event.
3. The look: bright, clear, one strong subject. Of two that say the same, take the brighter and simpler one.
Answer with the number of your choice, or 0 when every one of them would mislead or puzzle viewers. Reply as JSON."""
BEST_PHOTO_SCHEMA = {"type": "object", "properties": {"best": {"type": "integer"}, "why": {"type": "string"}},
                     "required": ["best", "why"], "additionalProperties": False}


def best_photo(story, line, pictures):
    """Which of these pictures ({url, title, query, note}) makes the best main photo: its place in the list, -1 when none
    of them does, None without an answer. The choice is kept per story, so that a card that is drawn again keeps its
    photo while that one is still offered (one the supervisor rejected isn't)."""
    import base64
    index_path = os.path.join(STOCK_DIR, "index.json")

    def saved():
        try:
            return json.load(open(index_path, encoding="utf-8"))
        except (OSError, ValueError):
            return {}
    key = hashlib_name(f"{story.strip()}|{line.strip()}")
    urls = [str(p.get("url") or "") for p in pictures]
    kept = (saved().get("_best") or {}).get(key)
    if kept in urls:
        return urls.index(kept)
    content = [{"type": "text", "text": f"Headline: {story or '(not given)'}\nLine under it: {line or '(none)'}"}]
    shown = []
    for place, p in enumerate(pictures):
        img = _look_image(urls[place])
        if img is None:
            continue
        shown.append(place)
        note = f"; note: {p['note']}" if p.get("note") else ""
        content.append({"type": "text", "text": f"Picture {len(shown)}: {_library_title(str(p.get('title') or p.get('query')), urls[place])}"
                                                f" (searched for: {p.get('query')}{note})"})
        content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                    "data": base64.b64encode(_jpeg(img, 512)).decode()}})
    if not shown:
        return None
    try:
        data = claude_json(BEST_PHOTO_SYSTEM, content, BEST_PHOTO_SCHEMA, max_tokens=400, effort="low", timeout=90)
    except ClaudeUnavailable:
        try:
            data = groq_json(BEST_PHOTO_SYSTEM, content, BEST_PHOTO_SCHEMA, vision=True, max_tokens=400, patience=90)
        except GroqUnavailable as e:
            print(f"best photo: no vision model ({str(e)[:60]})", file=sys.stderr)
            return None
    n = data.get("best")
    place = shown[n - 1] if isinstance(n, int) and 1 <= n <= len(shown) else -1
    print(f"best photo for {story[:60]!r}: {pictures[place].get('query') if place >= 0 else 'none'} of {len(shown)} "
          f"({str(data.get('why') or '')[:200]})", file=sys.stderr)
    if place >= 0:
        index = saved()
        index.setdefault("_best", {})[key] = urls[place]
        json.dump(index, open(index_path, "w", encoding="utf-8"), indent=1)
    return place


def look_named(url, query, line, story="", title=None, strict=True):
    """Look at a named subject's photo (or a clip's poster frame) from Commons / Wikipedia / Openverse
    before it goes on a slide: the right subject can still be the wrong picture for the line (a Kyiv
    destruction clip on a slide about a holiday truce, Dec 24 test). Cached per picture and slide.
    `title` (what the library calls it): asked about as a card's main photo; `strict` when it would take the
    place of the outlet's own, where only a real yes counts."""
    main = title is not None
    strict = strict and main
    index_path = os.path.join(STOCK_DIR, "index.json")
    try:
        index = json.load(open(index_path, encoding="utf-8"))
    except (OSError, ValueError):
        index = {}
    key = hashlib_name(f"{'main' if strict else 'card'}|{url}|{story.strip()}|{line.strip()}" if main else f"{url}|{line.strip()}")
    known = (index.get("_looks") or {}).get(key)
    if known is not None:
        return bool(known)
    img = _look_image(url)
    if img is None:
        print(f"look: {url[:80]} {'not used' if strict else 'accepted'} unchecked", file=sys.stderr)
        return not strict
    if main:
        title = _library_title(title, url)
    ok, why = stock_looks_right([_jpeg(img)], query, line, story, named=True, title=title, strict=strict)
    if why == "not checked":
        return not strict
    try:
        index = json.load(open(index_path, encoding="utf-8"))
    except (OSError, ValueError):
        index = {}
    index.setdefault("_looks", {})[key] = ok
    json.dump(index, open(index_path, "w", encoding="utf-8"), indent=1)
    return ok

def _jpeg(img, width=768):
    """A small JPEG of a PIL image, for the look check."""
    img = img.convert("RGB")
    if img.width > width:
        img = img.resize((width, round(img.height * width / img.width)))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=80)
    return buf.getvalue()


def _clip_frames(path):
    """Two frames of a clip (at 2 s and 9 s, or its middle), as JPEG bytes, for the look check."""
    import subprocess
    out = []
    for at in ("2", "9"):
        try:
            data = subprocess.run(["ffmpeg", "-loglevel", "error", "-ss", at, "-i", path, "-frames:v", "1",
                                   "-vf", "scale=512:-2", "-f", "image2", "-c:v", "mjpeg", "-"],
                                  capture_output=True, timeout=60).stdout
        except (OSError, subprocess.SubprocessError):
            data = b""
        if len(data) > 2000:
            out.append(data)
    return out

def _pexels_id(slug):
    tail = slug.rsplit("-", 1)[-1]
    return tail if tail.isdigit() else hashlib_name(slug)


def hashlib_name(text):
    import hashlib
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]


# Footage the owner filmed or has permission to use (owner, Dec 24: real videos of the news "must
# have if available"). Drop a clip into footage/ with a name that says what it shows, e.g.
# korle-bu-hospital-gate.mp4 or accra-floods-kaneshie.mp4; it is used ahead of any photo or stock clip
# on a slide whose photo subject or line shares two words of that name (one, if the name has one).
FOOTAGE_DIR = os.path.join(ROOT, "footage")
OWN_VIDEO_EXT = (".mp4", ".mov", ".m4v", ".webm", ".mkv", ".3gp")
OWN_SKIP_WORDS = {
    "the", "and", "for", "with", "from", "into", "over", "this", "that", "its", "our", "new", "news",
    "video", "clip", "footage", "copy", "final", "edit", "img", "vid", "mov", "mp4", "ghana", "ghanaian",
    "of", "in", "on", "at", "to", "by", "an", "as", "is", "it", "be", "are", "was", "has", "have",
}


def _own_words(text):
    return {w for w in re.findall(r"[a-z0-9]+", (text or "").lower())
            if len(w) >= 2 and w not in OWN_SKIP_WORDS and not w.isdigit()}


def _seekable_copy(src, dst, seconds=16):
    """The video exporter seeks a clip 15 times a second, so clips are re-encoded once: silent,
    900 px wide, 15 fps, every frame a keyframe, at most `seconds` long. True when dst is ready."""
    import subprocess
    tmp = dst + ".part.mp4"
    try:
        import deep_dive_build   # your own footage is never refused for being dark, only brightened
        lift = deep_dive_build.lift_filter(deep_dive_build.clip_luma(src, seconds))
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", src, "-t", str(seconds), "-an",
                        "-vf", "scale=900:-2,fps=15" + lift, "-c:v", "libx264", "-preset", "veryfast",
                        "-crf", "24", "-g", "1", "-pix_fmt", "yuv420p", "-movflags", "+faststart", tmp],
                       check=True, timeout=240)
        if os.path.getsize(tmp) < 50_000:
            return False
        os.replace(tmp, dst)
        return True
    except (OSError, subprocess.SubprocessError) as e:
        print(f"footage copy failed for {os.path.basename(src)}: {e}", file=sys.stderr)
        return False
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def own_clip(query, line="", exclude=()):
    """The best-named clip in footage/ for this slide, or None. Returns (served file name, id)."""
    if not os.path.isdir(FOOTAGE_DIR):
        return None
    want = _own_words(query) | _own_words(line)
    best = None
    for name in os.listdir(FOOTAGE_DIR):
        path = os.path.join(FOOTAGE_DIR, name)
        stem, ext = os.path.splitext(name)
        if ext.lower() not in OWN_VIDEO_EXT or not os.path.isfile(path):
            continue
        info = os.stat(path)
        clip_id = "own-" + hashlib_name(f"{name}|{info.st_size}|{int(info.st_mtime)}")[:12]
        if clip_id in exclude:
            continue
        have = _own_words(stem)
        score = len(have & want)
        if not have or score < min(2, len(have)):
            continue
        key = (score, info.st_mtime)
        if best is None or key > best[0]:
            best = (key, path, clip_id)
    if not best:
        return None
    _, path, clip_id = best
    os.makedirs(STOCK_DIR, exist_ok=True)
    served = f"{clip_id}-s15.mp4"
    out = os.path.join(STOCK_DIR, served)
    if not (os.path.exists(out) and os.path.getsize(out) > 50_000) and not _seekable_copy(path, out):
        return None
    return served, clip_id


def stock_clip(query, line="", exclude=(), story=""):
    """A Pexels stock-video clip for a generic b-roll subject ("fire engine spraying water"), downloaded
    once into content/.cache/stock and served from this helper (the Pexels key stays on this PC).
    A model judges Pexels' clip descriptions against the slide and refuses loose matches. `exclude`:
    Pexels ids this video already uses (no clip twice in one video). Returns (file name, id) or None."""
    import subprocess
    os.makedirs(STOCK_DIR, exist_ok=True)
    index_path = os.path.join(STOCK_DIR, "index.json")
    try:
        index = json.load(open(index_path, encoding="utf-8"))
    except (OSError, ValueError):
        index = {}
    key = hashlib_name(f"{query.lower().strip()}|{line.strip()}")
    known = index.get(key)
    refused = index.setdefault("_refused", {})   # clip ids a look found wrong, per slide (query + line)
    if known and known not in exclude and os.path.exists(os.path.join(STOCK_DIR, f"px{known}-s15.mp4")):
        looked = set(index.get("_looked") or [])
        if known in looked:
            return f"px{known}-s15.mp4", known
        ok, _why = stock_looks_right(_clip_frames(os.path.join(STOCK_DIR, f"px{known}-s15.mp4")), query, line, story)
        if ok:
            index["_looked"] = sorted(looked | {known})
            json.dump(index, open(index_path, "w", encoding="utf-8"), indent=1)
            return f"px{known}-s15.mp4", known
        refused[key] = sorted(set(refused.get(key, [])) | {known})
        index.pop(key, None)
        json.dump(index, open(index_path, "w", encoding="utf-8"), indent=1)
    nothing = index.setdefault("_none", {})   # slides (query + line) where no clip fitted: a re-render says the same
    if nothing.get(key):
        return None
    import deep_dive_build   # its pexels_candidates() lists Pexels' clips with their descriptions
    dark = set(index.get("_dark") or [])   # clips found too murky to use (deep_dive_build.DARK_REFUSE)
    skip = set(exclude) | dark | set(refused.get(key, []))
    candidates = [c for c in deep_dive_build.pexels_candidates(query) if _pexels_id(c["slug"]) not in skip]
    for _attempt in range(4):
        pick = judge_stock(query, line, candidates)
        if pick is None:
            return None
        if pick < 0:
            nothing[key] = True
            json.dump(index, open(index_path, "w", encoding="utf-8"), indent=1)
            return None
        clip_id = _pexels_id(candidates[pick]["slug"])
        name = f"px{clip_id}-s15.mp4"
        path = os.path.join(STOCK_DIR, name)
        if not (os.path.exists(path) and os.path.getsize(path) > 50_000):
            raw, tmp = path + ".raw", path + ".part.mp4"
            try:
                with open(raw, "wb") as f:
                    f.write(requests.get(candidates[pick]["link"], timeout=180).content)
                if os.path.getsize(raw) < 50_000:
                    return None
                luma = deep_dive_build.clip_luma(raw)
                if luma is not None and luma < deep_dive_build.DARK_REFUSE:
                    print(f"  stock clip {clip_id} too dark ({luma:.0f}/255), asking for another", file=sys.stderr)
                    dark.add(clip_id)
                    index["_dark"] = sorted(dark)
                    json.dump(index, open(index_path, "w", encoding="utf-8"), indent=1)
                    candidates.pop(pick)
                    continue
                # The video exporter seeks the clip 15 times a second. Pexels files are high-bitrate with
                # keyframes seconds apart, so each seek decoded a long run of frames (a 3-clip video took
                # over 5 minutes). This copy is 16 s, silent, 900 px wide, 15 fps, every frame a keyframe;
                # a dim clip also has its midtones lifted.
                subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", raw, "-t", "16", "-an",
                                "-vf", "scale=900:-2,fps=15" + deep_dive_build.lift_filter(luma), "-c:v", "libx264",
                                "-preset", "veryfast", "-crf", "24", "-g", "1", "-pix_fmt", "yuv420p",
                                "-movflags", "+faststart", tmp],
                               check=True, timeout=180)
                if os.path.getsize(tmp) < 50_000:
                    return None
                os.replace(tmp, path)
            except (OSError, ValueError, requests.RequestException, subprocess.SubprocessError) as e:
                print(f"stock clip failed for {query!r}: {e}", file=sys.stderr)
                return None
            finally:
                for f in (raw, tmp):
                    if os.path.exists(f):
                        os.remove(f)
        ok, _why = stock_looks_right(_clip_frames(path), query, line, story)
        if not ok:
            refused[key] = sorted(set(refused.get(key, [])) | {clip_id})
            json.dump(index, open(index_path, "w", encoding="utf-8"), indent=1)
            candidates.pop(pick)
            continue
        index[key] = clip_id
        index["_looked"] = sorted(set(index.get("_looked") or []) | {clip_id})
        json.dump(index, open(index_path, "w", encoding="utf-8"), indent=1)
        return name, clip_id
    nothing[key] = True   # every pick was refused on a look
    json.dump(index, open(index_path, "w", encoding="utf-8"), indent=1)
    return None


def pexels_photo_candidates(query, per_page=20):
    """Pexels photos for a generic subject, in Pexels' rank order: [{"id", "desc", "link"}], where desc is
    the photo's caption and link a ~1900 px landscape file. American-football photos are refused unless
    asked for (same rule as the clips)."""
    import deep_dive_build
    r = requests.get("https://api.pexels.com/v1/search", headers={"Authorization": load_secrets_dict()["pexels"]["api_key"]},
                     params={"query": deep_dive_build._broll_search_query(query), "per_page": per_page,
                             "orientation": "landscape"}, timeout=30)
    refuse = deep_dive_build._NOT_OUR_FOOTBALL - set(re.findall(r"[a-z]+", query.lower()))
    out = []
    for p in r.json().get("photos", []):
        desc = re.sub(r"\s+", " ", str(p.get("alt") or "")).strip()
        link = (p.get("src") or {}).get("large2x") or (p.get("src") or {}).get("large")
        if not desc or not link or refuse & set(re.findall(r"[a-z]+", desc.lower())):
            continue
        out.append({"id": str(p.get("id")), "desc": desc[:160], "link": link})
    return out


def stock_photo(query, line="", exclude=(), story=""):
    """A Pexels stock PHOTO for a generic subject, for a slide where no clip or licensed photo fits (owner,
    Dec 24: "every card should at least have a good corresponding image or footage"). Judged from the
    photos' captions like the clips, downloaded once into content/.cache/stock as pxp<ID>.jpg (at most
    1600 px wide, murky photos refused) and served by this helper. `exclude`: Pexels photo ids already on
    screen or rejected. Returns (file name, id) or None."""
    from PIL import Image, ImageStat
    os.makedirs(STOCK_DIR, exist_ok=True)
    index_path = os.path.join(STOCK_DIR, "index.json")
    try:
        index = json.load(open(index_path, encoding="utf-8"))
    except (OSError, ValueError):
        index = {}
    key = "photo|" + hashlib_name(f"{query.lower().strip()}|{line.strip()}")
    known = index.get(key)
    if known and known not in exclude and os.path.exists(os.path.join(STOCK_DIR, f"pxp{known}.jpg")):
        return f"pxp{known}.jpg", known   # only ever cached after its look passed
    refused = index.setdefault("_refused", {})
    nothing = index.setdefault("_none", {})
    if nothing.get(key):
        return None
    dark = set(index.get("_dark_photos") or [])
    skip = set(exclude) | dark | set(refused.get(key, []))
    candidates = [c for c in pexels_photo_candidates(query) if c["id"] not in skip]
    for _attempt in range(4):
        pick = judge_stock(query, line, candidates, what="Photos")
        if pick is None:
            return None
        if pick < 0:
            nothing[key] = True
            json.dump(index, open(index_path, "w", encoding="utf-8"), indent=1)
            return None
        chosen = candidates[pick]
        name = f"pxp{chosen['id']}.jpg"
        path = os.path.join(STOCK_DIR, name)
        if not (os.path.exists(path) and os.path.getsize(path) > 20_000):
            try:
                img = Image.open(io.BytesIO(requests.get(chosen["link"], timeout=60).content)).convert("RGB")
                luma = ImageStat.Stat(img.convert("L")).mean[0]
                if luma < 42:   # deep_dive_build.DARK_REFUSE: murky on a phone
                    print(f"  stock photo {chosen['id']} too dark ({luma:.0f}/255), asking for another", file=sys.stderr)
                    dark.add(chosen["id"])
                    index["_dark_photos"] = sorted(dark)
                    json.dump(index, open(index_path, "w", encoding="utf-8"), indent=1)
                    candidates.pop(pick)
                    continue
                ok, _why = stock_looks_right([_jpeg(img)], query, line, story)
                if not ok:
                    refused[key] = sorted(set(refused.get(key, [])) | {chosen["id"]})
                    json.dump(index, open(index_path, "w", encoding="utf-8"), indent=1)
                    candidates.pop(pick)
                    continue
                if img.width > 1600:
                    img = img.resize((1600, round(img.height * 1600 / img.width)), Image.LANCZOS)
                img.save(path + ".part", "JPEG", quality=86)
                os.replace(path + ".part", path)
            except (OSError, ValueError, requests.RequestException) as e:
                print(f"stock photo failed for {query!r}: {e}", file=sys.stderr)
                return None
        else:
            ok, _why = stock_looks_right([_jpeg(Image.open(path))], query, line, story)
            if not ok:
                refused[key] = sorted(set(refused.get(key, [])) | {chosen["id"]})
                json.dump(index, open(index_path, "w", encoding="utf-8"), indent=1)
                candidates.pop(pick)
                continue
        index[key] = chosen["id"]
        json.dump(index, open(index_path, "w", encoding="utf-8"), indent=1)
        return name, chosen["id"]
    nothing[key] = True
    json.dump(index, open(index_path, "w", encoding="utf-8"), indent=1)
    return None


SLIDE_PICS_SYSTEM = """You choose the picture for ONE slide of a short news video (GreaterNews: Ghana,
Africa and the world). You get the story's headline, the slide's caption and narrator line, and the
subjects already tried, rejected (with the editor's reason when given) or shown on the video's other
slides: pick something visibly DIFFERENT from all of them, so the slides don't repeat one idea. Give:
- photo: up to 2 subjects for a FREE-LICENCE photo search (Wikimedia Commons, Wikipedia, Openverse): a
  specific named person, building, institution, place or landmark in THIS story, made unambiguous
  ('High Court of Ghana Accra', 'Ghana Cocoa Board headquarters Accra', 'Volodymyr Zelensky'). Never
  victims, relatives or private individuals, and never a militant, armed or criminal group itself (its
  pictures show fighters, flags or emblems): name the authority, institution or place instead
  ('Khyber Pakhtunkhwa Police', 'Peshawar'). [] when nothing named fits.
- broll: 3 generic subjects for STOCK video and photo libraries (2-4 plain English words, main subject
  first) that literally show what the line is about: 'judge gavel courtroom', 'cocoa beans drying',
  'road construction asphalt', 'hospital corridor', 'oil tanker sea'. Nothing a viewer would take for
  the story's own people or place, no identifiable faces or single person as the subject ('market stalls
  with produce', not 'market stall vendor'), and no subject that carries a nationality
  (banknotes, coins, flags, passports, uniforms, police cars, number plates, street signs) unless it is
  the story's own country and named ('Ghana cedi banknotes'). For deaths, violence or disasters only calm,
  neutral subjects (candles, flowers, a hospital exterior, an empty road), never the event itself.
Name a person ONLY exactly as the story or its list of named subjects names them: never add, guess or
expand a first name (a wrong name finds a photo of the wrong person). Never repeat a subject already
tried. Also give best: all your subjects in ONE list, best fit for this line FIRST, each with kind
"photo" or "broll" - a named photo comes first only when the line is about that person or place itself
(for "a US-led mission is monitoring the truce", monitoring screens fit better than the Kremlin). Reply
as JSON."""
SLIDE_PICS_SCHEMA = {"type": "object", "additionalProperties": False,
                     "properties": {"photo": {"type": "array", "items": {"type": "string"}},
                                    "broll": {"type": "array", "items": {"type": "string"}},
                                    "best": {"type": "array", "items": {
                                        "type": "object", "additionalProperties": False,
                                        "properties": {"kind": {"type": "string", "enum": ["photo", "broll"]},
                                                       "subject": {"type": "string"}},
                                        "required": ["kind", "subject"]}}},
                     "required": ["photo", "broll", "best"]}


def suggest_slide_pictures(story, line, avoid=(), why="", names=()):
    """Fresh picture subjects for one video slide: {"photo": [named subjects], "broll": [generic subjects]}.
    Used by the renderer for a slide nothing else filled, and by the supervisor for a slide whose picture
    the editor rejected (`why`). Claude first, then Groq; cached per slide so a re-render asks once."""
    avoid = [a.strip() for a in avoid if a and a.strip()]
    index_path = os.path.join(STOCK_DIR, "index.json")
    try:
        index = json.load(open(index_path, encoding="utf-8"))
    except (OSError, ValueError):
        index = {}
    names = [n.strip() for n in names if n and n.strip()]
    key = hashlib_name(f"{story}|{line}|{'|'.join(sorted(a.lower() for a in avoid))}|{why}|{'|'.join(names)}")
    cached = (index.get("_subjects") or {}).get(key)
    if cached:
        return cached
    user = (f"Story: {story or '(not given)'}\nSlide: {line or '(not given)'}\n"
            f"Named subjects in this story: {'; '.join(names) or '(only those in the story)'}\n"
            f"Already tried, rejected or on other slides: {'; '.join(avoid) or 'nothing yet'}"
            + (f"\nEditor's reason: {why}" if why else ""))
    try:
        data = claude_json(SLIDE_PICS_SYSTEM, user, SLIDE_PICS_SCHEMA, max_tokens=600, effort="low", timeout=60)
    except ClaudeUnavailable:
        try:
            data = groq_json(SLIDE_PICS_SYSTEM, user, SLIDE_PICS_SCHEMA, max_tokens=600, patience=90)
        except GroqUnavailable:
            return {"photo": [], "broll": []}
    seen = {a.lower() for a in avoid}
    out = {}
    for k, limit in (("photo", 2), ("broll", 3)):
        picks = []
        for x in data.get(k) or []:
            x = re.sub(r"\s+", " ", str(x)).strip()[:80]
            if x and x.lower() not in seen:
                seen.add(x.lower())
                picks.append(x)
        out[k] = picks[:limit]
    # The ranked list, kept to the subjects above (in the model's order of fit), then any it left out.
    allowed = {("photo", x.lower()) for x in out["photo"]} | {("broll", x.lower()) for x in out["broll"]}
    best, placed = [], set()
    for b in data.get("best") or []:
        if not isinstance(b, dict):
            continue
        k, x = b.get("kind"), re.sub(r"\s+", " ", str(b.get("subject") or "")).strip()[:80]
        if (k, x.lower()) in allowed and (k, x.lower()) not in placed:
            placed.add((k, x.lower()))
            best.append({"kind": k, "subject": x})
    for k in ("photo", "broll"):
        best += [{"kind": k, "subject": x} for x in out[k] if (k, x.lower()) not in placed]
    out["best"] = best
    print(f"slide subjects for {line[:50]!r}: {out}", file=sys.stderr)
    try:
        index = json.load(open(index_path, encoding="utf-8"))
    except (OSError, ValueError):
        index = {}
    index.setdefault("_subjects", {})[key] = out
    os.makedirs(STOCK_DIR, exist_ok=True)
    json.dump(index, open(index_path, "w", encoding="utf-8"), indent=1)
    return out

def voice_word_starts(audio, content_type, text):
    """When each word of `text` starts in the voiced audio (seconds), via speech-to-text, so the
    video's captions and slides follow the real voice. None when it can't be worked out."""
    conf = load_secrets_dict().get("groq", {})
    keys = [k for k in [conf.get("api_key")] + list(conf.get("api_keys") or []) if k]
    if not keys:
        return None
    mp3 = "mpeg" in (content_type or "")
    try:
        return word_starts(audio, text, list(dict.fromkeys(keys)), "voice.mp3" if mp3 else "voice.wav",
                           "audio/mpeg" if mp3 else "audio/wav")
    except Exception as error:
        print(f"  word times failed: {str(error)[:80]}", flush=True)
        return None


def claude_beats(api_key, headline, subline, details, source):
    data = claude_json(BEATS_SYSTEM_PROMPT, beats_user_message(headline, subline, details, source),
                       BEATS_JSON_SCHEMA, max_tokens=6000, effort="low", timeout=40)
    return clean_scenes(data.get("scenes", []))


def groq_beats(headline, subline, details, source):
    """Same prompt and shape as claude_beats, on Groq (groq_client picks a model the account can use now;
    the old fixed default, llama-3.3-70b-versatile, was retired and silently broke this fallback)."""
    data = groq_json(BEATS_SYSTEM_PROMPT, beats_user_message(headline, subline, details, source),
                     BEATS_JSON_SCHEMA, max_tokens=2500, temperature=0.4, patience=120)
    return clean_scenes(data.get("scenes", []))


# Draft the beats: Claude first (best writing), Groq as backup. Returns (scenes, error).
def draft_beats(headline, subline, details, source):
    api_key = load_api_key()
    if api_key:
        try:
            scenes = claude_beats(api_key, headline, subline, details, source)
            if scenes:
                return scenes, None
        except Exception as error:
            print(f"  beats: claude failed ({str(error)[:80]}); trying groq")
    try:
        return groq_beats(headline, subline, details, source), None
    except Exception as error:
        return None, str(error)[:200]


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(self, code, content_type, body, extra=None):
        self.send_response(code)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Expose-Headers", "X-Word-Times")
        for name, value in (extra or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        # Chromium asks before a public site (the live studio) may call this PC's helper.
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.end_headers()

    def _origin_allowed(self):
        """Costly endpoints (they spend the Claude credit) only answer the GreaterNews studio — the live
        site or a local copy — so no other website open in the browser can use this PC's helper."""
        origin = (self.headers.get("Origin") or "").rstrip("/")
        return (not origin or origin in ALLOWED_ORIGINS
                or re.match(r"^http://(localhost|127\.0\.0\.1)(:\d+)?$", origin) is not None)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path not in ("/draft", "/faces", "/bestphoto"):
            self._send(404, {"error": "not found"})
            return
        if not self._origin_allowed():
            self._send(403, {"error": "origin not allowed"})
            return
        length = int(self.headers.get("Content-Length", "0") or 0)
        if parsed.path == "/faces":   # where the faces are in this picture, so the page doesn't cut through one
            try:
                self._send(200, {"faces": find_faces(self.rfile.read(min(length, 5_000_000)))})
            except Exception as error:
                print(f"  faces failed: {str(error)[:120]}", flush=True)
                self._send(200, {"faces": []})
            return
        if parsed.path == "/bestphoto":   # which of these pictures is the card's main photo
            try:
                ask = json.loads(self.rfile.read(min(length, 60000)).decode("utf-8"))
                pictures = [p for p in ask.get("pictures") or [] if str(p.get("url") or "").startswith("http")][:5]
                best = best_photo(str(ask.get("story") or "")[:200], str(ask.get("line") or "")[:400], pictures)
            except Exception as error:
                print(f"  best photo failed: {str(error)[:120]}", flush=True)
                best = None
            self._send(200, {"best": best})
            return
        brief = self.rfile.read(min(length, 60000)).decode("utf-8", "replace").strip()
        if not brief:
            self._send(400, {"error": "missing brief"})
            return
        try:
            # The brief (outputs.ts buildClaudeBrief) tells Claude to verify with 2+ sources and end with
            # the ===FIELDS=== block the studio imports — the same text a manual paste would give.
            text, usage = claude_research(
                "You are the GreaterNews content engine. Use web search to verify before writing; never "
                "invent facts, quotes, numbers or URLs.", brief, max_tokens=16000, effort="medium", timeout=420)
            print(f"  draft: {len(text)} chars ({usage})", flush=True)
            self._send(200, {"text": text, "engine": f"Claude {MODEL}", "usage": usage})
        except ClaudeUnavailable as error:
            print(f"  draft: claude failed ({error}); trying groq", flush=True)
            try:   # the same brief, on Groq's web-searching model (its free tier fits ~8k tokens a request)
                text, model = groq_research(
                    "You are the GreaterNews content engine. Use web search to verify before writing; never "
                    "invent facts, quotes, numbers or URLs.\n\n" + brief[:10000], max_tokens=4500, patience=300)
                print(f"  draft (groq {model}): {len(text)} chars", flush=True)
                self._send(200, {"text": text, "engine": f"Groq {model} (Claude unavailable)", "usage": ""})
            except GroqUnavailable as groq_error:
                print(f"  draft failed on groq too: {groq_error}", flush=True)
                self._send(502, {"error": f"Claude: {str(error)[:150]} | Groq: {str(groq_error)[:150]}"})

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)

        if parsed.path == "/health":  # the studio checks this to offer one-click "Draft with Claude"
            self._send(200, {"ok": True, "claude": bool(load_api_key()), "model": MODEL,
                             "pid": os.getpid(), "started": STARTED})
            return

        if parsed.path == "/tts":
            params = urllib.parse.parse_qs(parsed.query)
            text = (params.get("text", [""])[0]).strip()
            voice = (params.get("voice", ["google"])[0]).strip()
            name = (params.get("name", [""])[0]).strip()
            if not text:
                self._send(400, {"error": "missing text"})
                return
            try:
                audio, content_type, error = synthesize(text[:2000], voice, name)
                if error:
                    self._send(503, {"error": error})
                    return
                extra = {}
                if (params.get("times", ["0"])[0]) == "1":   # captions that follow the voice
                    starts = voice_word_starts(audio, content_type, text[:2000])
                    if starts:
                        extra["X-Word-Times"] = json.dumps([round(t * 1000) for t in starts], separators=(",", ":"))
                print(f"  voiceover ({voice}): {len(audio) // 1024} KB for '{text[:50]}...'"
                      f"{' + word times' if extra else ''}")
                self._send_bytes(200, content_type, audio, extra)
            except Exception as error:
                print(f"  tts failed ({voice}): {error}")
                self._send(500, {"error": str(error)[:200]})
            return

        if parsed.path == "/stockclip":   # b-roll for a video slide with no fitting photo
            params = urllib.parse.parse_qs(parsed.query)
            query = (params.get("q", [""])[0]).strip()[:80]
            line = (params.get("line", [""])[0]).strip()[:400]
            exclude = {x for x in (params.get("exclude", [""])[0]).split(",") if x}
            if not query:
                self._send(400, {"error": "missing q"})
                return
            try:
                story = (params.get("story", [""])[0]).strip()[:200]
                found = stock_clip(query, line, exclude, story)
            except Exception as error:
                print(f"  stock clip failed for '{query}': {str(error)[:80]}", flush=True)
                found = None
            if not found:
                self._send(404, {"error": "no matching footage"})
                return
            name, clip_id = found
            print(f"  stock clip for '{query}': {name}", flush=True)
            self._send(200, {"url": f"http://127.0.0.1:{PORT}/stockfile/{name}", "id": clip_id,
                             "label": "Pexels stock"})   # not shown on the video; Pexels needs no credit
            return

        if parsed.path == "/stockphoto":   # a generic stock photo for a slide nothing else fits
            params = urllib.parse.parse_qs(parsed.query)
            query = (params.get("q", [""])[0]).strip()[:80]
            line = (params.get("line", [""])[0]).strip()[:400]
            exclude = {x for x in (params.get("exclude", [""])[0]).split(",") if x}
            if not query:
                self._send(400, {"error": "missing q"})
                return
            try:
                story = (params.get("story", [""])[0]).strip()[:200]
                found = stock_photo(query, line, exclude, story)
            except Exception as error:
                print(f"  stock photo failed for '{query}': {str(error)[:80]}", flush=True)
                found = None
            if not found:
                self._send(404, {"error": "no matching photo"})
                return
            name, photo_id = found
            print(f"  stock photo for '{query}': {name}", flush=True)
            self._send(200, {"url": f"http://127.0.0.1:{PORT}/stockfile/{name}", "id": photo_id,
                             "label": "Pexels"})   # Pexels needs no credit
            return

        if parsed.path == "/slidesubjects":   # new picture subjects for a slide nothing else filled
            params = urllib.parse.parse_qs(parsed.query)
            story = (params.get("story", [""])[0]).strip()[:200]
            line = (params.get("line", [""])[0]).strip()[:400]
            avoid = [x for x in (params.get("avoid", [""])[0]).split("|") if x.strip()][:12]
            names = [x for x in (params.get("names", [""])[0]).split("|") if x.strip()][:8]
            try:
                self._send(200, suggest_slide_pictures(story, line, avoid, names=names))
            except Exception as error:
                print(f"  slide subjects failed: {str(error)[:80]}", flush=True)
                self._send(200, {"photo": [], "broll": []})
            return

        if parsed.path == "/looknamed":   # a model looks at a named subject's photo before it goes on a slide
            params = urllib.parse.parse_qs(parsed.query)
            url = (params.get("url", [""])[0]).strip()
            if not url.startswith("http"):
                self._send(400, {"error": "missing url"})
                return
            title = params["title"][0][:200] if params.get("title") else None   # a card's main photo
            strict = bool(params.get("strict"))   # an outlet's own photo is waiting
            try:
                ok = look_named(url, (params.get("q", [""])[0])[:120], (params.get("line", [""])[0])[:400],
                                (params.get("story", [""])[0])[:200], title=title, strict=strict)
            except Exception as error:
                print(f"  look failed: {str(error)[:80]}", flush=True)
                ok = not strict
            self._send(200, {"ok": ok})
            return

        if parsed.path == "/ownclip":   # the owner's own footage (footage/), tried before anything else
            params = urllib.parse.parse_qs(parsed.query)
            query = (params.get("q", [""])[0]).strip()[:120]
            line = (params.get("line", [""])[0]).strip()[:400]
            exclude = {x for x in (params.get("exclude", [""])[0]).split(",") if x}
            try:
                found = own_clip(query, line, exclude)
            except Exception as error:
                print(f"  own footage lookup failed: {str(error)[:80]}", flush=True)
                found = None
            if not found:
                self._send(404, {"error": "no matching footage"})
                return
            name, clip_id = found
            print(f"  own footage for '{query or line[:40]}': {name}", flush=True)
            self._send(200, {"url": f"http://127.0.0.1:{PORT}/stockfile/{name}", "id": clip_id,
                             "label": "GreaterNews footage"})
            return

        if parsed.path.startswith("/stockfile/"):   # with byte ranges, so the video element can seek
            name = os.path.basename(urllib.parse.unquote(parsed.path[len("/stockfile/"):]))
            fpath = os.path.join(STOCK_DIR, name)
            if not name.endswith((".mp4", ".jpg")) or not os.path.isfile(fpath):
                self._send(404, {"error": "not found"})
                return
            size = os.path.getsize(fpath)
            start, end = 0, size - 1
            m = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range") or "")
            if m and (m.group(1) or m.group(2)):
                if m.group(1):
                    start = int(m.group(1))
                    end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
                else:
                    start = max(0, size - int(m.group(2)))
            with open(fpath, "rb") as handle:
                handle.seek(start)
                body = handle.read(end - start + 1)
            self.send_response(206 if m else 200)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Type", "image/jpeg" if name.endswith(".jpg") else "video/mp4")
            self.send_header("Content-Length", str(len(body)))
            if m:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return

        if parsed.path == "/beats":
            params = urllib.parse.parse_qs(parsed.query)
            headline = (params.get("headline", [""])[0]).strip()
            subline = (params.get("subline", [""])[0]).strip()
            details = (params.get("details", [""])[0]).strip()
            source = (params.get("source", [""])[0]).strip()
            if not headline and not subline and not details:
                self._send(400, {"error": "missing headline/subline"})
                return
            try:
                scenes, error = draft_beats(headline[:600], subline[:1200], details[:4000], source[:120])
                if error:
                    self._send(503, {"error": error})
                    return
                print(f"  beats: {len(scenes)} scenes for '{headline[:50]}...'")
                self._send(200, {"scenes": scenes})
            except Exception as error:
                print(f"  beats failed: {error}")
                self._send(500, {"error": str(error)[:200]})
            return

        if parsed.path != "/resolve":
            self._send(404, {"error": "not found"})
            return

        params = urllib.parse.parse_qs(parsed.query)
        query = (params.get("q", [""])[0]).strip()
        context = (params.get("context", [""])[0]).strip()
        if not query:
            self._send(400, {"error": "missing q"})
            return

        try:
            plan = resolve(query, context)
            print(f"  resolved '{query}' -> {plan.get('interpretation', '')[:70]}")
            self._send(200, plan)
        except Exception as error:
            print(f"  resolve failed for '{query}': {error}")
            self._send(500, {"error": str(error)[:200]})

    def log_message(self, *args):  # keep the console clean
        pass


def main():
    key = load_api_key()
    status = (f"Claude {MODEL} first, Groq as fallback" if key
              else "NO Claude key — add anthropic.api_key to secrets.json (Groq / heuristics only)")
    print(f"GreaterNews resolver on http://localhost:{PORT}/resolve  ({status})")
    open_server(PORT, Handler).serve_forever()


if __name__ == "__main__":
    main()
