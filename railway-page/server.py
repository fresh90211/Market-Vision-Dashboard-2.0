#!/usr/bin/env python3
"""Market Vision page host (Railway service #3) + Whop membership gate.

Serves the dashboard index.html at / and /index.html with no-cache headers,
behind a Whop membership check. Freshness: fetches the newest
site/index.html from GitHub raw main with a 60s cache, so page updates land
without a redeploy. Fail-open (content): any fetch error serves the bundled
index.html copy shipped in this folder. Fail-closed (access): any Whop API
error, missing config, or non-member gets the locked page, never the
dashboard. /health is always open.

Auth flow (Whop docs: Add Sign In with Whop; SaaS; Check User Access):
  GET /auth/login    -> OAuth 2.1 + PKCE redirect to api.whop.com/oauth/authorize
  GET /auth/callback -> code exchange at /oauth/token, profile at
                        /oauth/userinfo, then access check
                        GET api.whop.com/api/v1/users/{user_id}/access/{prod_id}
                        with the account API key. has_access true
                        (access_level customer or admin) mints a signed
                        session cookie; access is re-checked against Whop
                        at most every 5 minutes per user, so a cancelled /
                        expired membership loses the page within ~5 minutes.
  GET /auth/logout   -> clears the session cookie.

Free preview (Fresh-approved 2026-12-27): an unauthenticated first visit
to / mints a signed mv_preview cookie (start timestamp, kept 30 days) and
serves the dashboard with a countdown banner for MV_PREVIEW_MINUTES
(default 5). Refresh/revisit does not restart it; after expiry the locked
page returns. Only the JSON files the dashboard itself fetches
(data.json, earnings.json, exact_cme.json) are served during preview;
subpages stay locked. Clearing cookies / incognito resets the preview —
inherent to a cookie, no fingerprinting. Members never see the banner.

Env (Railway page service Variables; values never in code/chat):
  WHOP_API_KEY        account API key, read-only (already set by Fresh)
  WHOP_CLIENT_ID      OAuth app client id (app_...)   [Fresh to add]
  WHOP_CLIENT_SECRET  OAuth app client secret         [Fresh to add]
  WHOP_PRODUCT_ID     product id (prod_...)           [Fresh to add]
  WHOP_REDIRECT_URI   optional; default https://<host>/auth/callback
  WHOP_CHECKOUT_URL   optional; default the live storefront link below

Other paths (data.json fallback, exact_cme.json, earnings.json,
trading-plan.html, report-cards/...) are proxied from GitHub raw
<path> at repo root so relative links/fetches keep working on the Railway
domain — gated the same as the dashboard. Stdlib only. No signal logic.
"""
import base64
import hashlib
import hmac
import html as html_lib
import json
import mimetypes
import os
import secrets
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

WHOP_API_KEY = os.environ.get("WHOP_API_KEY", "").strip()
WHOP_CLIENT_ID = os.environ.get("WHOP_CLIENT_ID", "").strip()
WHOP_CLIENT_SECRET = os.environ.get("WHOP_CLIENT_SECRET", "").strip()
WHOP_PRODUCT_ID = os.environ.get("WHOP_PRODUCT_ID", "").strip()
WHOP_REDIRECT_URI = os.environ.get("WHOP_REDIRECT_URI", "").strip()
WHOP_CHECKOUT_URL = os.environ.get(
    "WHOP_CHECKOUT_URL",
    "https://whop.com/market-vision-e8d1/market-vision-dashboard/",
).strip()
WHOP_API_BASE = os.environ.get("WHOP_API_BASE", "https://api.whop.com").rstrip("/")
WHOP_API_VERSION_DATE = os.environ.get("WHOP_API_VERSION_DATE", "2026-12-23")

SESSION_COOKIE = "mv_session"
OAUTH_COOKIE = "mv_oauth"
PREVIEW_COOKIE = "mv_preview"
SESSION_SECONDS = 12 * 3600
ACCESS_CACHE_SECONDS = 300
PREVIEW_MINUTES = max(0.0, float(os.environ.get("MV_PREVIEW_MINUTES", "5") or 5))
PREVIEW_SECONDS = PREVIEW_MINUTES * 60
PREVIEW_COOKIE_SECONDS = 30 * 24 * 3600
# Only what the dashboard page itself fetches same-origin to render.
PREVIEW_ASSETS = {"/data.json", "/earnings.json", "/exact_cme.json"}

_lock = threading.Lock()
_cache = {"html": None, "fetched_at": 0.0, "source": "bundled", "last_error": None}
_access_cache = {}  # user_id -> (has_access, checked_at)


def gate_configured():
    return bool(WHOP_API_KEY and WHOP_CLIENT_ID and WHOP_CLIENT_SECRET
                and WHOP_PRODUCT_ID)


def _signing_key():
    seed = (WHOP_CLIENT_SECRET + "|" + WHOP_API_KEY).encode()
    return hashlib.sha256(b"mv-whop-gate|" + seed).digest()


def _b64e(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _b64d(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def make_token(payload):
    body = _b64e(json.dumps(payload, separators=(",", ":")).encode())
    sig = _b64e(hmac.new(_signing_key(), body.encode(), hashlib.sha256).digest())
    return f"{body}.{sig}"


def read_token(token):
    try:
        body, sig = token.split(".", 1)
        expected = _b64e(hmac.new(_signing_key(), body.encode(),
                                  hashlib.sha256).digest())
        if not hmac.compare_digest(sig, expected):
            return None
        payload = json.loads(_b64d(body))
        if payload.get("exp", 0) < time.time():
            return None
        return payload
    except Exception:
        return None


def _fetch(url, timeout=8):
    req = urllib.request.Request(url, headers={"User-Agent": "market-vision-railway-page"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _whop_json(method, url, headers=None, body=None, timeout=10):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "User-Agent": "market-vision-railway-page",
        "Accept": "application/json",
        **({"Content-Type": "application/json"} if data else {}),
        **(headers or {}),
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def check_access(user_id):
    """True only if Whop says this user can access the product right now.

    access_level customer = valid membership; admin = team member (owner
    tests without buying). Any error -> False (fail closed), cached briefly
    so a Whop outage doesn't hammer the API.
    """
    now = time.time()
    with _lock:
        hit = _access_cache.get(user_id)
        if hit and now - hit[1] < ACCESS_CACHE_SECONDS:
            return hit[0]
    ok = False
    try:
        url = (f"{WHOP_API_BASE}/api/v1/users/"
               f"{urllib.parse.quote(user_id, safe='')}/access/"
               f"{urllib.parse.quote(WHOP_PRODUCT_ID, safe='')}")
        resp = _whop_json("GET", url, headers={
            "Authorization": f"Bearer {WHOP_API_KEY}",
            "Api-Version-Date": WHOP_API_VERSION_DATE,
        })
        ok = bool(resp.get("has_access")) and resp.get("access_level") in (
            "customer", "admin")
    except Exception:
        ok = False
    with _lock:
        _access_cache[user_id] = (ok, now)
    return ok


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


# Polished metallic Market Vision logo (Fresh-approved render, not vector),
# 320px JPEG embedded so the locked page needs no extra asset file.
LOGO_JPEG = base64.b64decode(
    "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"
)

def locked_page(note=""):
    note_html = (f'<p class="note">{html_lib.escape(note)}</p>' if note else "")
    login = ('<a class="btn ghost" href="/auth/login">Log in with Whop</a>'
             if gate_configured() else
             '<p class="note">Login is being set up — check back shortly.</p>')
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Market Vision Dashboard</title>
<link rel="icon" href="/logo.jpg">
<style>
  body{{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
    background:#0b0f14;color:#f2ead9;font-family:system-ui,-apple-system,sans-serif;padding:24px}}
  .card{{max-width:440px;text-align:center}}
  .logo{{width:144px;height:144px;border-radius:28px;margin:0 auto 18px;display:block}}
  h1{{font-size:34px;margin:0 0 8px;letter-spacing:.5px}}
  .head{{color:#2dd4bf;font-size:19px;margin:0 0 18px}}
  p{{color:#c9c2b2;line-height:1.55}}
  .price{{font-size:22px;color:#f2ead9;margin:18px 0 4px}}
  .btn{{display:block;margin:14px auto 0;max-width:320px;padding:14px 20px;border-radius:10px;
    background:#e8762c;color:#fff;text-decoration:none;font-weight:700;font-size:16px}}
  .btn.ghost{{background:transparent;border:1px solid #2dd4bf;color:#2dd4bf}}
  .note{{color:#e8b26a;font-size:14px}}
  .fine{{font-size:12px;color:#8a8578;margin-top:26px}}
</style></head><body><div class="card">
<img class="logo" src="/logo.jpg" alt="Market Vision logo">
<h1>Market Vision Dashboard</h1>
<p class="head">See the market clearly. Trade with a plan.</p>
<p>Trading is hard when you're guessing. Market Vision gives you a clear
read on the market in one place — what's moving, which way it's leaning,
and when to wait — so you can make better decisions and trade with a plan
instead of a hunch.</p>
<p class="price">$19.99 / month</p>
<a class="btn" href="{html_lib.escape(WHOP_CHECKOUT_URL, quote=True)}">Get access on Whop</a>
{login}
{note_html}
<p class="fine">Members: log in with the Whop account you bought with.
Analysis tool only. Not financial advice. No outcome guaranteed.</p>
</div></body></html>""".encode()


def preview_banner(remaining):
    mins, secs = divmod(max(0, int(remaining)), 60)
    return f"""<div id="mv-preview-banner" style="position:fixed;left:0;right:0;bottom:0;z-index:99999;background:#0b0f14;color:#f2ead9;border-top:2px solid #e8762c;padding:10px 14px;display:flex;gap:14px;align-items:center;justify-content:center;flex-wrap:wrap;font-family:system-ui,-apple-system,sans-serif;font-size:15px">
<span>Free preview — <b id="mv-preview-left">{mins}:{secs:02d}</b> left</span>
<a href="{html_lib.escape(WHOP_CHECKOUT_URL, quote=True)}" style="color:#fff;background:#e8762c;padding:8px 14px;border-radius:8px;text-decoration:none;font-weight:700">Get access on Whop</a>
<a href="/auth/login" style="color:#2dd4bf;text-decoration:none;font-weight:700">Log in</a>
</div>
<script>(function(){{var left={int(remaining)};var el=document.getElementById("mv-preview-left");
var t=setInterval(function(){{left-=1;if(left<=0){{clearInterval(t);location.reload();return;}}
el.textContent=Math.floor(left/60)+":"+("0"+(left%60)).slice(-2);}},1000);}})();</script>""".encode()


def inject_banner(html, remaining):
    banner = preview_banner(remaining)
    idx = html.lower().rfind(b"</body>")
    if idx == -1:
        return html + banner
    return html[:idx] + banner + html[idx:]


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
            if isinstance(v, list):
                for item in v:
                    self.send_header(k, item)
            else:
                self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _redirect(self, location, cookies=None):
        extra = {"Location": location}
        if cookies:
            extra["Set-Cookie"] = cookies
        self._send(302, b"", "text/plain", extra)

    def _cookie(self, name):
        for part in self.headers.get("Cookie", "").split(";"):
            if "=" in part:
                k, v = part.strip().split("=", 1)
                if k == name:
                    return v
        return None

    def _set_cookie(self, name, value, max_age):
        secure = "; Secure" if self._is_https() else ""
        return (f"{name}={value}; Path=/; HttpOnly; SameSite=Lax; "
                f"Max-Age={max_age}{secure}")

    def _is_https(self):
        return (self.headers.get("X-Forwarded-Proto", "").split(",")[0].strip()
                == "https")

    def _redirect_uri(self):
        if WHOP_REDIRECT_URI:
            return WHOP_REDIRECT_URI
        host = self.headers.get("Host", "localhost")
        scheme = "https" if self._is_https() else "http"
        return f"{scheme}://{host}/auth/callback"

    def _session_user(self):
        token = self._cookie(SESSION_COOKIE)
        if not token:
            return None
        payload = read_token(token)
        return payload.get("uid") if payload else None

    def _authorized(self):
        if not gate_configured():
            return False
        uid = self._session_user()
        return bool(uid) and check_access(uid)

    def _preview(self, mint=False):
        """(state, remaining, set_cookie) — state: active|expired|none.

        mint=True (dashboard page only) starts the preview on first visit.
        A valid cookie's start never moves, so refresh can't reset it.
        """
        if not gate_configured() or PREVIEW_SECONDS <= 0:
            return "none", 0, None
        now = time.time()
        payload = read_token(self._cookie(PREVIEW_COOKIE) or "")
        start = payload.get("preview_start") if payload else None
        if not isinstance(start, (int, float)):
            if not mint:
                return "none", 0, None
            start = now
            token = make_token({"preview_start": start,
                                "exp": now + PREVIEW_COOKIE_SECONDS})
            cookie = self._set_cookie(PREVIEW_COOKIE, token,
                                      PREVIEW_COOKIE_SECONDS)
            return "active", PREVIEW_SECONDS, cookie
        remaining = start + PREVIEW_SECONDS - now
        if remaining > 0:
            return "active", remaining, None
        return "expired", 0, None

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path == "/health":
            with _lock:
                info = dict(_cache)
            body = json.dumps({
                "service": "market-vision-railway-page",
                "status": "up",
                "indexSource": info["source"],
                "indexAgeSeconds": round(time.time() - info["fetched_at"], 1) if info["fetched_at"] else None,
                "lastError": info["last_error"],
                "whopGate": {
                    "configured": gate_configured(),
                    "apiKey": bool(WHOP_API_KEY),
                    "clientId": bool(WHOP_CLIENT_ID),
                    "clientSecret": bool(WHOP_CLIENT_SECRET),
                    "productId": bool(WHOP_PRODUCT_ID),
                },
                "previewMinutes": PREVIEW_MINUTES,
            }).encode()
            return self._send(200, body, "application/json")
        if path == "/logo.jpg":
            return self._send(200, LOGO_JPEG, "image/jpeg")
        if path == "/auth/login":
            return self._auth_login()
        if path == "/auth/callback":
            return self._auth_callback(urllib.parse.parse_qs(parsed.query))
        if path == "/auth/logout":
            now = time.time()
            burned = make_token({"preview_start": now - PREVIEW_SECONDS - 1,
                                 "exp": now + PREVIEW_COOKIE_SECONDS})
            return self._redirect("/", [
                self._set_cookie(SESSION_COOKIE, "", 0),
                self._set_cookie(PREVIEW_COOKIE, burned,
                                 PREVIEW_COOKIE_SECONDS)])
        if not self._authorized():
            if path in ("/", "/index.html"):
                state, remaining, cookie = self._preview(mint=True)
                if state == "active":
                    html, source = current_index()
                    extra = {"X-MV-Page-Source": source, "X-MV-Gate": "preview"}
                    if cookie:
                        extra["Set-Cookie"] = cookie
                    return self._send(200, inject_banner(html, remaining),
                                      "text/html; charset=utf-8", extra)
                note = ("Your free preview has ended." if state == "expired"
                        else "")
                return self._send(401, locked_page(note),
                                  "text/html; charset=utf-8",
                                  {"X-MV-Gate": "locked"})
            if path in PREVIEW_ASSETS and self._preview()[0] == "active":
                pass  # fall through to the proxy below
            elif path.endswith(".html"):
                return self._send(401, locked_page(),
                                  "text/html; charset=utf-8",
                                  {"X-MV-Gate": "locked"})
            else:
                return self._send(401, b'{"error":"membership required"}',
                                  "application/json", {"X-MV-Gate": "locked"})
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

    def _auth_login(self):
        if not gate_configured():
            return self._send(503, locked_page("Login is being set up."),
                              "text/html; charset=utf-8")
        verifier = _b64e(secrets.token_bytes(32))
        challenge = _b64e(hashlib.sha256(verifier.encode()).digest())
        state = secrets.token_urlsafe(24)
        nonce = secrets.token_urlsafe(24)
        oauth_cookie = make_token({
            "verifier": verifier, "state": state, "nonce": nonce,
            "exp": time.time() + 600,
        })
        params = urllib.parse.urlencode({
            "response_type": "code",
            "client_id": WHOP_CLIENT_ID,
            "redirect_uri": self._redirect_uri(),
            "scope": "openid profile email",
            "state": state,
            "nonce": nonce,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        })
        self._redirect(f"{WHOP_API_BASE}/oauth/authorize?{params}",
                       [self._set_cookie(OAUTH_COOKIE, oauth_cookie, 600)])

    def _auth_callback(self, query):
        def fail(note):
            return self._send(401, locked_page(note),
                              "text/html; charset=utf-8",
                              {"X-MV-Gate": "locked",
                               "Set-Cookie": self._set_cookie(OAUTH_COOKIE, "", 0)})

        if not gate_configured():
            return fail("Login is being set up.")
        if query.get("error"):
            return fail("Whop login was cancelled or denied. Try again.")
        code = (query.get("code") or [""])[0]
        state = (query.get("state") or [""])[0]
        saved = read_token(self._cookie(OAUTH_COOKIE) or "")
        if not code or not saved or not hmac.compare_digest(
                state, saved.get("state", "")):
            return fail("Login session expired. Tap Log in with Whop again.")
        try:
            tokens = _whop_json("POST", f"{WHOP_API_BASE}/oauth/token", body={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self._redirect_uri(),
                "code_verifier": saved["verifier"],
                "client_id": WHOP_CLIENT_ID,
                "client_secret": WHOP_CLIENT_SECRET,
            })
            access_token = tokens["access_token"]
            profile = _whop_json("GET", f"{WHOP_API_BASE}/oauth/userinfo",
                                 headers={"Authorization": f"Bearer {access_token}"})
            user_id = profile.get("sub") or profile.get("id") or ""
        except Exception:
            return fail("Whop login failed. Try again in a moment.")
        if not user_id:
            return fail("Whop login failed. Try again in a moment.")
        if not check_access(user_id):
            return fail("That Whop account doesn't have an active Market "
                        "Vision membership yet.")
        session = make_token({"uid": user_id,
                              "exp": time.time() + SESSION_SECONDS})
        self._redirect("/", [
            self._set_cookie(SESSION_COOKIE, session, SESSION_SECONDS),
            self._set_cookie(OAUTH_COOKIE, "", 0),
        ])


if __name__ == "__main__":
    print(f"market-vision-railway-page on :{PORT} raw={RAW_BASE} "
          f"whop_gate_configured={gate_configured()}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
