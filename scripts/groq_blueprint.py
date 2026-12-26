"""The GreaterNews blueprint: Claude's own past work, used to teach the Groq fallback the house pattern.

Every pack Claude wrote (content/greaternews_<label>.md + cards_<label>.json) pairs the research
desk's checked facts ("Verification notes") with the finished Facebook / X / Instagram / WhatsApp posts
and the card (with the video script for the lead). groq_news.py shows Groq one of these real examples
from the same kind of story before it writes, plus the written pattern below. Models copy a worked
example far more faithfully than they follow rules.

    from groq_blueprint import BLUEPRINT, example_for
    text = example_for("Sports", video=False, avoid="Black Queens beat Uzbekistan")   # '' if none

Run it to see the library: python scripts/groq_blueprint.py
"""

import glob
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from supervisor import jaccard, tokens, x_length  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONTENT = os.path.join(ROOT, "content")

# The house pattern, written down from Claude's packs (Nov-Dec 2026).
BLUEPRINT = """GREATERNEWS HOUSE PATTERN (how our senior editor writes - follow it exactly):
FACEBOOK
- Line 1: ONE emoji that fits the topic + the hook as a normal sentence, never in capitals (e.g. "⛽ Petrol and LPG price floors cut for December."). A REPORTS/DEVELOPING story starts the hook with that label, the only words in capitals (e.g. "⚠️ DEVELOPING: At least 10 dead ...").
- Then 3-5 short paragraphs, one or two sentences each: who did what, where and when first; then the key numbers (old -> new, with units: GH¢12.36 a litre); one sentence that explains any jargon; what happens next ONLY if the facts say it.
- Credit claims inside the text when outlets differ ("Citi Newsroom reports..."). At most one short quote, in quotation marks, with who said it.
- Blank line, then the source line: (Source: Outlet / Outlet).
- Blank line, then 3-5 hashtags: #GreaterNews #Ghana + topic tags.
- Blank line, then a SPECIFIC question to the readers that fits the story, ending with 👇 (e.g. "Drivers and traders, what are you paying at the pump today? 👇"). Never just "What do you think?".
X: one emoji, one or two sentences with the key fact and numbers, (Source: A/B), 2-3 hashtags. 280 characters or fewer.
INSTAGRAM: a hook line with an emoji; 2-3 sentences; (Source: ...); a line of 8-12 hashtags ending #NewsYouCanTrust; then **[IMAGE SUGGESTION]** a concrete licensed image (never a victim, never AI art presented as real).
WHATSAPP: emoji + *HEADLINE IN BOLD* (WhatsApp asterisks); two short lines of the key facts and numbers (use -> for changes); (Outlet/Outlet); last line: Follow GreaterNews for more 📲
TONE: plain, exact English for busy readers. No hype words (shocking, massive, huge) on hard news. Light Ghanaian expressions (Chale, Herh!) only for sport and entertainment."""

# Facebook ranks captions with few capitals better (Meta's creator guidance, July 2025), so posts stopped
# opening with a line of capitals on Dec 25. This also turns the older posts Groq learns from into that style.
_LABEL = r"(?:UPDATE|DEVELOPING|REPORTS|BREAKING|FACT[ -]CHECK|EXPLAINER)"
_ALWAYS = {"us", "uk", "un", "eu", "au", "uae", "npp", "ndc", "osp", "gnpc", "bog", "ecg", "imf", "ai", "ceo", "mp", "gdp",
           "ecowas", "afcon", "fifa", "caf", "nhis", "lpg", "bece", "wassce", "ges", "gra", "gfa", "ghs", "tv", "nato", "opec",
           "icc", "lgbtq", "sml", "nss"}


def sentence_case(line, ref):
    """`line` in normal case when it is written in capitals: each word as the rest of the post (`ref`)
    spells it mid-sentence, lower case when the post doesn't use it. Labels (UPDATE:) stay as they are."""
    letters = [ch for ch in line if ch.isalpha()]
    if not letters or sum(ch.isupper() for ch in letters) / len(letters) < 0.6:
        return line
    forms = {}
    for sentence in re.split(r"(?<=[.!?:])\s+|\n+", ref):
        for i, w in enumerate(re.findall(r"[^\W\d_][^\W_]*", sentence)):
            if i and not (len(w) > 5 and w.isupper()):   # the first word is capitalised whatever it is
                forms.setdefault(w.lower(), {}).setdefault(w, 0)
                forms[w.lower()][w] += 1

    def word(m):
        w = m.group(0)
        seen = forms.get(w.lower())
        if seen:
            return max(seen, key=seen.get)
        return w if w.lower() in _ALWAYS else w.lower()

    lead = re.match(rf"^[^\w]*(?:{_LABEL}[^:]{{0,12}}:\s*)*", line).group(0)
    text = re.sub(r"[^\W\d_][^\W_]*", word, line[len(lead):])
    text = re.sub(r"\bGh(?=[¢₵])", "GH", text, flags=re.I)
    text = re.sub(r"^(\W*)([^\W\d_])", lambda m: m.group(1) + m.group(2).upper(), text)
    return lead + re.sub(r"([.!?]\s+)([^\W\d_])", lambda m: m.group(1) + m.group(2).upper(), text)


def normal_first_line(post, extra=""):
    """A Facebook post whose first line isn't in capitals (`extra`: more text that spells the names)."""
    first, sep, rest = (post or "").partition("\n")
    return sentence_case(first, rest + "\n" + extra) + sep + rest


POST_KEYS = {"A": "facebook", "B": "x", "C": "instagram", "D": "whatsapp"}
CARD_FIELDS = ["template", "headline", "subline", "highlight", "attribution", "chip", "statValue", "footer", "dim",
               "photoQuery", "photoFallbacks"]
VIDEO_FIELDS = ["scenes", "narration", "photoQueries", "sound"]


def bucket_of(text):
    t = (text or "").lower()
    if "sport" in t:
        return "Sports"
    if "entertain" in t or "culture" in t or "showbiz" in t:
        return "Entertainment"
    if "tech" in t:
        return "Tech"
    if "business" in t or "economy" in t:
        return "Ghana Business"
    if "world" in t or "africa" in t and "ghana" not in t:
        return "World"
    return "Ghana Politics"


def _clean(text):
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text or "")
    text = re.sub(r"\[([^\]]+)\]\(https?://[^)]+\)", r"\1", text)
    return text.strip()


def _notes(preamble):
    """The research notes before the posts, as short fact lines (sources list dropped)."""
    body = re.split(r"\*\*Sources?:?\*\*|^Sources?:", preamble, flags=re.M | re.I)[0]
    body = re.sub(r"\*\*Verification notes?:?\*\*", "", body, flags=re.I)
    lines = [_clean(re.sub(r"^\s*[-*]\s*", "", ln)) for ln in body.splitlines() if re.match(r"^\s*[-*]\s+\S", ln)]
    lines = [ln for ln in lines if ln and not ln.endswith(":") and not ln.lower().startswith(("not used", "tone", "http"))]
    if not lines:   # older packs: prose notes
        prose = _clean(" ".join(body.split()))
        lines = [s.strip() for s in re.split(r"(?<=[.!?])\s+", prose) if len(s.strip()) > 30]
    return [ln[:220] for ln in lines][:6]


def _post(text):
    text = re.sub(r"\n-{3,}\s*$", "", text.strip())
    return text.strip()


def parse_pack(path):
    """The Claude-written stories of one pack, each with its facts, posts and matching card."""
    text = open(path, encoding="utf-8").read()
    if "Groq fallback" in text[:800]:
        return []   # only Claude's work is a blueprint
    m = re.search(r"greaternews_(.+)\.md$", path)
    label = m.group(1) if m else ""
    try:
        cards = json.load(open(os.path.join(CONTENT, f"cards_{label}.json"), encoding="utf-8")).get("cards", [])
    except (OSError, ValueError):
        cards = []
    heads = list(re.finditer(r"^## STORY (\d+)\s*[:.]\s*(.+)$", text, re.M))
    out = []
    for i, h in enumerate(heads):
        end = heads[i + 1].start() if i + 1 < len(heads) else len(text)
        nxt = re.search(r"^## (?!STORY)", text[h.end():end], re.M)
        body = text[h.end(): h.end() + nxt.start()] if nxt else text[h.end():end]
        parts = re.split(r"^### ([A-F])\.[^\n]*\n", body, flags=re.M)
        story = {"label": label, "heading": h.group(2).strip(), "notes": _notes(parts[0])}
        bits = h.group(2).split(" — ")
        story["headline"] = re.sub(r"^UPDATE:\s*", "", bits[0]).strip()
        story["bucket"] = bucket_of(bits[1] if len(bits) > 1 else "")
        for letter, content in zip(parts[1::2], parts[2::2]):
            if letter in POST_KEYS:
                story[POST_KEYS[letter]] = _post(content)
        ht = tokens(story["headline"])
        best = max(cards, key=lambda c: jaccard(ht, tokens(c.get("headline", ""))), default=None)
        story["card"] = best if best and jaccard(ht, tokens(best.get("headline", ""))) >= 0.2 else None
        if all(story.get(k) for k in POST_KEYS.values()) and story["notes"]:
            out.append(story)
    return out


_library = None


def library():
    global _library
    if _library is None:
        _library = []
        for path in sorted(glob.glob(os.path.join(CONTENT, "greaternews_*.md"))):
            try:
                _library += parse_pack(path)
            except (OSError, ValueError, re.error):
                continue
    return _library


def _usable(ex, video):
    card = ex.get("card") or {}
    if not card or x_length(ex.get("x", "")) > 280:
        return False
    if video:
        return bool(card.get("scenes") and card.get("narration") and len(card["scenes"]) == len(card["narration"]))
    return True


def pick(bucket, *, video=False, avoid="", max_chars=None):
    """The most recent usable Claude example for this bucket (any bucket if none), never one about the
    story being written (it could leak facts)."""
    avoid_t = tokens(avoid)
    pool = [e for e in library() if _usable(e, video) and len(avoid_t & tokens(e["headline"])) < 2]
    same = [e for e in pool if e["bucket"] == bucket] or pool
    same.sort(key=lambda e: e["label"], reverse=True)
    for ex in same:
        if max_chars is None or len(example_text(ex, video)) <= max_chars:
            return ex
    return None


def example_text(ex, video=False):
    card = ex["card"]
    if video:
        written = {"headline": card.get("headline"), **{k: card.get(k) for k in VIDEO_FIELDS}}
    else:
        written = {k: ex[k] for k in ("facebook", "x", "instagram", "whatsapp")}
        written["facebook"] = normal_first_line(written["facebook"], " ".join(
            [str(card.get("headline") or ""), str(card.get("subline") or ""), *(card.get("narration") or []), *ex["notes"]]))
        written["card"] = {k: card.get(k) for k in CARD_FIELDS if card.get(k) not in (None, "", [])}
    return ("FACTS (from the research desk):\n" + "\n".join(f"- {n}" for n in ex["notes"]) +
            "\n\nWRITTEN BY OUR SENIOR EDITOR:\n" + json.dumps(written, ensure_ascii=False, indent=1))


def example_for(bucket, *, video=False, avoid="", max_chars=6000):
    """A ready-to-paste worked example ('' if the library has none that fits)."""
    ex = pick(bucket, video=video, avoid=avoid, max_chars=max_chars)
    if not ex:
        return ""
    kind = "video script" if video else f"{ex['bucket']} story"
    return (f"WORKED EXAMPLE - a {kind} our senior editor wrote on {ex['label']}. Copy its PATTERN (structure, "
            "tone, length, how the label, sources and numbers appear). NEVER copy its facts, names or numbers.\n\n"
            + example_text(ex, video))


# ---- lessons: Claude coaches Groq whenever Claude is working again ----------------------------------

LESSONS_PATH = os.path.join(CONTENT, "groq_lessons.json")
MAX_LESSONS = 30


def _load_lessons():
    try:
        with open(LESSONS_PATH, encoding="utf-8") as h:
            data = json.load(h)
    except (OSError, ValueError):
        data = {}
    data.setdefault("lessons", [])
    data.setdefault("coached", [])
    return data


def lessons_text(limit=10):
    """The lessons block for Groq's prompts ('' when there are none yet). Most-repeated first."""
    items = sorted(_load_lessons()["lessons"], key=lambda x: x.get("date", ""), reverse=True)   # newest first...
    items = sorted(items, key=lambda x: -x.get("count", 1))[:limit]                               # ...within count
    if not items:
        return ""
    return ("LESSONS FROM OUR EDITOR-IN-CHIEF (Claude reviewed earlier Groq-written posts; never repeat these "
            "mistakes):\n" + "\n".join(f"- {x['text']}" for x in items) + "\n\n")


def add_lessons(new, source):
    """Merge new lessons in: a repeat of an existing lesson raises its count instead of duplicating it."""
    from datetime import date
    data = _load_lessons()
    added = 0
    for text in new:
        text = " ".join(str(text).split())[:240]
        if len(text) < 12:
            continue
        t = tokens(text)
        same = next((x for x in data["lessons"] if jaccard(t, tokens(x["text"])) >= 0.5), None)
        if same:
            same["count"] = same.get("count", 1) + 1
            same["date"] = date.today().isoformat()
        else:
            data["lessons"].append({"text": text, "source": source, "date": date.today().isoformat(), "count": 1})
            added += 1
    data["lessons"] = sorted(data["lessons"], key=lambda x: (x.get("count", 1), x.get("date", "")), reverse=True)[:MAX_LESSONS]
    with open(LESSONS_PATH, "w", encoding="utf-8", newline="\n") as h:
        json.dump(data, h, indent=2, ensure_ascii=False)
    return added


def _groq_packs(days=21):
    from datetime import date, timedelta
    cutoff = (date.today() - timedelta(days=days)).isoformat()
    out = []
    for path in sorted(glob.glob(os.path.join(CONTENT, "greaternews_*.md"))):
        m = re.search(r"greaternews_(.+)\.md$", path)
        label = m.group(1) if m else ""
        if label[:10] >= cutoff and "Groq fallback" in open(path, encoding="utf-8").read(800) and "test" not in label:
            out.append((label, path))
    return out


def _coach_material(path):
    text = open(path, encoding="utf-8").read()
    parts = []
    for h in re.finditer(r"^## STORY \d+.*$", text, re.M):
        body = text[h.start(): h.start() + 6000]
        nxt = re.search(r"^### C\.", body, re.M)
        parts.append(body[: nxt.start()] if nxt else body[:3000])
    return "\n\n".join(parts)[:14000]


COACH_SCHEMA = {"type": "object", "properties": {"lessons": {"type": "array", "items": {"type": "string"}}},
                "required": ["lessons"]}
COACH_SYSTEM = ("You are the editor-in-chief of GreaterNews, a news page for Ghanaians and Africans at home and abroad. When you are unavailable, a "
                "smaller AI model (Groq) writes the posts from facts the research desk checked. Review its work against "
                "the facts and against how you would have written it, then coach it.")


def coach_from_claude(log=print):
    """Whenever Claude is working: review every Groq-written pack not reviewed yet (last 3 weeks) and add
    Claude's GENERAL lessons to content/groq_lessons.json. Claude API first, then the Claude Code login.
    Returns the number of new lessons (0 when there was nothing to review or Claude is unavailable)."""
    data = _load_lessons()
    todo = [(lab, p) for lab, p in _groq_packs() if lab not in data["coached"]]
    total = 0
    for label, path in todo:
        user = (f"GROQ-WRITTEN PACK {label} (facts first, then its Facebook and X posts and card):\n\n"
                + _coach_material(path) + "\n\nOUR HOUSE PATTERN:\n" + BLUEPRINT +
                "\n\nGive up to 6 short, GENERAL lessons (rules Groq can apply to ANY future story, not fixes for these "
                "stories) about accuracy against the facts, structure, tone, headlines, the card and the video script. "
                "Each under 30 words, written as an instruction. Skip anything it already does well.")
        lessons, engine = [], ""
        try:
            from claude_client import ClaudeUnavailable, claude_json
            try:
                lessons = claude_json(COACH_SYSTEM, user, COACH_SCHEMA, max_tokens=3000, effort="medium",
                                      timeout=180).get("lessons") or []
                engine = "Claude API"
            except ClaudeUnavailable:
                from claude_client import run_claude_cli
                out = os.path.join(CONTENT, ".runs", f"coach_{label}.json").replace("\\", "/")
                os.makedirs(os.path.dirname(out), exist_ok=True)
                prompt = (COACH_SYSTEM + "\n\n" + user + f"\n\nUse the Write tool to write ONLY this JSON to {out}: "
                          '{"lessons": ["...", "..."]}')
                ok, engine, _ = run_claude_cli(prompt, check=lambda: os.path.exists(out), allowed_tools="Write",
                                               timeout=600)
                if ok:
                    lessons = json.load(open(out, encoding="utf-8")).get("lessons") or []
        except Exception as e:   # coaching must never break a run
            log(f"  coach: Claude couldn't review {label} ({str(e)[:100]})")
            continue
        if not lessons:
            continue   # Claude unavailable: try again next time it picks up
        n = add_lessons(lessons, f"{engine} review of {label}")
        data = _load_lessons()
        data["coached"].append(label)
        with open(LESSONS_PATH, "w", encoding="utf-8", newline="\n") as h:
            json.dump(data, h, indent=2, ensure_ascii=False)
        log(f"  coach: Claude reviewed Groq's {label} pack — {n} new lesson(s), {len(lessons) - n} repeated")
        total += n
    return total


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    lib = library()
    print(f"{len(lib)} Claude-written stories in the blueprint library")
    for b in ["Ghana Politics", "Ghana Business", "Sports", "Entertainment", "World", "Tech"]:
        n = [e for e in lib if e["bucket"] == b]
        print(f"  {b}: {len(n)} ({sum(1 for e in n if _usable(e, True))} with a video script)")
    print()
    print(example_for("Sports")[:2500])
