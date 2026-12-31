#!/usr/bin/env python3
"""Local test: Whop gate (mocked Whop API) + health + locked/member paths.

Spins a stub Whop API on 127.0.0.1:18098 (oauth/token, oauth/userinfo,
users/{id}/access/{prod}) and the page server on 18099 pointed at it.
Member user_member -> customer; user_admin -> admin; anyone else no_access.
No real secrets, no external network.
"""
import base64
import hashlib
import hmac
import http.cookiejar
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MOCK_PORT = 18098
PORT = "18099"
STATE = {"user": "user_member"}


class MockWhop(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj):
        body = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        payload = json.loads(self.rfile.read(length) or b"{}")
        assert payload["grant_type"] == "authorization_code"
        assert payload["code_verifier"] and payload["client_secret"]
        self._json({"access_token": "mock-token", "token_type": "Bearer"})

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/oauth/userinfo":
            return self._json({"sub": STATE["user"]})
        if "/access/" in path:
            assert self.headers.get("Authorization") == "Bearer test-key"
            uid = path.split("/users/")[1].split("/access/")[0]
            level = {"user_member": "customer",
                     "user_admin": "admin"}.get(uid, "no_access")
            return self._json({"has_access": level != "no_access",
                               "access_level": level})
        self.send_response(404)
        self.end_headers()


mock = ThreadingHTTPServer(("127.0.0.1", MOCK_PORT), MockWhop)
threading.Thread(target=mock.serve_forever, daemon=True).start()

env = dict(os.environ, PORT=PORT, MV_PAGE_RAW_BASE="http://127.0.0.1:9/nope",
           WHOP_API_KEY="test-key", WHOP_CLIENT_ID="app_test",
           WHOP_CLIENT_SECRET="test-secret", WHOP_PRODUCT_ID="prod_test",
           WHOP_API_BASE=f"http://127.0.0.1:{MOCK_PORT}")
proc = subprocess.Popen([sys.executable, "server.py"], env=env,
                        cwd=os.path.dirname(os.path.abspath(__file__)))


def opener():
    return urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
        _NoRedirect())


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def get(op, url):
    try:
        with op.open(url, timeout=5) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


def login_as(user):
    STATE["user"] = user
    op = opener()
    status, headers, _ = get(op, base + "/auth/login")
    assert status == 302, status
    loc = headers["Location"]
    assert "/oauth/authorize?" in loc and "code_challenge=" in loc
    state = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)["state"][0]
    status, headers, body = get(
        op, base + f"/auth/callback?code=mock&state={state}")
    return op, status, headers, body


try:
    base = f"http://127.0.0.1:{PORT}"
    for _ in range(50):
        try:
            urllib.request.urlopen(base + "/health", timeout=2)
            break
        except Exception:
            time.sleep(0.2)
    checks = []
    def preview_cookie(start):
        key = hashlib.sha256(b"mv-whop-gate|test-secret|test-key").digest()
        body = base64.urlsafe_b64encode(json.dumps(
            {"preview_start": start, "exp": time.time() + 30 * 86400},
            separators=(",", ":")).encode()).rstrip(b"=").decode()
        sig = base64.urlsafe_b64encode(
            hmac.new(key, body.encode(), hashlib.sha256).digest()
        ).rstrip(b"=").decode()
        return f"mv_preview={body}.{sig}"

    def get_cookie(url, cookie):
        req = urllib.request.Request(url, headers={"Cookie": cookie})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    op = opener()
    status, _, body = get(op, base + "/health")
    h = json.loads(body)
    checks.append(("health up + gate configured",
                   status == 200 and h["status"] == "up"
                   and h["whopGate"]["configured"] is True))
    status, _, _ = get(opener(), base + "/data.json")
    checks.append(("asset without preview cookie 401 (no mint)", status == 401))
    status, headers, body = get(op, base + "/")
    checks.append(("first visit = preview dashboard + banner + cookie",
                   status == 200 and b"MV_SEED_URL" in body
                   and b"1-hour free preview" in body and b"60:00" in body
                   and "mv_preview=" in (headers.get("Set-Cookie") or "")
                   and headers.get("X-MV-Gate") == "preview"))
    status, headers, body = get(op, base + "/")
    checks.append(("refresh keeps preview, no new cookie (start fixed)",
                   status == 200 and b"free preview" in body
                   and "mv_preview=" not in (headers.get("Set-Cookie") or "")))
    status, _, _ = get(op, base + "/data.json")
    checks.append(("preview asset passes gate (502 upstream dead, not 401)",
                   status == 502))
    status, _, body = get(op, base + "/trading-plan.html")
    checks.append(("preview subpage stays locked",
                   status == 401 and b"Log in with Whop" in body))
    expired = preview_cookie(time.time() - 7200)
    status, _, body = get_cookie(base + "/", expired)
    checks.append(("expired preview locked page",
                   status == 401 and b"free preview has ended" in body
                   and b'src="/hero.png"' in body
                   and b"Trading is hard when you're guessing" not in body
                   and b"$19.99 / month" in body
                   and b"Get access on Whop" in body
                   and b"Log in with Whop" in body
                   and b"Not financial advice" in body))
    status, _, _ = get_cookie(base + "/data.json", expired)
    checks.append(("expired preview asset 401", status == 401))
    status, headers, body = get(op, base + "/logo.jpg")
    checks.append(("logo route open unauthenticated",
                   status == 200 and body[:2] == b"\xff\xd8"))
    status, headers, body = get(op, base + "/hero.png")
    checks.append(("hero route open unauthenticated",
                   status == 200 and body[:8] == b"\x89PNG\r\n\x1a\n"
                   and headers.get_content_type() == "image/png"))

    op, status, _, _ = login_as("user_member")
    checks.append(("member callback redirects home", status == 302))
    status, headers, body = get(op, base + "/")
    checks.append(("member gets dashboard, no preview banner",
                   status == 200 and b"MV_SEED_URL" in body
                   and b"free preview" not in body
                   and headers.get("X-MV-Page-Source") == "bundled"))
    status, _, _ = get(op, base + "/../server.py")
    checks.append(("traversal blocked for member", status in (400, 404)))

    op, status, _, _ = login_as("user_admin")
    status2, _, body = get(op, base + "/")
    checks.append(("admin/owner gets dashboard",
                   status == 302 and status2 == 200))

    op, status, _, body = login_as("user_stranger")
    checks.append(("non-member rejected at callback",
                   status == 401 and b"active Market" in body))
    status, _, body = get(op, base + "/")
    checks.append(("non-member gets free preview (not member access)",
                   status == 200 and b"free preview" in body))

    op, _, _, _ = login_as("user_member")
    get(op, base + "/auth/logout")
    status, _, _ = get(op, base + "/")
    checks.append(("logout locks again", status == 401))

    for name, ok in checks:
        print(("PASS" if ok else "FAIL"), name)
    print("ALL PASS" if all(ok for _, ok in checks) else "FAILURES")
    sys.exit(0 if all(ok for _, ok in checks) else 1)
finally:
    proc.terminate()
    mock.shutdown()
