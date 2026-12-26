"""GreaterNews Deep Dive assembler (CapCut-style, word-by-word captions).

Approved spec (chapters: narration + a visual) -> vertical explainer:
- ElevenLabs "with-timestamps" -> burned captions that reveal ONE WORD at a time (Poppins).
- Stills come from a broad search (Google/Serper -> Commons -> Openverse -> Pexels) so specific
  subjects (a Ghana Shell station, a Strait map) resolve; b-roll comes from Pexels video.
- "clip" chapters use REAL news footage when a free-to-reuse copy exists (Wikimedia Commons:
  public-domain DVIDS/VOA/White House video, CC-licensed clips) or a file you supply; otherwise a still.
  Footage credits go into <slug>_credits.json for the post text (none on screen since Dec 21).
- Brand header on top: GREATERNEWS wordmark + the real GN logo in a rounded badge (like the cards),
  placed below the phone notch / Reels top bar (SAFE_TOP).
- No on-screen sources card (sources go in the post text).
Composited + concatenated with ffmpeg. Keys from secrets.json (elevenlabs, pexels, serper).
Output: content/deep-dive/<slug>_9x16.mp4  (human review before publishing).
"""

import base64
import functools
import glob
import html
import hashlib
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.parse import unquote, urlparse
import unicodedata
from datetime import date

import requests
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
from speakable import heard_coverage, speakable, word_starts  # noqa: E402  numbers spelled out for the voice + spoken-words check
from loudness import level  # noqa: E402
from kokoro_tts import DEFAULT_VOICE as KOKORO_VOICE, kokoro_wav  # noqa: E402  the PC's own offline voice (backup)

SECRETS = json.load(open(os.path.join(ROOT, "secrets.json"), encoding="utf-8"))
OUT_DIR = os.path.join(ROOT, "content", "deep-dive")
TTS_CACHE = os.path.join(ROOT, "content", ".cache", "tts")   # shared with resolver.py
LOGO = os.path.join(ROOT, "public", "logo.png")
POPPINS_BOLD = "C:/Windows/Fonts/Poppins-Bold.ttf"
UA = {"User-Agent": "Mozilla/5.0 (GreaterNews DeepDive)"}
# Wikimedia's API 403s browser-style "Mozilla/5.0 (...)" agents that aren't a real browser, which
# silently disabled the Commons tier — it needs a plain tool-style agent (policy: meta.wikimedia.org/wiki/User-Agent_policy).
# Downloading FILES from upload.wikimedia.org (news clips) additionally needs contact info in the agent
# (an email or website, per the Wikimedia User-Agent policy) - without it they're throttled to HTTP 429.
# Set it in secrets.json: {"wikimedia": {"contact": "https://your-site or you@example.com"}}.
WIKI_CONTACT = ((SECRETS.get("wikimedia") or {}).get("contact") or "").strip()
WIKI_UA = {"User-Agent": (f"GreaterNews-DeepDive/1.0 ({WIKI_CONTACT}) python-requests/{requests.__version__}"
                          if WIKI_CONTACT else "GreaterNews-DeepDive/1.0 (python-requests)")}
W, H = 1080, 1920
# Reels safe zone (Meta guidance): the top ~14% sits under the notch/status bar + app top bar, and
# the bottom ~30% under the page name, post caption and buttons. Keep brand marks and captions out.
SAFE_TOP = 0.145
CAPTION_MARGIN = 600   # caption baseline, px up from the bottom edge (was 520)
CAPTION_EM = 78        # letter size of the highlight captions, px
CAPTION_GAP = 0.36     # space between their words, in letter sizes: the font's own space ran capitals together
CAPTION_LEAST = 0.45   # seconds each caption stays at least; shorter ones only flashed by
CAPTION_Y = 1280       # the middle of their panel: it ends at 70% of the height, above Facebook's own text
POPPINS_LINE = 1.762   # Poppins Bold's line height per em (its OS/2 table): what an ASS font size measures

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

GOLD = "57C4F3"  # brand gold (#F3C457) as ASS &HBBGGRR, for the word being said


def ass_header(fontsize, margin_v=470):
    return (
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: 1920\n"
        "WrapStyle: 0\nScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Cap,Poppins,{fontsize},&H00FFFFFF,&H000000FF,&H00121212,&H00000000,-1,0,0,0,100,100,0,0,1,8,4,2,90,90,{margin_v},1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )


def font(size):
    for p in (POPPINS_BOLD, "C:/Windows/Fonts/arialbd.ttf"):
        try:
            return ImageFont.truetype(p, size)
        except Exception:
            continue
    return ImageFont.load_default()


def eleven_timestamps(text, mp3_path):
    conf = SECRETS["elevenlabs"]
    r = requests.post(
        f"https://api.elevenlabs.io/v1/text-to-speech/{conf.get('voice_id', 'cjVigY5qzO86Huf0OWal')}/with-timestamps",
        headers={"xi-api-key": conf["api_key"], "Content-Type": "application/json"},
        json={"text": text, "model_id": "eleven_multilingual_v2"},
        timeout=120,
    )
    r.raise_for_status()
    d = r.json()
    open(mp3_path, "wb").write(base64.b64decode(d["audio_base64"]))
    a = d["alignment"] or {}
    return a.get("characters", []), a.get("character_start_times_seconds", []), a.get("character_end_times_seconds", [])


def groq_tts(text, path, voice_name=None):
    c = SECRETS["groq"]
    keys = [k for k in (c.get("api_keys") or [c.get("api_key")]) if k]
    voice = voice_name or c.get("tts_voice", "hannah")
    last_err = None
    for ki, key in enumerate(keys):
        for attempt in range(3):
            r = requests.post(
                "https://api.groq.com/openai/v1/audio/speech",
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                json={"model": c.get("tts_model", "canopylabs/orpheus-v1-english"), "input": text,
                      "voice": voice, "response_format": "wav"},
                timeout=120,
            )
            if r.status_code == 429:
                wait = float(r.headers.get("retry-after", 0))
                if wait > 90:  # this key's daily quota is gone -> try the next key
                    last_err = RuntimeError(f"key {ki + 1} quota exhausted (~{int(wait / 60)}m)")
                    break
                wait = wait or (5 * (attempt + 1))
                print(f"    (Groq key {ki + 1} throttled; waiting {int(wait)}s)")
                time.sleep(min(wait, 30))
                continue
            if r.status_code >= 400:  # bad/terms-required key -> try the next key
                last_err = RuntimeError(f"key {ki + 1}: {r.status_code} {r.text[:100]}")
                break
            open(path, "wb").write(r.content)
            return
    raise last_err or RuntimeError("Groq TTS failed on all keys")


def groq_tts_checked(text, path, voice_name=None):
    """The Groq voice on the spelled-out text (it misreads digits), checked with speech-to-text and
    re-voiced up to twice when words are missing; the best take is kept."""
    spoken = speakable(text)
    keys = [k for k in (SECRETS["groq"].get("api_keys") or [SECRETS["groq"].get("api_key")]) if k]
    voice = voice_name or SECRETS["groq"].get("tts_voice", "hannah")
    kept = os.path.join(TTS_CACHE, "d" + hashlib.sha1(f"{voice}|{spoken}".encode("utf-8")).hexdigest()[:19] + ".wav")
    if os.path.exists(kept) and os.path.getsize(kept) > 1000:   # a rebuild: same words, same voice
        shutil.copy(kept, path)
        return
    best, best_cov = None, -1.0
    for attempt in range(3):
        groq_tts(spoken, path, voice_name)
        audio = open(path, "rb").read()
        cov = heard_coverage(audio, spoken, keys)
        if cov > best_cov:
            best, best_cov = audio, cov
        if cov >= 0.75:
            break
        print(f"    (voice check: only {cov:.0%} of the words heard - re-voicing {attempt + 1}/2)")
    open(path, "wb").write(best)
    os.makedirs(TTS_CACHE, exist_ok=True)
    shutil.copy(path, kept)   # resolver.py clears lines older than three days from this folder


def windows_tts(text, path):
    """Offline stopgap voice (Windows SAPI) — no quota. Lower quality than Groq/ElevenLabs."""
    tf = path + ".txt"
    with open(tf, "w", encoding="utf-8") as h:
        h.write(text)
    ps = (
        "$t=[IO.File]::ReadAllText('{txt}');Add-Type -AssemblyName System.Speech;"
        "$s=New-Object System.Speech.Synthesis.SpeechSynthesizer;"
        "$f=$s.GetInstalledVoices()|?{{$_.VoiceInfo.Gender -eq 'Female' -and $_.Enabled}}|select -First 1;"
        "if($f){{$s.SelectVoice($f.VoiceInfo.Name)}};$s.Rate=-1;"
        "$s.SetOutputToWaveFile('{wav}');$s.Speak($t);$s.Dispose()"
    ).format(txt=tf.replace("'", "''"), wav=path.replace("'", "''"))
    pwsh = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                        "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    if not os.path.exists(pwsh):
        pwsh = "powershell"
    subprocess.run([pwsh, "-NoProfile", "-Command", ps],
                   check=True, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
    os.remove(tf)


def approx_words(text, total):
    """No timestamps (Groq) -> estimate word timing by length AND pauses at punctuation, so the
    highlighted word tracks the speech closely."""
    raw = text.split()

    def weight(w):
        base = len(speakable(w) if any(ch.isdigit() for ch in w) else w) + 2   # "$90.62" takes long to say
        if w[-1:] in ".!?":
            base += 7  # sentence pause
        elif w[-1:] in ",;:":
            base += 4  # clause pause
        return base

    weights = [weight(w) for w in raw]
    tot = sum(weights) or 1
    lead, tail = 0.10, 0.30
    span = max(0.2, total - lead - tail)
    t, out = lead, []
    for w, wt in zip(raw, weights):
        d = span * wt / tot
        out.append((w, t, t + d))
        t += d
    return out


def trim_silence(path):
    """Cut the dead air a voice leaves around its words (up to 0.6 s on each side): with the pause between chapters it
    came to more than a second of nothing, seven times in one video. The file stays as it is when this fails."""
    cut = "silenceremove=start_periods=1:start_silence={}:start_threshold=-42dB"
    out = path + ".trim.wav"
    done = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", path, "-af",
                           f"{cut.format(0.06)},areverse,{cut.format(0.12)},areverse", "-c:a", "pcm_s16le", out],
                          stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
    if done.returncode == 0 and duration(out) > duration(path) * 0.6:
        os.replace(out, path)


def voice_one(engine, text, path, groq_voice=None):
    """One chapter in one engine -> the audio at `path` and each word's timing. Raises when it can't."""
    if engine == "elevenlabs":   # word-accurate timings straight from ElevenLabs
        chars, starts, ends = eleven_timestamps(text, path)
        return words_from_alignment(chars, starts, ends)
    if engine == "groq":
        groq_tts_checked(text, path, groq_voice)
    elif engine == "kokoro":     # the PC's own voice (owner's pick, Dec 24): no allowance, no internet
        with open(path, "wb") as handle:
            handle.write(kokoro_wav(speakable(text), SECRETS.get("kokoro", {}).get("voice") or KOKORO_VOICE))
    else:                        # last resort: the built-in Windows voice
        windows_tts(text, path)
        return approx_words(text, duration(path))
    trim_silence(path)
    return heard_words(text, path) or approx_words(text, duration(path))


def voice_chapters(chapters, work, voice, groq_voice=None):
    """Every chapter's audio file and word timings, ALL in one voice: ElevenLabs (when chosen) -> Groq ->
    Kokoro -> Windows. When a voice fails part-way, every chapter is re-voiced with the next one, so a
    Deep Dive never changes voice in the middle. Never hard-fails on the voice."""
    paths = [os.path.join(work, f"v{i:02d}.mp3") for i in range(len(chapters))]
    engines = (["elevenlabs"] if voice == "elevenlabs" else []) + ["groq", "kokoro", "windows"]
    for engine in engines:
        try:
            out = [(path, voice_one(engine, ch["say"], path, groq_voice)) for ch, path in zip(chapters, paths)]
            if engine != engines[0]:
                print(f"  voice: every chapter read by the {engine} voice")
            return out, engine
        except Exception as e:
            if engine == "windows":
                raise
            print(f"  ({engine} voice unavailable: {str(e)[:70]} -> the next voice reads every chapter)")
    raise RuntimeError("no voice")


def heard_words(text, path):
    """Each word's real timing in the Groq voice (speech-to-text), so the captions follow it exactly.
    None when it can't be worked out (the estimate is used then)."""
    keys = [k for k in (SECRETS["groq"].get("api_keys") or [SECRETS["groq"].get("api_key")]) if k]
    try:
        starts = word_starts(open(path, "rb").read(), text, keys, "voice.wav", "audio/wav")
    except Exception as e:
        print(f"    (word timing unavailable: {str(e)[:60]} - estimating)")
        return None
    if not starts:
        return None
    total = duration(path)
    words = text.split()
    out = []
    for i, (w, start) in enumerate(zip(words, starts)):
        end = starts[i + 1] if i + 1 < len(starts) else max(start + 0.3, total - 0.2)
        out.append((w, start, max(start + 0.05, end)))
    return out


def words_from_alignment(chars, starts, ends):
    words, cur, ws, we = [], "", None, None
    for c, s, e in zip(chars, starts, ends):
        if not c.strip():
            if cur:
                words.append((cur, ws, we))
                cur, ws = "", None
        else:
            if not cur:
                ws = s
            cur += c
            we = e
    if cur:
        words.append((cur, ws, we))
    return words


# ---------- captions: spoken numbers -> digits ----------
# Narration spells numbers out so the voice reads them right ("one-nil", "June twenty-fourth"); on
# screen they should read like a news graphic ("1-0", "June 24"). News style: small cardinals
# ("seven weeks", "one of the largest") stay as words; 10+, decimals, scores, %, dates and years
# become digits. Merged words keep the first word's start and the last word's end time.
_UNITS = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen "
    "sixteen seventeen eighteen nineteen".split())}
_TENS = {w: 10 * (i + 2) for i, w in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split())}
_SCALES = {"hundred": 100, "thousand": 1000, "million": 10**6, "billion": 10**9, "trillion": 10**12}
_ORD_TO_CARD = {"first": "one", "second": "two", "third": "three", "fifth": "five", "eighth": "eight",
                "ninth": "nine", "twelfth": "twelve"}
for _w in _UNITS:
    if _w != "zero" and _w not in _ORD_TO_CARD.values():
        _ORD_TO_CARD[_w + "th"] = _w                       # fourth, sixth, tenth, eighteenth...
for _w in _TENS:
    _ORD_TO_CARD[_w[:-1] + "ieth"] = _w                    # twentieth, thirtieth...
for _w in _SCALES:
    _ORD_TO_CARD[_w + "th"] = _w                           # hundredth, thousandth...
_NUMBER_WORDS = set(_UNITS) | set(_TENS) | set(_SCALES) | set(_ORD_TO_CARD)
_MONTHS = set("january february march april may june july august september october november december".split())
_CURRENCY = {"dollars": "$", "cedis": "GH¢", "euros": "€"}
_YEAR_CONTEXT = _MONTHS | {"in", "since", "until", "by", "of", "from", "to", "season", "year"}


def _cardinal(toks):
    """'two thousand and twenty-six' -> 2026; None if the tokens aren't exactly one number."""
    total, cur, last = 0, 0, None
    for t in toks:
        if t == "and":
            if last not in ("hundred", "scale"):
                return None
            continue
        if t in _UNITS:
            v = _UNITS[t]
            if last in ("unit", "teen") or (last == "tens" and (v >= 10 or v == 0)):
                return None
            cur, last = cur + v, ("teen" if v >= 10 else "unit")
        elif t in _TENS:
            if last in ("unit", "teen", "tens"):
                return None
            cur, last = cur + _TENS[t], "tens"
        elif t == "hundred":
            if last not in ("unit", "teen") or cur >= 100:
                return None
            cur, last = cur * 100, "hundred"
        elif t in _SCALES:
            if cur == 0:
                return None
            total, cur, last = total + cur * _SCALES[t], 0, "scale"
        else:
            return None
    return None if last is None else total + cur


def _ordinal_suffix(n):
    return "th" if 10 <= n % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")


def _spoken_number(toks, prev):
    """Display text for a run of number tokens, or None to leave the words as spoken."""
    if toks[-1] == "nil":                                  # scores: "one-nil" -> 1-0
        n = 0 if toks[:-1] == ["nil"] else _cardinal(toks[:-1])
        return None if n is None else f"{n}-0"
    if "point" in toks:                                    # "seven point four" / "... point five eight billion"
        k = toks.index("point")
        whole, rest = _cardinal(toks[:k]), toks[k + 1:]
        scale = rest.pop() if rest and rest[-1] in ("million", "billion", "trillion") else None
        if whole is None or not rest or any(_UNITS.get(t, 99) > 9 for t in rest):
            return None
        return f"{whole:,}." + "".join(str(_UNITS[t]) for t in rest) + (f" {scale}" if scale else "")
    if toks[-1] in _ORD_TO_CARD:                           # ordinals: dates or 10th+
        n = _cardinal(toks[:-1] + [_ORD_TO_CARD[toks[-1]]])
        if n is None:
            return None
        if prev in _MONTHS:
            return str(n)
        return f"{n}{_ordinal_suffix(n)}" if n >= 10 else None
    n = _cardinal(toks)
    if n is None and len(toks) >= 2 and toks[0] in _UNITS and 11 <= _UNITS[toks[0]] <= 19 or (
            n is None and len(toks) >= 2 and toks[0] in _TENS):
        rest = _cardinal(toks[1:])                         # years: "twenty twenty-five" -> 2025
        head = _UNITS.get(toks[0]) or _TENS.get(toks[0])
        if rest is not None and 10 <= rest <= 99 and toks[1] not in _SCALES:
            return str(head * 100 + rest)
        return None
    if n is None or n < 10:
        return None
    if toks[-1] in ("million", "billion", "trillion") and n >= 10**6:
        return f"{n / _SCALES[toks[-1]]:g} {toks[-1]}"     # "ten billion" -> 10 billion
    if 1900 <= n <= 2100 and prev in _YEAR_CONTEXT:
        return str(n)
    return f"{n:,}"


def _split_punct(text):
    m = re.match(r"^([\"'“‘(\[]*)(.*?)([\"'”’)\].,;:!?]*)$", text)
    return m.group(1), m.group(2), m.group(3)


def digitize_words(words):
    """Merge spoken-number word runs into digit tokens for the captions (timing preserved)."""
    out, i = [], 0
    parts = [_split_punct(w[0]) for w in words]

    def toks_of(core):
        return core.lower().split("-")

    def is_num(k, first):
        ts = toks_of(parts[k][1])
        if not parts[k][1]:
            return False
        if first:  # a run starts on a number word ("one-nil" and "nil-nil" included)
            return ((ts[0] in _NUMBER_WORDS or (ts[0] == "nil" and len(ts) > 1))
                    and all(t in _NUMBER_WORDS or t == "nil" for t in ts[1:]))
        return all(t in _NUMBER_WORDS or t in ("and", "point", "nil") for t in ts)

    while i < len(words):
        if not is_num(i, True):
            out.append(words[i])
            i += 1
            continue
        j = i
        while j + 1 < len(words) and not parts[j][2] and is_num(j + 1, False):
            j += 1                                         # extend the run until punctuation
        prev = _split_punct(words[i - 1][0])[1].lower() if i else ""
        for k in range(j, i - 1, -1):                      # longest phrase that reads as one number
            toks = [t for w in range(i, k + 1) for t in toks_of(parts[w][1])]
            if toks[-1] == "and":
                continue
            shown = _spoken_number(toks, prev)
            if shown is None:
                continue
            end_k, tail = k, parts[k][2]
            nxt = _split_punct(words[k + 1][0]) if k + 1 < len(words) else ("", "", "")
            if not tail and nxt[1].lower() == "percent":   # "forty percent" -> 40%
                shown, end_k, tail = shown + "%", k + 1, nxt[2]
            elif not tail and nxt[1].lower() in _CURRENCY:  # "six point three seven billion dollars" -> $6.37 billion
                shown, end_k, tail = _CURRENCY[nxt[1].lower()] + shown, k + 1, nxt[2]
            out.append((parts[i][0] + shown + tail, words[i][1], words[end_k][2]))
            i = end_k + 1
            break
        else:
            out.append(words[i])
            i += 1
    return out


def ass_time(t):
    return f"{int(t // 3600)}:{int((t % 3600) // 60):02d}:{t % 60:05.2f}"


def spaced(starts, least):
    """Start times moved just enough for each caption to stay `least` seconds: half of what it lacks comes from
    the one before when that has time to spare, the rest from the one after. A caption goes when the next one
    comes, so two are never on screen together, whatever the speech-to-text says."""
    out = []
    for t in starts:
        out.append(max(out[-1] if out else 0.0, t or 0.0))
    for i in range(len(out) - 1):
        lack = least - (out[i + 1] - out[i])
        if lack > 0:
            spare = out[i] - (out[i - 1] + least if i else 0.0)
            out[i] -= max(0.0, min(lack / 2, spare))
            out[i + 1] = out[i] + least
    return out


def _word_lines(words):
    out, starts = [], spaced([w[1] for w in words], 0.12)
    for i, (text, _ws, we) in enumerate(words):
        end = starts[i + 1] if i + 1 < len(words) else max(we or 0.0, starts[i]) + 0.4
        text = text.replace("{", "(").replace("}", ")")
        out.append(f"Dialogue: 0,{ass_time(starts[i])},{ass_time(end)},Cap,,0,0,0,,{{\\fad(40,0)}}{text}")
    return out


# Words a caption shouldn't end on ("THE BANK OF"): they lean on the next one. The same list and rules as
# the news Reels' captions (subtitleChunks in src/videoScenes.ts).
LEANING = set("""a an the of to in on at for and or but nor with from by as into onto over under about after before
than like his her its their our your my this that these those is was are were be been has have had will would can
could not no very more most mr mrs dr when while where if because who which""".split())


_SIZE = r"(?:^|\s)(?:hundred|thousand|million|billion|trillion)"


def _belongs(word, after):
    """An amount stays in one caption: a number belongs with the word after it, and so does its "million".
    A year stands alone."""
    return bool(re.search(_SIZE + r"[.!?;:,]?$", after, re.I) or re.search(_SIZE + "$", word, re.I)
                or (re.search(r"\d$", word) and not re.fullmatch(r"(19|20)\d\d", word)))


def caption_groups(words, most=3, chars=18, comma=1):
    """Positions of the words shown together: up to `most` that read as a phrase, one more to finish an amount.
    A pause ends a group; a comma only once the group has `comma` words."""
    groups, now = [], []
    for i, word in enumerate(words):
        length = sum(len(words[k][0]) + 1 for k in now) + len(word[0])
        # A phrase may run a little over rather than leave its last word alone on the screen ("THE GULF / WAR,").
        last_word = re.search(r"[.!?;:,]$", word[0]) and length <= chars + (10 if comma > 1 else 4)
        amount = i and _belongs(words[i - 1][0], word[0]) and len(now) <= most and length <= chars + 4
        if now and not last_word and not amount and (len(now) >= most or length > chars):
            carry = []
            while len(now) > 1 and _belongs(words[now[-1]][0], words[i - len(carry)][0]):   # the whole amount
                carry.insert(0, now.pop())
            leaning = not carry
            if carry and _belongs(words[now[-1]][0], words[i - len(carry)][0]):   # longer than a caption: it has to break
                now, carry = now + carry, []
            while leaning and len(now) > 1 and len(carry) < 2 and re.sub(r"[^a-z]", "", words[now[-1]][0].lower()) in LEANING:
                carry.insert(0, now.pop())
            groups.append(now)
            now = carry
        now.append(i)
        if re.search(r"[.!?;:]$", word[0]) or (word[0].endswith(",") and len(now) >= comma):
            groups.append(now)
            now = []
    return groups + [now] if now else groups


def _panel(x0, y0, x1, y1, r):
    """A rounded rectangle as an ASS drawing."""
    k = round(r * 0.45)
    return (f"m {x0 + r} {y0} l {x1 - r} {y0} b {x1 - k} {y0} {x1} {y0 + k} {x1} {y0 + r} "
            f"l {x1} {y1 - r} b {x1} {y1 - k} {x1 - k} {y1} {x1 - r} {y1} "
            f"l {x0 + r} {y1} b {x0 + k} {y1} {x0} {y1 - k} {x0} {y1 - r} "
            f"l {x0} {y0 + r} b {x0} {y0 + k} {x0 + k} {y0} {x0 + r} {y0}")


# The captions take turns, so videos don't all look the same (owner, Dec 26): the dark panel and the gold box
# share them, the whole phrase comes now and then. The news Reels have the same three (drawSubtitle).
CAPTION_LOOKS = ("panel", "pill", "phrase")
CAPTION_TURNS = ("panel", "pill", "panel", "pill", "phrase")


def caption_look(spec, day=None):
    """The design named in the spec ("captions": panel, pill or phrase), else the one whose turn it is: one
    step for each Deep Dive day (Monday, Wednesday, Friday), so a rebuild on the same day keeps its look."""
    if spec.get("captions") in CAPTION_LOOKS:
        return spec["captions"]
    week, weekday = divmod((day or date.today()).toordinal() - 1, 7)
    return CAPTION_TURNS[(week * 3 + min(weekday // 2, 2)) % len(CAPTION_TURNS)]


def _caption_events(words, groups):
    """(start, end, texts, [(said, over)]) for each group: when it is on screen, and when each word is said, in ms
    from the group's start (over: None for the last word, which stays lit until the next group)."""
    starts = spaced([ws for _text, ws, _we in words], 0.0)
    shown = spaced([starts[group[0]] for group in groups], CAPTION_LEAST)
    for g, group in enumerate(groups):
        start = shown[g]
        end = shown[g + 1] if g + 1 < len(groups) else max(words[group[-1]][2] or 0.0, start) + 0.4
        said = [0] + [max(0, round((starts[k] - start) * 1000)) for k in group[1:]]
        yield (start, end, [words[k][0].replace("{", "(").replace("}", ")") for k in group],
               list(zip(said, said[1:] + [None])))


def _fit(texts, em, gap, room, smallest=44):
    """(letter size, word widths, gap) for a row of words: `em`, or smaller when they don't fit in `room` px."""
    while True:
        letters = font(em)
        space = em * gap
        widths = [letters.getlength(t) for t in texts]
        if sum(widths) + space * (len(texts) - 1) <= room or em <= smallest:
            return em, widths, space
        em -= 2


def _line(layer, start, end, tags, text):
    return f"Dialogue: {layer},{ass_time(start)},{ass_time(end)},Cap,,0,0,0,,{{{tags}}}{text}"


def _word_tags(x, y, em):
    return f"\\an4\\pos({x:.0f},{y + em * 0.04:.0f})\\fs{em * POPPINS_LINE:.0f}\\shad0"


def _turns(said, over, before, during, after):
    """Tags that switch a word's look when it is said, and back."""
    tags = during if said <= 0 else f"{before}\\t({said},{said + 1},{during})"
    return tags + (f"\\t({over},{over + 1},{after})" if over is not None else "")


def _panel_lines(words):
    """White capitals on a dark rounded panel, the word being said in gold: the look of the page's best Reel,
    larger because nothing else is written on the picture."""
    white, gold = "\\1c&HFFFFFF&", f"\\1c&H{GOLD}&"
    for start, end, texts, times in _caption_events(words, caption_groups(words)):
        texts = [t.upper() for t in texts]
        em, widths, space = _fit(texts, CAPTION_EM, CAPTION_GAP, W - 150)
        total = sum(widths) + space * (len(texts) - 1)
        x, pad, half = (W - total) / 2, em * 0.5, em * 0.78
        yield _line(0, start, end, "\\an7\\pos(0,0)\\bord0\\shad0\\1c&H000000&\\1a&H57&\\p1",
                    _panel(round(x - pad), round(CAPTION_Y - half), round(x + total + pad), round(CAPTION_Y + half),
                           round(em * 0.42)))
        for text, width, (said, over) in zip(texts, widths, times):
            yield _line(1, start, end, _word_tags(x, CAPTION_Y, em) + "\\bord0" + _turns(said, over, white, gold, white), text)
            x += width + space


def _pill_lines(words):
    """White capitals with a dark edge (they vanished on bright photos without one), the word being said in black
    on a gold box."""
    white, ink = "\\1c&HFFFFFF&\\bord7", "\\1c&H141414&\\bord0"
    for start, end, texts, times in _caption_events(words, caption_groups(words)):
        texts = [t.upper() for t in texts]
        em, widths, space = _fit(texts, CAPTION_EM + 4, 0.42, W - 150)   # wide gaps: the box needs room
        x = (W - sum(widths) - space * (len(texts) - 1)) / 2
        for text, width, (said, over) in zip(texts, widths, times):
            box = _panel(round(x - em * 0.2), round(CAPTION_Y - em * 0.66), round(x + width + em * 0.2),
                         round(CAPTION_Y + em * 0.66), round(em * 0.26))
            yield _line(1, start + said / 1000, end if over is None else start + over / 1000,
                        f"\\an7\\pos(0,0)\\bord0\\shad0\\1c&H{GOLD}&\\p1", box)
            yield _line(2, start, end, _word_tags(x, CAPTION_Y, em) + "\\3c&H121212&\\blur1"
                        + _turns(said, over, white, ink, white), text)
            x += width + space


def _phrase_lines(words):
    """A whole phrase on two lines: words already said white, the one being said gold, the rest grey until their
    turn, over a soft dark cloud that leaves the picture visible."""
    grey, gold, white = "\\1c&HA9A9A9&", f"\\1c&H{GOLD}&", "\\1c&HFFFFFF&"
    for start, end, texts, times in _caption_events(words, caption_groups(words, most=7, chars=36, comma=4)):
        em = 72
        while True:
            letters = font(em)
            space, widths = letters.getlength(" "), [letters.getlength(t) for t in texts]
            row = lambda a, b: sum(widths[a:b]) + space * max(0, b - a - 1)  # noqa: E731
            n = len(texts)
            cut = n if row(0, n) <= (W - 150) * 0.75 else min(range(1, n), key=lambda i: max(row(0, i), row(i, n)))
            if max(row(0, cut), row(cut, n)) <= W - 150 or em <= 44:
                break
            em -= 2
        rows = [(0, cut), (cut, n)] if cut < n else [(0, n)]
        step, wide = em * 1.3, max(row(a, b) for a, b in rows)
        half = step * len(rows) / 2 + em * 0.15
        yield _line(0, start, end, "\\an7\\pos(0,0)\\bord0\\shad0\\1c&H000000&\\1a&H60&\\blur34\\p1",
                    _panel(round((W - wide) / 2 - em * 0.5), round(CAPTION_Y - half), round((W + wide) / 2 + em * 0.5),
                           round(CAPTION_Y + half), round(em * 0.5)))
        for r, (a, b) in enumerate(rows):
            x, y = (W - row(a, b)) / 2, CAPTION_Y + (r - (len(rows) - 1) / 2) * step
            for k in range(a, b):
                yield _line(1, start, end, _word_tags(x, y, em) + "\\3c&H121212&\\bord5\\blur1"
                            + _turns(*times[k], grey, gold, white), texts[k])
                x += widths[k] + space


def write_ass(words, path, style="word"):
    """`style`: one word at a time ("word"), or one of CAPTION_LOOKS."""
    draw = {"panel": _panel_lines, "pill": _pill_lines, "phrase": _phrase_lines}.get(style)
    if draw:
        header, lines = ass_header(84, margin_v=CAPTION_MARGIN), draw(words)
    else:
        header, lines = ass_header(116, margin_v=CAPTION_MARGIN), _word_lines(words)
    open(path, "w", encoding="utf-8").write(header + "\n".join(lines) + "\n")


NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)  # don't flash console windows on Windows


def duration(path):
    return float(subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nk=1:nw=1", path],
        text=True, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW
    ).strip())


def brand_header(path):
    """Transparent overlay: a single centered lockup — GN badge beside the GREATERNEWS wordmark, on a soft
    dark fade at the top of the frame (the white letters vanished on bright pictures)."""
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    full, end = int(H * 0.17), int(H * 0.29)
    for y in range(end):
        t = max(0.0, (y - full) / (end - full))
        d.line([(0, y), (W, y)], fill=(0, 0, 0, round(105 * (1 - t * t * (3 - 2 * t)))))

    text = "G R E A T E R N E W S"
    fs = int(W * 0.033)
    wm = font(fs)
    tb = d.textbbox((0, 0), text, font=wm)
    tw = tb[2] - tb[0]
    s = int(fs * 2.0)                         # badge sized to sit inline with the wordmark
    # Badge top on the 14.5% line: higher up, the phone's notch / status bar and Facebook's Reels
    # top bar cover it (it was at 6% and sat under the camera cut-out on some phones).
    cy = int(H * SAFE_TOP) + s // 2           # lockup centre-line
    gap = int(W * 0.020)
    x0 = (W - (s + gap + tw)) // 2            # left edge of the whole lockup -> centred

    bx, by = x0, cy - s // 2                   # badge
    d.rounded_rectangle([bx + 3, by + 3, bx + s + 3, by + s + 3],
                        radius=int(s * 0.24), outline=(0, 0, 0, 90), width=5)   # shadow
    d.rounded_rectangle([bx, by, bx + s, by + s],
                        radius=int(s * 0.24), outline=(255, 255, 255, 235), width=5)
    try:
        logo = Image.open(LOGO).convert("RGBA")
        pad = int(s * 0.16)
        logo.thumbnail((s - 2 * pad, s - 2 * pad))
        img.alpha_composite(logo, (bx + (s - logo.width) // 2, by + (s - logo.height) // 2))
    except Exception:
        d.text((bx + s / 2, by + s / 2), "GN", font=font(int(s * 0.42)), fill=(243, 196, 87), anchor="mm")

    wx = bx + s + gap                          # wordmark, left-middle anchored beside the badge
    d.text((wx + 2, cy + 2), text, font=wm, fill=(0, 0, 0, 110), anchor="lm")   # shadow
    d.text((wx, cy), text, font=wm, fill=(255, 255, 255, 230), anchor="lm")
    img.save(path)


def _download_img(url, path):
    # Wikimedia answers 403 to a download that doesn't say who is asking. Until Dec 26 that threw away nearly
    # every free photo without a word, and the chapter went on to a picture from Google.
    wiki = (urlparse(url).hostname or "").endswith("wikimedia.org")
    r = requests.get(url, timeout=60, headers=WIKI_UA if wiki else UA)
    r.raise_for_status()
    im = Image.open(io.BytesIO(r.content)).convert("RGB")
    if min(im.size) < 400:
        raise ValueError("too small")
    im.save(path, "JPEG", quality=90)
    return True


# Each source returns [{"url", "title", "by", "license"}] in best-match-first order. "by" and "license" feed
# the post's photo credits (empty: none needed, or unknown for a Google result).
def _hit(url, title, by="", license=""):
    return {"url": url, "title": title or "", "by": by, "license": license}


def _wiki_get(url, params, tries=3):
    """A Wikimedia API answer. Their search is sometimes "too busy" for a few seconds; that used to look the
    same as "no such picture", so the chapter silently went on to a Google image."""
    for attempt in range(tries):
        r = requests.get(url, headers=WIKI_UA, timeout=30, params={"action": "query", "format": "json", **params})
        data = r.json() if r.status_code == 200 else {}
        code = (data.get("error") or {}).get("code") or ("" if r.status_code == 200 else f"HTTP {r.status_code}")
        if not code:
            return data
        if attempt + 1 < tries:
            time.sleep(4 * (attempt + 1))
    print(f"    (Wikimedia didn't answer: {code})")
    return {}


def name_phrases(q):
    """The names in a query, longest first ('Donald Trump speaking at a rally' -> ['Donald Trump'])."""
    found = re.findall(r"[A-Z][\w'.-]*(?:\s+(?:(?:of|the|for|and|de|al)\s+)*[A-Z][\w'.-]*)*", q)
    return sorted({f for f in found if " " in f or re.fullmatch(r"[A-Z]{3,}", f)}, key=len, reverse=True)


@functools.lru_cache(maxsize=256)
def wiki_subjects(q):
    """The people, places and bodies a query names, by their Wikipedia article: ((title, lead photo's file or ""), ...).
    A name with more words after it is shortened until an article fits ("Jensen Huang Nvidia CEO" -> Jensen Huang)."""
    out = []
    for name in name_phrases(q)[:2]:
        words = name.split()
        titles = [" ".join(words[:n]) for n in range(len(words), 1, -1) if words[n - 1].lower() not in _NAME_STOP] or [name]
        data = _wiki_get("https://en.wikipedia.org/w/api.php", {
            "titles": "|".join(titles), "redirects": 1, "prop": "pageimages", "piprop": "name", "pilicense": "free"}).get("query") or {}
        moved = {m["from"]: m["to"] for step in ("normalized", "redirects") for m in data.get(step) or []}
        pages = {page.get("title"): page for page in (data.get("pages") or {}).values() if "missing" not in page}
        for title in titles:
            title = moved.get(title, title)
            title = moved.get(title, title)
            if title in pages:   # the fullest name with an article; a shorter one may be something else
                out.append((title, pages[title].get("pageimage") or ""))
                break
    return tuple(dict.fromkeys(out))


def wikipedia_image(q):
    """The lead photo of the Wikipedia article about the query's subject: an editor chose it, so it is the
    right person or place. Only files that are on Commons (free licence), never fair-use ones."""
    return [{**h, "title": title} for title, photo in wiki_subjects(q) if photo
            for h in _commons_files({"titles": "File:" + photo})]


def _commons_files(params):
    pages = ((_wiki_get(COMMONS_API, {**params, "prop": "imageinfo", "iiprop": "url|extmetadata", "iiurlwidth": 1920})
              .get("query") or {}).get("pages") or {}).values()
    out = []
    # `pages` is keyed by page id, NOT search rank — sort by `index` or the oldest file wins
    # (that ordering put Yul Edochie's photo on a Pete Edochie card, 2026-11-25).
    for page in sorted(pages, key=lambda x: x.get("index", 10**6)):
        info = (page.get("imageinfo") or [{}])[0]
        url = info.get("thumburl") or info.get("url")
        meta = info.get("extmetadata") or {}
        if url and not url.lower().endswith((".svg", ".svg.png", ".pdf", ".tif", ".tiff")):
            out.append(_hit(url, page.get("title"), _clip_by(meta), (meta.get("LicenseShortName") or {}).get("value") or ""))
    return out


def commons_images(q):
    return _commons_files({"generator": "search", "gsrnamespace": 6, "gsrsearch": f"filetype:bitmap {q}", "gsrlimit": 8})


def openverse_images(q):
    r = requests.get("https://api.openverse.org/v1/images/", headers=UA, timeout=30,
                     params={"q": q, "page_size": 8, "license_type": "commercial,modification"})
    if r.status_code == 429:
        print("    (Openverse: today's free searches are used up)")
        return []
    return [_hit(i["url"], i.get("title"), i.get("creator") or "",
                 f"CC {str(i.get('license') or '').upper()} {i.get('license_version') or ''}".strip()
                 if i.get("license") not in ("cc0", "pdm") else "public domain")
            for i in r.json().get("results", []) if i.get("url")]


def pexels_photo(q):
    r = requests.get("https://api.pexels.com/v1/search", headers={"Authorization": SECRETS["pexels"]["api_key"]},
                     params={"query": q, "per_page": 8, "orientation": "portrait"}, timeout=30)
    # large2x stops at 1300 px of height; a full-screen photo needs 1920.
    return [_hit(p["src"]["original"] + "?auto=compress&cs=tinysrgb&h=1920&w=1920" if p["src"].get("original")
                 else p["src"].get("large2x"), p.get("alt"))
            for p in r.json().get("photos", []) if p.get("src")]


# The owner's rule for photos (master prompt, "Photo sourcing"): official handouts, our own, or licensed ones.
# Until Dec 26 any website's picture could come in through Google, and a cover and a chapter showed two other
# publishers' photos.
OFFICIAL_SITE = re.compile(r"(^|\.)(gov|mil|parliament)(\.[a-z]{2})?$|\.(go|gob|gouv|gc)\.[a-z]{2}$|(^|\.)(europa\.eu|dvidshub\.net)$")


def official_site(url):
    """The website's name when it is a government's, parliament's, central bank's or military's, else ''."""
    host = re.sub(r"^www\.", "", (urlparse(url or "").hostname or "").lower())
    return host if OFFICIAL_SITE.search(host) else ""


def official_images(q):
    """Photos that official websites publish (a ministry, parliament, the Bank of Ghana, a navy), found with Google."""
    key = (SECRETS.get("serper") or {}).get("api_key")
    if not key:
        return []
    sites = "(site:gov.gh OR site:parliament.gh OR site:gov OR site:mil OR site:gov.uk OR site:europa.eu)"
    r = requests.post("https://google.serper.dev/images", headers={"X-API-KEY": key, "Content-Type": "application/json"},
                      json={"q": f"{q} {sites}", "num": 10, "gl": "gh"}, timeout=30)
    names = own_names(name_words(q))
    hits = []
    for i in r.json().get("images", []):
        site = official_site(i.get("imageUrl")) or official_site(i.get("link"))
        if i.get("imageUrl") and site:
            hits.append({**_hit(i["imageUrl"], i.get("title"), site, "official photo"), "page": i.get("link") or ""})
    hits = [h for h in hits if says(f"{h['title']} {h['page']} {h['url']}", names)]
    return sorted(hits, key=lambda h: not says(h["url"], names))   # files named after the subject first


NOT_A_PHOTO = re.compile(r"\b(maps?|karte|osm|locator|charts?|graphs?|diagram|infographic|logos?|seal|emblem|coat of arms|"
                         r"wordmark|transits)\b", re.I)
LOOKALIKE = re.compile(r"\b(look-?alikes?|impersonat\w*|cosplay\w*|wax figure|parody)\b", re.I)
_NAME_STOP = {"the", "a", "an", "of", "in", "on", "at", "for", "and", "or", "to", "with", "by", "from", "as"}


def _norm(text):
    text = "".join(c for c in unicodedata.normalize("NFD", text) if not unicodedata.combining(c))
    return " " + re.sub(r"[^a-z0-9]+", " ", text.lower()).strip() + " "


def name_words(q):
    """The specific people/places a query names = its capitalised words ('Pete', 'Edochie', 'Accra')."""
    words = []
    for w in re.findall(r"\b[A-Z][\w'-]*", q):
        words += [t for t in _norm(w).split() if len(t) > 1 and t not in _NAME_STOP]
    # Queries tack on "Ghana" to disambiguate ("... in Accra Ghana"); when something more specific is
    # named, an "Accra skyline" photo shouldn't be rejected for not also saying "Ghana".
    specific = [w for w in words if w not in ("ghana", "ghanaian")]
    return specific or words


def phrase_words(name):
    """Every word of one name ("Supreme Court of Ghana" -> supreme, court, ghana): on its own, all of them count."""
    return [w for w in _norm(re.sub(r"\([^)]*\)", "", name)).split() if len(w) > 1 and w not in _NAME_STOP]


def names_match(text, names):
    """Every named word appears (as a word start, so 'Ghana' matches 'Ghanaian') in the title/alt text."""
    t = _norm(text)
    return all(f" {n}" in t for n in names)


_COMMON_NAME = set("""bank ministry minister president prime court supreme high office university hospital government national
parliament house authority commission council company service police army forces navy north south east west central
region district city state states united republic international world centre center building headquarters accra""".split())


def own_names(names):
    """The words that are the subject's own ('johnson', 'asiama'), not a title or a kind of place ('bank')."""
    return [n for n in names if n not in _COMMON_NAME]


def says(text, names):
    """The text (a page title, address or file name) carries these names: all of one or two, two thirds of
    more. Google also returns other people's pictures from pages that merely mention a name (a stranger
    was shown over "Trump began talks", Dec 23)."""
    t = " " + _norm(re.sub(r"[_\-+/.,%]+", " ", unquote(text)))
    return sum(f" {n}" in t for n in names) >= (len(names) if len(names) <= 2 else -(-2 * len(names) // 3))


def still_ok(source, url, title, names):
    if any(b in url.lower() for b in STOCK_BLOCK):
        return False
    # News-agency and big-outlet photos are copyrighted (a Reuters-logo frame and a Reuters-style
    # infographic reached a Dec 2026 Deep Dive), also when an official website shows one.
    if source is official_images and (any(b in url.lower() for b in AGENCY_BLOCK) or AGENCY_TITLE.search(title or "")):
        return False
    if LOOKALIKE.search(title or ""):
        return False
    # Google's results are checked in official_images(); the others (Commons/Openverse/stock) must
    # visibly be OF the named subject — never a relative, namesake, or a stock stranger.
    if source is not official_images and names and not names_match(title or "", names):
        return False
    return True


STOCK_BLOCK = (
    "shutterstock", "gettyimages", "istockphoto", "istock", "alamy", "dreamstime",
    "depositphotos", "123rf", "stock.adobe", "fotolia", "bigstock", "vecteezy",
    "agefotostock", "picfair", "canstockphoto", "adobestock", "shutter",
)


AGENCY_BLOCK = (
    "reuters", "apnews", "ap.org", "afp.com", "afpforum", "gettyimages", "epa.eu", "bloomberg", "nytimes", "nyt.com",
    "wsj.com", "ft.com", "cnn.com", "bbci.co.uk", "bbc.co", "aljazeera", "theguardian", "guim.co.uk", "washingtonpost",
    "economist.com", "xinhua", "aa.com.tr", "skynews", "france24", "dw.com", "abcnews", "nbcnews", "cbsnews", "foxnews",
    "independent.co.uk", "telegraph.co.uk", "dailymail", "thetimes", "cnbc", "usatoday", "latimes", "politico",
)
AGENCY_TITLE = re.compile(r"\b(reuters|ap photo|associated press|afp|getty images|epa|bloomberg|infographic)\b", re.I)


def _frames_at(path, times):
    """JPEG frames of a clip at these seconds, for a look."""
    out = []
    for t in times:
        data = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{max(0.0, t):.2f}", "-i", path, "-frames:v", "1", "-vf",
                               "scale=512:-2", "-f", "image2", "-c:v", "mjpeg", "-"], capture_output=True, timeout=60,
                              stdin=subprocess.DEVNULL, creationflags=NO_WINDOW).stdout
        if len(data) > 2000:
            out.append(data)
    return out


def looks_right(path, q, line, story, times=None):
    """A vision model looks at a picture before a chapter uses it, as the news videos do. (Dec 23-25: a
    stranger over "Trump began talks", Alcatraz in a story about fuel, another outlet's map: the editor saw
    them only in the finished video, and it went out.) True when no model answers."""
    import resolver   # it imports this module, so only here
    try:
        if times is None:
            with Image.open(path) as im:
                frames = [resolver._jpeg(im)]
        else:
            frames = _frames_at(path, times)
        if not frames:
            return True
        ok, why = resolver.stock_looks_right(frames, q, line, story, named=bool(name_phrases(q)))
    except Exception as e:
        print(f"    (picture not checked: {str(e)[:80]})")
        return True
    if not ok:
        print(f"    refused for '{q}': {why[:110]}")
    return ok


def find_still(q, path, line="", story="", used=None, looks=6):
    """A photo of the query's subject, saved to `path`. Returns {"by", "license", "url"}, or None.
    Licensed sources first; then official websites, for a NAMED subject the libraries don't have. Skips
    watermarked and agency pictures, lookalikes, and results that don't name who or what the query asks for."""
    used = used if used is not None else set()
    plain = re.sub(r"\s*\b(?:19|20)\d\d\b", "", q).strip() or q   # the libraries' titles rarely carry the year
    phrases, whole = name_phrases(plain), [name_words(plain)]
    if phrases:
        # A long query finds nothing in the libraries ("U.S. Navy escorts tankers Strait of Hormuz"); the
        # name on its own does, and the look below decides whether that photo suits the line.
        subjects = [title for title, _photo in wiki_subjects(plain)] or phrases[:2]
        each = [phrase_words(x) for x in subjects]
        tries = [(wikipedia_image, plain, each, 2), (commons_images, plain, whole + each, 8), (openverse_images, plain, whole + each, 8)]
        tries += [(commons_images, x, [n], 3) for x, n in zip(subjects, each) if x.lower() != plain.lower()]
        tries += [(official_images, plain, whole, 10), (pexels_photo, plain, whole, 8)]
    else:
        tries = [(src, plain, whole, 8) for src in (pexels_photo, commons_images, openverse_images)]
    for src, asked, wanted, most in tries:
        try:
            hits = src(asked)
        except Exception as e:
            print(f"    ({src.__name__} failed: {str(e)[:60]})")
            hits = []
        for h in [h for h in hits if any(still_ok(src, h["url"], h["title"], names) for names in wanted)][:most]:
            named = re.sub(r"[_\-]+", " ", unquote(f"{h['title']} {h['url'].split('?')[0].rsplit('/', 1)[-1]}"))
            if h["url"] in used or (NOT_A_PHOTO.search(named) and not NOT_A_PHOTO.search(q)):
                continue
            try:
                _download_img(h["url"], path)
            except Exception as e:
                print(f"    (couldn't fetch {official_site(h['url']) or urlparse(h['url']).hostname}: {str(e)[:70]})")
                continue
            if looks <= 0:
                return None
            looks -= 1
            if not looks_right(path, q, line, story):
                continue
            used.add(h["url"])
            print(f"    photo: {h['title'][:60]} ({src.__name__.split('_')[0]}{', ' + h['license'] if h['license'] else ''})")
            return {"by": h["by"], "license": h["license"], "url": h["url"]}
    return None


_BROLL_GENERIC = {"the", "and", "with", "for", "from", "into", "near", "over", "view", "shot", "video", "footage",
                  "clip", "close", "slow", "motion", "scene", "people", "person", "man", "woman", "very"}


def _stems(text):
    """Crude stems for matching a query to a Pexels slug: 'celebrating'~'celebration', 'flags'~'flag',
    and 'soccer'~'football' (they're the same sport for our audience)."""
    out = set()
    for w in re.findall(r"[a-z]+", text.lower()):
        if len(w) > 2 and w not in _BROLL_GENERIC:
            w = "football" if w in ("soccer", "soccers") else w
            w = w[:-1] if w.endswith("s") and len(w) > 3 else w
            out.add(w[:5])
    return out


# For a Ghana audience "football" is soccer; Pexels' "football" mixes in American football
# (an end zone and goalposts under AFCON narration), so search "soccer" and refuse those clips.
_NOT_OUR_FOOTBALL = {"american", "nfl", "touchdown", "quarterback", "gridiron", "helmet", "rugby"}


def _broll_search_query(q):
    if re.search(r"\bamerican football\b", q, re.I):
        return q
    return re.sub(r"\bfootball\b", "soccer", q, flags=re.I)


def pexels_candidates(q, per_page=15):
    """Pexels' portrait clips for a query, in Pexels' rank order: [{"slug", "link", "image"}] where slug is
    the clip's description from its pexels.com URL ("a-person-getting-a-water-hose-from-a-fire-truck"), link
    a ~1080p file (not 4K) and image its preview picture. American-football clips are refused unless asked for."""
    r = requests.get("https://api.pexels.com/videos/search", headers={"Authorization": SECRETS["pexels"]["api_key"]},
                     params={"query": _broll_search_query(q), "per_page": per_page, "orientation": "portrait",
                             "size": "medium"}, timeout=30)
    refuse = _NOT_OUR_FOOTBALL - set(re.findall(r"[a-z]+", q.lower()))
    out = []
    for v in r.json().get("videos", []):
        files = [f for f in v.get("video_files", [])
                 if f.get("file_type") == "video/mp4" and (f.get("height") or 0) >= (f.get("width") or 0)
                 and (f.get("height") or 0) >= 1080]
        if not files:
            continue
        slug = (v.get("url") or "").rstrip("/").rsplit("/", 1)[-1]
        if refuse & set(slug.split("-")):
            continue
        fits = [f for f in files if f["height"] <= 1920]
        pick = max(fits, key=lambda f: f["height"]) if fits else min(files, key=lambda f: f["height"])
        out.append({"slug": slug, "link": pick["link"], "image": v.get("image") or ""})
    return out


# Dark footage: a clip that averages under DARK_REFUSE (0-255) is murky on a phone and is refused (the
# picker tries the next match); one under DARK_LIFT has its midtones lifted. Dec 24: a "film camera on
# set" clip averaging 39 played as a near-black box in the Clint Eastwood video.
DARK_REFUSE, DARK_LIFT = 42, 75


def clip_luma(path, seconds=16):
    """A clip's average brightness (0-255) over its first `seconds`, sampled once a second; None if unknown."""
    try:
        out = subprocess.run(["ffmpeg", "-v", "error", "-t", str(seconds), "-i", path, "-vf",
                              "fps=1,scale=160:-2,signalstats,metadata=print:key=lavfi.signalstats.YAVG:file=-",
                              "-f", "null", "-"], capture_output=True, text=True, timeout=180).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    vals = [float(v) for v in re.findall(r"YAVG=([0-9.]+)", out)]
    return sum(vals) / len(vals) if vals else None


def lift_filter(luma):
    """ffmpeg filter text (leading comma) that lifts a dim clip's midtones; '' when it isn't needed."""
    if luma is None or luma >= DARK_LIFT:
        return ""
    gamma = 1.0 + 0.5 * min(1.0, (DARK_LIFT - luma) / (DARK_LIFT - DARK_REFUSE))
    return f",eq=gamma={gamma:.2f}:saturation=1.06"


def pexels_video(q, path, line="", story="", used=None, looks=4):
    """A stock clip that shows `q`, saved to `path` (~1080p, not 4K). As in the news videos, a model picks from
    Pexels' clip titles and then looks at the frames: matching words took cargo trucks for "fuel tanker
    trucks" (Dec 25) and left most chapters as photos. A murky clip is refused, a dim one brightened.
    Returns the clip's link, or None: a loosely related clip under specific narration misleads viewers."""
    import resolver   # it imports this module, so only here
    want = _stems(q)
    pool = [c for c in pexels_candidates(q, per_page=20) if not used or c["link"] not in used]   # no clip twice
    for _try in range(looks):
        pick = resolver.judge_stock(q, line, pool)
        if pick is None:   # no model answered: the title sharing most words with the query, a third at least
            scores = [len(want & _stems(c["slug"])) for c in pool]
            pick = scores.index(max(scores)) if scores and max(scores) >= max(1, -(-len(want) // 3)) else -1
        if pick < 0:
            return None
        c = pool.pop(pick)
        preview = path + ".jpg"   # looked at first: a refused clip then costs 0.1 MB, not a 13 MB download
        try:
            fits = not (c.get("image") and _download_img(c["image"], preview)) or looks_right(preview, q, line, story)
        except Exception:
            fits = True   # no preview: the frames below decide
        if os.path.exists(preview):
            os.remove(preview)
        if not fits:
            continue
        open(path, "wb").write(requests.get(c["link"], timeout=180).content)
        luma = clip_luma(path)
        if luma is not None and luma < DARK_REFUSE:
            print(f"    b-roll: {c['slug']} too dark ({luma:.0f}/255), trying the next")
            os.remove(path)
            continue
        if not looks_right(path, q, line, story, times=(1.5, 6)):
            os.remove(path)
            continue
        if used is not None:
            used.add(c["link"])
        lift = lift_filter(luma)
        if lift:
            tmp = path + ".lift.mp4"
            try:
                subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", path, "-an", "-vf", lift[1:],
                                "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", tmp],
                               check=True, timeout=300)
                os.replace(tmp, path)
            except (OSError, subprocess.SubprocessError):
                if os.path.exists(tmp):
                    os.remove(tmp)
        print(f"    b-roll: {c['slug']}{' (brightened)' if lift else ''}")
        return c["link"]
    return None


# ---- Real news footage, only when it's free to reuse ------------------------------------------
# Wikimedia Commons hosts public-domain US-government news video (DVIDS military footage, VOA, the
# White House) and CC-licensed clips from news events. Broadcaster footage (TV news, YouTube news
# channels) is deliberately NOT used: Facebook's Rights Manager matches it and mutes/blocks the reel.
COMMONS_API = "https://commons.wikimedia.org/w/api.php"
CLIP_MAX_BYTES = 160 * 2**20


def _strip_html(s):
    text = html.unescape(re.sub(r"<[^>]+>", " ", s or ""))
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text)).strip()


def _clip_year(em):
    for k in ("DateTimeOriginal", "DateTime"):      # when it was shot, else when it was uploaded
        m = re.search(r"\b(19|20)\d\d\b", str((em.get(k) or {}).get("value") or ""))
        if m:
            return int(m.group(0))
    return None


def _clip_by(em):
    """A short 'who shot it' for the on-screen credit and the post's footage line."""
    artist = _strip_html((em.get("Artist") or {}).get("value"))
    cats = str((em.get("Categories") or {}).get("value") or "")
    if artist and "null" not in artist.lower() and len(artist) <= 48:
        return artist
    if "Voice of America" in cats or "VOA" in cats:
        return "VOA"
    if any(k in cats for k in ("PD US Military", "Department of Defense", "DVIDS")):
        return "U.S. Dept. of Defense (DVIDS)"
    if "White House" in cats:
        return "The White House"
    if "PD US Government" in cats:
        return "U.S. Government"
    return "Wikimedia Commons"


def commons_clips(q):
    r = requests.get(COMMONS_API, headers=WIKI_UA, timeout=30, params={
        "action": "query", "format": "json", "generator": "search", "gsrnamespace": 6, "gsrlimit": 15,
        "gsrsearch": f"filetype:video {q}", "prop": "videoinfo",
        "viprop": "url|size|extmetadata|derivatives"})
    pages = ((r.json().get("query") or {}).get("pages") or {}).values()
    out = []
    for p in sorted(pages, key=lambda p: p.get("index", 10**6)):   # search rank, not page id
        vi = (p.get("videoinfo") or [{}])[0]
        em = vi.get("extmetadata") or {}
        out.append({
            "title": p.get("title", "").split(":", 1)[-1].rsplit(".", 1)[0],
            "desc": _strip_html((em.get("ImageDescription") or {}).get("value"))[:300],
            "page": vi.get("descriptionurl") or "", "url": vi.get("url") or "",
            "duration": float(vi.get("duration") or 0), "height": int(vi.get("height") or 0),
            "size": int(vi.get("size") or 0), "derivatives": vi.get("derivatives") or [],
            "license": _strip_html((em.get("LicenseShortName") or {}).get("value")) or "free license",
            "by": _clip_by(em), "year": _clip_year(em)})
    return out


def _clip_source_url(c):
    """A web-playable transcode: up to 1080p for short clips, 480p for long ones (smaller download)."""
    cap = 1080 if c["duration"] <= 240 else 480
    webm = [d for d in c["derivatives"]
            if "webm" in (d.get("type") or "") and 360 <= int(d.get("height") or 0) <= cap]
    if webm:
        return max(webm, key=lambda d: int(d.get("height") or 0))["src"]
    return c["url"] if c["size"] and c["size"] <= CLIP_MAX_BYTES else None


def _download_commons(url, path):
    """upload.wikimedia.org throttles bursts (429 + Retry-After) - wait once, then give up."""
    for attempt in range(2):
        with requests.get(url, headers=WIKI_UA, timeout=180, stream=True) as r:
            if r.status_code == 429 and not WIKI_CONTACT:
                print("    (Commons refused the clip download: add a contact to secrets.json -> "
                      "wikimedia.contact so Wikimedia lets the downloads through; using a photo instead)")
                return False
            if r.status_code == 429 and attempt == 0:
                wait = min(int(float(r.headers.get("retry-after") or 30)), 75)
                print(f"    (Commons is throttling downloads; waiting {wait}s)")
                time.sleep(wait)
                continue
            r.raise_for_status()
            got = 0
            with open(path, "wb") as h:
                for chunk in r.iter_content(1 << 16):
                    got += len(chunk)
                    if got > CLIP_MAX_BYTES:
                        raise ValueError("clip too large")
                    h.write(chunk)
            return True
    return False


def find_clip(vis, path, used):
    """Footage for a 'clip' chapter -> {'path','label','credit'} or None (caller falls back to a still).
    1) the spec's own file (footage you have the right to use): vis.file under content/, + vis.credit;
    2) a free Commons clip that NAMES the query's subject, matches at least half its words, and is
       recent (vis.since, default: this year or last) - old footage of a different strike or flood
       under today's narration would mislead."""
    own = vis.get("file")
    if own:
        p = own if os.path.isabs(own) else os.path.join(ROOT, "content", own)
        if os.path.exists(p):
            credit = (vis.get("credit") or "").strip()
            return {"path": p, "start": vis.get("start"), "label": f"VIDEO: {credit}" if credit else "",
                    "credit": {"by": credit, "title": os.path.basename(p), "license": vis.get("license") or "",
                               "url": vis.get("url") or ""} if credit else None}
        print(f"    (clip file not found: {own})")

    q = vis["query"]
    names, want = name_words(q), _stems(q)
    need = max(1, -(-len(want) // 2))
    this_year = time.gmtime().tm_year
    since = int(vis.get("since") or this_year - 1)
    try:
        cands = commons_clips(q)
    except Exception as e:
        print(f"    (Commons video search failed: {str(e)[:60]})")
        return None
    best = None
    for c in cands:
        text = f"{c['title']} {c['desc']}"
        if c["title"] in used or (names and not names_match(text, names)):
            continue
        score = len(want & _stems(text))
        if score < need or not (4 <= c["duration"] <= 1800) or c["height"] < 360:
            continue
        if not c["year"] or c["year"] < since:
            continue
        if best is None or (score, c["year"]) > best[0]:          # ties keep Commons' rank order
            best = ((score, c["year"]), c)
    if not best:
        return None
    c = best[1]
    src = _clip_source_url(c)
    try:
        if not src or not _download_commons(src, path):
            return None
    except Exception as e:
        print(f"    (clip download failed: {str(e)[:60]})")
        return None
    used.add(c["title"])
    print(f"    news clip: {c['title'][:70]} ({c['year']}, {c['license']}, matched {best[0][0]}/{len(want)})")
    file_tag = "FILE · " if c["year"] < this_year else ""
    return {"path": path, "start": None,
            "label": f"{file_tag}VIDEO: {c['by']} · {c['year']} · {c['license']}",
            "credit": {"by": c["by"], "title": c["title"], "license": c["license"], "url": c["page"]}}


def _clip_start(clip_dur, need):
    """Skip opening slates/titles (~12% in) but keep enough runway for the chapter."""
    if clip_dur <= need + 1:
        return 0.0
    return max(0.0, min(max(2.0, clip_dur * 0.12), clip_dur - need - 0.5))


def _probe_size(path):
    out = subprocess.check_output(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height",
         "-of", "csv=p=0", path], text=True, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW).strip()
    w, h = (int(x) for x in out.split(",")[:2])
    return w, h


CLIP_CENTER = 0.41   # where a landscape clip's picture sits: clear of the header above and the captions below


def clip_layout(path):
    """ffmpeg filter for a news clip -> [bg] at 1080x1920, plus the top of the picture (for the credit).
    Vertical clips fill the frame. Landscape ones go in a 4:3 window (a slight centre zoom of 16:9,
    so faces stay big) over a blurred, darkened copy of the same footage - the familiar news-reel look."""
    cw, ch = _probe_size(path)
    a = cw / ch
    if a < 0.75:
        return (f"[0:v]fps=30,scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1[bg]",
                int(H * SAFE_TOP) + 110)
    fa = min(a, 4 / 3) if a >= 1 else a
    fh = int(round(W / fa / 2)) * 2
    fy = int(H * CLIP_CENTER - fh / 2)
    fc = (f"[0:v]fps=30,split=2[cb][cf];"
          f"[cb]scale=270:480:force_original_aspect_ratio=increase,crop=270:480,boxblur=10:2,"
          f"scale={W}:{H},eq=brightness=-0.22:saturation=0.8[cbg];"
          f"[cf]scale={W}:{fh}:force_original_aspect_ratio=increase,crop={W}:{fh},setsar=1[cfg];"
          f"[cbg][cfg]overlay=0:{fy},setsar=1[bg]")
    return fc, fy + 18


def overlay_with_label(brand_png, label, y, out):
    """The brand header plus a small credit tag ('VIDEO: VOA · 2026 · Public domain')."""
    img = Image.open(brand_png).convert("RGBA")
    if label:
        d = ImageDraw.Draw(img)
        try:
            f = ImageFont.truetype("C:/Windows/Fonts/Poppins-SemiBold.ttf", 24)
        except Exception:
            f = font(24)
        label = label if len(label) <= 64 else label[:63] + "…"
        tb = d.textbbox((0, 0), label, font=f)
        x, pad = 28, 12
        d.rounded_rectangle([x, y, x + tb[2] - tb[0] + 2 * pad, y + tb[3] - tb[1] + 2 * pad],
                            radius=10, fill=(0, 0, 0, 150))
        d.text((x + pad - tb[0], y + pad - tb[1]), label, font=f, fill=(255, 255, 255, 235))
    img.save(out)
    return out


COVER_SECS = 1.8   # opening card (also the Facebook thumbnail)
END_SECS = 2.2     # closing brand card
SEG_ENCODE = ["-r", "30", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-video_track_timescale", "30000",
              "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2"]


def _source_names(post, n=2):
    names = []
    for s in post.get("sources") or []:
        name = ((s.get("name") if isinstance(s, dict) else str(s)) or "").split("(")[0].strip()
        if name and name not in names:
            names.append(name)
    return names[:n]


def cover_points(spec):
    """2-3 key facts for the lower half of the cover (the card engine shows them only where the cover
    would otherwise look empty): the spec's cover.points, else the short key-fact lines of the post body."""
    cover = spec.get("cover") or {}
    points = [str(p).strip() for p in (cover.get("points") or []) if str(p).strip()]
    if not points:
        body = str((spec.get("post") or {}).get("body") or "")
        lines = [ln.strip(" -•*\t") for ln in re.split(r"\n+|(?<=[.!?])\s+", body)]
        points = [ln.rstrip(".") for ln in lines if 12 <= len(ln) <= 90]
    return points[:3]


def cover_subjects(spec, headline):
    """What the cover may show, best first: its own subject; when no free photo shows that, what a model suggests
    for this headline (asked only then); last, the first chapters' subjects."""
    cover = spec.get("cover") or {}
    own = (cover.get("query") or "").strip()
    if own:
        yield own
    try:
        import resolver
        ideas = resolver.suggest_slide_pictures(headline, cover.get("subline") or headline, avoid=[own]).get("best") or []
    except Exception as e:
        print(f"    (no picture ideas for the cover: {str(e)[:60]})")
        ideas = []
    yield from [idea["subject"] for idea in ideas[:3]]
    yield from [c["visual"]["query"] for c in spec["chapters"][:3] if c["visual"].get("query")]


def render_cover(spec, work, used=None, photos=None):
    """Opening frame + thumbnail, drawn by the SAME card engine as the daily image posts
    (src/cardEngine.ts, 9:16 'story' format, via scripts/render_assets.py) so a Deep Dive looks like
    a GreaterNews card in the feed. Needs a built dist/. Returns the PNG path, or None (the build
    carries on without a cover)."""
    cover = spec.get("cover") or {}
    headline = (cover.get("headline") or "").strip()
    if not headline:
        print("  (no cover headline in spec - skipping the cover card)")
        return None
    query = (cover.get("query") or "").strip()
    photo_url, jpg = None, os.path.join(work, "cover_photo.jpg")
    if used is not None:
        used |= set(cover.get("reject") or [])
    credit, tried = None, set()
    for q in cover_subjects(spec, headline):
        if q.lower() in tried:
            continue
        tried.add(q.lower())
        credit = find_still(q, jpg, headline, headline, used)
        if credit is not None:
            query = q
            break
    spec["_cover"] = {"query": query, "source": (credit or {}).get("url") or ""}
    if credit is not None:
        if photos is not None:
            photos.append(credit)
        with Image.open(jpg) as im:
            im = im.convert("RGB")
            im.thumbnail((1600, 1600))
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=88)
        photo_url = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()

    label = f"ddcover-{spec['slug']}"
    card_spec = os.path.join(ROOT, "content", f"cards_{label}.json")
    out_dir = os.path.join(ROOT, "content", label)
    names = _source_names(spec.get("post") or {})
    card = {"slug": "cover", "template": "headline", "headline": headline,
            "subline": cover.get("subline", ""), "highlight": cover.get("highlight", ""),
            "points": cover_points(spec),
            "footer": ("Source: " + " / ".join(names)) if names else "",
            "dim": cover.get("dim", 0.3), "formats": ["story"], "video": False,
            "photoUrl": photo_url, "articleUrl": None, "photoQuery": None if photo_url else (query or None)}
    with open(card_spec, "w", encoding="utf-8") as h:
        json.dump({"date": label, "cards": [card]}, h, ensure_ascii=False)
    try:
        p = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "render_assets.py"), label],
                           cwd=ROOT, capture_output=True, text=True, timeout=300,
                           stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
        png = os.path.join(out_dir, "assets", "cover_9x16.png")
        if not os.path.exists(png):
            print(f"  (cover render failed - continuing without it: {(p.stdout or p.stderr or '').strip()[-160:]})")
            return None
        dst = os.path.join(work, "cover.png")
        shutil.copy(png, dst)
        return dst
    except Exception as e:
        print(f"  (cover render failed - continuing without it: {e})")
        return None
    finally:
        try:
            os.remove(card_spec)
        except OSError:
            pass
        shutil.rmtree(out_dir, ignore_errors=True)


def end_card(path):
    """Closing brand card: GN badge, wordmark, tagline — matches the sign-off line."""
    img = Image.new("RGB", (W, H), (6, 6, 6))
    glow = Image.new("L", (W, H), 0)
    ImageDraw.Draw(glow).ellipse([int(W * 0.05), int(H * 0.26), int(W * 0.95), int(H * 0.66)], fill=60)
    img.paste(Image.new("RGB", (W, H), (243, 196, 87)), (0, 0), glow.filter(ImageFilter.GaussianBlur(170)))
    d = ImageDraw.Draw(img)
    cx, s = W // 2, 250
    by = int(H * 0.36)
    d.rounded_rectangle([cx - s // 2, by, cx + s // 2, by + s], radius=int(s * 0.24),
                        outline=(255, 255, 255), width=8, fill=(14, 14, 16))
    try:
        logo = Image.open(LOGO).convert("RGBA")
        logo.thumbnail((int(s * 0.68), int(s * 0.68)))
        img.paste(logo, (cx - logo.width // 2, by + (s - logo.height) // 2), logo)
    except Exception:
        d.text((cx, by + s // 2), "GN", font=font(int(s * 0.42)), fill=(243, 196, 87), anchor="mm")
    y = by + s + 90
    d.text((cx, y), "G R E A T E R N E W S", font=font(58), fill=(255, 255, 255), anchor="mm")
    d.line([cx - 90, y + 70, cx + 90, y + 70], fill=(243, 196, 87), width=5)
    d.text((cx, y + 150), "News You Can Trust", font=font(64), fill=(243, 196, 87), anchor="mm")
    try:
        small = ImageFont.truetype("C:/Windows/Fonts/Poppins-Medium.ttf", 40)
    except Exception:
        small = font(40)
    d.text((cx, y + 250), "Follow for more Deep Dives", font=small, fill=(200, 200, 200), anchor="mm")
    img.save(path)


def still_segment(png, secs, out, zoom=0.04):
    """A short silent clip of one image with a gentle push-in (the music bed plays over it)."""
    n = max(1, int(secs * 30))
    fc = (f"[0:v]scale=2160:3840,zoompan=z='1+{zoom}*on/{n}':d={n}:x='iw/2-(iw/zoom/2)':"
          f"y='ih/2-(ih/zoom/2)':s={W}x{H}:fps=30,setsar=1[v]")
    ffmpeg(["-i", png, "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-t", f"{secs:.3f}",
            "-filter_complex", fc, "-map", "[v]", "-map", "1:a"] + SEG_ENCODE + [out])
    return out


def ffmpeg(args, cwd=None):
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error"] + args, check=True, cwd=cwd,
                   stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)


def concat_reencode(segments, out):
    """Join segments by decoding + re-encoding as ONE continuous stream (concat filter), so the
    audio has no click at the joins (stream-copy of AAC pops at each boundary)."""
    ins = []
    for s in segments:
        ins += ["-i", s]
    streams = "".join(f"[{i}:v:0][{i}:a:0]" for i in range(len(segments)))
    fc = f"{streams}concat=n={len(segments)}:v=1:a=1[v][a]"
    ffmpeg(ins + ["-filter_complex", fc, "-map", "[v]", "-map", "[a]",
                  "-r", "30", "-c:v", "libx264", "-crf", "20", "-pix_fmt", "yuv420p",
                  "-video_track_timescale", "30000",
                  "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2", out])


def track_credit(music):
    """The credit a music file's licence asks for (tracks.json "credit"), or ""."""
    if not music or music == "generated":
        return ""
    try:
        tracks = json.load(open(os.path.join(ROOT, "public", "music", "tracks.json"), encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    return next((str(t.get("credit") or "") for t in tracks if isinstance(t, dict) and t.get("file") == music), "")


def real_track(music, mood, seed=""):
    """A real music file from public/music/ for the bed. 'generated' (the old synthesized pad, which
    viewers heard as a hum) now means: a track whose tracks.json mood fits, else no music at all."""
    if music and music != "generated":
        return music if os.path.exists(os.path.join(ROOT, "public", "music", music)) else None
    try:
        tracks = json.load(open(os.path.join(ROOT, "public", "music", "tracks.json"), encoding="utf-8"))
    except (OSError, ValueError):
        return None
    family = {"documentary": ["documentary", "newsroom", "calm"], "newsroom": ["newsroom", "documentary"],
              "calm": ["calm", "documentary"], "uplift": ["uplift", "afro", "anthem"]}.get(mood, [mood])
    for want in family:
        fits = [t["file"] for t in tracks if isinstance(t, dict) and t.get("file") and
                str(t.get("mood", "")).lower() == want and os.path.exists(os.path.join(ROOT, "public", "music", t["file"]))]
        if fits:
            return fits[sum(map(ord, seed + mood)) % len(fits)]   # stories vary the track
    return None


def add_music(video_in, out_path, music):
    """Mix a bed under the voice. music='generated' synthesizes a calm pad; otherwise it's a file
    name in public/music/. Bed is low + faded so narration stays clear."""
    dur = duration(video_in)
    if music == "generated":
        # A-minor pad (110/C/E/A) with a slow ~16s swell so it breathes; low-passed + unobtrusive.
        chord = "0.30*sin(2*PI*110*t)+0.22*sin(2*PI*130.81*t)+0.20*sin(2*PI*164.81*t)+0.16*sin(2*PI*220*t)"
        expr = f"({chord})*(0.82+0.18*sin(2*PI*0.06*t))"
        bed_in = ["-f", "lavfi", "-i", f"aevalsrc={expr}:s=48000:d={dur:.2f}"]
        pre = "lowpass=f=850,"
    else:
        bed_in = ["-stream_loop", "-1", "-i", os.path.join(ROOT, "public", "music", music)]
        pre = ""
    fade_out = max(0.0, dur - 1.5)
    fc = (
        f"[1:a]{pre}afade=t=in:st=0:d=1.5,afade=t=out:st={fade_out:.2f}:d=1.5,volume=0.24,"
        "aformat=channel_layouts=stereo:sample_rates=48000[bed];"
        "[0:a][bed]amix=inputs=2:duration=first:normalize=0[a]"
    )
    ffmpeg(["-i", video_in] + bed_in + ["-t", f"{dur:.2f}", "-filter_complex", fc,
            "-map", "0:v", "-map", "[a]", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
            "-ar", "48000", "-ac", "2", out_path])


def soft_photo(im):
    """A photo across the width of the frame over a blurred, darker copy of itself, its top and bottom edges
    faded into the copy (hard edges looked like a mistake). Twice the frame's size, for a smooth zoom."""
    big_w, big_h = 2 * W, 2 * H
    back = ImageOps.fit(im, (W // 4, H // 4)).filter(ImageFilter.GaussianBlur(14)).point(lambda v: int(v * 0.8))
    canvas = back.resize((big_w, big_h), Image.BICUBIC)
    grow = min(1.35, max(1.0, im.width / im.height / 1.2))   # a very wide one is brought closer
    front = im.resize((round(big_w * grow), round(big_w * grow * im.height / im.width)), Image.LANCZOS)
    left = (front.width - big_w) // 2
    front = front.crop((left, 0, left + big_w, front.height))
    fade = min(220, front.height // 5)
    edge = Image.new("L", (1, front.height), 255)
    for y in range(fade):
        shade = round(255 * (0.5 - 0.5 * math.cos(math.pi * y / fade)))
        edge.putpixel((0, y), shade)
        edge.putpixel((0, front.height - 1 - y), shade)
    canvas.paste(front, (0, round(big_h * 0.44 - front.height / 2)), edge.resize(front.size))
    return canvas


def photo_layout(asset, ready, i, dur):
    """(ffmpeg input, filter) that shows a photo for `dur` seconds: a wide one is panned across, a phone-shaped
    one fills the frame, anything else (squares, headshots, small pictures) is shown whole with soft edges."""
    with Image.open(asset) as opened:
        im = opened.convert("RGB")
    shape = im.width / im.height
    if shape > 1.2 and im.height >= 800:   # smaller ones turned to mush when blown up to the full height
        p = f"min(1,t/{dur:.3f})"
        ease = f"(0.5-0.5*cos(PI*{p}))"    # ease in and out, across 70% of the width, left and right in turn
        x = f"(iw-2160)*(0.5{'+' if i % 2 == 0 else '-'}0.7*({ease}-0.5))"
        return (["-loop", "1", "-i", asset],
                f"[0:v]scale=-2:3840,crop=2160:3840:x='{x}':y=0,scale={W}:{H},setsar=1[bg]")
    fills = shape <= 0.68 and im.height >= 800
    # Tall crops keep more of the top, where the heads are.
    (ImageOps.fit(im, (2 * W, 2 * H), Image.LANCZOS, centering=(0.5, 0.35)) if fills else soft_photo(im)).save(ready, quality=95)
    frames = max(1, int(dur * 30))
    peak = 0.15 if fills else 0.22
    ease = f"(1-pow(1-min(1,on/{max(1, frames - 1)}),2))"
    z = f"(1+{peak}*{ease})" if i % 2 == 0 else f"({1 + peak}-{peak}*{ease})"
    return (["-i", ready], f"[0:v]zoompan=z='{z}':d={frames}:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
                           f":s={W}x{H}:fps=30,setsar=1[bg]")


def pick_visual(vis, base, line, story, dur, used_clips, used, credits, photos):
    """(kind, file, clip, source) for a chapter: what the spec asks for; for a b-roll chapter then another
    filmed subject for the same line (people watch moving pictures far more than photos); then a photo of
    it; then whatever else a model suggests. Every pick is looked at first. The file is None when nothing fits. vis["reject"]: pictures the editor turned down in an earlier build, vis["why"]: the editor's reason."""
    used |= set(vis.get("reject") or [])
    used_clips |= set(vis.get("reject") or [])
    why = (vis.get("why") or "").strip()
    seen_line = line + (f" (The editor turned down the last picture for this: {why})" if why else "")

    def still(q):
        credit = find_still(q, base + ".jpg", seen_line, story, used)
        if credit is None:
            return None
        photos.append(credit)
        return "still", base + ".jpg", None, credit["url"]

    def broll(q):
        link = pexels_video(q, base + ".mp4", seen_line, story, used)
        return ("broll", base + ".mp4", None, link) if link else None

    q = vis["query"]
    if vis["type"] == "clip":
        clip = find_clip(vis, base + ".clip", used_clips)
        if clip:
            start = clip["start"] if clip["start"] is not None else _clip_start(duration(clip["path"]), dur)
            # The owner's own file and newsroom footage were chosen for this chapter already.
            if vis.get("file") or looks_right(clip["path"], q, seen_line, story, times=(start + 1, start + dur / 2)):
                if clip["credit"]:
                    credits.append(clip["credit"])
                return "clip", clip["path"], clip, (clip["credit"] or {}).get("title") or clip["path"]
    found = broll(q) if vis["type"] == "broll" else still(q)
    if found:
        return found
    try:
        import resolver
        fresh = resolver.suggest_slide_pictures(story, line, avoid=[q], why=why)
    except Exception as e:
        print(f"    (no fresh picture ideas: {str(e)[:60]})")
        fresh = {}
    tries = []
    if vis["type"] == "broll":   # another filmed subject first, then a photo of this one
        tries = [("broll", subject) for subject in (fresh.get("broll") or [])[:3]] + [("photo", q)]
    tries += [(idea["kind"], idea["subject"]) for idea in (fresh.get("best") or [])[:4]]
    for kind, subject in dict.fromkeys(tries):
        found = broll(subject) if kind == "broll" else still(subject)
        if found:
            if subject != q:
                print(f"    chapter picture: '{subject}' instead of '{q}'")
            return found
    return vis["type"], None, None, ""


def build(spec):
    slug = spec["slug"]
    for old in glob.glob(os.path.join(tempfile.gettempdir(), "gn-dd-*")):
        shutil.rmtree(old, ignore_errors=True)  # clear leftover temp dirs from past builds
    work = tempfile.mkdtemp(prefix="gn-dd-")
    os.makedirs(OUT_DIR, exist_ok=True)
    shutil.copy(POPPINS_BOLD, os.path.join(work, "Poppins-Bold.ttf"))
    brand = os.path.join(work, "brand.png")
    brand_header(brand)
    cap_style = "word" if spec.get("captions", "word") == "word" else caption_look(spec)   # "highlight": they take turns
    print(f"  captions: {cap_style}")
    voice = spec.get("voice", "elevenlabs")
    groq_voice = spec.get("groq_voice") or "hannah"   # Deep Dives are read by a woman's voice (owner, Dec 26)
    cache, segments = {}, []
    used_clips, credits = set(), []   # don't reuse one clip twice; credit every clip in the post
    used, photos = set(), []          # the same for photos and stock clips
    story = (spec.get("cover") or {}).get("headline") or spec.get("title") or slug
    at, shown_at = 0.0, []            # when each chapter is on screen, so the reviewer sees every one

    # Opening card — the same design as the daily image posts; also saved as the video thumbnail.
    cover = render_cover(spec, work, used, photos)
    if cover:
        at += COVER_SECS
        shutil.copy(cover, os.path.join(OUT_DIR, f"{slug}_cover.png"))
        segments.append(still_segment(cover, COVER_SECS, os.path.join(work, "seg_cover.mp4")))
        print(f"  cover card OK -> content/deep-dive/{slug}_cover.png")

    # Guarantee the spoken brand sign-off closes every deep dive
    chapters = spec["chapters"]
    sign_off = "Follow GreaterNews, news you can trust."
    if chapters and "greaternews" not in chapters[-1]["say"].lower():
        chapters[-1]["say"] = chapters[-1]["say"].rstrip().rstrip(".") + ". " + sign_off

    voiced, spec["voice_used"] = voice_chapters(chapters, work, voice, groq_voice)
    # Real footage of the story from newsrooms that license it for reuse (news_footage.py: Creative
    # Commons newsroom videos such as 3News's): chapters it fits show it ahead of Commons clips, stock and
    # stills, credited in the post like any clip.
    try:
        import news_footage
        for i, f in news_footage.footage_for_deep_dive(spec, log=print).items():
            turned_down = chapters[i]["visual"].get("reject") or [] if i < len(chapters) else []
            if i < len(chapters) and not chapters[i]["visual"].get("file") and os.path.basename(f["path"]) not in turned_down:
                chapters[i]["visual"] = {**chapters[i]["visual"], "type": "clip", "file": f["path"], "start": 0,
                                         "credit": f["by"], "license": f["license"], "url": f["url"]}
                print(f"  chapter {i + 1}: real footage from {f['by']} ({f['shows']})")
    except Exception as e:
        print(f"  (news footage skipped: {str(e)[:80]})")
    for i, ch in enumerate(chapters):
        mp3, words = voiced[i]
        write_ass(digitize_words(words), os.path.join(work, f"cap{i:02d}.ass"), cap_style)
        dur = duration(mp3) + 0.3   # a breath between chapters; the voice's own silence is cut

        vis = ch["visual"]
        key = (vis["type"], vis["query"], vis.get("file"))
        if key not in cache:
            cache[key] = pick_visual(vis, os.path.join(work, f"a{len(cache)}"), ch["say"], story, dur,
                                     used_clips, used, credits, photos)
        kind, asset, clip, source = cache[key]
        if not asset:   # nothing fits: the cover's photo, or the last chapter's, rather than a black screen
            cover_photo = os.path.join(work, "cover_photo.jpg")
            asset = cover_photo if os.path.exists(cover_photo) else next(
                (a for k, a, _c, _s in reversed(list(cache.values())) if k == "still" and a), None)
            kind = "still" if asset else kind
        shown_at.append({"t": round(at + dur / 2, 1), "query": vis["query"], "line": ch["say"][:120], "source": source})
        at += dur
        overlay = brand

        if kind == "clip" and asset:   # real news footage, muted under the narration
            start = clip["start"] if clip["start"] is not None else _clip_start(duration(asset), dur)
            vin = ["-ss", f"{float(start):.2f}", "-stream_loop", "-1", "-i", asset]
            bg_fc, label_y = clip_layout(asset)
            # No credit tag on screen (owner, Dec 21); every clip is credited in the post text (_credits.json).
            overlay = overlay_with_label(brand, "", label_y, os.path.join(work, f"ovl{i:02d}.png"))
        elif kind == "broll" and asset:
            vin = ["-stream_loop", "-1", "-i", asset]
            bg_fc = f"[0:v]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1[bg]"
        elif asset:
            vin, bg_fc = photo_layout(asset, os.path.join(work, f"photo{i:02d}.jpg"), i, dur)
        else:
            vin = ["-f", "lavfi", "-i", f"color=c=0x0b0b0d:s={W}x{H}:r=30"]
            bg_fc = f"[0:v]scale={W}:{H},setsar=1[bg]"
        fc = (
            f"{bg_fc};"
            f"[bg][1:v]overlay=0:0[hb];"
            f"[hb]subtitles=cap{i:02d}.ass:fontsdir=.[v];"
            f"[2:a]apad[aud]"  # pad voice with silence to the full clip length (a == v)
        )
        args = vin + ["-loop", "1", "-i", overlay, "-i", mp3, "-t", f"{dur:.3f}", "-filter_complex", fc,
                      "-map", "[v]", "-map", "[aud]",
                      "-r", "30", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-video_track_timescale", "30000",
                      "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
                      os.path.join(work, f"seg{i:02d}.mp4")]
        ffmpeg(args, cwd=work)
        segments.append(os.path.join(work, f"seg{i:02d}.mp4"))
        shown = kind + ("" if kind == vis["type"] else f" (no matching {vis['type']})")
        print(f"  chapter {i} ({shown}: {vis['query']}) {'OK' if asset else 'NO ASSET'} -> {dur:.1f}s")

    end_png = os.path.join(work, "end.png")
    end_card(end_png)
    segments.append(still_segment(end_png, END_SECS, os.path.join(work, "seg_end.mp4"), zoom=0.02))

    out = os.path.join(OUT_DIR, f"{slug}_9x16.mp4")
    music = real_track(spec.get("music"), spec.get("mood") or "documentary", slug)
    print(f"  music: {music or 'none (voice only)'}")
    if music:
        concat_tmp = os.path.join(work, "concat.mp4")
        concat_reencode(segments, concat_tmp)
        add_music(concat_tmp, out, music)
    else:
        concat_reencode(segments, out)
    # Footage credits for the post text (deep_dive_publish.py) - rewritten every build so a rebuild
    # without clips doesn't leave stale credits behind.
    with open(os.path.join(OUT_DIR, f"{slug}_credits.json"), "w", encoding="utf-8", newline="\n") as h:
        json.dump({"footage": credits, "photos": photos, "music": track_credit(music), "captions": cap_style, "chapters": shown_at,
                   "cover": spec.get("_cover") or {}}, h,
                  indent=2, ensure_ascii=False)
    level(out)   # as loud as the news Reels (loudness.py)
    print(f"Done: {out}  ({duration(out):.1f}s)")
    shutil.rmtree(work, ignore_errors=True)  # free the temp assets/segments


if __name__ == "__main__":
    spec_path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(OUT_DIR, "spec.json")
    build(json.load(open(spec_path, encoding="utf-8")))
