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

import re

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
    for key in keys[:2]:
        try:
            r = requests.post("https://api.groq.com/openai/v1/audio/transcriptions", timeout=120,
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
    print("all ok" if not bad else f"{bad} failed")
