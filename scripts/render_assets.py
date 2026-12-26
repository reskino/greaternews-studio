"""GreaterNews auto-render: turns content/<date>/cards.json into finished PNGs and videos.

Starts a local file receiver, serves the built app, drives it in headless Edge,
and collects the rendered assets into content/<date>/assets/.

Usage: python scripts/render_assets.py [YYYY-MM-DD] [--only slug1,slug2]
  --only   re-render just these cards (the supervisor's repair pass); other assets are left alone.
"""

import glob
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import uuid
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler

from local_server import free_port, open_server
from loudness import level


def kill_port_holders(*ports):
    """A crashed previous run can leave Edge/vite holding our ports — clear them first."""
    try:
        output = subprocess.check_output(["netstat", "-ano"], text=True)
    except Exception:
        return
    pids = set()
    for line in output.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[3] == "LISTENING":
            for port in ports:
                if parts[1].endswith(f":{port}"):
                    pids.add(parts[4])
    for pid in pids:
        subprocess.run(["taskkill", "/F", "/PID", pid], capture_output=True)
        print(f"  cleared stale process {pid}")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Page log lines carry ✓/✗ and emoji; Windows consoles default to cp1252, which crashed the receiver.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
RECEIVER_PORT = 5198
APP_PORT = 4179
TIMEOUT_SECONDS = 3000  # photo fetching, a picture search for every slide (looked at by a model) and 3 videos

_args = [a for a in sys.argv[1:] if not a.startswith("--")]
run_date = _args[0] if _args else date.today().isoformat()
ONLY = set()
for _i, _a in enumerate(sys.argv):
    if _a.startswith("--only"):
        _v = _a.split("=", 1)[1] if "=" in _a else (sys.argv[_i + 1] if _i + 1 < len(sys.argv) else "")
        ONLY |= {x.strip() for x in _v.split(",") if x.strip()}
if ONLY and _args and _args[0] in ONLY:   # "--only slug" consumed as the date by the filter above
    _args = _args[1:]
    run_date = _args[0] if _args else date.today().isoformat()
content_dir = os.path.join(ROOT, "content")
spec_path = os.path.join(content_dir, f"cards_{run_date}.json")
out_dir = os.path.join(content_dir, run_date, "assets")

if not os.path.exists(spec_path):
    print(f"No card spec at {spec_path} - nothing to render.")
    sys.exit(0)

os.makedirs(out_dir, exist_ok=True)
done_event = threading.Event()
results = {"rendered": 0, "failed": 0}
saved_videos = []   # brought to one loudness once the browser is done

# Article photos are fetched HERE, server-side, not through a public CORS proxy from the page: the
# proxy (allorigins) timed out often and three cards went out with no photo in a week (Nov 29-Dec 2).
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0")
META_TAG = re.compile(r"<meta\b[^>]*>", re.I)
META_ATTR = re.compile(r"""([a-zA-Z:_-]+)\s*=\s*("[^"]*"|'[^']*'|[^\s>]+)""")


def fetch_url(url, limit, timeout=15, referer=None):
    if not re.match(r"^https?://", url or ""):
        raise ValueError("not an http(s) url")
    headers = {"User-Agent": BROWSER_UA, "Accept": "*/*", "Accept-Language": "en-GB,en;q=0.9"}
    if referer:
        headers["Referer"] = referer
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout) as r:
        return r.read(limit + 1), r.headers.get("Content-Type", ""), r.geturl()


def article_image(url):
    """The article's lead picture (og:image / twitter:image), absolute, or None."""
    body, _ctype, final = fetch_url(url, 1_500_000, timeout=15)
    page = body.decode("utf-8", "replace")
    found = {}
    for tag in META_TAG.findall(page):
        attrs = {k.lower(): html.unescape(v.strip("\"'")) for k, v in META_ATTR.findall(tag)}
        key = (attrs.get("property") or attrs.get("name") or "").lower()
        if key in ("og:image", "og:image:url", "og:image:secure_url", "twitter:image", "twitter:image:src") and attrs.get("content"):
            found.setdefault(key, attrs["content"])
    for key in ("og:image:secure_url", "og:image", "og:image:url", "twitter:image", "twitter:image:src"):
        if found.get(key):
            return urllib.parse.urljoin(final, found[key])
    return None


def recent_photos(days=14):
    """The main photos on the cards of the last two weeks, except the cards drawn now: the page takes another
    one when it can. Our own search finds the same portrait of a person every time."""
    since = (date.today() - timedelta(days=days)).isoformat()
    drawn = {c.get("slug") for c in json.load(open(spec_path, encoding="utf-8")).get("cards", [])}
    drawn = drawn & ONLY if ONLY else drawn
    found = []
    for path in glob.glob(os.path.join(content_dir, "20*", "assets", "*.render.json")):
        label = os.path.basename(os.path.dirname(os.path.dirname(path)))
        if label[:10] < since or "test" in label or (label == run_date and os.path.basename(path)[:-12] in drawn):
            continue
        try:
            url = (json.load(open(path, encoding="utf-8")).get("photo") or {}).get("url")
        except (OSError, ValueError):
            continue
        if url and url not in found:
            found.append(url)
    return found


class Handler(BaseHTTPRequestHandler):
    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/cards.json":
            spec = json.load(open(spec_path, encoding="utf-8"))
            if ONLY:   # repair pass: just the cards the supervisor sent back
                spec["cards"] = [c for c in spec.get("cards", []) if c.get("slug") in ONLY]
            spec["recentPhotos"] = recent_photos()
            body = json.dumps(spec, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self._cors()
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
        elif parsed.path.startswith("/music/"):
            # Serve user music tracks from public/music/ (vite preview returns 204 to the headless
            # fetch, so the renderer fetches tracks from here instead).
            name = os.path.basename(urllib.parse.unquote(parsed.path[len("/music/"):]))
            fpath = os.path.join(ROOT, "public", "music", name)
            if name and os.path.exists(fpath):
                data = open(fpath, "rb").read()
                self.send_response(200)
                self._cors()
                self.send_header("Content-Type", "audio/mpeg")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_response(404)
                self._cors()
                self.end_headers()
        elif parsed.path in ("/og", "/img"):
            target = (urllib.parse.parse_qs(parsed.query).get("url") or [""])[0]
            try:
                if parsed.path == "/og":
                    data = json.dumps({"image": article_image(target)}).encode()
                    ctype = "application/json"
                else:
                    host = urllib.parse.urlparse(target)
                    data, ctype, _ = fetch_url(target, 20_000_000, timeout=20, referer=f"{host.scheme}://{host.netloc}/")
                    if len(data) > 20_000_000 or not ctype.lower().startswith("image/"):
                        raise ValueError(f"not an image ({ctype or 'no type'})")
                self.send_response(200)
                self._cors()
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except Exception as exc:
                self.send_response(502)
                self._cors()
                self.end_headers()
                self.wfile.write(str(exc)[:200].encode("utf-8", "replace"))
        elif parsed.path == "/done":
            params = urllib.parse.parse_qs(parsed.query)
            results["rendered"] = int(params.get("rendered", ["0"])[0])
            results["failed"] = int(params.get("failed", ["0"])[0])
            self.send_response(200)
            self._cors()
            self.end_headers()
            self.wfile.write(b"ok")
            done_event.set()
        else:
            self.send_response(404)
            self._cors()
            self.end_headers()

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/save":
            params = urllib.parse.parse_qs(parsed.query)
            name = os.path.basename(params.get("name", ["file.bin"])[0])
            length = left = int(self.headers.get("Content-Length", "0"))
            path = os.path.join(out_dir, name)
            # In pieces, and under another name until it is whole: a 25 MB video asked for in one go was refused when
            # the PC ran out of memory (Dec 26). The page sends it again after a failure.
            with open(path + ".part", "wb") as handle:
                while left:
                    piece = self.rfile.read(min(left, 1 << 18))
                    if not piece:
                        raise ConnectionError(f"{name}: the page stopped sending with {left} bytes to go")
                    handle.write(piece)
                    left -= len(piece)
            os.replace(path + ".part", path)
            print(f"  saved {name} ({length // 1024} KB)")
            if name.endswith(".mp4"):
                saved_videos.append(os.path.join(out_dir, name))
            self.send_response(200)
            self._cors()
            self.end_headers()
            self.wfile.write(b"ok")
        elif parsed.path == "/log":  # the page's own log lines (beat clips/photos, failures, timings)
            length = int(self.headers.get("Content-Length", "0"))
            print(f"    [page] {self.rfile.read(length).decode('utf-8', 'replace')[:300]}", flush=True)
            self.send_response(200)
            self._cors()
            self.end_headers()
        else:
            self.send_response(404)
            self._cors()
            self.end_headers()

    def log_message(self, *args):  # keep the console clean
        pass


def wait_for(url, seconds):
    for _ in range(seconds * 2):
        try:
            urllib.request.urlopen(url, timeout=2)
            return True
        except Exception:
            time.sleep(0.5)
    return False


kill_port_holders(RECEIVER_PORT, APP_PORT)
RECEIVER_PORT, APP_PORT = free_port(RECEIVER_PORT), free_port(APP_PORT)   # another one when it's taken

server = open_server(RECEIVER_PORT, Handler, wait=60)
threading.Thread(target=server.serve_forever, daemon=True).start()
print(f"Receiver on :{RECEIVER_PORT}, assets -> {out_dir}")

app = subprocess.Popen(
    ["npx.cmd", "vite", "preview", "--port", str(APP_PORT), "--strictPort"],
    cwd=ROOT,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)

def kill_tree(proc):
    """Stop a process AND its children (Popen.terminate() on Windows only ends the top one, which
    left the node under `npx vite preview` running)."""
    if proc and proc.poll() is None:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)


def kill_render_edges(marker="gn-render-"):
    """Stop headless Edge processes started by render runs, matched by their throwaway profile dir.
    The msedge.exe we launch is only a stub that exits at once, so its browser/renderer/GPU
    processes are orphans no process-tree kill can reach - 100+ of them had piled up (2026-11-26)."""
    try:
        import psutil
    except ImportError:
        return
    for p in psutil.process_iter(["name", "cmdline"]):
        try:
            if (p.info["name"] or "").lower() == "msedge.exe" and marker in " ".join(p.info["cmdline"] or []):
                p.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass


# Only one render can run at a time (fixed ports), so anything left from an earlier run is stale.
kill_render_edges()
for _old in glob.glob(os.path.join(tempfile.gettempdir(), "gn-render-*")):
    shutil.rmtree(_old, ignore_errors=True)


edge = None
profile_dir = None
try:
    if not wait_for(f"http://localhost:{APP_PORT}/render.html", 30):
        print("App server did not start.")
        sys.exit(1)

    # Unique debug port and profile per run — a shared profile/port makes a new Edge
    # hand the URL to any stuck previous instance and exit, hanging the render.
    profile_dir = os.path.join(tempfile.gettempdir(), f"gn-render-{uuid.uuid4().hex[:8]}")
    edge = subprocess.Popen(
        [
            EDGE,
            "--headless=new",
            "--disable-gpu",
            "--autoplay-policy=no-user-gesture-required",
            # A headless page counts as "in the background": Edge throttles its timers harder and harder,
            # so a narrated video's encode crawled from ~20s to never finishing (2026-11-26). Turn it off.
            "--disable-background-timer-throttling",
            "--disable-renderer-backgrounding",
            "--disable-backgrounding-occluded-windows",
            "--disable-features=IntensiveWakeUpThrottling,CalculateNativeWinOcclusion",
            f"--remote-debugging-port={free_port()}",
            f"--user-data-dir={profile_dir}",
            f"http://localhost:{APP_PORT}/render.html?receiver={RECEIVER_PORT}",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    print("Rendering...")
    if done_event.wait(TIMEOUT_SECONDS):
        print(f"Done: {results['rendered']} files rendered, {results['failed']} failures.")
    else:
        print("Timed out waiting for the renderer.")
finally:
    kill_tree(edge)
    if profile_dir:   # this run's browser processes + throwaway profile
        kill_render_edges(os.path.basename(profile_dir))
        time.sleep(1)  # let Edge release its files
        shutil.rmtree(profile_dir, ignore_errors=True)
    kill_tree(app)
    server.shutdown()

for video in dict.fromkeys(saved_videos):
    level(video)

sys.exit(0 if done_event.is_set() and results["failed"] == 0 else 1)
