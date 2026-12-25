"""GreaterNews automatic news run — hot news in, scheduled Facebook posts out, a report to the editor.

  python scripts/news_run.py --slot morning     (Task Scheduler, ~06:00 — via morning-run.cmd)
  python scripts/news_run.py --slot evening     (Task Scheduler, ~17:00 — via evening-run.cmd)
  options: --deep-dive yes|no|auto (auto = Mon/Wed/Fri mornings), --no-publish (everything except posting)

Steps: build the app -> Claude researches + writes the day's pack/cards/queue (API credit first, CLI
login as fallback) -> render cards + videos (news clips when free footage exists) -> schedule the
Facebook posts to go live 2h out, 45 min apart (editable/deletable in Facebook until then) ->
optional automatic Deep Dive -> report on Telegram / email / PC pop-up (scripts/notify.py),
including failures, so a silent dead run (like 2026-11-26's "Not logged in") can't happen again.
Run label: the date for the morning run, "<date>-pm" for the evening run (separate files).
"""

import argparse
import glob
import json
import os
import re
import socket
import subprocess
import sys
import time
import traceback
import urllib.parse
from datetime import date, datetime, timedelta, timezone

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from claude_client import ClaudeUnavailable, claude_research, last_json_block, run_claude_cli  # noqa: E402
from notify import notify  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONTENT = os.path.join(ROOT, "content")
LOG = os.path.join(CONTENT, "news-run.log")
PY = sys.executable
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
GHANA_TZ = timezone.utc  # Ghana is UTC+0 all year

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def log(msg):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line)
    with open(LOG, "a", encoding="utf-8") as h:
        h.write(line + "\n")


def run(cmd, timeout=1800, **kw):
    """Run a command, log its tail, return (returncode, output)."""
    try:
        p = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=timeout, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW, **kw)
        out = (p.stdout or "") + (p.stderr or "")
        code = p.returncode
    except subprocess.TimeoutExpired:
        out, code = f"timed out after {timeout}s", -1
    with open(LOG, "a", encoding="utf-8") as h:
        h.write(out[-4000:] + "\n")
    return code, out


SLOT_RULES = {
    "morning": ("MORNING RUN for {LABEL}. Cover today's top stories."),
    "evening": ("EVENING RUN for {LABEL}. This morning's pack is C:\\GreaterNews\\content\\greaternews_{TODAY}.md and "
                "its queue is C:\\GreaterNews\\content\\queue_{TODAY}.json (if they exist). Cover only stories that broke "
                "or moved on SINCE this morning — 2 to 4 of them, strongest first. Do not repeat a morning story unless "
                "there is a significant verified new development; then use the 'update' template with chip UPDATE. "
                "If nothing new clears the verification bar, write the files with an empty cards list and an empty "
                "items list rather than padding."),
}


def _read(path, limit=None):
    try:
        text = open(path, encoding="utf-8").read()
        return text[-limit:] if limit else text
    except OSError:
        return ""


def already_covered(label):
    """What the API run can't look up itself: the posting log + headlines of the latest packs."""
    parts = ["posted_log.md (most recent last):\n" + _read(os.path.join(ROOT, "posted_log.md"), 6000)]
    packs = sorted(glob.glob(os.path.join(CONTENT, "greaternews_*.md")), key=os.path.getmtime)[-4:]
    for p in packs:
        heads = [l.strip() for l in _read(p).splitlines() if l.startswith("## STORY")]
        if heads:
            parts.append(f"{os.path.basename(p)}:\n" + "\n".join(heads))
    return "\n\n".join(parts)


API_DELIVERY = (
    "\n\nDELIVERY (overrides any instruction above to read or write files): you cannot read or write files in "
    "this session. The files you were told to check are summarised below. When the research is done, return "
    "ONE JSON object in a single ```json fenced block, exactly: "
    "{\"pack_md\": \"<the full markdown pack you would have written to greaternews_{LABEL}.md>\", "
    "\"cards\": <the exact object for cards_{LABEL}.json>, \"queue\": <the exact object for queue_{LABEL}.json>}. "
    "Nothing after the block.\n\nALREADY COVERED — do not repeat these stories:\n{COVERED}")


def research(label, slot):
    """Claude API (hosted web search, the API credit) writes the pack/cards/queue; the claude CLI login is the
    first fallback, and Groq (groq_news.py: same rules, same files, done in small steps) the last."""
    template = open(os.path.join(ROOT, "scripts", "news_run_prompt.md"), encoding="utf-8").read()
    rules = SLOT_RULES[slot].replace("{LABEL}", label).replace("{TODAY}", date.today().isoformat())
    prompt = template.replace("{SLOT_RULES}", rules).replace("{LABEL}", label)
    paths = {k: os.path.join(CONTENT, f"{k}_{label}.json") for k in ("cards", "queue")}
    pack_path = os.path.join(CONTENT, f"greaternews_{label}.md")
    out = ""
    try:
        system = _read(os.path.join(ROOT, "GreaterNews_Master_Prompt.md"))
        user = prompt + API_DELIVERY.replace("{LABEL}", label).replace("{COVERED}", already_covered(label))
        text, usage = claude_research(system, user, max_tokens=64000, effort="high", timeout=2400)
        data = last_json_block(text)
        cards, queue = data.get("cards") or {}, data.get("queue") or {}
        if not isinstance(cards.get("cards"), list) or not isinstance(queue.get("items"), list) or not data.get("pack_md"):
            raise ClaudeUnavailable("reply was missing the pack, cards or queue")
        cards["date"], queue["date"] = label, label
        with open(pack_path, "w", encoding="utf-8", newline="\n") as h:
            h.write(data["pack_md"].rstrip() + "\n")
        for key, obj in (("cards", cards), ("queue", queue)):
            with open(paths[key], "w", encoding="utf-8", newline="\n") as h:
                json.dump(obj, h, indent=2, ensure_ascii=False)
        return True, f"Claude API ({usage})", "researched via the API"
    except (ClaudeUnavailable, ValueError) as e:
        out = f"[Claude API] {e}\n"
        log(f"API research failed ({e}) — trying the claude CLI login")

    started = time.time()

    def check():  # the CLI run must have written THIS run's files
        return all(os.path.exists(p) and os.path.getmtime(p) >= started - 5 for p in paths.values())

    ok, engine, cli_out = run_claude_cli(prompt, check=check, allowed_tools="Read,Write,Glob,Grep,WebSearch,WebFetch",
                                         bypass_permissions=False, timeout=2400)
    out += cli_out
    with open(LOG, "a", encoding="utf-8") as h:
        h.write(out[-6000:] + "\n")
    if ok:
        return ok, engine, out

    # Last resort: Groq (the other provider) does the same job in small steps — see groq_news.py.
    why = out.strip().splitlines()[-1][:160] if out.strip() else "no reply"
    log(f"Claude CLI login failed too ({why}) — trying the Groq fallback")
    try:
        from groq_news import groq_daily_pack
        ok, engine, groq_out = groq_daily_pack(label, slot, out_dir=CONTENT, log=log,
                                               why="the Claude API and the Claude Code login both failed")
    except Exception as e:   # the fallback must never crash the run (the report still goes out)
        ok, engine, groq_out = False, "", f"Groq fallback crashed: {e}\n{traceback.format_exc()[-1500:]}"
        log(groq_out)
    return ok, engine, out + "\n" + groq_out


def port_open(port):
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


HELPER_CODE = ("resolver.py", "speakable.py", "groq_client.py", "claude_client.py", "deep_dive_build.py", "kokoro_tts.py")  # resolver imports deep_dive_build for b-roll


def refresh_helper():
    """The voice helper (port 5199) is started at logon and keeps running whatever code it had then, so
    a fix made during the day never reached the runs (Dec 21: the evening run voiced with the morning's
    copy). If its code changed since it started, restart it — detached, so it stays up for the studio."""
    try:
        import requests
        health = requests.get("http://127.0.0.1:5199/health", timeout=3).json()
    except Exception:
        return
    newest = max(os.path.getmtime(os.path.join(ROOT, "scripts", f)) for f in HELPER_CODE
                 if os.path.exists(os.path.join(ROOT, "scripts", f)))
    pid, started = health.get("pid"), health.get("started")
    if not pid or (started and newest <= started):
        return
    log(f"voice helper is running old code (pid {pid}) - restarting it")
    subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)
    for _ in range(20):
        if not port_open(5199):
            break
        time.sleep(0.25)
    pyw = os.path.join(os.path.dirname(PY), "pythonw.exe")
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    subprocess.Popen([pyw if os.path.exists(pyw) else PY, os.path.join(ROOT, "scripts", "resolver.py")], cwd=ROOT,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                     creationflags=flags | NO_WINDOW, close_fds=True)
    for _ in range(40):
        if port_open(5199):
            break
        time.sleep(0.5)


def render(label):
    resolver = None
    refresh_helper()
    if not port_open(5199):  # local resolver = voiceover (TTS) + Claude script drafting for the renderer
        resolver = subprocess.Popen([PY, os.path.join(ROOT, "scripts", "resolver.py")], cwd=ROOT,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)
        for _ in range(40):
            if port_open(5199):
                break
            time.sleep(0.5)
    try:
        return run([PY, os.path.join(ROOT, "scripts", "render_assets.py"), label], timeout=1800)
    finally:
        if resolver:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(resolver.pid)], capture_output=True)


def queue_items(label):
    p = os.path.join(CONTENT, f"queue_{label}.json")
    try:
        return json.load(open(p, encoding="utf-8")).get("items", [])
    except (OSError, ValueError):
        return []


def fallback_to_images(label, notes):
    """A story whose video didn't render still gets posted — as its card image — instead of failing."""
    p = os.path.join(CONTENT, f"queue_{label}.json")
    try:
        queue = json.load(open(p, encoding="utf-8"))
    except (OSError, ValueError):
        return
    changed = False
    for it in queue.get("items", []):
        vid = it.get("video")
        if it.get("status", "pending") == "pending" and vid and not os.path.exists(os.path.join(CONTENT, vid)):
            img = it.get("image")
            if img and os.path.exists(os.path.join(CONTENT, img)):
                it["video"] = None
                changed = True
                notes.append(f"Video missing for '{headline_of(it)[:60]}' — posting its card image instead.")
    if changed:
        with open(p, "w", encoding="utf-8", newline="\n") as h:
            json.dump(queue, h, indent=2, ensure_ascii=False)


NO_CREDIT_NEEDED = ("public domain", "pd", "cc0", "cc zero", "no restrictions")


def footage_credits(label, it):
    """Credits the post text owes for the news footage in this item's video: Commons clips under a
    licence that asks for attribution (CC BY / BY-SA). Pexels stock and public-domain footage need none.
    Videos show no credit tag since Dec 21 (owner: remove 'Illustrative footage · Pexels' "or any other")."""
    vid = it.get("video") or ""
    slug = os.path.basename(vid).rsplit("_9x16", 1)[0]
    try:
        report = json.load(open(os.path.join(CONTENT, label, "assets", f"{slug}.render.json"), encoding="utf-8"))
    except (OSError, ValueError):
        return []
    out = []
    for beat in report.get("beats", []):
        if beat.get("kind") == "news" and beat.get("credit"):
            # "3News · YouTube · CC BY 3.0 · youtu.be/ID" (news_footage.py): CC BY asks for the name, the
            # licence and where the video is.
            name, site, lic, where = ([x.strip() for x in str(beat["credit"]).split(" · ")] + ["", "", "", ""])[:4]
            line = f"{name} on {site or 'YouTube'} ({lic or 'CC BY'}" + (f", {where})" if where else ")")
            if line not in out:
                out.append(line)
            continue
        if beat.get("kind") != "clip" or not beat.get("credit"):
            continue
        parts = [x.strip() for x in str(beat["credit"]).split(" · ")]
        by, lic = (parts + ["", ""])[:2]
        if by.upper().startswith(("VIDEO:", "FILE")):   # an old report that kept the on-screen label
            continue
        if not lic or lic.lower() in NO_CREDIT_NEEDED or lic.lower().startswith("pd"):
            continue
        line = f"{by} ({lic}), Wikimedia Commons"
        if line not in out:
            out.append(line)
    return out



def photo_credits(label, it):
    """Credits for the licensed photos on this item's video slides ("Photo: Author (CC BY-SA 4.0)" in the
    render report): CC BY and BY-SA ask for one. Pexels and public-domain photos need none, and the main
    photo's credit is printed on the card itself."""
    slug = os.path.basename(it.get("video") or "").rsplit("_9x16", 1)[0]
    try:
        report = json.load(open(os.path.join(CONTENT, label, "assets", f"{slug}.render.json"), encoding="utf-8"))
    except (OSError, ValueError):
        return []
    out = []
    for beat in report.get("beats", []):
        if beat.get("kind") != "photo":
            continue
        m = re.match(r"Photo:\s*(.+?)\s*\(([^()]+)\)\s*$", str(beat.get("credit") or ""))
        if not m:   # "Pexels", or no licence named
            continue
        by, lic = m.group(1).strip(), m.group(2).strip()
        if not lic or lic.lower() in NO_CREDIT_NEEDED or lic.lower().startswith(("pd", "cc0", "public domain")):
            continue
        line = f"{by} ({lic})"
        if line not in out:
            out.append(line)
    return out

def music_credit(label, it):
    """The credit a CC BY music bed asks for (public/music/tracks.json "credit"), from the render report."""
    vid = it.get("video") or ""
    slug = os.path.basename(vid).rsplit("_9x16", 1)[0]
    try:
        report = json.load(open(os.path.join(CONTENT, label, "assets", f"{slug}.render.json"), encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    return str((report.get("music") or {}).get("credit") or "").strip()


def voice_failure_reason(error):
    """Why a video's usual voice failed, in plain words for the run report."""
    e = str(error or "")
    if "429" in e:
        return "Groq's daily voice allowance is used up"
    m = re.search(r"failed on all keys: (\d{3})", e)
    if m:
        return f"Groq's voice refused it on every key (error {m.group(1)})"
    if "timed out" in e.lower() or "timeout" in e.lower():
        return "the voice took too long"
    return re.sub(r"^(Error:\s*|no voiceover\s*—\s*)+", "", e)[:90] or "voice failed"


def music_edition_notes(label, notes):
    """Say which videos lost their usual voice: the PC's own backup voice (Kokoro) read them, or, when
    that failed too, they are the music edition (read-along captions over music) instead of a silent
    photo post (Dec 24)."""
    folder = os.path.join(CONTENT, label, "assets")
    try:
        names = sorted(n for n in os.listdir(folder) if n.endswith(".render.json"))
    except OSError:
        return
    for name in names:
        try:
            report = json.load(open(os.path.join(folder, name), encoding="utf-8"))
        except (OSError, ValueError):
            continue
        why = voice_failure_reason(report.get("voiceError"))
        if report.get("backupVoice"):
            notes.append(f"Backup voice for '{report.get('slug', name[:-12])}': {why}, "
                         "so the PC's own voice (Kokoro Heart) read it.")
        elif report.get("edition") == "music":
            notes.append(f"Music edition for '{report.get('slug', name[:-12])}': no voice ({why}), "
                         "so it posts with read-along captions over music instead of as a photo.")


def add_footage_credits(label, notes):
    """Write the footage credits a licence requires into each pending Facebook post, under its sources."""
    p = os.path.join(CONTENT, f"queue_{label}.json")
    try:
        queue = json.load(open(p, encoding="utf-8"))
    except (OSError, ValueError):
        return
    changed = False
    for it in queue.get("items", []):
        if it.get("platform") != "facebook" or it.get("status", "pending") != "pending" or not it.get("video"):
            continue
        text = it.get("text") or ""
        add = []
        credits = footage_credits(label, it)
        footage_line = "🎥 Footage: " + "; ".join(credits) if credits else ""
        old_lines = [ln for ln in text.split("\n") if ln.startswith("🎥 Footage:")]
        if old_lines and old_lines != [footage_line]:   # re-rendered since: credit what the video shows now
            text = "\n".join(ln for ln in text.split("\n") if not ln.startswith("🎥 Footage:"))
            it["text"] = text
            changed = True
        if footage_line and "🎥 Footage:" not in text:
            add.append(footage_line)
        photos = photo_credits(label, it)
        photos_line = "📷 Photos: " + "; ".join(photos) if photos else ""
        old_photos = [ln for ln in text.split("\n") if ln.startswith("📷 Photos:")]
        if old_photos and old_photos != [photos_line]:   # re-rendered since: credit what the slides show now
            text = "\n".join(ln for ln in text.split("\n") if not ln.startswith("📷 Photos:"))
            it["text"] = text
            changed = True
        if photos_line and "📷 Photos:" not in text:
            add.append(photos_line)
        music = music_credit(label, it)
        if music and "🎵 Music:" not in text:
            add.append("🎵 Music: " + music)
        if not add:
            continue
        lines = text.split("\n")
        at = next((i + 1 for i, ln in enumerate(lines) if ln.strip().startswith("(Source:")), len(lines))
        lines[at:at] = add
        it["text"] = "\n".join(lines)
        changed = True
        notes.append(f"Credit added to '{headline_of(it)[:50]}': {' | '.join(add)[:140]}")
    if changed:
        with open(p, "w", encoding="utf-8", newline="\n") as h:
            json.dump(queue, h, indent=2, ensure_ascii=False)


def uses_news_footage(label, it):
    """Names of the newsrooms whose licensed footage this item's video shows (render report)."""
    slug = os.path.basename(it.get("video") or "").rsplit("_9x16", 1)[0]
    try:
        report = json.load(open(os.path.join(CONTENT, label, "assets", f"{slug}.render.json"), encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return sorted({str(b.get("credit") or "").split(" · ")[0] for b in report.get("beats", []) if b.get("kind") == "news"})


def copyright_watch(label, notes, problems, wait_minutes=8):
    """Facebook scans every upload against protected videos (Rights Manager). A scheduled Reel that uses
    licensed newsroom footage and still matches someone's protected video is pulled before it goes live,
    its card image is scheduled for the same minute instead, and that newsroom's footage isn't used again."""
    p = os.path.join(CONTENT, f"queue_{label}.json")
    try:
        queue = json.load(open(p, encoding="utf-8"))
        token = json.load(open(os.path.join(ROOT, "secrets.json"), encoding="utf-8"))["facebook"]["page_token"]
    except (OSError, ValueError, KeyError):
        return
    watch = {it["postId"]: it for it in queue.get("items", [])
             if it.get("platform") == "facebook" and it.get("status") == "scheduled" and it.get("postId")
             and it.get("video") and uses_news_footage(label, it)}
    if not watch:
        return
    graph = "https://graph.facebook.com/v21.0"
    done, deadline = {}, time.time() + wait_minutes * 60
    while len(done) < len(watch) and time.time() < deadline:
        for vid in [v for v in watch if v not in done]:
            try:
                st = ((requests.get(f"{graph}/{vid}", params={"fields": "status", "access_token": token}, timeout=30)
                       .json().get("status") or {}).get("copyright_check_status") or {})   # {status, matches_found}
            except (requests.RequestException, ValueError):
                continue
            if str(st.get("status") or "").lower() == "complete":
                done[vid] = st
        if len(done) < len(watch):
            time.sleep(30)
    repost = False
    for vid, it in watch.items():
        names = uses_news_footage(label, it)
        who = ", ".join(names)
        if vid not in done:
            notes.append(f"Facebook's copyright scan hadn't finished for '{headline_of(it)[:50]}' ({who} footage) "
                         "after 8 minutes: check it in Meta Business Suite before it goes live.")
            continue
        if not done[vid].get("matches_found"):
            continue
        try:
            requests.delete(f"{graph}/{vid}", params={"access_token": token}, timeout=60)
        except requests.RequestException:
            problems.append(f"Copyright match on '{headline_of(it)[:50]}' ({who} footage), and the Reel couldn't be "
                            "deleted: delete it in Meta Business Suite before it goes live.")
            continue
        it["scheduleAt"] = it.get("scheduledFor")
        it["status"], it["video"], it["format"] = "pending", None, None
        it.pop("postId", None)
        repost = True
        try:
            import news_footage
            for cid, ch in news_footage.channels().items():
                if ch.get("credit") in names:
                    news_footage.block_channel(cid, f"copyright match on reel {vid} ({label})")
        except Exception:
            pass
        problems.append(f"Facebook's copyright scan matched the {who} footage in '{headline_of(it)[:50]}': the Reel was "
                        "pulled before going live and the card image goes out at the same time. That footage won't be used again.")
    if repost:
        with open(p, "w", encoding="utf-8", newline="\n") as h:
            json.dump(queue, h, indent=2, ensure_ascii=False)
        run([PY, os.path.join(ROOT, "scripts", "publish.py"), "--date", label, "--all"], timeout=600)
    elif done:
        notes.append(f"Facebook's copyright scan passed {len([d for d in done.values() if not d.get('matches_found')])} "
                     "Reel(s) with licensed news footage.")


# Two anchors, like a TV newsroom: a male and a female Groq (Orpheus) voice take turns. secrets.json
# groq.anchor_voices can change the pair. Morning runs open with the first, evening runs with the second,
# so each voice reads three videos a day and their views can be compared (voice_stats).
ANCHORS = ("austin", "hannah")
PUBLIC_SINCE = "2026-12-24"   # the publishing app went Live: older posts were invisible, so don't count them


def anchor_voices():
    try:
        pair = json.load(open(os.path.join(ROOT, "secrets.json"), encoding="utf-8")).get("groq", {}).get("anchor_voices")
    except (OSError, ValueError):
        pair = None
    return list(pair)[:2] if pair and len(pair) >= 2 else list(ANCHORS)


def assign_voices(label, slot, notes):
    """Give each narrated video an anchor before rendering, alternating within the run. A card that
    already names a voice keeps it (and still counts in the alternation)."""
    p = os.path.join(CONTENT, f"cards_{label}.json")
    try:
        spec = json.load(open(p, encoding="utf-8"))
    except (OSError, ValueError):
        return
    voices, turn, picks, changed = anchor_voices(), (0 if slot == "morning" else 1), [], False
    for c in spec.get("cards", []):
        if c.get("voice") != "groq" or not c.get("narration"):
            continue
        if not c.get("voiceName"):
            c["voiceName"] = voices[turn % 2]
            changed = True
        picks.append(c["voiceName"])
        turn += 1
    if changed:
        with open(p, "w", encoding="utf-8", newline="\n") as h:
            json.dump(spec, h, indent=2, ensure_ascii=False)
    if picks:
        notes.append("Voices: " + ", ".join(picks))


def voice_stats(notes, days=7):
    """Average views per voice for the last week's public videos, so the better voice shows itself."""
    try:
        secrets = json.load(open(os.path.join(ROOT, "secrets.json"), encoding="utf-8"))
        tok = secrets["facebook"]["page_token"]
    except (OSError, ValueError, KeyError):
        return
    views = {}
    for back in range(0, days + 1):
        day = (date.today() - timedelta(days=back)).isoformat()
        if day < PUBLIC_SINCE:
            break
        for label in (day, f"{day}-pm"):
            try:
                cards = json.load(open(os.path.join(CONTENT, f"cards_{label}.json"), encoding="utf-8")).get("cards", [])
            except (OSError, ValueError):
                continue
            # Only videos that record their voice (assign_voices, from Dec 24 evening): older cards used
            # whatever the default was then, so guessing would credit the wrong voice.
            voice_of = {c.get("slug"): c["voiceName"] for c in cards if c.get("voiceName")}
            for it in queue_items(label):
                if it.get("platform") != "facebook" or not it.get("video") or not it.get("postId") \
                        or it.get("status") not in ("scheduled", "posted"):
                    continue
                when = it.get("scheduledFor") or it.get("postedAt") or ""
                if when and when[:16] > datetime.now(timezone.utc).isoformat()[:16]:
                    continue   # not live yet
                slug = os.path.basename(it["video"]).rsplit("_9x16", 1)[0]
                try:
                    n = requests.get(f"https://graph.facebook.com/v21.0/{it['postId']}", timeout=30,
                                     params={"access_token": tok, "fields": "views"}).json().get("views")
                except requests.RequestException:
                    n = None
                try:
                    report = json.load(open(os.path.join(CONTENT, label, "assets", f"{slug}.render.json"),
                                            encoding="utf-8"))
                except (OSError, ValueError):
                    report = {}
                who = ("music only" if report.get("edition") == "music"
                       else "backup voice (Kokoro)" if report.get("backupVoice") else voice_of.get(slug))
                if isinstance(n, int) and who:
                    views.setdefault(who, []).append(n)
    if views:
        notes.append(f"Voices, last {days} days (views per video): " + " · ".join(
            f"{v} {sum(ns) / len(ns):.0f} avg over {len(ns)}" for v, ns in sorted(views.items())))


PUBLIC_CONTROL_REEL = "1605362597907956"   # posted by hand in July 2026 and known to be public
BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"


def _plays_logged_out(video_id):
    """Does Facebook's public embed hand a logged-out visitor a playable video? None = couldn't tell."""
    url = ("https://www.facebook.com/plugins/video.php?show_text=false&width=300&href="
           + urllib.parse.quote(f"https://www.facebook.com/reel/{video_id}/", safe=""))
    try:
        html = requests.get(url, headers={"User-Agent": BROWSER_UA}, timeout=30).text
    except requests.RequestException:
        return None
    return "hd_src" in html or "sd_src" in html


def public_check(problems, notes):
    """Are the automation's posts public? From Aug to Dec 2026 the "GreaterNews Publisher" app sat in
    Facebook's Development mode, where an app's posts are shown only to people with a role on the app,
    and nobody noticed for four months (views 0-11). Each run now plays the newest app-made video as a
    logged-out visitor, next to a hand-posted Reel as a control (so a Facebook block isn't a false alarm)."""
    try:
        fb = json.load(open(os.path.join(ROOT, "secrets.json"), encoding="utf-8"))["facebook"]
        posts = requests.get(f"https://graph.facebook.com/v21.0/{fb['page_id']}/posts", timeout=30, params={
            "access_token": fb["page_token"], "limit": 25,
            "fields": "created_time,application,attachments{media_type,target{id}}"}).json().get("data", [])
    except (OSError, ValueError, KeyError, requests.RequestException) as e:
        notes.append(f"Public check skipped ({str(e)[:60]}).")
        return
    latest = None
    for post in posts:   # newest first; only posts already live (scheduled ones aren't listed here)
        att = ((post.get("attachments") or {}).get("data") or [{}])[0]
        if (post.get("application") or {}).get("name") == "GreaterNews Publisher" and att.get("media_type") == "video":
            latest = (att.get("target") or {}).get("id")
            break
    if not latest:
        notes.append("Public check skipped (no live automated video yet).")
        return
    ours, control = _plays_logged_out(latest), _plays_logged_out(PUBLIC_CONTROL_REEL)
    if ours:
        notes.append("Public check: the newest automated video plays for logged-out visitors ✓")
    elif control and ours is False:
        problems.append("POSTS ARE NOT PUBLIC: the newest automated video doesn't play for logged-out visitors "
                        "(a hand-posted Reel does). Check developers.facebook.com → GreaterNews Publisher → "
                        "App Mode must be Live.")
    else:
        notes.append("Public check inconclusive (Facebook didn't serve the test video).")


def fb_link(post_id):
    return f"https://www.facebook.com/{post_id}" if post_id else ""


def when_local(iso):
    try:
        return datetime.fromisoformat(iso).astimezone(GHANA_TZ).strftime("%H:%M")
    except (TypeError, ValueError):
        return "?"


def headline_of(item):
    first = (item.get("text") or "").strip().splitlines()
    return (first[0] if first else "")[:110]


def report_posts(items):
    lines = []
    for it in items:
        if it.get("platform") != "facebook":
            continue
        st = it.get("status", "pending")
        kind = "video" if it.get("video") else "card"
        if st == "scheduled":
            lines.append(f"• {when_local(it.get('scheduledFor'))} GMT ({kind}) {headline_of(it)}")
        elif st == "posted":
            lines.append(f"• LIVE ({kind}) {headline_of(it)}  {fb_link(it.get('postId'))}")
        elif st == "held":
            lines.append(f"• HELD by the supervisor ({kind}) {headline_of(it)} — {(it.get('heldReason') or '')[:160]}")
        else:
            lines.append(f"• NOT POSTED ({st}) {headline_of(it)}")
    return lines


# ---- surviving shutdowns, restarts, sleep and power cuts ---------------------------------------
# Task Scheduler starts a missed run as soon as the PC is back (and at logon), retries failures, and
# wakes the PC from sleep. These guards make that safe: once per slot per day, never two at once,
# never too late to be useful, and a run cut off half-way RESUMES instead of researching/posting again.
RUNS = os.path.join(CONTENT, ".runs")
SLOTS = {  # scheduled start, and the latest time a catch-up still makes sense
    "morning": {"from": (4, 30), "at": (5, 20), "until": (15, 0)},   # after 15:00 the evening run covers the day
    "evening": {"from": (15, 30), "at": (15, 50), "until": (23, 0)},  # a 07:00 logon must not run it early
}

# When the posts go live (Ghana time = GMT). Ghanaians are most on Facebook on the morning commute and in
# the 18:00-20:00 evening peak (Dec 2026 research); the runs start early enough to leave the editor ~2h to
# review. publish.py --at never schedules sooner than 90 minutes from now, so a late run still gets review.
POST_TIMES = {"morning": "07:30,08:15,09:00", "evening": "18:00,18:45,19:30"}   # Deep Dives: 12:30 (deep_dive_auto)


def done_marker(label):
    return os.path.join(RUNS, f"{label}.done.json")


def acquire_lock():
    """One run at a time (a catch-up morning run can overlap the evening run). Stale locks are taken over."""
    os.makedirs(RUNS, exist_ok=True)
    path = os.path.join(RUNS, "news_run.lock")
    try:
        pid = int(open(path).read().strip() or 0)
        import psutil
        if pid and pid != os.getpid() and psutil.pid_exists(pid) and "python" in psutil.Process(pid).name().lower():
            return None
    except (OSError, ValueError, ImportError):
        pass
    except Exception:
        pass
    with open(path, "w") as h:
        h.write(str(os.getpid()))
    return path


def keep_awake(on=True):
    """Stop Windows sleeping while a run is working (it would freeze research/rendering mid-way)."""
    if os.name == "nt":
        import ctypes
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0))


def wait_for_internet(max_minutes=15):
    """Right after boot/wake the network can take a while — wait instead of failing the run."""
    deadline = time.time() + max_minutes * 60
    while True:
        try:
            socket.create_connection(("api.anthropic.com", 443), timeout=5).close()
            return True
        except OSError:
            if time.time() > deadline:
                return False
            time.sleep(15)


def media_ready(label):
    """True when every Facebook item's image/video already exists (a resumed run can skip rendering)."""
    items = [i for i in queue_items(label) if i.get("platform") == "facebook"]
    paths = [i.get("video") or i.get("image") for i in items]
    return bool(items) and all(p and os.path.exists(os.path.join(CONTENT, p)) for p in paths)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--slot", choices=["morning", "evening"], required=True)
    ap.add_argument("--deep-dive", choices=["auto", "yes", "no"], default="auto")
    ap.add_argument("--no-publish", action="store_true")
    ap.add_argument("--force", action="store_true", help="run even if this slot already ran or its window passed")
    a = ap.parse_args()

    today = date.today().isoformat()
    label = today if a.slot == "morning" else f"{today}-pm"
    now = datetime.now()
    slot = SLOTS[a.slot]
    if not a.force:
        if os.path.exists(done_marker(label)):
            print(f"{a.slot} run for {label} already done — nothing to do.")
            return 0
        if (now.hour, now.minute) < slot["from"]:
            print(f"Too early for the {a.slot} run ({now:%H:%M}) — its scheduled trigger will run it.")
            return 0
        if (now.hour, now.minute) > slot["until"]:
            log(f"{a.slot} run for {label} skipped: it's {now:%H:%M}, past {slot['until'][0]:02d}:{slot['until'][1]:02d} "
                f"(the PC was off/asleep at the scheduled time).")
            return 0
    lock = acquire_lock()
    if not lock:
        print("Another news run is in progress — leaving it to finish.")
        return 0
    keep_awake(True)
    problems, notes = [], []
    log(f"===== news run ({a.slot}, {label}) started =====")
    scheduled = now.replace(hour=slot["at"][0], minute=slot["at"][1], second=0, microsecond=0)
    if now > scheduled + timedelta(minutes=30):
        notes.append(f"Started late at {now:%H:%M} (the PC was off or asleep at {scheduled:%H:%M}) — posts are scheduled from now.")
    if not wait_for_internet():
        problems.append("No internet for 15 minutes after start — will retry.")
        return finish(a, label, [], problems, notes, None, mark_done=False)

    code, out = run(["cmd", "/c", "npm", "run", "build"], timeout=600)
    if code != 0:
        problems.append("App build failed — rendered with the previous build.")

    have_pack = all(os.path.exists(os.path.join(CONTENT, f"{k}_{label}.json")) for k in ("cards", "queue"))
    if have_pack:   # an earlier attempt researched this slot and was cut off — resume, don't redo/repost
        ok, engine, out = True, "resumed (already researched)", ""
        notes.append("Resumed an interrupted run — kept its stories, no new research.")
    else:
        ok, engine, out = research(label, a.slot)
    if ok:
        notes.append(f"Research: {engine}")
        if engine.startswith("Groq"):
            notes.append("Claude was unavailable, so Groq (the backup AI) wrote today's posts from source-checked "
                         "facts. Its writing is plainer: look them over in Facebook's 2-hour review window.")
        elif not engine.startswith("resumed"):
            try:   # Claude is working: it coaches Groq on any posts Groq wrote while it was away
                from groq_blueprint import coach_from_claude
                n = coach_from_claude(log=log)
                if n:
                    notes.append(f"Claude reviewed the posts Groq wrote while it was away and gave Groq {n} new lesson(s).")
            except Exception as e:
                log(f"coach: skipped ({e})")
    else:
        lines = [ln for ln in out.strip().splitlines() if ln.strip() and "Permission allow rule" not in ln]
        problems.append("Research failed — no new pack. " + " | ".join(lines[-4:])[:400])

    items = []
    sup = None
    if ok:
        try:
            cards = json.load(open(os.path.join(CONTENT, f"cards_{label}.json"), encoding="utf-8")).get("cards", [])
        except (OSError, ValueError):
            cards = []
        if cards and media_ready(label):
            notes.append("Cards/videos were already rendered.")
        elif cards:
            assign_voices(label, a.slot, notes)   # male and female anchors take turns
            try:   # real footage of the stories, where a newsroom licenses it for reuse (3News, CC BY)
                import news_footage
                notes.extend(news_footage.add_to_cards(label, log=log))
            except Exception as e:
                log(f"news footage: skipped ({e})")
            code, out = render(label)
            saved = len(re.findall(r"  saved \S+\.(?:png|mp4|webm) ", out))
            notes.append(f"Rendered {saved} file(s)")
            if code != 0:
                problems.append("Some cards/videos failed to render: " + " ".join(
                    ln for ln in out.splitlines() if "✗" in ln or "fail" in ln.lower())[:300])
        else:
            notes.append("No new stories cleared the verification bar.")
        fallback_to_images(label, notes)
        music_edition_notes(label, notes)
        add_footage_credits(label, notes)   # licence credits in the text; none on the video
        # The duty editor checks every post before anything is scheduled: real photo, files, sound,
        # complete text, card and caption agree, no repeats — then Claude looks at each card. What it
        # can't repair is held (status "held"), and publish.py only posts "pending" items.
        if queue_items(label):
            try:
                import supervisor
                sup = supervisor.review(label, log=log)
                log("\n".join(supervisor.summary_lines(sup)))
            except Exception as e:
                problems.append(f"Supervisor crashed ({e}) — the posts were NOT checked; look at them before they go live.")
                log(traceback.format_exc())
            add_footage_credits(label, notes)   # again: a repaired video may show less footage now
        if queue_items(label) and not a.no_publish:
            code, out = run([PY, os.path.join(ROOT, "scripts", "publish.py"), "--date", label, "--all",
                             "--at", POST_TIMES[a.slot], "--min-lead", "90m", "--stagger", "45m"], timeout=1200)
            if "FAILED" in out or code != 0:
                problems.append("Some posts failed to schedule: " + " ".join(
                    l for l in out.splitlines() if "FAILED" in l)[:300])
            try:
                copyright_watch(label, notes, problems)
            except Exception as e:
                problems.append(f"Copyright check of the news footage failed ({e}): look at the Reels in Meta Business Suite.")
        items = queue_items(label)

    dd = None
    weekday = date.today().weekday()  # Mon=0 Wed=2 Fri=4
    dd_marker = os.path.join(RUNS, f"deepdive_{today}.done.json")
    want_dd = a.deep_dive == "yes" or (a.deep_dive == "auto" and a.slot == "morning" and weekday in (0, 2, 4))
    if want_dd and (a.force or not os.path.exists(dd_marker)):
        try:
            import deep_dive_auto
            dd = deep_dive_auto.run(publish=not a.no_publish, log=log)
            if dd.get("ok") or "no fresh story" in str(dd.get("error", "")):
                with open(dd_marker, "w", encoding="utf-8") as h:   # once per day, even after a catch-up
                    json.dump(dd, h, ensure_ascii=False, default=str)
            if not dd.get("ok"):
                problems.append(f"Deep Dive: {dd.get('error')}")
        except Exception as e:
            problems.append(f"Deep Dive crashed: {e}")
            log(traceback.format_exc())

    # The slot counts as done once its stories exist and posting was attempted — a later retry or
    # catch-up then won't research or post again. A failed research leaves it open for a retry.
    public_check(problems, notes)
    if a.slot == "morning":
        voice_stats(notes)
    return finish(a, label, items, problems, notes, dd, mark_done=ok, sup=sup)


def _pack_stories(label):
    """Each story of the day's pack: its Facebook text (### A) and WhatsApp text (### D)."""
    text = _read(os.path.join(CONTENT, f"greaternews_{label}.md"))
    stories = []
    heads = list(re.finditer(r"^## STORY \d+.*$", text, re.M))
    for i, h in enumerate(heads):
        body = text[h.end(): heads[i + 1].start() if i + 1 < len(heads) else len(text)]
        parts = re.split(r"^### ([A-F])\.[^\n]*\n", body, flags=re.M)
        sections = {k: v.strip() for k, v in zip(parts[1::2], parts[2::2])}
        clean = lambda s: re.sub(r"\n-{3,}\s*$", "", s or "").strip()
        stories.append({"facebook": clean(sections.get("A")), "whatsapp": clean(sections.get("D"))})
    return stories


def whatsapp_texts(label, items):
    """WhatsApp-ready text for every story that was scheduled (not held), with the page link added,
    so the editor can copy each one from Telegram into WhatsApp Status or groups."""
    import supervisor
    try:
        page_id = json.load(open(os.path.join(ROOT, "secrets.json"), encoding="utf-8"))["facebook"]["page_id"]
        page_link = f"https://www.facebook.com/{page_id}"
    except (OSError, ValueError, KeyError):
        page_link = ""
    stories = _pack_stories(label)
    out = []
    for item in items:
        if item.get("platform") != "facebook" or item.get("status") not in ("scheduled", "posted"):
            continue
        fb = supervisor.tokens(item.get("text", ""))
        best = max(stories, key=lambda s: supervisor.jaccard(fb, supervisor.tokens(s["facebook"])), default=None)
        wa = best["whatsapp"] if best and supervisor.jaccard(fb, supervisor.tokens(best["facebook"])) >= 0.4 else ""
        if not wa:   # no WhatsApp version in the pack: the Facebook hook + first paragraph
            paras = [p for p in item.get("text", "").split("\n\n") if p.strip()]
            wa = "\n".join(paras[:2]) + "\nFollow GreaterNews for more 📲"
        if page_link:
            wa = wa.rstrip() + f"\n👉 {page_link}"
        out.append(wa)
    return out


def finish(a, label, items, problems, notes, dd, mark_done, sup=None):
    """Send the report, record the slot as done (when it is), release the lock, let the PC sleep."""
    try:
        posts = report_posts(items)
        queued = sum(1 for i in items if i.get("status") in ("scheduled", "posted") and i.get("platform") == "facebook")
        held = sum(1 for i in items if i.get("status") == "held" and i.get("platform") == "facebook")
        title = f"GreaterNews {a.slot} run — " + ("⚠️ needs attention" if problems else f"✅ {queued} post(s) queued") \
            + (f" · {held} held by the supervisor" if held else "")
        body = []
        if posts:
            body.append("Facebook (goes live at these times — edit or delete in Meta Business Suite before then):")
            body += posts
            body.append("Scheduled posts: https://business.facebook.com/latest/posts/scheduled_posts")
        if sup:
            import supervisor
            body.append("")
            body += supervisor.summary_lines(sup, include_held=False)
            if held:
                body.append("Held posts were NOT scheduled. To post one anyway, fix it in the studio and post it by hand.")
        if dd and dd.get("ok"):
            body.append("")
            body.append(f"Deep Dive: {dd.get('title')} ({dd.get('duration', 0):.0f}s) — "
                        + (f"goes live {when_local(dd.get('scheduledFor'))} GMT" if dd.get("scheduledFor") else "built, not posted"))
            if dd.get("caption"):
                body.append(f"  “{dd['caption'][:160]}”")
            if dd.get("voice"):
                body.append(f"  Voice: {dd['voice']}.")
            body += [f"  • {n}" for n in (dd.get("notes") or [])[:4]]   # the supervisor's warnings (not holds)
        if problems:
            body.append("")
            body.append("Problems:")
            body += [f"• {p}" for p in problems]
            if not mark_done:
                body.append("It will try again automatically (retry / next time the PC starts).")
        if notes:
            body.append("")
            body += notes
        body.append(f"\nLog: {LOG}")
        text = "\n".join(body)
        log(title + "\n" + text)
        sent = notify(title, text)
        log(f"report sent: {sent}")
        try:   # one Telegram message per story: long-press, copy, paste into WhatsApp
            from notify import _secrets as notify_secrets, send_telegram
            tg = notify_secrets().get("telegram")
            texts = whatsapp_texts(label, items)
            for n, wa in enumerate(texts, 1):
                send_telegram(f"📲 WhatsApp {n}/{len(texts)} — copy and share", wa, tg)
            if texts:
                log(f"whatsapp texts sent to Telegram: {len(texts)}")
        except Exception as e:   # never let this break the run
            log(f"whatsapp texts: skipped ({e})")
        if mark_done:
            os.makedirs(RUNS, exist_ok=True)
            with open(done_marker(label), "w", encoding="utf-8") as h:
                json.dump({"finished": datetime.now().isoformat(timespec="seconds"), "problems": problems,
                           "queued": queued}, h, ensure_ascii=False)
        log(f"===== news run ({a.slot}) finished =====")
        return 1 if (problems and not mark_done) else 0
    finally:
        keep_awake(False)
        try:
            os.remove(os.path.join(RUNS, "news_run.lock"))
        except OSError:
            pass


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # last resort: still tell the editor
        tb = traceback.format_exc()
        try:
            log(tb)
            notify("GreaterNews run CRASHED ⚠️", f"{exc}\n\n{tb[-1500:]}")
        finally:
            sys.exit(2)
