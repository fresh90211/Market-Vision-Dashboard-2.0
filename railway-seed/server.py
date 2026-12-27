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
import json, os, subprocess, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
COLLECTORS = os.path.join(HERE, "collectors")
SEED_FILE = os.path.join(COLLECTORS, "site", "data.json")
PORT = int(os.environ.get("PORT", "8080"))
LOOP_SECONDS = int(os.environ.get("MV_SEED_LOOP_SECONDS", "60"))
COLLECT_TIMEOUT = int(os.environ.get("MV_SEED_COLLECT_TIMEOUT", "55"))
ALLOWED_ORIGINS = {o.strip() for o in os.environ.get(
    "MV_SEED_ALLOWED_ORIGINS",
    "https://fresh90211.github.io,http://localhost,http://127.0.0.1",
).split(",") if o.strip()}

state = {
    "startedAt": int(time.time() * 1000),
    "lastRunAt": None, "lastSuccessAt": None, "lastError": None,
    "runs": 0, "successes": 0, "build": None, "seedAsOf": None,
}
lock = threading.Lock()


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
        r = subprocess.run(
            [sys.executable, "build_data.py"], cwd=COLLECTORS,
            capture_output=True, text=True, timeout=COLLECT_TIMEOUT,
            env={**os.environ, "GITHUB_ACTIONS": ""})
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
        ok, err = run_collector_once()
        with lock:
            state["runs"] += 1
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
        "sources": {
            "finnhub": "configured" if finnhub else "missing-key",
            "tradier": "configured" if tradier else "missing-key (greeks prior block, age-labeled)",
            "hyperliquid": "keyless",
            "exactCme": "via railway-relay websocket, not this service",
        },
        "stale": not bool(fresh),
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
        elif path in ("/seed.json", "/data.json"):
            try:
                raw, _ = read_seed()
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
            self._send(200, b"Market Vision seed service. GET /seed.json, /health\n",
                       "text/plain")
        else:
            self._send(404, b'{"error":"not found"}')

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.end_headers()

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    threading.Thread(target=loop, daemon=True).start()
    print("railway-seed listening on %d" % PORT, flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
