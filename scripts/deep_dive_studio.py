"""GreaterNews Deep Dive Studio — a LOCAL control panel (runs on your machine).

Start it:
    python scripts/deep_dive_studio.py
Then open http://localhost:5200 in your browser. The page is scripts/deep_dive_studio.html, styled by
the shared design system src/ui/gn-ui.css (inlined per request — edit either and just reload).
AI: Claude first (secrets.json anthropic.api_key, see claude_client.py), Groq as the fallback.
From there you can:
  - Find hot stories   (Serper headlines, ranked by Claude -> Groq fallback)
  - Research a topic  (Claude API -> Claude Code login -> Groq web search; writes a cited brief + spec)
  - Review/edit the brief and the chapters/settings
  - Build the video   (ElevenLabs/Groq voice, captions, b-roll, ffmpeg)
  - Preview it inline
  - Queue + Schedule it to Facebook (2h out, reviewable there first)

It just drives the same scripts (deep_dive_build.py / deep_dive_publish.py / publish.py) — the
reliable local ffmpeg pipeline — behind a UI. Local only (binds 127.0.0.1).
"""

import json
import os
import re
import subprocess
import sys
import shutil
import threading
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

from claude_client import MODEL as CLAUDE_MODEL, ClaudeUnavailable, claude_json
from claude_client import api_key as claude_api_key
from claude_client import claude_research, last_json_block, run_claude_cli

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DD = os.path.join(ROOT, "content", "deep-dive")
SPEC = os.path.join(DD, "spec.json")
PORT = 5200

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)  # don't flash console windows on Windows
JOB_LOCK = threading.Lock()  # only one heavy job (build/research/schedule) at a time


def run(cmd):
    p = subprocess.run([sys.executable] + cmd, cwd=ROOT, capture_output=True, text=True,
                       stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def _secrets():
    p = os.path.join(ROOT, "secrets.json")
    return json.load(open(p, encoding="utf-8")) if os.path.exists(p) else {}


# Buckets we scan for hot stories: (label, query, country-bias)
TREND_BUCKETS = [
    ("World", "breaking world news today", None),
    ("Ghana", "Ghana breaking news today", "gh"),
    ("Africa", "Africa top news today", None),
    ("Business", "global economy and markets news today", None),
    ("Energy", "oil gas and energy prices news today", None),
    ("Tech", "technology and AI news today", None),
    ("Sports", "major sports news today", None),
    ("Health", "global health and medical news today", None),
]


def serper_news(query, gl=None):
    key = _secrets().get("serper", {}).get("api_key")
    if not key:
        return []
    body = {"q": query, "num": 10}
    if gl:
        body["gl"] = gl
    r = requests.post("https://google.serper.dev/news",
                      headers={"X-API-KEY": key, "Content-Type": "application/json"},
                      json=body, timeout=20)
    r.raise_for_status()
    return r.json().get("news", [])


MAX_AGE_DAYS = 3


def _age_days(when):
    """Age in days of a news-feed date ('5 hours ago', '2 weeks ago', '23 Jun 2026', 'Aug 11, 2026');
    None when it can't be read."""
    when = (when or "").strip()
    m = re.match(r"(\d+)\s+(minute|hour|day|week|month|year)s?\s+ago", when, re.I)
    if m:
        per = {"minute": 0, "hour": 0, "day": 1, "week": 7, "month": 30, "year": 365}[m.group(2).lower()]
        return int(m.group(1)) * per
    for fmt in ("%d %b %Y", "%b %d, %Y", "%d %B %Y", "%B %d, %Y"):
        try:
            return (date.today() - datetime.strptime(when, fmt).date()).days
        except ValueError:
            continue
    return None


def trending_stories():
    """Scan the buckets (in parallel) and return a deduped list of current headlines (≤ 3 days old)."""
    def fetch(bucket):
        label, query, gl = bucket
        try:
            return label, serper_news(query, gl)
        except Exception:
            return label, []

    with ThreadPoolExecutor(max_workers=len(TREND_BUCKETS)) as ex:
        by_label = dict(ex.map(fetch, TREND_BUCKETS))

    out, seen = [], set()
    for label, query, gl in TREND_BUCKETS:
        for n in (by_label.get(label) or [])[:6]:
            title = (n.get("title") or "").strip()
            key = title.lower()[:60]
            if not title or key in seen:
                continue
            age = _age_days(n.get("date", ""))
            if age is not None and age > MAX_AGE_DAYS:
                continue   # the news feed mixes in old and recycled stories (e.g. a 2020 death re-posted as "breaking")
            seen.add(key)
            out.append({"bucket": label, "title": title,
                        "source": n.get("source", ""), "date": n.get("date", ""),
                        "link": n.get("link", ""), "snippet": n.get("snippet", "")})
    return out


CURATE_SCHEMA = {
    "type": "object",
    "properties": {"picks": {"type": "array", "items": {
        "type": "object",
        "properties": {"index": {"type": "integer"}, "score": {"type": "integer"}, "angle": {"type": "string"},
                       "why_now": {"type": "string"}, "topic": {"type": "string"}},
        "required": ["index", "score", "angle", "why_now", "topic"]}}},
    "required": ["picks"],
}


def _picks_from(data, stories):
    picks = []
    for p in (data or {}).get("picks", []):
        i = p.get("index")
        if isinstance(i, int) and 0 <= i < len(stories):
            s = dict(stories[i])
            s.update(score=p.get("score"), angle=p.get("angle", ""), why_now=p.get("why_now", ""),
                     topic=p.get("topic") or stories[i]["title"])
            picks.append(s)
    return picks


def curate(stories, want=6):
    """Rank the headlines for explainers: Claude first (your API credit), Groq as the fallback.
    Returns (picks, engine_label)."""
    if not stories:
        return [], ""
    system, user = _curate_prompt(stories, want)
    try:
        return _picks_from(claude_json(system, user, CURATE_SCHEMA, max_tokens=8000, effort="low",
                                       timeout=60), stories), f"Claude ({CLAUDE_MODEL})"
    except ClaudeUnavailable as e:
        print(f"  curate: Claude unavailable ({e}); using Groq")
    return groq_curate(stories, want), "Groq (fallback)"


def _curate_prompt(stories, want):
    listing = f"Today is {date.today():%A %d %B %Y}.\n" + "\n".join(
        f"{i}. [{s['bucket']}] {s['title']} - {s.get('source', '')}" + (f" ({s['date']})" if s.get("date") else "")
        for i, s in enumerate(stories))
    system = (
        "You are the commissioning editor for GreaterNews, a channel for Ghanaians and Africans at home and abroad making 1-3 minute "
        "REFERENCED explainer videos. The audience is Ghanaian — and Ghanaians follow BOTH local news "
        "AND the world's biggest stories. Pick the headlines that make the strongest explainers for them, "
        "blending the two.\n"
        "SCORE 8-10 (top picks) — EITHER (a) a clear Ghana or Africa angle, OR (b) a genuinely MAJOR world "
        "story people everywhere are following: big wars and geopolitics, the global economy and markets, "
        "fuel and oil, pandemics and health emergencies, major elections, huge disasters, or world-changing "
        "technology. A world-shaking story does NOT need a Ghana link to score high.\n"
        "SCORE 5-7: solid but more niche or slower-moving stories.\n"
        "SCORE 1-3 (keep OUT of the picks): bare sports results/scores/transfers, celebrity and "
        "entertainment gossip, royal/lifestyle fluff, clickbait listicles, and minor local crime.\n"
        "Make sure the final picks BLEND the day's biggest WORLD stories with the strongest Ghana/Africa "
        "ones — do not let either crowd the other out.")
    user = (
        "Headlines:\n" + listing + "\n\nReturn JSON of the form "
        '{"picks":[{"index":<int from the list>,"score":<1-10>,'
        '"angle":"the Ghana/Africa link OR the global stake, in a few words",'
        '"why_now":"one short sentence on why it matters now",'
        '"topic":"a specific research query to brief this story"}]} '
        "with up to " + str(want) + " picks, best first, blending top WORLD stories and Ghana/Africa "
        "ones. If several headlines cover the SAME underlying story, include only the single strongest "
        "one (never list the same story twice). Include only stories worth a full explainer (score 5+); "
        "skip thin sports/celebrity items.")
    return system, user


def groq_curate(stories, want=6):
    """Fallback editorial triage on Groq (same prompt as Claude gets). groq_client picks a model the
    account can use now — the old default, llama-3.3-70b-versatile, was retired and broke this."""
    if not stories:
        return []
    from groq_client import GroqUnavailable, groq_json
    system, user = _curate_prompt(stories, want)
    try:
        return _picks_from(groq_json(system, user, CURATE_SCHEMA, max_tokens=3000, patience=150), stories)
    except GroqUnavailable as e:
        print(f"  curate: Groq failed too ({e})")
        return []


PAGE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "deep_dive_studio.html")
GN_UI_CSS = os.path.join(ROOT, "src", "ui", "gn-ui.css")   # the design system shared with the web app
LOGO = os.path.join(ROOT, "public", "logo.png")


def page_html():
    """The Studio page (scripts/deep_dive_studio.html) with the shared GN UI stylesheet inlined.
    Read on every request, so edits to either file show up on reload without restarting."""
    html = open(PAGE_FILE, encoding="utf-8").read()
    try:
        css = open(GN_UI_CSS, encoding="utf-8").read()
    except OSError:
        css = ""
    return html.replace("/*GN_UI*/", css, 1)


def research_prompt(topic, length="auto"):
    """The Deep Dive research brief for the claude CLI -> (slug, prompt)."""
    slug = re.sub(r"[^a-z0-9]+", "-", topic.lower()).strip("-")[:40] or "deep-dive"
    # Each chapter is ~10-12s of voice, so the chapter count sets the running time. Over 15 Deep Dives the
    # length was 4.3s + 0.44s a word, never more than 7.5s off: 165 words stay under the 90 seconds Facebook
    # allows a Reel, which is what it shows to people who don't follow the page yet.
    short = ("6 or 7 chapters and at most 165 words in all of them together (about 75 seconds; it must stay under "
             "90) that arc: hook, why it matters to Ghanaians (when a source supports it), what/where, why now, "
             "the numbers, what's next")
    long_ = ("9 to 13 chapters (about 2-3 minutes) for a big, multi-part story: hook, why it matters to "
             "Ghanaians and Africans (when a source supports it), background, the key moments in order, "
             "who the players are, the numbers, reactions, what's next")
    length_rule = {
        "short": f"Write {short}.",
        "long": f"Write {long_}. Only include facts your sources support - never pad to fill time.",
    }.get(length, f"Choose the length the story deserves: {short} for a single development; or {long_} "
                  f"when the story has several stages and enough verified facts to fill it. Never pad.")
    prompt = (
        f"You are the GreaterNews deep-dive researcher. Research this story for GreaterNews, a news "
        f"channel for Ghanaians and Africans at home and abroad: \"{topic}\". Web-search and verify with 2+ independent current sources. "
        f"Write TWO files. (1) content/deep-dive/{slug}.md: a cited brief — one-line summary, a Ghana/"
        f"Africa angle ONLY if a source states a concrete link (never invent one or close on 'what it means for Ghana' without it), timeline, key facts (each with a source), the numbers, what's next, "
        f"and a numbered References list with URLs. (2) content/deep-dive/spec.json with EXACTLY this shape: "
        f'{{"slug":"{slug}","captions":"highlight","music":"generated","voice":"groq","groq_voice":"hannah",'
        f'"cover":{{"headline":"6-9 word Title Case card headline; when its main claim or figure rests on one outlet, start with that outlet, e.g. FT: ...","highlight":"2-4 words of it to colour gold",'
        f'"subline":"one short sentence of context, under 16 words",'
        f'"points":["2 or 3 key facts for the lower half of the cover, each \'[LABEL] short fact\' with a 1-2 word '
        f'ALL-CAPS label and at most 7 words, e.g. \'[THE TOLL] 122 bodies found so far\'; never repeat the headline"],'
        f'"query":"the cover photo: one person, place, building or object from the story that a free photo library has, never an event"}},'
        f'"post":{{"caption":"a punchy 1-2 sentence hook","body":"2-3 lines of the key facts",'
        f'"question":"one question of at most 10 words that anyone can answer from their own life",'
        f'"sources":[{{"name":"Outlet (what it backs)","url":"https://real-url-from-your-research"}}],'
        f'"cta":"Follow GreaterNews - news you can trust.","hashtags":["#GreaterNews","#Ghana","#Explainer"]}},'
        f'"chapters":[{{"say":"one spoken sentence ~18-26 words, facts only","visual":{{"type":"broll, still or clip",'
        f'"query":"a concrete subject for a free photo or stock-video library"}}}}]}}. {length_rule} '
        f"Chapter 1 is the hook and decides whether people keep watching: if the story touches Ghanaians "
        f"(prices, the cedi, fuel, jobs, school, health, travel, Ghanaians abroad, cocoa or gold) and a source "
        f"supports it, open with THAT effect; otherwise open with the most striking fact or speak to the "
        f"viewer directly. Never save the Ghana impact for the end. "
        f"Keep every 'say' to ONE sentence of at most 26 words (the voice engine takes short lines). "
        f"Facts only from your sources. "
        f"Write numbers and dates in 'say' as WORDS (e.g. 'one-nil', 'June twenty-fourth') so the voice reads "
        f"them right; captions turn them into digits. Give a little-known organisation its full name in 'say', then call "
        f"it 'the centre' or 'the group': the voice misreads abbreviations such as CREA (IMF, ECOWAS or NDC are fine). 'still' queries name ONE real person, place, building or "
        f"organisation that Wikipedia or Wikimedia Commons has a photo of, e.g. 'Jensen Huang' or 'Bank of Ghana' "
        f"(photos of a news event belong to agencies and can't be used); 'broll' queries are generic Pexels stock-VIDEO searches that must literally show what "
        f"is said (never name a person or place in a broll query; use a still for anything specific). "
        f"People watch moving pictures far more than photos: make at least TWO THIRDS of the chapters "
        f"'clip' or 'broll', and use 'still' only for a specific person, document, map or place. "
        f"'clip' = REAL news footage of the event, used only when a free-to-reuse copy exists (public-domain "
        f"U.S. government video such as DVIDS military footage, VOA or the White House, or CC-licensed video "
        f"on Wikimedia Commons); otherwise the build shows a photo for that query. Use 'clip' for 1-3 "
        f"chapters about a concrete, filmed moment (strikes, disasters and rescues, summits, a head of "
        f"state's speech), with a query worded like a news-archive title that names the subject, e.g. "
        f"'U.S. forces strikes Iran' or 'Mahama speech Accra'. Never use broadcaster clips (TV news, "
        f"YouTube news channels). "
        f"The final chapter's spoken 'say' MUST end with the exact sign-off: Follow GreaterNews, news you can trust."
    )
    return slug, prompt


API_DELIVERY = (
    " DELIVERY: you cannot write files in this session. Instead, when the research is done, return ONE JSON "
    "object in a single ```json fenced block, exactly: {\"brief_md\": \"<the full markdown brief described in (1)>\", "
    "\"spec\": <the spec object described in (2)>}. Nothing after the block.")


def run_research(topic, length="auto"):
    """Research a topic into content/deep-dive/<slug>.md + spec.json. Claude API first (Anthropic-hosted web
    search on the GreaterNews API credit — no CLI login, no subscription limits), the claude CLI's own login
    as the fallback. Used by the Studio's Research button and the automatic Deep Dive (deep_dive_auto.py)."""
    slug, prompt = research_prompt(topic, length)
    log = ""
    try:
        text, usage = claude_research(
            "You are the GreaterNews deep-dive researcher: verify every fact with 2+ independent current sources "
            "and cite them. Never invent facts, quotes, numbers or URLs.", prompt + API_DELIVERY,
            max_tokens=32000, effort="high")
        data = last_json_block(text)
        spec = data.get("spec") or {}
        if spec.get("slug") != slug or not spec.get("chapters") or not data.get("brief_md"):
            raise ClaudeUnavailable("reply was missing the brief or a valid spec")
        with open(os.path.join(DD, f"{slug}.md"), "w", encoding="utf-8", newline="\n") as h:
            h.write(data["brief_md"].rstrip() + "\n")
        with open(SPEC, "w", encoding="utf-8", newline="\n") as h:
            json.dump(spec, h, indent=2, ensure_ascii=False)
        os.makedirs(os.path.join(DD, "specs"), exist_ok=True)
        shutil.copy(SPEC, os.path.join(DD, "specs", f"{slug}.json"))
        return {"ok": True, "engine": f"Claude API ({CLAUDE_MODEL}, {usage})", "slug": slug, "log": "researched via the API"}
    except (ClaudeUnavailable, ValueError) as e:
        log = f"[Claude API] {e}\n"

    def check():  # the spec must really be for THIS topic (not a stale leftover)
        written = json.load(open(SPEC, encoding="utf-8"))
        return written.get("slug") == slug and bool(written.get("chapters"))

    ok, engine, cli_log = run_claude_cli(prompt, check=check, timeout=900)
    if ok:  # preserve this spec alongside the others
        os.makedirs(os.path.join(DD, "specs"), exist_ok=True)
        shutil.copy(SPEC, os.path.join(DD, "specs", f"{slug}.json"))
        return {"ok": ok, "engine": engine, "slug": slug, "log": (log + cli_log) or "research failed"}
    print("  research: Claude API and Claude Code login both failed — trying Groq")
    g = groq_deep_dive(topic, slug, prompt)
    return {"ok": g["ok"], "engine": g["engine"], "slug": slug, "log": log + cli_log + g["log"]}


DD_SPEC_SCHEMA = {"type": "object", "properties": {
    "slug": {"type": "string"},
    "cover": {"type": "object", "properties": {"headline": {"type": "string"}, "highlight": {"type": "string"},
                                               "subline": {"type": "string"}, "query": {"type": "string"},
                                               "points": {"type": "array", "items": {"type": "string"}}}},
    "post": {"type": "object", "properties": {
        "caption": {"type": "string"}, "body": {"type": "string"},
        "sources": {"type": "array", "items": {"type": "object", "properties": {
            "name": {"type": "string"}, "url": {"type": "string"}}}},
        "cta": {"type": "string"}, "question": {"type": "string"},
        "hashtags": {"type": "array", "items": {"type": "string"}}}},
    "chapters": {"type": "array", "items": {"type": "object", "properties": {
        "say": {"type": "string"},
        "visual": {"type": "object", "properties": {"type": {"type": "string"}, "query": {"type": "string"}}}}}}},
    "required": ["slug", "cover", "post", "chapters"]}


def groq_deep_dive(topic, slug, prompt):
    """Last-resort Deep Dive research on Groq, the same job in two steps that fit its free tier:
    (1) web research written up as the cited brief; every reference link is opened and dead or
    invented ones are removed; (2) the spec, from the brief only, under the same instructions Claude
    gets. Returns {"ok", "engine", "log"}."""
    from groq_client import GroqUnavailable, groq_json, groq_research, text_models
    from groq_news import link_status
    notes = []
    try:
        brief, model = groq_research(
            f"Today is {date.today():%A %d %B %Y}. You are the GreaterNews deep-dive researcher. Search the web now "
            f"and research this story for GreaterNews, a news channel for Ghanaians and Africans at home and abroad: \"{topic}\". Verify each fact with 2+ "
            "independent current sources. The news hook must be from the last few days: if the latest reporting you "
            "find is older than a week, start the brief with the line STALE: and the date of the latest report. "
            "Older events are background only, and must be dated as past. Never invent facts, quotes, numbers or "
            "URLs: use only pages you found.\nWrite the cited brief in markdown, "
            "under 900 words: '# <title>', a one-line summary, '## Ghana / Africa angle' (if relevant), "
            "'## Timeline', '## Key facts' (each ending with its reference number like [1]), '## The numbers', "
            "'## What's next', and '## References': a numbered list, one per line: [n] Outlet — headline — full URL.",
            max_tokens=5000)
    except GroqUnavailable as e:
        return {"ok": False, "engine": "", "log": f"[Groq] research failed: {e}\n"}
    if re.match(r"\s*\**STALE", brief):
        return {"ok": False, "engine": "", "log": f"[Groq] not current news — {brief.strip().splitlines()[0][:160]}\n"}
    urls = list(dict.fromkeys(re.findall(r"https?://[^\s)\]>\"']+", brief)))
    with ThreadPoolExecutor(8) as pool:
        status = dict(zip(urls, pool.map(link_status, urls)))
    good = [u for u in urls if status[u] == "ok"]
    dead = [u for u in urls if status[u] != "ok"]
    for u in dead:   # an invented or dead link must not be published as a reference
        brief = brief.replace(u, "(link did not open — removed)")
    notes.append(f"[Groq] researched via {model}: {len(good)} working reference link(s), {len(dead)} removed")
    if len(good) < 2:
        return {"ok": False, "engine": "", "log": "\n".join(notes) + "\n[Groq] fewer than 2 working sources — not used\n"}
    delivery = (" DELIVERY: you cannot write files. The brief (1) is ALREADY WRITTEN, below; use only its facts "
                "and only these source URLs: " + ", ".join(good[:8]) + ". Return ONLY the spec object (2) as JSON.\n\n"
                "THE BRIEF:\n" + brief[:6000])
    try:
        spec = groq_json("You are the GreaterNews deep-dive producer. You turn a cited research brief into the video "
                         "spec. Never add facts that are not in the brief.", prompt + delivery, DD_SPEC_SCHEMA,
                         max_tokens=3800, patience=300)
    except GroqUnavailable as e:
        return {"ok": False, "engine": "", "log": "\n".join(notes) + f"\n[Groq] spec failed: {e}\n"}
    chapters = [c for c in spec.get("chapters") or [] if isinstance(c, dict) and str(c.get("say") or "").strip()]
    if len(chapters) < 4:
        return {"ok": False, "engine": "", "log": "\n".join(notes) + "\n[Groq] the spec had too few chapters\n"}
    for c in chapters:
        v = c.get("visual") if isinstance(c.get("visual"), dict) else {}
        c["visual"] = {"type": v.get("type") if v.get("type") in ("broll", "still", "clip") else "still",
                       "query": str(v.get("query") or topic)}
    if not re.search(r"follow greater\s*news", chapters[-1]["say"], re.I):
        chapters[-1]["say"] = chapters[-1]["say"].rstrip() + " Follow GreaterNews, news you can trust."
    post = spec.get("post") if isinstance(spec.get("post"), dict) else {}
    sources = [s for s in post.get("sources") or [] if isinstance(s, dict) and s.get("url") in good]
    if not sources:
        sources = [{"name": urllib.parse.urlparse(u).hostname.replace("www.", ""), "url": u} for u in good[:4]]
    post.update(sources=sources, cta=post.get("cta") or "Follow GreaterNews - news you can trust.",
                hashtags=post.get("hashtags") or ["#GreaterNews", "#Ghana", "#Explainer"])
    out = {"slug": slug, "captions": "highlight", "music": "generated", "voice": "groq", "groq_voice": "hannah",
           "cover": spec.get("cover") or {"headline": topic[:60], "highlight": "", "subline": "", "query": topic},
           "post": post, "chapters": chapters}
    with open(os.path.join(DD, f"{slug}.md"), "w", encoding="utf-8", newline="\n") as h:
        h.write(brief.rstrip() + "\n\n_Researched by the Groq fallback (Claude was unavailable); every reference "
                "link was opened before use._\n")
    with open(SPEC, "w", encoding="utf-8", newline="\n") as h:
        json.dump(out, h, indent=2, ensure_ascii=False)
    os.makedirs(os.path.join(DD, "specs"), exist_ok=True)
    shutil.copy(SPEC, os.path.join(DD, "specs", f"{slug}.json"))
    engine = f"Groq fallback ({model} web search + {text_models()[0] if text_models() else '?'})"
    return {"ok": True, "engine": engine, "log": "\n".join(notes) + f"\n[Groq] spec: {len(chapters)} chapters\n"}


class H(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json"):
        b = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/":
            return self._send(200, page_html(), "text/html; charset=utf-8")
        if path == "/logo.png" and os.path.exists(LOGO):
            return self._send(200, open(LOGO, "rb").read(), "image/png")
        if path == "/spec":
            return self._send(200, open(SPEC, encoding="utf-8").read() if os.path.exists(SPEC) else "{}")
        if path == "/brief":
            spec = json.load(open(SPEC, encoding="utf-8")) if os.path.exists(SPEC) else {}
            md = os.path.join(DD, spec.get("brief") or f"{spec.get('slug','')}.md")
            if not os.path.exists(md):  # fall back to any brief in the folder
                mds = [f for f in os.listdir(DD) if f.endswith(".md")]
                md = os.path.join(DD, mds[0]) if mds else md
            return self._send(200, open(md, encoding="utf-8").read() if os.path.exists(md) else "(no brief yet — Research a topic)", "text/plain; charset=utf-8")
        if path == "/video":
            return self._serve_video()
        if path == "/cover":
            spec = json.load(open(SPEC, encoding="utf-8")) if os.path.exists(SPEC) else {}
            png = os.path.join(DD, f"{spec.get('slug', '')}_cover.png")
            if not os.path.exists(png):
                return self._send(404, "no cover")
            return self._send(200, open(png, "rb").read(), "image/png")
        if path == "/trending":
            try:
                return self._send(200, json.dumps({"stories": trending_stories()}))
            except Exception as e:
                return self._send(200, json.dumps({"stories": [], "error": str(e)}))
        if path == "/curate":
            try:
                stories = trending_stories()
                picks, engine = curate(stories)
                return self._send(200, json.dumps({"picks": picks, "all": stories, "engine": engine}))
            except Exception as e:
                return self._send(200, json.dumps({"picks": [], "all": [], "error": str(e)}))
        if path == "/status":
            s = _secrets()
            return self._send(200, json.dumps({
                "claude": bool(claude_api_key()), "claude_model": CLAUDE_MODEL,
                "groq": bool((s.get("groq") or {}).get("api_key")),
                "serper": bool((s.get("serper") or {}).get("api_key")),
                "pexels": bool((s.get("pexels") or {}).get("api_key")),
                "wikimedia": bool((s.get("wikimedia") or {}).get("contact")),
                "facebook": bool((s.get("facebook") or {}).get("page_token")),
                "busy": JOB_LOCK.locked()}))
        self._send(404, "{}")

    def _serve_video(self):
        spec = json.load(open(SPEC, encoding="utf-8"))
        vid = os.path.join(DD, f"{spec['slug']}_9x16.mp4")
        if not os.path.exists(vid):
            return self._send(404, "no video")
        size = os.path.getsize(vid)
        rng = self.headers.get("Range")
        with open(vid, "rb") as f:
            if rng and (m := re.match(r"bytes=(\d+)-(\d*)", rng)):
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else size - 1
                f.seek(start)
                data = f.read(end - start + 1)
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(size))
                self.end_headers()
                self.wfile.write(f.read())

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length).decode("utf-8") if length else "{}"
        if path == "/spec":
            spec = json.loads(body)
            with open(SPEC, "w", encoding="utf-8", newline="\n") as h:
                json.dump(spec, h, indent=2, ensure_ascii=False)
            return self._send(200, json.dumps({"ok": True, "spec": spec}))
        if path in ("/build", "/schedule", "/post", "/research"):
            if not JOB_LOCK.acquire(blocking=False):
                return self._send(200, json.dumps(
                    {"ok": False, "log": "Another job (build/research/schedule) is already running — "
                                         "wait for it to finish."}))
            try:
                if path == "/build":
                    code, out = run([os.path.join("scripts", "deep_dive_build.py"), SPEC])
                    return self._send(200, json.dumps({"ok": code == 0, "log": out}))
                if path in ("/schedule", "/post"):
                    # /schedule: lands in Facebook's scheduled queue 2h out; /post: goes live now
                    # (like the daily image posts). Either way the cover card is the thumbnail.
                    slug = json.load(open(SPEC, encoding="utf-8"))["slug"]
                    c1, o1 = run([os.path.join("scripts", "deep_dive_publish.py"), SPEC])
                    when = ["--schedule", "+2h"] if path == "/schedule" else []
                    c2, o2 = run([os.path.join("scripts", "publish.py"), "--date", f"deepdive_{slug}", "--all"] + when)
                    ok = c1 == 0 and c2 == 0 and "FAILED" not in o2
                    return self._send(200, json.dumps({"ok": ok, "log": o1 + "\n" + o2}))
                req = json.loads(body)  # /research
                return self._research(req.get("topic", "").strip(), req.get("length", "auto"))
            finally:
                JOB_LOCK.release()
        self._send(404, "{}")

    def _research(self, topic, length="auto"):
        return self._send(200, json.dumps(run_research(topic, length)))

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    print(f"GreaterNews Deep Dive Studio -> http://localhost:{PORT}")
    # Windows lets a second copy bind the same port (SO_REUSEADDR) and then requests land on the
    # OLD copy's code — refuse to start twice instead (2026-11-26: a stale resolver served old TTS).
    ThreadingHTTPServer.allow_reuse_address = False
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
