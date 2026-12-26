"""The Groq fallback for the daily news run: the same job the Claude run does, on the second provider.

Claude writes the whole day in one long call. Groq's free tier allows about 8k tokens per request and
200k tokens per day per model and key, so the same process runs in small steps, under the same rules
(the master prompt and news_run_prompt.md):

  1-3, preferred: GOOGLE NEWS (Serper key) — the last 24h of headlines per bucket (links and times come
       from Google, so none can be invented) → Groq groups them into stories and picks the line-up → the
       script reads up to 3 articles per story itself → Groq extracts the facts → code keeps a quote only
       if it is word for word in an article, drops a fact whose number is in no article, and labels the
       story (2+ independent outlets, wire copies counted once = CONFIRMED; 3News alone never counts).
  1-3, backup (no Serper key / Serper down): Groq's own browser search, then every source link is opened
       and dead or invented ones dropped. Web search costs far more Groq tokens.
  4. WRITE  each story's Facebook / X / Instagram / WhatsApp posts and its card, from the checked facts only
  5. BUILD  greaternews_<label>.md, cards_<label>.json and queue_<label>.json in exactly the Claude run's shape

Everything still goes through the supervisor before it is scheduled.

    from groq_news import groq_daily_pack
    ok, engine, log_text = groq_daily_pack(label, slot)

Manual test (writes to another folder, posts nothing):
    python scripts/groq_news.py 2026-12-03 --slot morning --out C:/somewhere
"""

import argparse
import glob
import json
import os
import re
import sys
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from urllib.parse import urlparse

import requests
from html import unescape

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from groq_client import USAGE, GroqUnavailable, extract_json, groq_json, groq_research, text_models  # noqa: E402
from supervisor import jaccard, recent_posts, tokens, x_length  # noqa: E402
from groq_blueprint import BLUEPRINT, example_for, lessons_text, normal_first_line  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONTENT = os.path.join(ROOT, "content")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0 Safari/537.36")

BUCKETS = ["Ghana Politics", "Ghana Business", "Sports", "Entertainment", "World", "Tech"]
GROUPS = [
    ("Ghana politics (1-2 stories) and the Ghana economy and business (1 story)",
     ["Ghana Politics", "Ghana Business"], 4),
    ("sport (1-2 stories: Ghana and African football first - Black Stars, Black Queens, the Ghana Premier "
     "League, Ghanaian players abroad - then big world sport) and Ghana entertainment and showbiz (1 story)",
     ["Sports", "Entertainment"], 4),
    ("world news that matters to Ghanaians at home and abroad (1-2 stories, Africa first) and technology "
     "(optional, 1 story)", ["World", "Tech"], 3),
]
TIER1 = ("Ghana: official pages (government, GFA, Bank of Ghana, Ghana Statistical Service), MyJoyOnline, "
         "Citi Newsroom, Graphic Online, GNA, GBC. World: Reuters, AP, BBC, Al Jazeera, AFP, official statements.")
# Ghana outlets whose article photo the renderer may use (credited). 3News is left out (AI-written
# stories, see the 3News caution) and GhanaWeb blocks automated fetches.
GHANA_OUTLETS = ("myjoyonline.com", "citinewsroom.com", "citifmonline.com", "graphic.com.gh", "gna.org.gh",
                 "gbcghanaonline.com", "pulse.com.gh", "adomonline.com", "asaaseradio.com", "modernghana.com",
                 "ghanaiantimes.com.gh", "thehighstreetjournal.com", "starrfm.com.gh", "dailyguidenetwork.com",
                 "newsghana.com.gh", "thebftonline.com", "ghanasoccernet.com", "ghanafa.org", "bog.gov.gh",
                 "presidency.gov.gh", "peacefmonline.com", "yen.com.gh")
SOUNDS = {"newsroom", "uplift", "calm", "breaking", "documentary", "tech"}
SIGN_OFF = re.compile(r"(?:\band\s+)?\b(?:follow|stay with|subscribe to)\s+greater\s*news\b[^.!?]*[.!?]?"
                      r"|\bnews you can trust\b[.!]?", re.I)


def _say(log, msg):
    (log or print)(msg)


# ---- the rules (taken from the same files the Claude run reads) ---------------------------------

def master_rules():
    """Master prompt sections 1 (voice), 2 (sourcing), 3 (labels), 5 (formats), 7 (red lines)."""
    text = open(os.path.join(ROOT, "GreaterNews_Master_Prompt.md"), encoding="utf-8").read()
    keep, out = False, []
    for line in text.splitlines():
        m = re.match(r"## (\d+)\.", line)
        if m:
            keep = m.group(1) in {"1", "2", "3", "7"}   # 5 (formats) is replaced by the blueprint + example
        if keep:
            out.append(line)
    return "\n".join(out)


def card_rules():
    """The card-spec paragraph of news_run_prompt.md (field meanings, photo rules)."""
    text = open(os.path.join(ROOT, "scripts", "news_run_prompt.md"), encoding="utf-8").read()
    start = text.find("ALSO write a card spec file")
    end = text.find("ALSO write a publish queue")
    return text[start:end].strip() if start >= 0 and end > start else ""


# ---- what is already covered --------------------------------------------------------------------

def covered_headlines(label, days=3):
    """Headlines of the last few packs + the posting log, for the 'don't repeat' list."""
    out = []
    cutoff = date.fromisoformat(label[:10]) - timedelta(days=days)
    for path in sorted(glob.glob(os.path.join(CONTENT, "greaternews_*.md"))):
        m = re.search(r"greaternews_(\d{4}-\d{2}-\d{2})(-pm)?\.md$", path)
        if not m or os.path.basename(path) == f"greaternews_{label}.md":
            continue
        try:
            if date.fromisoformat(m.group(1)) < cutoff:
                continue
        except ValueError:
            continue
        for line in open(path, encoding="utf-8").read().splitlines():
            h = re.match(r"## STORY \d+\s*[:.\-—]\s*(.+)", line)
            if h:
                out.append(h.group(1).split(" — ")[0].strip()[:100])
    out += [h[:100] for _, h in recent_posts(label, days=days)]
    seen, uniq = set(), []
    for h in out:
        k = h.lower()
        if k not in seen:
            seen.add(k)
            uniq.append(h)
    return uniq[-60:]


# ---- 1. FIND ------------------------------------------------------------------------------------

FIND_SCHEMA = {
    "type": "object",
    "properties": {"stories": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "headline": {"type": "string"}, "bucket": {"type": "string"},
            "facts": {"type": "array", "items": {"type": "string"}},
            "quote": {"type": "object", "properties": {"text": {"type": "string"}, "speaker": {"type": "string"}}},
            "sources": {"type": "array", "items": {"type": "object", "properties": {
                "outlet": {"type": "string"}, "url": {"type": "string"}, "date": {"type": "string"}}}},
            "label": {"type": "string"}, "sensitive": {"type": "boolean"},
            "people": {"type": "array", "items": {"type": "string"}}}}}},
    "required": ["stories"],
}


def find_prompt(today, slot, topic, buckets, n, covered):
    day = date.fromisoformat(today)
    if slot == "evening":
        window = (f"Window: stories that broke or moved SINCE THIS MORNING ({day:%A %d %B %Y}, after 06:00 GMT). "
                  "Skip this morning's stories unless there is a significant verified new development; then start "
                  "that headline with 'UPDATE:'. If nothing new clears the bar, return an empty list.")
    else:
        window = f"Window: published in the last 36 hours (since {day - timedelta(days=1):%A %d %B} 00:00 GMT)."
    skip = "\n".join(f"  - {h}" for h in covered) or "  (none)"
    return f"""Today is {day:%A %d %B %Y} (Ghana time, GMT). You are the research desk of GreaterNews, a news page for Ghanaians at home and abroad.
Search the web now and find up to {n} of the most important NEW stories in: {topic}.
{window}
Rules:
- Check each article's publish date; use only stories inside the window.
- Prefer these outlets: {TIER1}
- Confirm each story with two INDEPENDENT outlets that did their own reporting (copies of one wire story count once). A single-source story is allowed but must be labelled REPORTS.
- 3News stories by "Araba Incoom" or marked "AI-Assisted" never count as a source.
- Never invent anything. Every fact must come from a page you found today, and every URL must be one you actually saw.
- Do NOT return these stories, already covered:
{skip}

Reply with one ```json block only:
{{"stories":[{{"headline":"plain headline, max 12 words","bucket":"one of: {', '.join(buckets)}","facts":["5 to 8 short facts with names, numbers and dates, each ending with its outlet in brackets, e.g. (Citi Newsroom)"],"quote":{{"text":"one quote under 15 words exactly as reported, or empty","speaker":"name and title, or empty"}},"sources":[{{"outlet":"name","url":"full article URL","date":"YYYY-MM-DD"}}],"label":"CONFIRMED (2+ independent sources or an official statement) | REPORTS (one source) | DEVELOPING (facts still changing)","sensitive":true or false (death, crime, victims, disaster, private individuals),"people":["named public figures, institutions, teams, venues and places in the story"]}}]}}"""


def find(today, slot, covered, log):
    stories, models, notes = [], set(), []
    for topic, buckets, n in GROUPS:
        n = 2 if slot == "evening" else n
        prompt = find_prompt(today, slot, topic, buckets, n, covered)
        try:
            text, model = groq_research(prompt, max_tokens=4500)
        except GroqUnavailable as e:
            notes.append(f"search failed for {buckets[0]}/{buckets[1]}: {e}")
            _say(log, f"  groq find [{'/'.join(buckets)}]: FAILED ({e})")
            continue
        models.add(model)
        try:
            found = extract_json(text).get("stories") or []
        except ValueError:
            try:   # the search reply wasn't clean JSON: have a text model structure the notes
                found = groq_json("Convert these news research notes to JSON. Keep only what the notes say; "
                                  "never add facts or URLs.", text[:9000], FIND_SCHEMA, max_tokens=3000).get("stories") or []
            except GroqUnavailable as e:
                notes.append(f"could not read the {buckets[0]} research: {e}")
                found = []
        for s in found:
            if isinstance(s, dict) and s.get("headline"):
                if s.get("bucket") not in BUCKETS:
                    s["bucket"] = buckets[0]
                stories.append(s)
        _say(log, f"  groq find [{'/'.join(buckets)}]: {len(found)} candidate(s) via {model}")
    return stories, models, notes


# ---- 2. CHECK -----------------------------------------------------------------------------------

def domain(url):
    host = (urlparse(url or "").hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def link_status(url):
    """'ok' (the page exists, or the site refuses bots), or 'dead' (404/410, no such host, or a redirect
    to the homepage: what an invented URL usually gets)."""
    if not re.match(r"https?://", url or ""):
        return "dead"
    try:
        r = requests.get(url, headers={"User-Agent": UA, "Accept": "text/html,*/*"}, timeout=15,
                         allow_redirects=True, stream=True)
        r.close()
    except requests.exceptions.ConnectionError as e:
        return "dead" if re.search(r"getaddrinfo|Name or service|NameResolution|nodename", str(e)) else "ok"
    except requests.RequestException:
        return "ok"   # slow site: can't tell, keep it
    if r.status_code in (404, 410):
        return "dead"
    path_in = urlparse(url).path.strip("/")
    path_out = urlparse(r.url).path.strip("/")
    if len(path_in) > 12 and not path_out:
        return "dead"   # soft 404: bounced to the homepage
    return "ok"


def _date(s):
    try:
        return date.fromisoformat(str(s)[:10])
    except ValueError:
        return None


def truthy(v):
    return v is True or str(v).strip().lower() in ("true", "yes", "1")


CITE_MARK = re.compile(r"\s*【[^】]*】")   # gpt-oss browser citations, e.g. 【0†L12-L14】


def wire_key(url):
    """Two outlets carrying the same article slug are one wire story (GNA copy on Graphic and
    MyJoyOnline, say): the master prompt counts that as ONE source."""
    last = [p for p in urlparse(url).path.split("/") if p]
    slug = re.sub(r"\.\w+$", "", last[-1].lower()) if last else ""
    return slug if slug.count("-") >= 4 else url


def check(stories, today, covered, log):
    """Opens every source link; drops stories that don't survive; normalises the rest."""
    urls = sorted({src.get("url", "") for s in stories for src in (s.get("sources") or []) if isinstance(src, dict)})
    with ThreadPoolExecutor(8) as pool:
        status = dict(zip(urls, pool.map(link_status, urls)))
    day = date.fromisoformat(today)
    covered_tokens = [tokens(h) for h in covered]
    kept, dropped = [], []
    for s in stories:
        good = []
        for src in s.get("sources") or []:
            if not isinstance(src, dict) or status.get(src.get("url", "")) != "ok":
                continue
            d = _date(src.get("date"))
            if d and (day - d).days > 3:
                continue
            good.append(src)
        outlets = {domain(src["url"]) for src in good} - {"3news.com"}
        stories_seen = {wire_key(src["url"]) for src in good if domain(src["url"]) != "3news.com"}
        independent = min(len(outlets), len(stories_seen))   # wire copies count once
        head = CITE_MARK.sub("", s["headline"]).strip()
        if not outlets:
            dropped.append(f"{head[:70]} (no working source link{' besides 3News' if good else ''})")
            continue
        ht = tokens(head)
        if not head.upper().startswith("UPDATE") and any(
                len(ht & c) >= 3 and jaccard(ht, c) >= 0.3 for c in covered_tokens):
            dropped.append(f"{head[:70]} (already covered)")
            continue
        label = str(s.get("label") or "").upper()
        label = "DEVELOPING" if "DEVELOPING" in label else ("REPORTS" if "REPORT" in label else "CONFIRMED")
        if independent < 2 and label == "CONFIRMED" and not any(".gov" in d or d.endswith("ghanafa.org") for d in outlets):
            label = "REPORTS"
        facts = [CITE_MARK.sub("", str(f)).strip() for f in (s.get("facts") or [])]
        facts = [f for f in facts if f][:8]
        if len(facts) < 2:
            dropped.append(f"{head[:70]} (too few facts)")
            continue
        q = s.get("quote") if isinstance(s.get("quote"), dict) else {}
        quote = {"text": CITE_MARK.sub("", str(q.get("text") or "")).strip().strip('"'), "speaker": str(q.get("speaker") or "").strip()}
        if len(quote["text"].split()) >= 15 or not quote["speaker"]:
            quote = {"text": "", "speaker": ""}
        kept.append({"headline": head, "bucket": s["bucket"], "facts": facts, "quote": quote, "sources": good,
                     "label": label, "sensitive": truthy(s.get("sensitive")),
                     "people": [str(p) for p in (s.get("people") or []) if str(p).strip()][:8]})
    # the same story found by two passes: keep the better-sourced one
    kept.sort(key=lambda s: -len(s["sources"]))
    unique = []
    for s in kept:
        if any(jaccard(tokens(s["headline"]), tokens(u["headline"])) >= 0.5 for u in unique):
            continue
        unique.append(s)
    dead = sum(1 for v in status.values() if v == "dead")
    _say(log, f"  groq check: {len(urls)} links opened ({dead} dead/invented); {len(unique)} stories kept, {len(dropped)} dropped")
    for d in dropped:
        _say(log, f"    dropped: {d}")
    return unique, dropped


# ---- 3. PICK ------------------------------------------------------------------------------------

def pick_lineup(stories, slot, log):
    n = min(len(stories), 5 if slot == "morning" else 4)
    if n == 0:
        return []
    lines = "\n".join(f"[{i}] {s['bucket']} | {s['label']} | {len(s['sources'])} sources | {s['headline']}"
                      for i, s in enumerate(stories))
    try:
        data = groq_json(
            f"You are the GreaterNews duty editor choosing the {slot} line-up for Ghanaians at home and abroad.",
            f"Pick the {n} strongest stories, strongest first (the first one leads the day and gets a video). "
            "Daily mix: world 2 (biggest global stories, Africa included), Ghana politics 1-2, business 1, sport 1, entertainment or tech optional. "
            "Spread the buckets; CONFIRMED before REPORTS. Return the ids.\n\nCandidates:\n" + lines,
            {"type": "object", "properties": {"picks": {"type": "array", "items": {"type": "integer"}}},
             "required": ["picks"]}, max_tokens=1500)
        ids = []
        for i in data.get("picks") or []:
            if isinstance(i, int) and 0 <= i < len(stories) and i not in ids:
                ids.append(i)
        if len(ids) >= min(n, 2):
            return [stories[i] for i in ids[:n]]
    except GroqUnavailable as e:
        _say(log, f"  groq pick: {e}; ranking by the daily mix instead")
    order = sorted(range(len(stories)), key=lambda i: (stories[i]["label"] != "CONFIRMED", -len(stories[i]["sources"])))
    picked, used = [], {}
    for rnd in range(3):   # round-robin over the buckets, in the daily-mix order
        for b in ["Ghana Politics", "Sports", "Ghana Business", "World", "Entertainment", "Tech"]:
            for i in order:
                s = stories[i]
                if s["bucket"] == b and s not in picked and used.get(b, 0) == rnd:
                    picked.append(s)
                    used[b] = rnd + 1
                    break
    return picked[:n]


# ---- 1-3 via Google News (the preferred path) ---------------------------------------------------
# Search is a Google News API call (Serper, the key the Deep Dive already uses), not the model: links
# and publish times come from Google, so nothing can be invented. Groq only groups and ranks the
# headlines, then extracts facts from article text this script fetched itself. Code then checks the
# extraction: quotes must appear word for word in an article, and numbers must appear in one.

NEWS_QUERIES = [
    ("Ghana Politics", "Ghana politics", "gh"),
    ("Ghana Politics", "Ghana government parliament minister", "gh"),
    ("Ghana Business", "Ghana economy business cedi", "gh"),
    ("Sports", "Ghana football Black Stars Black Queens", "gh"),
    ("Sports", "football news", None),
    ("Entertainment", "Ghana entertainment showbiz music movie", "gh"),
    ("World", "Africa news", None),
    ("World", "world news", None),
    ("Tech", "technology news", None),
]
NO_FETCH = ("ghanaweb.com", "asaaseradio.com", "bloomberg.com", "france24.com", "washingtonpost.com", "npr.org")


def serper_key():
    try:
        with open(os.path.join(ROOT, "secrets.json"), encoding="utf-8") as h:
            return (json.load(h).get("serper") or {}).get("api_key")
    except (OSError, ValueError):
        return None


def serper_news(query, gl=None, tbs="qdr:d"):
    body = {"q": query, "num": 10, "tbs": tbs}   # qdr:d = the last 24 hours, qdr:w = the last week
    if gl:
        body["gl"] = gl
    r = requests.post("https://google.serper.dev/news", json=body, timeout=20,
                      headers={"X-API-KEY": serper_key(), "Content-Type": "application/json"})
    r.raise_for_status()
    return r.json().get("news", [])


def age_hours(when):
    """'45 minutes ago' / '5 hours ago' / '1 day ago' / '23 Jun 2026' -> hours (None if unreadable)."""
    when = (when or "").strip()
    m = re.match(r"(\d+)\s+(minute|hour|day|week|month|year)s?\s+ago", when, re.I)
    if m:
        per = {"minute": 1 / 60, "hour": 1, "day": 24, "week": 168, "month": 720, "year": 8760}[m.group(2).lower()]
        return int(m.group(1)) * per
    for fmt in ("%d %b %Y", "%b %d, %Y", "%d %B %Y", "%B %d, %Y"):
        try:
            return (datetime.now() - datetime.strptime(when, fmt)).total_seconds() / 3600
        except ValueError:
            continue
    return None


def article_text(url, limit=2500):
    """The article's paragraphs as plain text ('' if the page can't be read)."""
    if domain(url).endswith(NO_FETCH):
        return ""
    try:
        r = requests.get(url, headers={"User-Agent": UA, "Accept": "text/html"}, timeout=15)
    except requests.RequestException:
        return ""
    if r.status_code != 200 or "html" not in r.headers.get("content-type", "text/html"):
        return ""
    if not r.encoding or r.encoding.lower() == "iso-8859-1":
        r.encoding = "utf-8"
    html = re.sub(r"(?is)<(script|style|noscript|nav|footer|header|aside|form)\b.*?</\1>", " ", r.text)
    paras = []
    for m in re.finditer(r"(?is)<p\b[^>]*>(.*?)</p>", html):
        t = re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", m.group(1)))).strip()
        if len(t) >= 40 and not re.search(r"(?i)cookie|subscribe|newsletter|all rights reserved|follow us|"
                                          r"click here|read also|also read|sign up|whatsapp channel", t):
            paras.append(t)
    return " ".join(dict.fromkeys(paras))[:limit]


def gather_headlines(slot, covered, log):
    """Today's headlines per bucket, newest window only, minus what we already covered."""
    window = 24.0
    if slot == "evening":   # only what broke or moved since this morning's run
        window = max(3.0, datetime.utcnow().hour + datetime.utcnow().minute / 60 - 6)
    with ThreadPoolExecutor(len(NEWS_QUERIES)) as pool:
        results = list(pool.map(lambda q: (q[0], serper_news(q[1], q[2])), NEWS_QUERIES))
    covered_tokens = [tokens(h) for h in covered]
    items, seen = [], set()
    for bucket, news in results:
        for n in news:
            title, link = (n.get("title") or "").strip(), n.get("link") or ""
            age = age_hours(n.get("date"))
            key = title.lower()[:70]
            if not title or not link or key in seen or (age is not None and age > window):
                continue
            seen.add(key)
            t = tokens(title)
            if any(len(t & c) >= 3 and jaccard(t, c) >= 0.3 for c in covered_tokens):
                continue
            items.append({"bucket": bucket, "title": title, "source": n.get("source") or domain(link),
                          "link": link, "age": age, "date": n.get("date") or "", "snippet": n.get("snippet") or ""})
    _say(log, f"  google news: {sum(len(r[1]) for r in results)} headlines, {len(items)} new in the last {window:.0f}h")
    return items[:80]


GROUP_SCHEMA = {"type": "object", "properties": {"stories": {"type": "array", "items": {
    "type": "object", "properties": {"ids": {"type": "array", "items": {"type": "integer"}},
                                     "bucket": {"type": "string"}, "headline": {"type": "string"}}}}},
    "required": ["stories"]}


def _audience():
    """What viewers did with the latest videos (scoreboard.py), for the line-up. '' until there's enough."""
    try:
        import scoreboard
        note = scoreboard.audience_note()
    except Exception as e:
        print(f"groq news: no audience note ({str(e)[:60]})", file=sys.stderr)
        return ""
    return "\n\n" + note if note else ""


def group_and_pick(items, slot, covered, log, n):
    listing = "\n".join(f"[{i}] {it['bucket']} | {it['source']} | {it['date']} | {it['title']}" for i, it in enumerate(items))
    data = groq_json(
        f"You are the GreaterNews duty editor choosing the {slot} line-up for Ghanaians at home and abroad.",
        "Headlines from Google News (id | bucket | outlet | age | headline):\n" + listing +
        "\n\nAlready covered, skip these stories:\n" + "\n".join(f"- {h}" for h in covered[-30:]) + _audience() +
        f"\n\nGroup the headlines that report the SAME story. Then rank up to {n} stories, strongest first (the first "
        "leads the day and gets a video). Daily mix: world 2 (biggest global stories, Africa included), Ghana politics 1-2, business 1, sport 1, entertainment or tech optional. "
        "Stories carried by 2+ different outlets OTHER THAN 3News first (a "
        "story only 3News carries can't be used). Skip opinion pieces, old stories, adverts and gossip. Return the "
        f"full {n} if there are that many. For each story give every id that covers it, its bucket (one of: "
        + ", ".join(BUCKETS) + ") and a plain headline.",
        GROUP_SCHEMA, max_tokens=2500)
    picked = []
    for s in data.get("stories") or []:
        ids = [i for i in (s.get("ids") or []) if isinstance(i, int) and 0 <= i < len(items)]
        if ids:
            picked.append({"ids": ids, "bucket": s.get("bucket") if s.get("bucket") in BUCKETS else items[ids[0]]["bucket"],
                           "headline": str(s.get("headline") or items[ids[0]]["title"]).strip()})
    return picked[:n]


EXTRACT_SCHEMA = {"type": "object", "properties": {
    "headline": {"type": "string"},
    "facts": {"type": "array", "items": {"type": "string"}},
    "quote": {"type": "object", "properties": {"text": {"type": "string"}, "speaker": {"type": "string"}}},
    "covering": {"type": "array", "items": {"type": "integer"}},
    "developing": {"type": "boolean"}, "sensitive": {"type": "boolean"},
    "people": {"type": "array", "items": {"type": "string"}}},
    "required": ["facts", "covering"]}


def _norm(text):
    return re.sub(r"\s+", " ", re.sub(r"[‘’“”\"'`]", "", (text or "").lower())).strip()


def corroborate(story, items, log):
    """Like a reporter checking a second outlet: when the story has fewer than two readable outlets
    besides 3News, search Google News for it and add the other outlets carrying the same story."""
    usable = {domain(items[i]["link"]) for i in story["ids"]} - {"3news.com"}
    usable = {d for d in usable if not d.endswith(NO_FETCH)}
    if len(usable) >= 2:
        return
    head_tokens = tokens(story["headline"])
    query = " ".join(re.sub(r"[\"'‘’“”:|]", " ", story["headline"]).split()[:10])
    try:   # other outlets may have reported it a day or two earlier: look back a week, keep <= 3 days
        found = serper_news(query, "gh" if story["bucket"].startswith("Ghana") else None, tbs="qdr:w")
    except requests.RequestException:
        return
    added = 0
    for n in found:
        link, title = n.get("link") or "", (n.get("title") or "").strip()
        d = domain(link)
        age = age_hours(n.get("date"))
        if not link or d == "3news.com" or d.endswith(NO_FETCH) or d in usable or (age is not None and age > 72):
            continue
        # the SAME story, not just the same team or person: 2+ key words in the title, 3+ with the snippet
        if len(head_tokens & tokens(title)) < 2 or len(head_tokens & tokens(title + " " + (n.get("snippet") or ""))) < 3:
            continue
        items.append({"bucket": story["bucket"], "title": title, "source": n.get("source") or d, "link": link,
                      "age": age_hours(n.get("date")), "date": n.get("date") or "", "snippet": n.get("snippet") or ""})
        story["ids"].append(len(items) - 1)
        usable.add(d)
        added += 1
    if added:
        _say(log, f"    + found {added} more outlet(s) for: {story['headline'][:60]}")


def extract_story(story, items, today, log):
    """Fetch up to 3 articles from different outlets and have Groq pull out the facts they state."""
    corroborate(story, items, log)
    chosen, outlets = [], set()
    for i in sorted(story["ids"], key=lambda i: (domain(items[i]["link"]) == "3news.com", items[i]["age"] or 99)):
        d = domain(items[i]["link"])
        if d not in outlets and not d.endswith(NO_FETCH):
            outlets.add(d)
            chosen.append(items[i])
        if len(chosen) == 6:   # some sites block automated readers: try up to 6 outlets, keep 3 readable
            break
    with ThreadPoolExecutor(6) as pool:
        texts = list(pool.map(lambda it: article_text(it["link"]), chosen))
    arts = [(it, txt) for it, txt in zip(chosen, texts) if txt][:3]
    if not arts:
        return None, "no article could be read"
    day = date.fromisoformat(today)
    blocks = "\n\n".join(f"[{k}] {it['source']} ({it['date']}): {it['title']}\n{txt}" for k, (it, txt) in enumerate(arts, 1))
    data = groq_json(
        "You are the GreaterNews research desk. Extract ONLY what the articles below state. Never add facts, "
        "names, numbers, dates or quotes from memory.",
        f"Today is {day:%A %d %B %Y}. Story: {story['headline']}\n\n{blocks}\n\n"
        "Return: headline = a plain headline (max 12 words) stating what the articles report; "
        "facts = 5 to 8 short facts (names, numbers, dates; turn 'yesterday' into the real date) each ending "
        "with its outlet in brackets, e.g. (Graphic Online); quote = one quote under 15 words copied EXACTLY from an "
        "article, with the speaker's name and title (empty if none); covering = the [numbers] of the articles that "
        "are really about this story; developing = true ONLY for a breaking event whose key facts are still changing "
        "(a toll still rising, an outcome not yet known); false for a finished match, an announcement, a ruling or a "
        "decision; sensitive = true for death, "
        "crime, victims, disaster or private individuals; people = named public figures, institutions, teams, venues "
        "and places in the story.",
        EXTRACT_SCHEMA, max_tokens=2200)
    corpus = " ".join(_norm(txt) for _, txt in arts)
    digits = re.sub(r"[,\s]", "", corpus)
    facts = []
    for f in data.get("facts") or []:
        f = CITE_MARK.sub("", str(f)).strip()
        nums = re.findall(r"\d+(?:\.\d+)?", f.replace(",", ""))
        if not f or not all(x in digits for x in nums if x not in (str(day.year), str(day.year - 1))):
            continue   # a number that appears in no article is a made-up number: drop the fact
        tag = re.search(r"\(([^()]*)\)\s*\.?$", f)
        if tag and re.search(r"3\s*news", tag.group(1), re.I) and not re.search(r"[,/;&]|\band\b", tag.group(1)):
            continue   # never let a fact rest on 3News alone (its AI-written stories)
        facts.append(f)
    q = data.get("quote") if isinstance(data.get("quote"), dict) else {}
    quote = {"text": str(q.get("text") or "").strip().strip('"“”'), "speaker": str(q.get("speaker") or "").strip()}
    outlet_names = {_norm(it["source"]) for it, _ in arts}
    if (not quote["text"] or not quote["speaker"] or len(quote["text"].split()) >= 15
            or _norm(quote["text"]) not in corpus or _norm(quote["speaker"]) in outlet_names):
        quote = {"text": "", "speaker": ""}   # not word for word in an article, or not a person's words
    covering = [arts[k - 1][0] for k in (data.get("covering") or []) if isinstance(k, int) and 1 <= k <= len(arts)]
    covering = covering or [arts[0][0]]
    sources = [{"outlet": it["source"], "url": it["link"], "date": it["date"]} for it in covering]
    outlets_ok = {domain(s["url"]) for s in sources} - {"3news.com"}
    if not outlets_ok:
        return None, "only 3News carried it"
    if len(facts) < 3:
        return None, "too few checkable facts"
    independent = min(len(outlets_ok), len({wire_key(s["url"]) for s in sources if domain(s["url"]) != "3news.com"}))
    official = any(".gov" in d or d.endswith("ghanafa.org") for d in outlets_ok)
    label = "DEVELOPING" if truthy(data.get("developing")) else ("CONFIRMED" if independent >= 2 or official else "REPORTS")
    headline = CITE_MARK.sub("", str(data.get("headline") or "")).strip() or story["headline"]
    return {"headline": headline, "bucket": story["bucket"], "facts": facts[:8], "quote": quote,
            "sources": sources, "label": label, "sensitive": truthy(data.get("sensitive")),
            "people": [str(p) for p in (data.get("people") or []) if str(p).strip()][:8]}, ""


def news_lineup(today, slot, covered, log):
    """Steps 1-3 on Google News. Returns (lineup, dropped)."""
    items = gather_headlines(slot, covered, log)
    if not items:
        return [], []
    want = 5 if slot == "morning" else 4
    picks = group_and_pick(items, slot, covered, log, want + 5)   # spares replace stories that fail the checks
    _say(log, f"  groq pick: {len(picks)} ranked stories from {len(items)} headlines (want {want})")
    lineup, dropped = [], []
    for p in picks:
        if len(lineup) >= want:
            break
        try:
            story, why = extract_story(p, items, today, log)
        except GroqUnavailable as e:
            story, why = None, f"fact extraction failed: {str(e)[:80]}"
        if story:
            st = tokens(story["headline"])
            repeat = next((h for h in covered if len(st & tokens(h)) >= 3 and jaccard(st, tokens(h)) >= 0.3), None)
            if repeat:   # the same story as one we posted: no new development to report
                dropped.append(f"{story['headline'][:70]} (already covered: {repeat[:50]})")
                _say(log, f"    ✗ {story['headline'][:70]} — already covered ({repeat[:50]})")
                continue
            follows = next((h for h in covered if len(st & tokens(h)) >= 2 and jaccard(st, tokens(h)) >= 0.2), None)
            if follows:
                story["follows"] = follows   # a follow-up: the writer must lead with what is new (update template)
            lineup.append(story)
            _say(log, f"    ✓ {story['headline'][:70]} — {story['label']}, {len(story['sources'])} source(s), "
                      f"{len(story['facts'])} facts{', quote' if story['quote']['text'] else ''}")
        else:
            dropped.append(f"{p['headline'][:70]} ({why})")
            _say(log, f"    ✗ {p['headline'][:70]} — {why}")
    return lineup, dropped


# ---- 4. WRITE -----------------------------------------------------------------------------------

CARD_SCHEMA = {"type": "object", "properties": {
    "template": {"type": "string", "enum": ["headline", "quote", "update", "stat"]},
    "headline": {"type": "string"}, "subline": {"type": "string"}, "highlight": {"type": "string"},
    "attribution": {"type": "string"}, "chip": {"type": "string"}, "statValue": {"type": "string"},
    "footer": {"type": "string"}, "dim": {"type": "number"},
    "photoQuery": {"type": "string"}, "photoFallbacks": {"type": "array", "items": {"type": "string"}},
    "points": {"type": "array", "items": {"type": "string"}}}}
WRITE_SCHEMA = {"type": "object", "properties": {
    "facebook": {"type": "string"}, "x": {"type": "string"}, "instagram": {"type": "string"},
    "whatsapp": {"type": "string"}, "card": CARD_SCHEMA},
    "required": ["facebook", "x", "instagram", "whatsapp", "card"]}
VIDEO_SCHEMA = {"type": "object", "properties": {
    "scenes": {"type": "array", "items": {"type": "string"}},
    "narration": {"type": "array", "items": {"type": "string"}},
    "hook": {"type": "string"}, "question": {"type": "string"},
    "photoQueries": {"type": "array", "items": {"type": "string"}},
    "brollQueries": {"type": "array", "items": {"type": "string"}}, "sound": {"type": "string"}},
    "required": ["hook", "scenes", "narration", "question", "photoQueries", "brollQueries", "sound"]}

# The card paragraph of news_run_prompt.md, condensed (the worked example shows the rest).
CARD_RULES = """CARD (the "card" object):
- template: "headline" for most stories; "quote" when a strong quote under 15 words IS the story (headline = the exact quote, attribution = name and title); "update" for a new development on a story we already covered (chip = UPDATE); "stat" when one number is the story (statValue = the number, headline = its label).
- headline: at most 9 words. subline: one sentence of context under it (headline, update and stat templates - for stat, what the number means; quote: ""). highlight: 2-4 words of the headline to colour; "" for tragedy. attribution / chip / statValue: only for their template, else "".
- points: 2 or 3 key facts shown on the card under the headline so its lower half isn't empty. Each "[LABEL] short fact": a 1-2 word ALL-CAPS label and at most 7 words, e.g. "[THE FUND] Paid into the Ghana Sports Fund". Never repeat the headline, subline or stat value; [] for tragedy.
- footer: "Source: Outlet / Outlet". dim: 0.3 to 0.6, higher for somber stories.
- photoQuery: the safe person, institution or place to show. A public figure comes first when one speaks, decides or acts: the player who signs (not his new stadium), the minister who announces it, the leader of the government, army or party behind it. A building or skyline only when no public figure plays a part. UNAMBIGUOUS for an image search ("Tamale, Northern Region Ghana", not "Tamale", which finds the food; "Black Queens Ghana women's football team", not "Black Queens"). "" for sensitive stories.
- photoFallbacks: 2 or 3 more subjects to try in order (other named people, the team, the institution, the venue, the town). Never victims or private individuals; [] for sensitive stories."""

VIDEO_RULES = """You write the script for a GreaterNews short vertical news video, from verified facts only.
- scenes: 4 to 5 on-screen captions in order. Each is an ALL-CAPS section label in brackets AND a caption of 3-6 words, e.g. "[THE STORY] BoG admits GH¢5 note error". Never the label alone, never a full sentence.
- hook: the line the voice says FIRST, over the headline card (at most 14 words), instead of reading the headline aloud. It decides whether people keep watching, so write it to grab a Ghanaian viewer in the first three seconds. If the story touches Ghanaians (prices, the cedi, fuel, jobs and pay, school, health, travel and visas, Ghanaians abroad, cocoa or gold, ECOWAS) and the verified facts support it, LEAD with that effect, e.g. 'Ghana's fuel prices follow crude oil, and crude just jumped above $90.' Otherwise lead with the most striking fact in plain words, or speak to the viewer directly, e.g. 'Government workers, check your bank accounts today.' Never just repeat the headline; never invent a Ghana link; no clickbait; never a question the video does not answer.
- narration: one fuller spoken sentence per scene (about 17 words each with 5 scenes, 20 with 4; at most 85 words in all, because the hook and the closing question are read on top of it and the video must run 40-55 seconds), same order, that tells the story. When the story affects Ghanaians, say how in the FIRST or second line, never only at the end. Only the verified facts; no hashtags; numbers from 10 up as digits with their sign, in the hook too ('18 charges', 'GH¢15 million', '40%', '$90'; one to nine stay words): the voice reads them out right and viewers see them on screen as written; NO sign-off and no closing question (never "Follow GreaterNews" or "News you can trust": the video adds those itself).
- question: the line the voice says at the END, before the sign-off; it is also shown on the last slide. ONE short question (at most 10 words, so the ending stays short) that makes viewers want to comment, then "Tell us in the comments." Ask what anyone can answer in a few words from their own life, hopes or taste, e.g. "What is your Christmas prayer for the world this year? Tell us in the comments." or "Has your December salary arrived yet? Tell us in the comments.", not something that needs an expert (never "What will it take to bring lasting peace?"). For tragedy: "Share your condolences in the comments."
- photoQueries: one concrete licensed-photo subject per scene (a named person, place, building, team or thing), Ghana-aware, same order, each different; "" for a scene with nothing safe to show.
- brollQueries: one generic stock-VIDEO search per scene, SAME ORDER as scenes, for EVERY scene (every slide must show a fitting picture), with a second option after ' | ', naming what the line literally shows in 2-4 plain English words with the main subject FIRST (the footage must contain it), e.g. 'fire engine spraying water | firefighters with hoses', 'laboratory test tubes', 'oil refinery flare', 'football stadium crowd', 'banknotes counting'; never a person's or place's name (stock footage can't show them). It plays on slides with no fitting photo, with no on-screen label, so it must be generic illustration a viewer would never take for the story's own people or place. Never a subject that carries a nationality (a passport, a flag, a uniform, a police car, banknotes, number plates, street signs) unless that country is the story's own, and say which, e.g. 'Ghana cedi banknotes counting': generic stock shows the wrong country (a Russian passport reached a Kenya video on Dec 24). People watch moving pictures far longer than photos, so give a photoQuery only for a specific named person, building or place, and leave it empty for generic scenes so their footage plays.
- sound: newsroom (steady hard news), uplift (sport, entertainment, good news), calm (somber or tragic), breaking (urgent), documentary (features) or tech (technology, innovation, business)."""


def write_system():
    return (master_rules() + "\n\n" + BLUEPRINT + "\n\n" + CARD_RULES + "\n\n" + lessons_text() +
            "## THIS TASK\nYou write ONE story at a time from facts the research desk has already checked. Use ONLY "
            "those facts, in your own words: never add a fact, number, name, date or quote from memory. Put the "
            "verification label where the pattern says. Name the sources in every post.")


def _calendar(today):
    day = date.fromisoformat(today)
    days = [f"{d:%A %d %B}" for d in (day - timedelta(days=n) for n in range(4))]
    return (f"Today is {days[0]} {day.year}; the days before were {', '.join(days[1:])}. Say 'today', 'yesterday' "
            "or a weekday ONLY when a fact's date matches this calendar; otherwise give the date or leave the day out.")


def _facts_block(story):
    q = story["quote"]
    return ("VERIFIED FACTS (use only these):\n" + "\n".join(f"- {f}" for f in story["facts"]) +
            (f"\n\nQUOTE you may use, exactly as written: \"{q['text']}\" ({q['speaker']})" if q["text"] else "\n\nNo quote.") +
            "\n\nSOURCES: " + "; ".join(sorted({s.get('outlet') or domain(s['url']) for s in story["sources"]})) +
            ("\nPEOPLE, INSTITUTIONS AND PLACES named: " + ", ".join(story["people"]) if story["people"] else ""))


def write_story(story, rank, slot, today, lead, system, log):
    """The posts and the card, in the footsteps of a real Claude-written story from the same bucket."""
    example = example_for(story["bucket"], avoid=story["headline"], max_chars=4500)
    update = (f"\nThis continues a story we already covered ({story['follows']}): lead with what is NEW, and use the "
              "update template (chip UPDATE)." if story.get("follows") else "")
    user = ((example + "\n\n" + "=" * 20 + "\n\n" if example else "") +
            f"NOW YOUR STORY ({rank} of the GreaterNews {slot} run). {_calendar(today)}\n"
            f"Bucket: {story['bucket']}. Verification label: {story['label']}. "
            f"Sensitive: {'yes: no highlight, somber dim, no photos of victims' if story['sensitive'] else 'no'}."
            f"{update}\n\n{_facts_block(story)}\n\n"
            "Write facebook, x (280 characters or fewer, each emoji counts as 2), instagram, whatsapp and the card, "
            "following the house pattern and the worked example.")
    tries = 0
    while True:
        tries += 1
        data = groq_json(system, user, WRITE_SCHEMA, max_tokens=2800, temperature=0.4)
        if all(str(data.get(k) or "").strip() for k in ("facebook", "x")) and isinstance(data.get("card"), dict) \
                and str(data["card"].get("headline") or "").strip():
            if lead:   # the top 3, the stories that are posted, get a video
                try:
                    data["card"].update(write_video(story, data["card"], today, log))
                except GroqUnavailable as e:
                    _say(log, f"  groq video: story {rank} script failed ({str(e)[:80]}) — card image only")
            return data
        if tries >= 2:
            raise GroqUnavailable(f"story {rank}: the reply was missing posts or the card")
        _say(log, f"  groq write: story {rank} came back incomplete; retrying")


def write_video(story, card, today, log):
    """The video script, in the footsteps of a real Claude-written script."""
    example = example_for(story["bucket"], video=True, avoid=story["headline"], max_chars=3500)
    user = ((example + "\n\n" + "=" * 20 + "\n\n" if example else "") +
            f"NOW YOUR VIDEO. {_calendar(today)}\nCard headline (shown first, as the hook): {card.get('headline')}\n"
            f"Sensitive: {'yes' if story['sensitive'] else 'no'}.\n\n{_facts_block(story)}\n\n"
            "Write hook, scenes, narration, question, photoQueries, brollQueries and sound, following the worked example.")
    return groq_json(VIDEO_RULES + "\n\n" + lessons_text(), user, VIDEO_SCHEMA, max_tokens=2200, temperature=0.4)


CHECK_SCHEMA = {"type": "object", "properties": {
    "claims": {"type": "array", "items": {"type": "object", "properties": {
        "claim": {"type": "string"}, "verdict": {"type": "string", "enum": ["supported", "unsupported", "contradicted"]},
        "why": {"type": "string"}}}},
    "headline": {"type": "string"}, "subline": {"type": "string"},
    "facebook": {"type": "string"}, "x": {"type": "string"},
    "narration": {"type": "array", "items": {"type": "string"}}, "hook": {"type": "string"},
    "points": {"type": "array", "items": {"type": "string"}}},
    "required": ["claims", "headline", "subline", "facebook", "x", "narration", "hook", "points"]}


def factcheck(story, written, log):
    """A second Groq pass that only CHECKS: every statement in the card, the Facebook and X posts and the
    narration must be backed by the verified facts. Unsupported or overstated statements are fixed with
    the smallest change or removed; everything else stays as written."""
    c = written["card"]
    q = story["quote"]
    narration = [str(n) for n in (c.get("narration") or [])]
    points = [str(p) for p in (c.get("points") or [])]
    user = ("VERIFIED FACTS:\n" + "\n".join(f"- {f}" for f in story["facts"]) +
            (f"\nQUOTE: \"{q['text']}\" ({q['speaker']})" if q["text"] else "") +
            f"\nLABEL: {story['label']}\n\nTO CHECK:\nHEADLINE: {c.get('headline', '')}\nSUBLINE: {c.get('subline', '')}"
            "\nPOINTS:\n" + ("\n".join(points) or "(none)") +
            f"\nFACEBOOK:\n{written['facebook']}\nX:\n{written['x']}\nVIDEO HOOK: {c.get('hook') or '(none)'}\nNARRATION:\n" +
            ("\n".join(f"{i + 1}. {n}" for i, n in enumerate(narration)) or "(none)"))
    try:
        data = groq_json(
            "You are the GreaterNews fact-checker. STEP 1: list EVERY factual claim in the texts (the headline, the "
            "subline, each sentence of the posts, the video hook and the narration, including claims about what happens next), each "
            "with a verdict against the verified facts: supported, unsupported (the facts don't say it, or say less) "
            "or contradicted. Examples: 'awaits presidential assent' when the facts say a vote is still pending = "
            "contradicted; 'wins the title' when the facts say it reached the final = unsupported; a weekday, date or "
            "number that isn't in the facts = unsupported. STEP 2: return the texts with every unsupported or "
            "contradicted claim fixed with the smallest change (or deleted). Change nothing else: keep the emojis, "
            "hashtags, the source line and the closing question. Return the narration as the same number of lines, "
            "and the points (each '[LABEL] fact') with any point you can't fix left out.",
            user, CHECK_SCHEMA, max_tokens=4000, temperature=0.1, reasoning_effort="medium")
    except GroqUnavailable as e:
        _say(log, f"  groq check: skipped ({str(e)[:80]})")
        return written
    problems = [f"{c.get('claim', '')[:70]} ({c.get('verdict')})" for c in data.get("claims") or []
                if isinstance(c, dict) and c.get("verdict") in ("unsupported", "contradicted")]
    if not problems:
        return written
    for key in ("facebook", "x"):
        new = str(data.get(key) or "").strip()
        if new:
            old = written[key]
            if "source" in old.lower() and "source" not in new.lower():
                line = next((ln for ln in old.splitlines() if "source" in ln.lower()), "")
                new = f"{new}\n\n{line}".strip() if key == "facebook" else new
            if key == "facebook" and "#" in old and "#" not in new:
                new += "\n\n" + " ".join(re.findall(r"#\w+", old))
            question = old.strip().splitlines()[-1] if old.strip().endswith("?") else ""
            if key == "facebook" and question and question not in new:
                new += "\n\n" + question   # the master prompt's closing engagement question
            written[key] = new
    for key in ("headline", "subline"):
        if str(data.get(key) or "").strip():
            c[key] = str(data[key]).strip()
    fixed = [str(n).strip() for n in data.get("narration") or []]
    if narration and len(fixed) == len(narration) and all(fixed):
        c["narration"] = fixed
    if str(c.get("hook") or "").strip() and str(data.get("hook") or "").strip() not in ("", "(none)"):
        c["hook"] = str(data["hook"]).strip()
    fixed_points = [str(p).strip() for p in data.get("points") or [] if str(p).strip()]
    if points and len(fixed_points) <= len(points):
        c["points"] = fixed_points[:3]
    _say(log, f"  groq check ({USAGE.get('model', '?')}): fixed {len(problems)} claim(s): " + " | ".join(problems[:4]))
    return written


# Groq's qwen model sometimes turns emojis into hex fragments when it writes JSON: "447e0f" is 👇
# (U+1F447 U+FE0F), "6a7e0f" is ⚠️ (U+26A0 U+FE0F), plus stray "d0" / "c0" lines.
HEXJUNK = re.compile(r"(?<![\w#@/.%-])(?=[0-9a-f]*\d)[0-9a-f]{1,5}e0f(?![\w/.%-])"          # emoji + U+FE0F remnant
                     r"|^[ \t]*(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{1,6}[ \t]*$", re.M)  # a hex code alone on a line


def _lead_emoji(text):
    m = re.match(r"\s*([^\w\s#(\"'“‘*]{1,3})\s", text or "")
    return m.group(1) if m and any(ord(ch) > 0x2000 for ch in m.group(1)) else ""


def scrub(text, reference="", original=""):
    """Removes hex junk that isn't in the facts/original, then restores the hook emoji and the closing
    👇 the original had."""
    text = text or ""
    allowed = (reference or "") + " " + (original or "")
    bad = {m.group(0).strip() for m in HEXJUNK.finditer(text) if m.group(0).strip() not in allowed}
    if not bad:
        return text
    for b in bad:
        text = re.sub(rf"(?<![\w#@/.%-]){re.escape(b)}(?![\w/.%-])", "", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    text = re.sub(r"^[ \t]+", "", text, flags=re.M)
    if original:
        emoji = _lead_emoji(original)
        if emoji and not _lead_emoji(text):
            text = f"{emoji} {text}"
        if original.rstrip().endswith("👇") and not text.rstrip().endswith("👇"):
            text = text.rstrip() + " 👇"
    return text


def ensure_hook(fb, story, card):
    """The house pattern opens every Facebook post with an emoji + a headline sentence of its own, not in
    capitals, with the REPORTS/DEVELOPING label when the story has one. If Groq's text lost it (it dives
    straight into a paragraph), the line is built from the card headline."""
    extra = " ".join([str(card.get("headline") or ""), str(card.get("subline") or ""), *map(str, card.get("narration") or []),
                      *story["facts"]])
    fb = normal_first_line((fb or "").strip(), extra)
    first = fb.splitlines()[0] if fb else ""
    label = f"{story['label']}: " if story["label"] in ("REPORTS", "DEVELOPING") else ""
    if _lead_emoji(fb) and len(first) <= 130 and (not label or label.strip(": ") in first):
        return fb
    emoji = _lead_emoji(fb) or {"Sports": "⚽", "Ghana Business": "📊", "Entertainment": "🎬", "World": "🌍",
                                "Tech": "💻"}.get(story["bucket"], "🇬🇭")
    hook = f"{emoji} {label}{str(card.get('headline') or story['headline']).rstrip('.')}."
    body = re.sub(r"^\s*" + re.escape(emoji) + r"\s*", "", fb) if _lead_emoji(fb) else fb
    if label and _lead_emoji(fb) and len(first) <= 130:   # only the label was missing
        return f"{emoji} {label}{body}"
    return f"{hook}\n\n{body}"


def scrub_written(written, story, original=None):
    """scrub() every text field of a Groq write (posts, card, video script)."""
    ref = " ".join(story["facts"]) + " " + story["quote"]["text"]
    for key in ("facebook", "x", "instagram", "whatsapp"):
        written[key] = scrub(written.get(key), ref, (original or {}).get(key, ""))
    c = written.get("card") or {}
    for key in ("headline", "subline", "highlight", "footer", "photoQuery"):
        if isinstance(c.get(key), str):
            c[key] = scrub(c[key], ref)
    for key in ("scenes", "narration", "photoQueries", "photoFallbacks", "points"):
        if isinstance(c.get(key), list):
            c[key] = [scrub(str(x), ref) for x in c[key]]
    return written


WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
_MON = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"


def allowed_weekdays(facts, today):
    """Weekdays the facts back: named in them, or the weekday of a date they give."""
    text = " ".join(facts)
    ok = {w for w in WEEKDAYS if re.search(rf"\b{w}\b", text, re.I)}
    day = date.fromisoformat(today)
    for m in re.finditer(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+{_MON}|\b{_MON}\s+(\d{{1,2}})\b", text, re.I):
        num, mon = (m.group(1), m.group(2)) if m.group(1) else (m.group(4), m.group(3))
        try:
            dt = date(day.year, MONTHS[mon.lower()[:3]], int(num))
        except (ValueError, KeyError):
            continue
        if dt > day + timedelta(days=180):
            dt = dt.replace(year=day.year - 1)
        ok.add(WEEKDAYS[dt.weekday()])
    return ok


def fix_weekdays(text, allowed):
    """Groq invents weekdays ("on Sunday" for a Wednesday match): drop any the facts don't back."""
    def repl(m):
        if m.group(2).capitalize() in allowed:
            return m.group(0)
        return " the" if m.group(3) else ""
    text = text or ""
    out = re.sub(r"\s?\b(on |this |last |next )?(monday|tuesday|wednesday|thursday|friday|saturday|sunday)('s)?\b",
                 repl, text, flags=re.I)
    if out != text:
        out = re.sub(r"(^|[.!?]\s+|\n)\s*the\b", lambda m: m.group(1) + "The", out)
        out = re.sub(r" +([.,;:!?])", r"\1", out)
    return out


def fit_x(text, story, log):
    """X posts name a source (master prompt, format B) and are 280 characters or fewer (X's weighting)."""
    if "source" not in text.lower():
        outlet = next((s.get("outlet") or domain(s["url"]) for s in story["sources"]), "")
        if outlet:
            m = re.search(r"\s#\w", text)
            cut = m.start() if m else len(text)
            text = f"{text[:cut].rstrip()} (Source: {outlet}){text[cut:]}"
    for _ in range(2):
        if x_length(text) <= 280:
            return text
        try:
            text = groq_json("You shorten X (Twitter) posts for GreaterNews without changing any fact.",
                             f"Shorten this X post to 250 characters or fewer (each emoji counts as 2). Keep the "
                             f"label, the key fact, the source and at most 2 hashtags. Add nothing new.\n\n{text}",
                             {"type": "object", "properties": {"x": {"type": "string"}}, "required": ["x"]},
                             max_tokens=1200).get("x") or text
        except GroqUnavailable:
            break
    while x_length(text) > 280 and re.search(r"\s#\w+\s*$", text):
        text = re.sub(r"\s#\w+\s*$", "", text)       # drop trailing hashtags first
    if x_length(text) > 280:
        cut = text[:270].rsplit(" ", 1)[0].rstrip(",;:-")
        text = cut + "…"
        _say(log, f"  groq x: hard-trimmed the X post for '{story['headline'][:50]}'")
    return text


def slugify(text, used):
    s = text.lower().replace("¢", "c").replace("₵", "c")
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()   # Coetzé -> coetze
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")[:60].rstrip("-") or "story"
    base, n = s, 2
    while s in used:
        s = f"{base}-{n}"
        n += 1
    used.add(s)
    return s


SCENE_OK = re.compile(r"^\[[^\]]+\]\s*\S+\s+\S+")   # "[LABEL] at least two words of caption"


def repair_scenes(scenes, narration, log):
    """Groq sometimes returns bare labels ("[THE LAUNCH]") with no caption: write the captions from the
    narration. Returns the fixed scenes, or [] (the story then posts as a card image, not a video)."""
    if all(SCENE_OK.match(s) for s in scenes):
        return scenes
    labels = [(re.match(r"^\[([^\]]+)\]", s).group(1) if re.match(r"^\[([^\]]+)\]", s) else "THE STORY") for s in scenes]
    try:
        data = groq_json("You write on-screen captions for a GreaterNews news video.",
                         "For each spoken line, write a caption of 3 to 6 words that packs in its key detail (a name, "
                         "number, place or outcome). Not a full sentence, no ending period, nothing that isn't in the "
                         "line.\n\n" + "\n".join(f"{i + 1}. {n}" for i, n in enumerate(narration)),
                         {"type": "object", "properties": {"captions": {"type": "array", "items": {"type": "string"}}},
                          "required": ["captions"]}, max_tokens=1200)
        caps = [str(c).strip().rstrip(".") for c in data.get("captions") or []]
    except GroqUnavailable:
        caps = []
    if len(caps) != len(scenes) or not all(caps):
        _say(log, "  groq write: the video captions were missing and couldn't be repaired — posting the card image")
        return []
    _say(log, "  groq write: video captions were bare labels — rewrote them from the narration")
    return [f"[{lab.upper()}] {cap}" for lab, cap in zip(labels, caps)]


def build_card(story, written, lead, used_slugs, log=None):
    c = written["card"]
    template = c.get("template") if c.get("template") in ("headline", "quote", "update", "stat") else "headline"
    if template == "quote" and not (c.get("attribution") or "").strip():
        template = "headline"
    if template == "stat" and not str(c.get("statValue") or "").strip():
        template = "headline"
    scenes = [str(x).strip() for x in (c.get("scenes") or []) if str(x).strip()]
    narration = [SIGN_OFF.sub("", str(x)).strip() for x in (c.get("narration") or [])]
    narration = [x for x in narration if x]
    queries = [str(x).strip() for x in (c.get("photoQueries") or [])]
    brolls = [str(x).strip() for x in (c.get("brollQueries") or [])]
    k = min(len(scenes), len(narration), 6)
    video = (lead or template == "stat") and k >= 3
    if video:
        scenes, narration = scenes[:k], narration[:k]
        queries = (queries + [""] * k)[:k]
        brolls = (brolls + [""] * k)[:k] if not story["sensitive"] else [""] * k
        # Groq often repeats one subject ("Bank of Ghana building") for every beat, and the video then
        # shows the same photo again and again: give repeats the next unused named subject instead.
        spare = [str(x).strip() for x in [c.get("photoQuery")] + list(c.get("photoFallbacks") or []) + story["people"]
                 if x and str(x).strip()]
        seen_q, fixed = set(), []
        for q in queries:
            if q and q.lower() in seen_q:
                q = next((s for s in spare if s.lower() not in seen_q), q)
            if q:
                seen_q.add(q.lower())
            fixed.append(q)
        queries = fixed if not story["sensitive"] else queries
        scenes = repair_scenes(scenes, narration, log)
        video = bool(scenes)
    if not video:
        scenes, narration, queries, brolls = [], [], [], []
    hook = SIGN_OFF.sub("", str(c.get("hook") or "")).strip() if video else ""
    question = SIGN_OFF.sub("", str(c.get("question") or "")).strip() if video else ""
    if question and "?" not in question and "comment" not in question.lower():
        question = ""   # not a question for the comments: the video's default one is used
    outlets = []
    for s in story["sources"]:
        o = (s.get("outlet") or domain(s["url"])).strip()
        if o and o not in outlets:
            outlets.append(o)
    footer = str(c.get("footer") or "").strip() or "Source: " + " / ".join(outlets[:3])
    if not footer.lower().startswith("source"):
        footer = "Source: " + footer
    article = None
    if not story["sensitive"] and story["bucket"] not in ("World", "Tech"):
        article = next((s["url"] for s in story["sources"] if domain(s["url"]).endswith(GHANA_OUTLETS)), None)
    sensitive = story["sensitive"]
    pq = str(c.get("photoQuery") or "").strip() or None
    try:
        dim = float(c.get("dim"))
    except (TypeError, ValueError):
        dim = 0.35
    dim = min(0.6, max(0.3, dim))
    if sensitive:
        dim = max(dim, 0.5)
    sound = str(c.get("sound") or "").strip().lower()
    return {
        "slug": slugify(str(c.get("headline")), used_slugs),
        "template": template,
        "headline": str(c.get("headline") or "").strip(),
        "subline": str(c.get("subline") or "").strip() if template in ("headline", "update", "stat") else "",
        "highlight": "" if sensitive else str(c.get("highlight") or "").strip(),
        "attribution": str(c.get("attribution") or "").strip() if template == "quote" else "",
        "chip": (str(c.get("chip") or "").strip().upper() or "UPDATE") if template == "update" else "",
        "statValue": str(c.get("statValue") or "").strip() if template == "stat" else "",
        "footer": footer,
        "dim": round(dim, 2),
        "formats": ["portrait"],
        "video": video,
        "photoUrl": None,
        "articleUrl": article,
        "photoQuery": None if (sensitive and not pq) else pq,
        "photoFallbacks": [] if sensitive else [str(x).strip() for x in (c.get("photoFallbacks") or []) if str(x).strip()][:3],
        "points": [] if sensitive else [str(x).strip() for x in (c.get("points") or []) if str(x).strip()][:3],
        "scenes": scenes,
        "hook": hook,
        "narration": narration,
        "question": question,
        "photoQueries": queries,
        "brollQueries": brolls,
        "sound": (sound if sound in SOUNDS else ("calm" if sensitive else "newsroom")) if video else "none",
        "voice": "groq" if video else "none",
    }


# ---- 5. BUILD -----------------------------------------------------------------------------------

def pack_markdown(label, slot, stories, cards, written, dropped, engine, why):
    out = [f"# GreaterNews — {slot.upper()} RUN — {label}", "",
           f"_Written by the Groq fallback ({engine}) because Claude was unavailable: {why}. Facts come only "
           "from the sources listed; every link was opened before writing. The supervisor checks every post "
           "before it is scheduled._", "", "## STORY MENU"]
    for i, (s, c) in enumerate(zip(stories, cards), 1):
        out.append(f"{i}. **{s['headline']}** — {s['bucket']} — {s['label'].title()}")
        out.append("   - Sources: " + "; ".join(f"{src.get('outlet') or domain(src['url'])} ({src['url']})" for src in s["sources"]))
    for i, (s, c, w) in enumerate(zip(stories, cards, written), 1):
        out += ["", f"## STORY {i}: {c['headline']} — {s['bucket']} — {s['label'].title()}", "",
                "**Verification notes:**"] + [f"- {f}" for f in s["facts"]]
        if s["quote"]["text"]:
            out.append(f"- **Quote:** \"{s['quote']['text']}\" ({s['quote']['speaker']})")
        out += ["", "**Sources:**"] + [f"- {src['url']} ({src.get('outlet') or domain(src['url'])}"
                                         f"{', ' + src['date'] if src.get('date') else ''})" for src in s["sources"]]
        out += ["", "### A. Facebook", w["facebook"].strip(), "", "### B. X (Twitter)", w["x"].strip(), "",
                "### C. Instagram", w["instagram"].strip(), "", "### D. WhatsApp", w["whatsapp"].strip()]
        if c["video"]:
            out += ["", "### E. Short Video Script (30–45s): today's #1 story" if i == 1 else "### E. Short Video Script",
                    f"**HOOK (0–3s):** {c.get('hook') or c['narration'][0]}", f"**STORY:** {' '.join(c['narration'][1:])}",
                    "**CTA:** Follow GreaterNews. News you can trust."]
        out += ["", "### F. News Card Text",
                f"- **Template:** {c['template'].title()}{' (chip: ' + c['chip'] + ')' if c['chip'] else ''}"
                f"{', with a video' if c['video'] else ''}",
                f"- **Headline:** {c['headline']}"]
        if c["highlight"]:
            out.append(f"- **Highlight phrase:** {c['highlight']}")
        if c["subline"]:
            out.append(f"- **Subline:** {c['subline']}")
        out += [f"- **Source strip:** ({c['footer']})",
                f"- **Photo:** articleUrl = {c['articleUrl'] or 'none'}. photoQuery = {c['photoQuery'] or 'none'}."
                + (f" Fallbacks: {', '.join(c['photoFallbacks'])}." if c["photoFallbacks"] else ""), "", "---"]
    dev = [s["headline"] for s in stories if s["label"] in ("DEVELOPING", "REPORTS")] + [d for d in dropped if "already covered" not in d]
    out += ["", "## DEVELOPING — follow up"] + ([f"- {d}" for d in dev] or ["- none"])
    return "\n".join(out) + "\n"


def queue_items(label, cards, written):
    items = []
    for c, w in list(zip(cards, written))[:3]:
        image = f"{label}/assets/{c['slug']}_4x5.png"
        items.append({"platform": "facebook", "status": "pending", "image": image,
                      "video": f"{label}/assets/{c['slug']}_9x16.mp4" if c["video"] else None, "text": w["facebook"].strip()})
        items.append({"platform": "x", "status": "pending", "image": image, "video": None, "text": w["x"].strip()})
    return items


def groq_daily_pack(label, slot, *, out_dir=CONTENT, log=None, why="the Claude API and the Claude Code login both failed"):
    """Research and write the day's pack on Groq. Returns (ok, engine, log_text)."""
    lines = []

    def say(msg):
        lines.append(msg)
        _say(log, msg)

    today = label[:10]
    started = datetime.now()
    USAGE.update(tokens=0, calls=0)
    try:
        covered = covered_headlines(label)
        say(f"groq fallback: researching the {slot} run for {label} ({len(covered)} covered headlines to skip)")
        lineup, dropped, search = None, [], ""
        if serper_key():   # Google News + reading the articles: real links and dates, few Groq tokens
            try:
                lineup, dropped = news_lineup(today, slot, covered, say)
                search = "Google News search + article reading"
            except (GroqUnavailable, requests.RequestException, ValueError, KeyError) as e:
                say(f"  google news path failed ({str(e)[:160]}) — trying Groq's own web search")
                lineup = None
        if lineup is None:   # no Serper key, or it failed: Groq's built-in browser search
            found, search_models, notes = find(today, slot, covered, say)
            for n in notes:
                say(f"  note: {n}")
            if not found and len(notes) == len(GROUPS):
                raise GroqUnavailable("every web-search pass failed")
            stories, dropped = check(found, today, covered, say)
            lineup = pick_lineup(stories, slot, say)
            search = f"{'/'.join(sorted(search_models)) or 'none'} web search"
        if not lineup and slot == "morning":
            raise GroqUnavailable("no story survived the source check")
        say(f"  groq pick: {len(lineup)} stories: " + " | ".join(s["headline"][:50] for s in lineup))
        system = write_system()
        cards, written, done, used = [], [], [], set()
        for i, story in enumerate(lineup, 1):
            try:
                w = write_story(story, i, slot, today, i <= 3, system, say)   # the top 3 post as Reels
            except GroqUnavailable as e:
                say(f"  groq write: story {i} failed ({e}); skipped")
                dropped.append(f"{story['headline'][:70]} (writing failed)")
                continue
            w = scrub_written(w, story)
            first_draft = {k: w[k] for k in ("facebook", "x", "instagram", "whatsapp")}
            w = factcheck(story, w, say)
            w = scrub_written(w, story, original=first_draft)
            w["facebook"] = ensure_hook(w["facebook"], story, w["card"])
            days = allowed_weekdays(story["facts"], today)
            for key in ("facebook", "x", "instagram", "whatsapp"):
                w[key] = fix_weekdays(w[key], days)
            w["card"]["subline"] = fix_weekdays(w["card"].get("subline"), days)
            w["card"]["narration"] = [fix_weekdays(n, days) for n in w["card"].get("narration") or []]
            w["x"] = fit_x(w["x"], story, say)
            card = build_card(story, w, len(cards) < 3, used, say)   # the first 3 written get videos (Reels)
            cards.append(card)
            written.append(w)
            done.append(story)
            say(f"  groq write: {i}. {card['headline']} [{card['template']}{', video' if card['video'] else ''}]"
                f" X {x_length(w['x'])} chars")
        lineup = done
        if not cards and slot == "morning":
            raise GroqUnavailable("no story could be written")
        engine = (f"{search} + {text_models()[0] if text_models() else '?'}, "
                  f"{USAGE['calls']} Groq calls, ~{USAGE['tokens'] // 1000}k tokens")
        os.makedirs(out_dir, exist_ok=True)
        with open(os.path.join(out_dir, f"greaternews_{label}.md"), "w", encoding="utf-8", newline="\n") as h:
            h.write(pack_markdown(label, slot, lineup, cards, written, dropped, engine, why))
        for name, obj in ((f"cards_{label}.json", {"date": label, "cards": cards}),
                          (f"queue_{label}.json", {"date": label, "items": queue_items(label, cards, written)})):
            with open(os.path.join(out_dir, name), "w", encoding="utf-8", newline="\n") as h:
                json.dump(obj, h, indent=2, ensure_ascii=False)
        mins = (datetime.now() - started).seconds // 60
        say(f"groq fallback: wrote {len(cards)} cards and {min(len(cards), 3) * 2} queue items in {mins} min")
        return True, f"Groq fallback ({engine})", "\n".join(lines)
    except GroqUnavailable as e:
        say(f"groq fallback FAILED: {e}")
        return False, "", "\n".join(lines)


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("label")
    ap.add_argument("--slot", choices=["morning", "evening"], default="morning")
    ap.add_argument("--out", required=True, help="folder for the three files (use a test folder, not content/)")
    a = ap.parse_args()
    ok, engine, _ = groq_daily_pack(a.label, a.slot, out_dir=a.out, why="manual test")
    print("OK" if ok else "FAILED", engine)
