"""Queue an assembled Deep Dive for scheduling on Facebook (reviewed by a human first).

Usage:
  python scripts/deep_dive_publish.py [content/deep-dive/spec.json]

Reads the spec (for slug + the "post" caption/sources), checks the rendered video exists, and writes
content/queue_deepdive_<slug>.json with a Facebook VIDEO item (caption + sources in the text). Then:

  1) Review the video: content/deep-dive/<slug>_9x16.mp4
  2) Schedule it (2h out, reviewable/deletable in Facebook before it goes live):
       python scripts/publish.py --date deepdive_<slug> --all --schedule +2h

Nothing posts here — this only prepares the queue.
"""

import json
import os
import re
import sys
from urllib.parse import urlparse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


# No web addresses in the caption: Meta's guidance for creators says captions without links do best, and Deep
# Dives used to carry 3 to 11 (Dec 25). The full links stay in the cited brief, content/deep-dive/<slug>.md.
def _source_line(s):
    """A source by name and what it backs. A source is either 'Name' or {'name':..., 'url':...}."""
    if isinstance(s, dict):
        name = (s.get("name") or "").strip() or (urlparse(s.get("url") or "").hostname or "").removeprefix("www.")
    else:
        name = str(s).strip()
    return f"• {name}" if name else ""


def _footage_line(c):
    """A news clip's credit: who made it, the licence and where it is (CC BY / BY-SA need attribution; public
    domain gets it as courtesy). YouTube footage keeps its short address, as in the news posts."""
    who = (c.get("by") or "").strip()
    url = (c.get("url") or "").strip()
    where = "Wikimedia Commons" if "wikimedia.org" in url else re.sub(r"^https?://(www\.)?", "", url)[:60]
    rest = ", ".join(x for x in ((c.get("license") or "").strip(), where) if x)
    return f"• {who or 'Footage'} ({rest})" if rest else (f"• {who}" if who else "")


def _photo_line(photos):
    """One line crediting the licensed and official photos (CC BY / BY-SA ask for it; public domain needs none)."""
    names = [f"{str(c.get('by') or 'Wikimedia Commons').strip()[:60]} ({c['license']})" for c in photos or []
             if re.match(r"CC(?!0)|official", str(c.get("license") or ""), re.I)]
    return "📷 Photos in the video: " + ", ".join(dict.fromkeys(names)) if names else ""


def build_post_text(post, footage=None, music="", photos=None):
    """Assemble the Facebook caption: hook -> body -> question -> sources by name -> credits -> CTA -> hashtags."""
    caption = (post.get("caption") or "").strip()
    body = (post.get("body") or "").strip()
    sources = post.get("sources") or []
    cta = (post.get("cta") or "").strip()
    hashtags = post.get("hashtags") or ["#GreaterNews", "#Ghana", "#Explainer"]

    parts = [caption, body]
    question = (post.get("question") or "").strip()
    if question:   # above the sources, where people still read; a news post ends with one too
        parts.append(f"💬 {question}")
    src_lines = [ln for ln in (_source_line(s) for s in sources) if ln]
    if src_lines:
        parts.append("📚 Sources\n" + "\n".join(src_lines))
    foot_lines = list(dict.fromkeys(ln for ln in (_footage_line(c) for c in (footage or [])) if ln))
    if foot_lines:
        parts.append("🎥 Footage\n" + "\n".join(foot_lines))
    if _photo_line(photos):
        parts.append(_photo_line(photos))
    if music:
        parts.append("🎵 Music: " + music)   # CC BY tracks ask for this credit
    if cta:
        parts.append(cta)
    if hashtags:
        parts.append(" ".join(hashtags[:5]))   # Meta: no more than five
    return "\n\n".join(p for p in parts if p)


def main(spec_path):
    spec = json.load(open(spec_path, encoding="utf-8"))
    slug = spec["slug"]
    video_rel = f"deep-dive/{slug}_9x16.mp4"
    if not os.path.exists(os.path.join(ROOT, "content", video_rel)):
        print(f"No rendered video at content/{video_rel} — run deep_dive_build.py first.")
        sys.exit(1)

    credits_path = os.path.join(ROOT, "content", "deep-dive", f"{slug}_credits.json")
    footage, music, photos = [], "", []
    if os.path.exists(credits_path):   # written by deep_dive_build.py: news clips and the music bed
        saved = json.load(open(credits_path, encoding="utf-8")) or {}
        footage, music = saved.get("footage") or [], str(saved.get("music") or "")
        photos = saved.get("photos") or []
    text = build_post_text(spec.get("post", {}), footage, music, photos)

    item = {"platform": "facebook", "status": "pending", "video": video_rel, "text": text}
    cover_rel = f"deep-dive/{slug}_cover.png"   # the build's cover card -> the video's thumbnail
    if os.path.exists(os.path.join(ROOT, "content", cover_rel)):
        item["thumb"] = cover_rel
    queue = {"date": f"deepdive_{slug}", "items": [item]}
    out = os.path.join(ROOT, "content", f"queue_deepdive_{slug}.json")
    with open(out, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(queue, handle, indent=2, ensure_ascii=False)

    print(f"Queued -> {out}")
    print(f"\nPost text:\n{text}\n")
    print("Next:")
    print(f"  1) Review: content/{video_rel}")
    print("  2) Schedule (2h out, review in Facebook first):")
    print(f"     python scripts/publish.py --date deepdive_{slug} --all --schedule +2h")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else os.path.join(ROOT, "content", "deep-dive", "spec.json"))
