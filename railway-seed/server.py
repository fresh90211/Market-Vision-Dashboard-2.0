#!/usr/bin/env python3
"""Market Vision Railway seed service.

Always-on replacement for the GitHub Actions refresh chain: runs the
existing collector (collectors/build_data.py, vendored verbatim) on a
60-second loop and serves its output at GET /seed.json in the exact
shape site/index.html already consumes (build/payload/pnl/todayStats/log).
GET /health reports per-source status with honest stale labeling.

Keys come from env vars only (names match the GitHub secrets):
FINNHUB_API_KEY (required for collector runs), TRADIER_TOKEN (greeks;
absent = prior greeks block kept, age-labeled by build_data itself).
Missing FINNHUB_API_KEY never crashes and never fakes data: the last
seed is served labeled degraded in /health and response headers.
No GitHub writes. Analysis/display only; no order endpoints anywhere.
"""
import hmac, json, os, re, subprocess, sys, threading, time
from datetime import datetime
from zoneinfo import ZoneInfo
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
COLLECTORS = os.path.join(HERE, "collectors")
SEED_FILE = os.path.join(COLLECTORS, "site", "data.json")
PORT = int(os.environ.get("PORT", "8080"))
LOOP_SECONDS = int(os.environ.get("MV_SEED_LOOP_SECONDS", "60"))
COLLECT_TIMEOUT = int(os.environ.get("MV_SEED_COLLECT_TIMEOUT", "110"))
ALLOWED_ORIGINS = {o.strip() for o in os.environ.get(
    "MV_SEED_ALLOWED_ORIGINS",
    "https://fresh90211.github.io,https://marketvision.up.railway.app,http://localhost,http://127.0.0.1",
).split(",") if o.strip()}

state = {
    "startedAt": int(time.time() * 1000),
    "lastRunAt": None, "lastSuccessAt": None, "lastError": None,
    "runs": 0, "successes": 0, "build": None, "seedAsOf": None,
    "collectorRunning": False, "currentRunStartedAt": None,
    "lastRunDurationMs": None,
}
lock = threading.Lock()
BRIEF_FILE = os.path.join(HERE, "brief_latest.json")
NEWS_FILE = os.path.join(HERE, "news_latest.json")
GEX_FILE = os.path.join(HERE, "gex_latest.json")
_gex = None
_news = None
BRIEF_URL = "https://muse.ai/s/d-o-s-morning-brief-yh6xcxtxv3qxvxbe/gHR2NWd4csT1GZzKVz6-dzrU1bPAOAExfoMLYH6Z76E"
_brief = None

def today_et():
    return datetime.now(ZoneInfo("America/New_York")).date().isoformat()

def load_brief():
    global _brief
    if _brief is None:
        try:
            _brief = json.load(open(BRIEF_FILE))
        except Exception:
            _brief = {"dateET": None, "markdown": "", "url": BRIEF_URL}
    b = dict(_brief); today = today_et()
    b["stale"] = b.get("dateET") != today
    b["staleNote"] = None if not b["stale"] else (
        "Latest D.O.S. Morning Brief is %s ET — not today's yet." % b.get("dateET"))
    b.setdefault("url", BRIEF_URL)
    return b

_news_restore_at = 0
def load_news():
    global _news, _news_restore_at
    if _news is None:
        try:
            _news = json.load(open(NEWS_FILE))
        except Exception:
            _news = {"dateET": None, "headlines": []}
    if _news.get("dateET") != today_et() and time.time() - _news_restore_at > 60:
        # Railway restarts/redeploys wipe the ephemeral file/memory
        # (Dec 31: seed restart-looping ~30-50s, news empty, strip fell
        # back to stale seed headlines). Restore from the pushed
        # news_latest.json, same pattern as GEX walls. Throttled 60s.
        _news_restore_at = time.time()
        try:
            import urllib.request
            url = ("https://fresh90211.github.io/"
                   "Market-Vision-Dashboard-2.0/news_latest.json")
            with urllib.request.urlopen(url, timeout=5) as r:
                nj = json.loads(r.read())
            if nj.get("dateET") == today_et() and nj.get("headlines"):
                _news = nj
        except Exception:
            pass
    n = dict(_news)
    n["stale"] = n.get("dateET") != today_et()
    return n


def merge_brief(seed):
    try:
        db = seed["payload"]["dayBrief"]
        cur = db.get("dosBrief") or {}
        live = load_brief()
        if live.get("markdown") and (live.get("dateET") or "") >= (cur.get("dateET") or ""):
            db["dosBrief"] = live
        elif cur:
            cur["stale"] = cur.get("dateET") != today_et()
    except Exception:
        pass
    return seed



def load_gex():
    global _gex
    if _gex is None:
        try:
            _gex = json.load(open(GEX_FILE))
        except Exception:
            _gex = {}
        if not _gex.get("symbols"):
            # Railway redeploys wipe the ephemeral file/memory, which made
            # walls vanish after every push. Restore from the pushed
            # gex_walls.json (age-labeled downstream, stale-neutral >45m).
            try:
                import urllib.request
                url = ("https://fresh90211.github.io/"
                       "Market-Vision-Dashboard-2.0/gex_walls.json")
                with urllib.request.urlopen(url, timeout=5) as r:
                    gj = json.loads(r.read())
                if gj.get("symbols"):
                    _gex = gj
            except Exception:
                pass
    return _gex

def merge_gex(seed):
    try:
        live = load_gex()
        cur = seed["payload"].get("gexWalls") or {}
        if live.get("symbols") and live.get("asOf", 0) >= cur.get("asOf", 0):
            seed["payload"]["gexWalls"] = live
    except Exception:
        pass
    return seed


def read_seed():
    with open(SEED_FILE, "rb") as f:
        raw = f.read()
    return raw, json.loads(raw)


def refresh_state_from_seed():
    try:
        _, d = read_seed()
        with lock:
            state["build"] = d.get("build")
            state["seedAsOf"] = (d.get("payload") or {}).get("asOf")
    except Exception as e:
        with lock:
            state["lastError"] = "seed unreadable: %s" % e


def run_collector_once():
    """One collector pass. Returns (ok, error). Never raises."""
    if not os.environ.get("FINNHUB_API_KEY"):
        return False, "FINNHUB_API_KEY not set; serving last seed (degraded)"
    try:
        # Light mode (default): skip the Tradier option-chain blocks
        # (greeks 9 sym x 2 expiries, biotech 81 names) whose memory/
        # time on a small Railway container killed the process ~30s
        # into every pass (restart loop, runs stuck at 0, seed frozen
        # at build 154 — Dec 28). Prior blocks are kept age-labeled.
        # Set MV_SEED_LIGHT=0 in Railway Variables to re-enable.
        env = {**os.environ, "GITHUB_ACTIONS": "",
               "MV_SEED_LIGHT": os.environ.get("MV_SEED_LIGHT", "1")}
        r = subprocess.run(
            [sys.executable, "build_data.py"], cwd=COLLECTORS,
            capture_output=True, text=True, timeout=COLLECT_TIMEOUT,
            env=env)
        if r.returncode != 0:
            tail = (r.stderr or r.stdout or "").strip()[-300:]
            return False, "collector exit %d: %s" % (r.returncode, tail)
        return True, None
    except subprocess.TimeoutExpired:
        return False, "collector timeout after %ds" % COLLECT_TIMEOUT
    except Exception as e:
        return False, "collector failed: %s" % e


def loop():
    refresh_state_from_seed()
    while True:
        t0 = time.time()
        with lock:
            # Count the attempt at start: runs=0 + collectorRunning
            # for minutes means the process is dying mid-pass.
            state["runs"] += 1
            state["collectorRunning"] = True
            state["currentRunStartedAt"] = int(t0 * 1000)
        ok, err = run_collector_once()
        with lock:
            state["collectorRunning"] = False
            state["currentRunStartedAt"] = None
            state["lastRunDurationMs"] = int((time.time() - t0) * 1000)
            state["lastRunAt"] = int(time.time() * 1000)
            if ok:
                state["successes"] += 1
                state["lastSuccessAt"] = state["lastRunAt"]
                state["lastError"] = None
            else:
                state["lastError"] = err
        if ok:
            refresh_state_from_seed()
        print("seed pass ok=%s %s" % (ok, err or ""), flush=True)
        time.sleep(max(1, LOOP_SECONDS - (time.time() - t0)))


def health():
    now = int(time.time() * 1000)
    with lock:
        s = dict(state)
    seed_age = (now - s["seedAsOf"]) // 1000 if s["seedAsOf"] else None
    finnhub = bool(os.environ.get("FINNHUB_API_KEY"))
    tradier = bool(os.environ.get("TRADIER_TOKEN"))
    fresh = s["lastSuccessAt"] and now - s["lastSuccessAt"] < 180_000
    return {
        "service": "market-vision-railway-seed",
        "status": "up" if fresh else "degraded",
        "build": s["build"], "seedAsOf": s["seedAsOf"],
        "seedAgeSeconds": seed_age,
        "startedAt": s["startedAt"], "lastRunAt": s["lastRunAt"],
        "lastSuccessAt": s["lastSuccessAt"], "lastError": s["lastError"],
        "runs": s["runs"], "successes": s["successes"],
        "collectorRunning": s["collectorRunning"],
        "currentRunStartedAt": s["currentRunStartedAt"],
        "lastRunDurationMs": s["lastRunDurationMs"],
        "lightMode": os.environ.get("MV_SEED_LIGHT", "1") == "1",
        "sources": {
            "finnhub": "configured" if finnhub else "missing-key",
            "tradier": "configured" if tradier else "missing-key (greeks prior block, age-labeled)",
            "hyperliquid": "keyless",
            "exactCme": "via railway-relay websocket, not this service",
        },
        "stale": not bool(fresh),
        "brief": {"dateET": load_brief().get("dateET"),
                  "stale": load_brief().get("stale"),
                  "ingestConfigured": bool(os.environ.get("MV_BRIEF_INGEST_TOKEN"))},
    }


class Handler(BaseHTTPRequestHandler):
    def _cors(self):
        origin = self.headers.get("Origin", "")
        base = "/".join(origin.split("/")[:3]) if origin else ""
        if base in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    def _send(self, code, body, ctype="application/json"):
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/health":
            self._send(200, json.dumps(health()).encode())
        elif path == "/brief.json":
            self._send(200, json.dumps(load_brief()).encode())
        elif path == "/news.json":
            self._send(200, json.dumps(load_news()).encode())
        elif path in ("/seed.json", "/data.json"):
            try:
                _, seed_obj = read_seed()
                raw = json.dumps(merge_gex(merge_brief(seed_obj))).encode()
            except Exception as e:
                self._send(503, json.dumps(
                    {"error": "seed unavailable", "detail": str(e)}).encode())
                return
            h = health()
            self.send_response(200)
            self._cors()
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-MV-Seed-Status", h["status"])
            if h["seedAgeSeconds"] is not None:
                self.send_header("X-MV-Seed-Age-Seconds",
                                 str(h["seedAgeSeconds"]))
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        elif path == "/":
            self._send(200, b"Market Vision seed service. GET /seed.json, /brief.json, /health\n",
                       "text/plain")
        else:
            self._send(404, b'{"error":"not found"}')

    def do_POST(self):
        route = self.path.split("?")[0]
        if route not in ("/brief", "/news", "/gex"):
            self._send(404, b'{"error":"not found"}'); return
        token = os.environ.get("MV_BRIEF_INGEST_TOKEN", "")
        auth = self.headers.get("Authorization", "")
        if not token or not hmac.compare_digest(auth, "Bearer " + token):
            self._send(401, b'{"error":"unauthorized"}'); return
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if n <= 0 or n > 262144: raise ValueError("size")
            data = json.loads(self.rfile.read(n))
            if route == "/gex":
                if not isinstance(data.get("symbols"), dict) or not data.get("asOf"):
                    raise ValueError("shape")
                global _gex
                _gex = data
                try:
                    with open(GEX_FILE, "w") as f: json.dump(_gex, f)
                except Exception: pass
                self._send(200, json.dumps({"ok": True, "asOf": data["asOf"]}).encode())
                return
            if route == "/news":
                if not re.fullmatch(r"20\d\d-\d\d-\d\d", data.get("dateET") or ""):
                    raise ValueError("shape")
                global _news
                _news = data
                try:
                    with open(NEWS_FILE, "w") as f: json.dump(_news, f)
                except Exception: pass
                self._send(200, json.dumps({"ok": True, "dateET": data["dateET"],
                                            "score": data.get("score")}).encode())
                return
            date, md = data.get("dateET"), data.get("markdown") or ""
            if not re.fullmatch(r"20\d\d-\d\d-\d\d", date or "") or len(md) < 200:
                raise ValueError("shape")
            cur = load_brief()
            if cur.get("dateET") and date < cur["dateET"]:
                self._send(409, b'{"error":"older than current brief"}'); return
            global _brief
            _brief = {"dateET": date, "markdown": md[:24000],
                      "sourceFile": data.get("sourceFile") or "ingest",
                      "url": BRIEF_URL, "ingestedAt": int(time.time()*1000)}
            try:
                with open(BRIEF_FILE, "w") as f: json.dump(_brief, f)
            except Exception: pass  # ephemeral FS; memory copy serves
            self._send(200, json.dumps({"ok": True, "dateET": date}).encode())
        except Exception as e:
            self._send(400, json.dumps({"error": str(e)}).encode())

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    threading.Thread(target=loop, daemon=True).start()
    print("railway-seed listening on %d" % PORT, flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
