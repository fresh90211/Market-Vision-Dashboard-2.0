#!/usr/bin/env python3
"""Market Vision page host (Railway service #3).

Serves the dashboard index.html at / and /index.html with no-cache headers.
Freshness: fetches the newest site/index.html from GitHub raw main with a
60s cache, so page updates land without a redeploy. Fail-open: any fetch
error serves the bundled index.html copy shipped in this folder.

Other paths (data.json fallback, exact_cme.json, earnings.json,
trading-plan.html, report-cards/...) are proxied from GitHub raw
<path> at repo root so relative links/fetches keep working on the Railway domain.
Stdlib only. No secrets. No signal logic.
"""
import json
import mimetypes
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
BUNDLED = HERE / "index.html"
RAW_BASE = os.environ.get(
    "MV_PAGE_RAW_BASE",
    "https://raw.githubusercontent.com/fresh90211/Market-Vision-Dashboard-2.0/main",
).rstrip("/")
CACHE_SECONDS = 60
PORT = int(os.environ.get("PORT", "8080"))

_lock = threading.Lock()
_cache = {"html": None, "fetched_at": 0.0, "source": "bundled", "last_error": None}


def _fetch(url, timeout=8):
    req = urllib.request.Request(url, headers={"User-Agent": "market-vision-railway-page"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def current_index():
    """Return (html_bytes, source). Refresh from GitHub raw at most every 60s."""
    now = time.time()
    with _lock:
        if _cache["html"] is not None and now - _cache["fetched_at"] < CACHE_SECONDS:
            return _cache["html"], _cache["source"]
    try:
        html = _fetch(f"{RAW_BASE}/site/index.html")
        if b"<html" not in html[:2000].lower() and b"<!doctype" not in html[:2000].lower():
            raise ValueError("raw index did not look like HTML")
        with _lock:
            _cache.update(html=html, fetched_at=now, source="github-raw", last_error=None)
        return html, "github-raw"
    except Exception as e:  # fail open to bundled / last good
        with _lock:
            _cache["last_error"] = f"{type(e).__name__}: {e}"
            _cache["fetched_at"] = now  # don't hammer GitHub on failure
            if _cache["html"] is not None:
                return _cache["html"], _cache["source"] + "+stale"
        return BUNDLED.read_bytes(), "bundled"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Pragma", "no-cache")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/health":
            with _lock:
                info = dict(_cache)
            body = json.dumps({
                "service": "market-vision-railway-page",
                "status": "up",
                "indexSource": info["source"],
                "indexAgeSeconds": round(time.time() - info["fetched_at"], 1) if info["fetched_at"] else None,
                "lastError": info["last_error"],
            }).encode()
            return self._send(200, body, "application/json")
        if path in ("/", "/index.html"):
            html, source = current_index()
            return self._send(200, html, "text/html; charset=utf-8",
                              {"X-MV-Page-Source": source})
        # Proxy relative assets/subpages from GitHub raw site/ (sanitized).
        rel = urllib.parse.unquote(path).lstrip("/")
        if not rel or ".." in rel.split("/") or "\\" in rel:
            return self._send(404, b"not found", "text/plain")
        try:
            body = _fetch(f"{RAW_BASE}/{urllib.parse.quote(rel)}")
        except urllib.error.HTTPError as e:
            return self._send(e.code, b"not found", "text/plain")
        except Exception:
            return self._send(502, b"upstream fetch failed", "text/plain")
        ctype = mimetypes.guess_type(rel)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype == "application/json":
            ctype += "; charset=utf-8"
        return self._send(200, body, ctype, {"X-MV-Page-Source": "github-raw-proxy"})


if __name__ == "__main__":
    print(f"market-vision-railway-page on :{PORT} raw={RAW_BASE}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
