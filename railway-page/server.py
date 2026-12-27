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
SESSION_SECONDS = 12 * 3600
ACCESS_CACHE_SECONDS = 300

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


def locked_page(note=""):
    note_html = (f'<p class="note">{html_lib.escape(note)}</p>' if note else "")
    login = ('<a class="btn ghost" href="/auth/login">Log in with Whop</a>'
             if gate_configured() else
             '<p class="note">Login is being set up — check back shortly.</p>')
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Market Vision Dashboard</title>
<style>
  body{{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
    background:#0b0f14;color:#f2ead9;font-family:system-ui,-apple-system,sans-serif;padding:24px}}
  .card{{max-width:440px;text-align:center}}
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
<h1>Market Vision Dashboard</h1>
<p class="head">See the market clearly, trade with a plan.</p>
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
            }).encode()
            return self._send(200, body, "application/json")
        if path == "/auth/login":
            return self._auth_login()
        if path == "/auth/callback":
            return self._auth_callback(urllib.parse.parse_qs(parsed.query))
        if path == "/auth/logout":
            return self._redirect("/", [self._set_cookie(SESSION_COOKIE, "", 0)])
        if not self._authorized():
            if path in ("/", "/index.html"):
                return self._send(401, locked_page(),
                                  "text/html; charset=utf-8",
                                  {"X-MV-Gate": "locked"})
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
