"""Text the voice engine reads correctly. Groq's Orpheus voice garbles digits: "11th National Delegates
Congress" came out as "one, one thank this", "a 2.2-kilometre runway" as "twenty-two kilometre", and some
dollar amounts were dropped (Dec 2026 review). So before any narration is voiced, numbers, money,
percentages, ordinals, decimals, years, scores and common units are spelled out as a newsreader says them.

    from speakable import speakable
    speakable("Vanderpuye polled 5,418 votes (61%) at the 11th congress; GH¢114.1bn for pay.")
    -> "Vanderpuye polled five thousand four hundred and eighteen votes (sixty-one percent) at the
        eleventh congress; one hundred and fourteen point one billion cedis for pay."

Run it to see the self-test: python scripts/speakable.py
"""

import io
import re
import wave

ONES = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve",
        "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen"]
TENS = ["", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]
SCALES = [(10 ** 12, "trillion"), (10 ** 9, "billion"), (10 ** 6, "million"), (1000, "thousand")]
ORDINAL_FIX = {"one": "first", "two": "second", "three": "third", "five": "fifth", "eight": "eighth", "nine": "ninth",
               "twelve": "twelfth"}


def _under_100(n):
    if n < 20:
        return ONES[n]
    return TENS[n // 10] + ("-" + ONES[n % 10] if n % 10 else "")


def _under_1000(n):
    hundreds, rest = divmod(n, 100)
    if not hundreds:
        return _under_100(rest)
    return ONES[hundreds] + " hundred" + (" and " + _under_100(rest) if rest else "")


def int_words(n):
    """Cardinal in British English: 5418 -> 'five thousand four hundred and eighteen'."""
    if n < 0:
        return "minus " + int_words(-n)
    if n < 1000:
        return _under_1000(n)
    parts = []
    for value, name in SCALES:
        if n >= value:
            count, n = divmod(n, value)
            parts.append(f"{int_words(count)} {name}")
    if n:
        parts.append(("and " if n < 100 else "") + _under_1000(n))
    return " ".join(parts)


def number_words(text):
    """'5,418' / '2.2' / '114.1' -> words (decimals read digit by digit: 'two point two')."""
    text = text.replace(",", "")
    if "." in text:
        whole, frac = text.split(".", 1)
        return f"{int_words(int(whole or 0))} point " + " ".join(ONES[int(d)] for d in frac if d.isdigit())
    return int_words(int(text))


def ordinal_words(n):
    words = int_words(n)
    head, sep, last = words.rpartition(" ") if " " in words else ("", "", words)
    if "-" in last:
        a, b = last.rsplit("-", 1)
        last = a + "-" + ORDINAL_FIX.get(b, b + "th")
    elif last.endswith("y"):
        last = last[:-1] + "ieth"
    else:
        last = ORDINAL_FIX.get(last, last + "th")
    return (head + sep + last) if head else last


def year_words(n):
    """2027 -> 'twenty twenty-seven', 2005 -> 'two thousand and five', 1990 -> 'nineteen ninety'."""
    if 2000 <= n <= 2009:
        return "two thousand" + (f" and {ONES[n % 10]}" if n % 10 else "")
    hi, lo = divmod(n, 100)
    return f"{_under_100(hi)} {'hundred' if lo == 0 else ('oh ' + ONES[lo] if lo < 10 else _under_100(lo))}"


CURRENCIES = [  # symbol/code before the amount, (unit, sub-unit)
    (r"(?:GH¢|GH₵|GHS\s?|GHC\s?|¢|₵)", ("cedis", "pesewas")),
    (r"(?:US\$|USD\s?|\$)", ("dollars", "cents")),
    (r"(?:€|EUR\s?)", ("euros", "cents")),
    (r"(?:£|GBP\s?)", ("pounds", "pence")),
]
SCALE_WORDS = {"bn": "billion", "billion": "billion", "b": "billion", "m": "million", "mn": "million",
               "million": "million", "k": "thousand", "thousand": "thousand", "tn": "trillion", "trillion": "trillion"}
NUM = r"\d[\d,]*(?:\.\d+)?"
MONTHS = "January|February|March|April|May|June|July|August|September|October|November|December"


def _money(match, unit, sub):
    amount, scale = match.group(1), (match.group(2) or "").lower()
    if scale:
        return f"{number_words(amount)} {SCALE_WORDS[scale]} {unit}"
    amount = amount.replace(",", "")
    # "the GH¢5 note", "a $1 coin", "one cedi": singular unit
    after = match.string[match.end():match.end() + 8].lower()
    single = unit[:-1] if unit.endswith("s") else unit
    if "." in amount:
        whole, frac = amount.split(".", 1)
        cents = int((frac + "0")[:2])
        return f"{int_words(int(whole or 0))} {unit}" + (f" {int_words(cents)} {sub}" if cents else "")
    if int(amount) == 1 or re.match(r"\s*(note|coin|bill)s?\b", after):
        return f"{int_words(int(amount))} {single}"
    return f"{int_words(int(amount))} {unit}"


def speakable(text):
    """Spell out what the voice engine misreads. Leaves the words of the sentence alone."""
    t = text or ""
    for symbol, (unit, sub) in CURRENCIES:
        t = re.sub(rf"{symbol}\s?({NUM})(?:\s?(bn|billion|tn|trillion|mn|million|m|k|thousand|b)\b)?",
                   lambda m, u=unit, s=sub: _money(m, u, s), t, flags=re.I)
    # dates: "December 18" / "18 December" -> "December eighteenth"
    t = re.sub(rf"\b({MONTHS})\s+(\d{{1,2}})\b(?!,?\d)", lambda m: f"{m.group(1)} {ordinal_words(int(m.group(2)))}", t)
    t = re.sub(rf"\b(\d{{1,2}})\s+({MONTHS})\b", lambda m: f"the {ordinal_words(int(m.group(1)))} of {m.group(2)}", t)
    t = re.sub(r"\b(?:the\s+)?the\s+", lambda m: m.group(0) if m.group(0).count("the") < 2 else "the ", t)   # "on the the"
    # seasons / year ranges: "2026-27" -> "twenty twenty-six to twenty-seven"
    t = re.sub(r"\b((?:19|20)\d\d)\s?[-–]\s?(\d\d)\b", lambda m: f"{year_words(int(m.group(1)))} to {_under_100(int(m.group(2)))}", t)
    # "421 billion cedis", "5 million dollars" are fine as words: only the number needs spelling
    t = re.sub(rf"({NUM})\s?(?:%|per\s?cent\b|percent\b)", lambda m: f"{number_words(m.group(1))} percent", t)
    t = re.sub(r"\b(\d+)(st|nd|rd|th)\b", lambda m: ordinal_words(int(m.group(1))), t)
    # scores: "2-0" -> "two nil" (not year ranges like 2026-27)
    t = re.sub(r"\b(\d{1,2})\s?-\s?(\d{1,2})\b(?!\s?(?:km|kilomet|percent|%))",
               lambda m: f"{int_words(int(m.group(1)))} {'nil' if m.group(2) == '0' else int_words(int(m.group(2)))}", t)
    t = re.sub(rf"({NUM})\s?(-?)\s?(km|kilometres?|kilometers?)\b", lambda m: f"{number_words(m.group(1))} kilometre{'' if m.group(2) else 's'}", t, flags=re.I)
    t = re.sub(rf"({NUM})\s?(kg|kilogrammes?|kilograms?)\b", lambda m: f"{number_words(m.group(1))} kilograms", t, flags=re.I)
    t = re.sub(rf"({NUM})\s?(MW)\b", lambda m: f"{number_words(m.group(1))} megawatts", t)
    t = re.sub(r"\b(\d{1,2})(?::(\d{2}))?\s?(am|pm|a\.m\.|p\.m\.)", lambda m: f"{int_words(int(m.group(1)))}"
               + (f" {int_words(int(m.group(2)))}" if m.group(2) and m.group(2) != "00" else "")
               + (" a.m." if m.group(3).lower().startswith("a") else " p.m."), t, flags=re.I)
    t = re.sub(r"\b(1[89]\d\d|20\d\d)\b(?![,.]\d)", lambda m: year_words(int(m.group(1))), t)   # years
    t = re.sub(NUM, lambda m: number_words(m.group(0)), t)                                    # everything else
    t = t.replace("&", " and ").replace(" vs ", " versus ").replace(" vs. ", " versus ")
    return re.sub(r"\s{2,}", " ", t).strip()


VOICE_STOP = set("the a an and or of to in on at for by with from as is are was were be it its this that has have had "
                 "will would said says".split())


def transcribe(audio, keys, filename="chunk.wav", mime="audio/wav"):
    """What the audio actually says (Groq whisper), or None when it can't be checked."""
    import requests
    for key in keys[:4]:   # one account may be at its limit for the minute
        try:
            r = requests.post("https://api.groq.com/openai/v1/audio/transcriptions", timeout=60,
                              headers={"Authorization": f"Bearer {key}"},
                              files={"file": (filename, audio, mime)},
                              data={"model": "whisper-large-v3-turbo", "response_format": "text", "language": "en"})
        except requests.RequestException:
            continue
        if r.ok:
            return r.text
    return None


def coverage(script, heard):
    """Share of the script's words found in what was heard. Names come back spelled differently
    ("Vanderpuye" -> "van der Pooyer"), so close matches count."""
    import difflib
    words = [w for w in re.findall(r"[a-z']+", speakable(script).lower()) if w not in VOICE_STOP and len(w) > 2]
    if not words:
        return 1.0
    got = re.findall(r"[a-z']+", speakable(heard or "").lower())
    hits = sum(1 for w in words if w in got or difflib.get_close_matches(w, got, n=1, cutoff=0.72))
    return hits / len(words)


def heard_coverage(audio, script, keys, filename="chunk.wav", mime="audio/wav"):
    """Share of the script's words the voice actually said. 1.0 when it can't check. Groq's Orpheus
    voice sometimes drops words or whole amounts ("Brent settled at ... on")."""
    if len([w for w in re.findall(r"[a-z']+", speakable(script).lower()) if w not in VOICE_STOP and len(w) > 2]) < 4:
        return 1.0
    heard = transcribe(audio, keys, filename, mime)
    return 1.0 if heard is None else coverage(script, heard)


# ---- word timing: captions that follow the voice ----------------------------------------------

def _key(word):
    return re.sub(r"[^a-z0-9]", "", word.lower())


def transcribe_words(audio, keys, filename="voice.wav", mime="audio/wav"):
    """Speech-to-text with each word's start time (Groq whisper): [(word, seconds)], or None."""
    import requests
    for key in keys[:4]:   # one account may be at its limit for the minute
        try:
            r = requests.post("https://api.groq.com/openai/v1/audio/transcriptions", timeout=60,
                              headers={"Authorization": f"Bearer {key}"},
                              files={"file": (filename, audio, mime)},
                              data=[("model", "whisper-large-v3-turbo"), ("response_format", "verbose_json"),
                                    ("language", "en"), ("timestamp_granularities[]", "word")])
        except requests.RequestException:
            continue
        if not r.ok:
            continue
        try:
            words = r.json().get("words") or []
        except ValueError:
            continue
        out = [(str(w.get("word", "")).strip(), float(w.get("start") or 0)) for w in words]
        return [(w, t) for w, t in out if w]
    return None


def token_map(src, dst):
    """For each script word, the index of the spoken word where it starts. speakable() turns one
    word into several ("$90.62" -> "ninety dollars sixty-two cents"): equal words anchor, and a
    changed word takes the spoken run up to the next anchor."""
    out, i, j, n, m = [], 0, 0, len(src), len(dst)
    if not m:
        return [0] * n
    while i < n:
        if j >= m:
            out.append(m - 1)
            i += 1
            continue
        if src[i].lower() == dst[j].lower() or (_key(src[i]) and _key(src[i]) == _key(dst[j])):
            out.append(j)
            i, j = i + 1, j + 1
            continue
        found = None
        for k in range(i + 1, min(n, i + 6)):
            kk = _key(src[k])
            if not kk:
                continue
            for jj in range(j, min(m, j + 30)):
                if _key(dst[jj]) == kk:
                    found = (k, jj)
                    break
            if found:
                break
        if not found:   # nothing lines up again: spread the rest evenly
            for r in range(i, n):
                out.append(min(m - 1, j + (r - i) * (m - j) // (n - i)))
            break
        k, jj = found
        for r in range(i, k):
            out.append(j + (r - i) * (jj - j) // (k - i))
        i, j = k, jj
    return out


def align_starts(tokens, heard):
    """Start time (s) of each spoken token, from speech-to-text word times. Words are matched in
    order (close spellings count: names come back spelled differently); the rest are spread between
    their matched neighbours by length. None when under half of them match."""
    import difflib
    a = [_key(t) for t in tokens]
    b = [_key(w) for w, _ in heard]
    n, m = len(a), len(b)
    if not n or not m:
        return None

    def sim(x, y):
        if not x or not y:
            return 0.0
        return 1.0 if x == y else difflib.SequenceMatcher(None, x, y).ratio()

    gap = -0.4
    score = [[0.0] * (m + 1) for _ in range(n + 1)]
    for i in range(1, n + 1):
        score[i][0] = gap * i
    for j in range(1, m + 1):
        score[0][j] = gap * j
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            s = sim(a[i - 1], b[j - 1])
            score[i][j] = max(score[i - 1][j - 1] + (2 * s - 1 if s >= 0.6 else -1.0),
                              score[i - 1][j] + gap, score[i][j - 1] + gap)
    anchors, i, j = [], n, m
    while i > 0 and j > 0:
        s = sim(a[i - 1], b[j - 1])
        if score[i][j] == score[i - 1][j - 1] + (2 * s - 1 if s >= 0.6 else -1.0):
            if s >= 0.72:
                anchors.append((i - 1, heard[j - 1][1]))
            i, j = i - 1, j - 1
        elif score[i][j] == score[i - 1][j] + gap:
            i -= 1
        else:
            j -= 1
    anchors.reverse()
    clean = []
    for idx, t in anchors:   # times must only go forward; two words at one time would start together
        if not clean or t > clean[-1][1]:
            clean.append((idx, t))
    if len(clean) < max(2, n * 0.5):
        return None
    weights = [len(_key(t)) + 2 for t in tokens]
    (i0, t0), (i1, t1) = clean[0], clean[-1]
    rate = (t1 - t0) / max(1, sum(weights[i0:i1])) if i1 > i0 else 0.06
    starts = [0.0] * n
    for idx, t in clean:
        starts[idx] = t
    for k in range(i0 - 1, -1, -1):
        starts[k] = max(0.0, starts[k + 1] - weights[k] * rate)
    for (ia, ta), (ib, tb) in zip(clean, clean[1:]):
        span, acc = sum(weights[ia:ib]) or 1, 0
        for k in range(ia + 1, ib):
            acc += weights[k - 1]
            starts[k] = ta + (tb - ta) * acc / span
    for k in range(i1 + 1, n):
        starts[k] = starts[k - 1] + weights[k - 1] * rate
    return starts


def heard_pieces(heard):
    """The heard words the way they are spoken, each with its own time. Speech-to-text gives some words together
    ("hit $6.37") with one time: their pieces share the time up to the next word by length."""
    out = []
    for i, (word, t) in enumerate(heard):
        pieces = speakable(word).split()
        weights = [len(_key(p)) + 2 for p in pieces]
        total, before = sum(weights), 0
        room = 0.08 * total   # as long as saying them takes; the rest of the gap is a pause
        if i + 1 < len(heard):
            room = max(0.0, min(room, heard[i + 1][1] - t))
        for piece, weight in zip(pieces, weights):
            out.append((piece, t + room * before / total))
            before += weight
    return out


def loudness(pcm, rate, channels=1):
    """16-bit audio -> (the level of every 10 ms, the level up to which that is silence)."""
    import numpy as np
    step = rate // 100 * channels
    samples = np.frombuffer(pcm[:len(pcm) // (2 * step) * 2 * step], dtype=np.int16).reshape(-1, step).astype(float)
    level = np.sqrt((samples ** 2).mean(axis=1))
    return level, float(np.sort(level)[int(len(level) * 0.95)]) * 0.03 if len(level) else 0.0


def starts_on_sound(starts, words, audio):
    """Word starts (seconds) put where the voice is really heard. Speech-to-text gives one line in six 0.35-0.6 s too
    early, at the start of the pause before it, so the next slide and caption came in while the last word was still
    being said. A new sentence follows a pause: its first word starts where the longest pause nearby ends. Any other
    word that starts in silence moves to the next sound. Of 48 line starts in nine narrations 12 were off by more than
    0.1 s, and none after this (Dec 26). Audio that isn't a WAV keeps the starts it has."""
    try:
        with wave.open(io.BytesIO(audio)) as w:
            if w.getsampwidth() != 2:
                return starts
            level, quiet = loudness(w.readframes(w.getnframes()), w.getframerate(), w.getnchannels())
    except (wave.Error, EOFError, ImportError):
        return starts
    pauses, begin = [], None
    for f, value in enumerate(level):
        if value <= quiet:
            begin = f if begin is None else begin
        elif begin is not None:
            if f - begin >= 15:
                pauses.append((begin, f))
            begin = None
    out = []
    for k, start in enumerate(starts):
        f = round(start * 100)
        if k and re.search(r"[.!?][\"'”’)]*$", words[k - 1]):
            near = [p for p in pauses if f - 35 <= p[1] <= f + 75]
            f = max(near, key=lambda p: p[1] - p[0])[1] if near else f
        else:
            f = next((g for g in range(f, min(len(level), f + 100)) if level[g] > quiet), f)
        out.append(max(f / 100, out[-1] + 0.08) if out else f / 100)
    return out


def word_starts(audio, text, keys, filename="voice.wav", mime="audio/wav"):
    """When each word of `text` starts in its voiced audio (the voice said speakable(text)), in
    seconds, from speech-to-text. None when it can't be worked out."""
    heard = transcribe_words(audio, keys, filename, mime)
    if not heard:
        return None
    spoken = speakable(text).split()
    starts = align_starts(spoken, heard_pieces(heard))
    if starts is None:
        return None
    starts = starts_on_sound(starts, spoken, audio)
    return [starts[j] for j in token_map(text.split(), spoken)]


if __name__ == "__main__":
    import sys
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    cases = {
        "elected at the party's 11th National Delegates Congress": "elected at the party's eleventh National Delegates Congress",
        "a 2.2-kilometre runway": "a two point two kilometre runway",
        "Vanderpuye polled 5,418 of the 8,887 valid votes, about 61 percent": "Vanderpuye polled five thousand four hundred and eighteen of the eight thousand eight hundred and eighty-seven valid votes, about sixty-one percent",
        "Public sector pay takes GH¢114.1bn": "Public sector pay takes one hundred and fourteen point one billion cedis",
        "Brent crude settled at $90.62 on December 18": "Brent crude settled at ninety dollars sixty-two cents on December eighteenth",
        "petrol to GH¢12.77 a litre": "petrol to twelve cedis seventy-seven pesewas a litre",
        "a December 2027 referendum": "a December twenty twenty-seven referendum",
        "Kotoko beat Hearts 2-0 at 5pm": "Kotoko beat Hearts two nil at five p.m.",
        "up about 6% in a week": "up about six percent in a week",
        "inflation eased to 5.4% from 5.5%": "inflation eased to five point four percent from five point five percent",
        "the 21st and 22nd of December, 1st place, 3rd round": "the twenty-first and twenty-second of December, first place, third round",
        "in 2005 and 1990": "in two thousand and five and nineteen ninety",
        "US$13 million": "thirteen million dollars",
    }
    bad = 0
    for given, want in cases.items():
        got = speakable(given)
        ok = got == want
        bad += not ok
        print(("ok  " if ok else "FAIL"), given, "->", got)
    src = "Brent settled at $90.62 on December 18 after 1 January".split()
    dst = speakable(" ".join(src)).split()
    got = [dst[j] for j in token_map(src, dst)]
    want = ["Brent", "settled", "at", "ninety", "on", "December", "eighteenth", "after", "the", "January"]
    ok = got == want
    bad += not ok
    print(("ok  " if ok else "FAIL"), "token_map ->", got)
    # "hit $6.37" comes back as one word: "six" must still start after "hit", and before "billion"
    heard = [("bill", 1.6), ("hit $6.37", 1.86), ("billion", 3.38), ("in", 3.94)]
    times = align_starts("bill hit six point three seven billion in".split(), heard_pieces(heard))
    ok = all(b - a > 0.1 for a, b in zip(times, times[1:])) and times[1] == 1.86 and times[6] == 3.38
    bad += not ok
    print(("ok  " if ok else "FAIL"), "words heard together ->", [round(t, 2) for t in times])
    # A second of sound, half a second of silence, a second of sound, and a short pause before the last word. "During"
    # was put into the pause, "and" at the start of the short one.
    pcm = b"".join((b"\x00\x20\x00\xe0" if loud else b"\x00\x00\x00\x00") * (rate_ms * 8)
                   for loud, rate_ms in ((1, 1000), (0, 500), (1, 1000), (0, 200), (1, 600)))
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(pcm)
    got = starts_on_sound([0.0, 0.7, 1.15, 1.9, 2.52], "was hit. During the and".split(), out.getvalue())
    ok = got == [0.0, 0.7, 1.5, 1.9, 2.7] and starts_on_sound([0.5], ["mp3"], b"not a wav") == [0.5]
    bad += not ok
    print(("ok  " if ok else "FAIL"), "starts on sound ->", got)
    print("all ok" if not bad else f"{bad} failed")
