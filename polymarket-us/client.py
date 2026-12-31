#!/usr/bin/env python3
"""Polymarket US authenticated client skeleton — DRY-RUN BY DEFAULT.

PAPER ONLY. Live orders refuse unless ALL of:
  POLYMARKET_LIVE=1  AND  POLYMARKET_FRESH_AUTHORIZED=1  AND keys in env.
Keys come from environment (Railway env / secure entry by Fresh himself).
NEVER put the secret in chat, GitHub, or the static GitHub Pages page.

Docs: https://docs.polymarket.us  Auth: Ed25519, headers
X-PM-Access-Key / X-PM-Timestamp (ms, within 30s) /
X-PM-Signature = base64(sign(timestamp + METHOD + path)); body not signed.
Secret is base64; first 32 decoded bytes are the Ed25519 seed.
Endpoints (verified vs docs guides 2026-12-30):
  POST /v1/orders                 create order (Idempotency-Key header)
  POST /v1/order/preview          validate, body {"request": order}
  POST /v1/orders/open/cancel     cancel open, body {"slugs": []}
  GET  /v1/portfolio/positions
  GET  /v1/account/balances
Order fields: marketSlug, intent ORDER_INTENT_BUY_LONG / SELL_LONG /
BUY_SHORT / SELL_SHORT, type ORDER_TYPE_LIMIT, price (YES/long side),
quantity. Up = long, Down = short. Preview before any live order.
Requires: pip install cryptography requests  (only for live-signed calls;
dry-run needs neither).
"""
import base64, json, os, sys, time, uuid

API = "https://api.polymarket.us"
LIVE = os.environ.get("POLYMARKET_LIVE") == "1"
AUTHORIZED = os.environ.get("POLYMARKET_FRESH_AUTHORIZED") == "1"
KEY_ID = os.environ.get("POLYMARKET_KEY_ID", "")
SECRET = os.environ.get("POLYMARKET_SECRET_KEY", "")


def _headers(method, path):
    from cryptography.hazmat.primitives.asymmetric import ed25519
    ts = str(int(time.time() * 1000))
    key = ed25519.Ed25519PrivateKey.from_private_bytes(base64.b64decode(SECRET)[:32])
    sig = base64.b64encode(key.sign(f"{ts}{method}{path}".encode())).decode()
    return {"X-PM-Access-Key": KEY_ID, "X-PM-Timestamp": ts,
            "X-PM-Signature": sig, "Content-Type": "application/json"}


def _call(method, path, body=None):
    if not (LIVE and AUTHORIZED and KEY_ID and SECRET):
        print(f"[DRY-RUN] would {method} {API}{path} body={json.dumps(body)}")
        print("[DRY-RUN] live refused: needs POLYMARKET_LIVE=1 + "
              "POLYMARKET_FRESH_AUTHORIZED=1 + keys in env (Fresh's call).")
        return {"dry_run": True, "method": method, "path": path, "body": body}
    import requests
    h = _headers(method, path)
    if method == "POST" and path == "/v1/orders":
        h["Idempotency-Key"] = str(uuid.uuid4())
    r = requests.request(method, API + path, headers=h, json=body, timeout=15)
    r.raise_for_status()
    return r.json()


def balances():   return _call("GET", "/v1/account/balances")
def positions():  return _call("GET", "/v1/portfolio/positions")
def cancel_all(slugs=None): return _call("POST", "/v1/orders/open/cancel", {"slugs": slugs or []})

def order(slug, side, price, quantity):
    """side: 'Up' (buy long) or 'Down' (buy short). price 0-1 limit."""
    body = {"marketSlug": slug,
            "intent": "ORDER_INTENT_BUY_LONG" if side == "Up" else "ORDER_INTENT_BUY_SHORT",
            "type": "ORDER_TYPE_LIMIT", "price": str(price), "quantity": str(quantity)}
    preview = _call("POST", "/v1/order/preview", {"request": body})
    print("preview:", json.dumps(preview)[:500])
    return _call("POST", "/v1/orders", body)


if __name__ == "__main__":
    # Dry-run demo: prints would-be calls, sends nothing.
    print(balances()); print(positions())
    print(order("cpc-btc-updown-5m-EXAMPLE", "Up", 0.55, 45))
    sys.exit(0)
