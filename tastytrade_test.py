#!/usr/bin/env python3
"""Read-only tastytrade exact-CME connectivity test for Market Vision.

Authenticates with the personal OAuth grant (read scope only), resolves the
active ES/NQ futures contracts, opens the DXLink market-data websocket, and
collects ~20 seconds of Quote/Trade/Summary events. Prints a sanitized
report only: no secrets, tokens, or account numbers are ever printed.
No order endpoints are touched; there is no trading code in this file.
"""

import asyncio
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

BASE = "https://api.tastyworks.com"
USER_AGENT = "market-vision/1.0"
PRODUCTS = ["ES", "NQ"]
COLLECT_SECONDS = float(os.environ.get("TASTYTRADE_TEST_SECONDS", "20"))

# dxFeed DXLink field names (tastytrade stream-market-data guide + dxFeed
# QD model): Quote carries bidTime/askTime, Trade carries time (epoch ms).
EVENT_FIELDS = {
    "Quote": ["eventType", "eventSymbol", "bidTime", "bidPrice", "bidSize",
              "askTime", "askPrice", "askSize"],
    "Trade": ["eventType", "eventSymbol", "time", "price", "size", "dayVolume"],
    "Summary": ["eventType", "eventSymbol", "openInterest", "dayOpenPrice",
                "dayHighPrice", "dayLowPrice", "prevDayClosePrice"],
}


def utcnow():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def fmt_epoch_ms(value):
    try:
        ms = float(value)
    except (TypeError, ValueError):
        return str(value)
    if ms <= 0:
        return str(value)
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).isoformat(
        timespec="milliseconds")


class SanitizedError(Exception):
    pass


def _sanitize(text, limit=300):
    text = " ".join(str(text).split())
    return text[:limit]


def rest(method, path, access_token=None, payload=None, params=None):
    url = BASE + path
    if params:
        url += "?" + urllib.parse.urlencode(params, doseq=True)
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    if access_token:
        headers["Authorization"] = "Bearer " + access_token
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            parsed = json.loads(exc.read().decode("utf-8", "replace"))
            err = parsed.get("error") or {}
            if isinstance(err, dict):
                code = err.get("code") or err.get("error") or ""
                msg = err.get("message") or err.get("error_description") or ""
                detail = _sanitize(f"{code} {msg}".strip())
            elif isinstance(err, str):
                detail = _sanitize(err)
            if not detail:
                detail = _sanitize(parsed.get("error_description") or "")
        except Exception:
            detail = ""
        raise SanitizedError(
            f"{method} {path} -> HTTP {exc.code}" + (f": {detail}" if detail else ""))
    except urllib.error.URLError as exc:
        raise SanitizedError(f"{method} {path} -> network error: {_sanitize(exc.reason)}")
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        raise SanitizedError(f"{method} {path} -> non-JSON response")


def mint_access_token():
    missing = [name for name in ("TASTYTRADE_CLIENT_ID", "TASTYTRADE_CLIENT_SECRET",
                                 "TASTYTRADE_REFRESH_TOKEN")
               if not os.environ.get(name)]
    if missing:
        raise SanitizedError("missing env secrets: " + ", ".join(missing))
    resp = rest("POST", "/oauth/token", payload={
        "grant_type": "refresh_token",
        "refresh_token": os.environ["TASTYTRADE_REFRESH_TOKEN"],
        "client_secret": os.environ["TASTYTRADE_CLIENT_SECRET"],
        "client_id": os.environ["TASTYTRADE_CLIENT_ID"],
    })
    token = resp.get("access_token")
    if not token:
        raise SanitizedError("POST /oauth/token -> no access_token in response")
    print("OAuth: access token minted (15-min, read scope grant)")
    return token


def resolve_contracts(access_token):
    resp = rest("GET", "/instruments/futures", access_token, params=[
        ("only-active-futures", "true"),
        ("product-code[]", "ES"),
        ("product-code[]", "NQ"),
    ])
    items = (resp.get("data") or {}).get("items") or []
    print(f"Futures instruments returned: {len(items)}")
    chosen = {}
    for product in PRODUCTS:
        rows = [r for r in items if r.get("product-code") == product]
        if not rows:
            raise SanitizedError(f"no active futures returned for {product}")
        active = [r for r in rows if r.get("active-month") is True]
        if active:
            pick = sorted(active, key=lambda r: r.get("expiration-date") or "")[0]
            why = "active-month=true"
        else:
            pick = sorted(rows, key=lambda r: r.get("expiration-date") or "9999")[0]
            why = "fallback: earliest expiration-date (no active-month flag)"
        if not pick.get("streamer-symbol"):
            raise SanitizedError(f"{product} contract has no streamer-symbol")
        chosen[product] = pick
        print(f"{product}: symbol={pick.get('symbol')} "
              f"streamer-symbol={pick.get('streamer-symbol')} "
              f"expiration={pick.get('expiration-date')} "
              f"active-month={pick.get('active-month')} [{why}]")
    return chosen


def quote_token(access_token):
    resp = rest("GET", "/api-quote-tokens", access_token)
    data = resp.get("data") or {}
    token, url, level = data.get("token"), data.get("dxlink-url"), data.get("level")
    if not token or not url:
        raise SanitizedError("GET /api-quote-tokens -> missing token or dxlink-url")
    parts = urllib.parse.urlsplit(url)
    print(f"Quote token: level={level} dxlink={parts.scheme}://{parts.netloc}{parts.path}")
    return token, url


def parse_feed_data(frame, counts, latest):
    data = frame.get("data") or []
    if not data:
        return
    label = data[0]
    fields = EVENT_FIELDS.get(label)
    if not fields:
        return
    rows = []
    rest_items = data[1:]
    if rest_items and all(isinstance(r, list) for r in rest_items):
        rows = rest_items
    else:  # flat positional values, stride = field count
        stride = len(fields)
        rows = [rest_items[i:i + stride]
                for i in range(0, len(rest_items) - stride + 1, stride)]
    received = utcnow()
    for row in rows:
        event = dict(zip(fields, row))
        symbol = event.get("eventSymbol")
        if not symbol:
            continue
        counts[(label, symbol)] = counts.get((label, symbol), 0) + 1
        event["_received_at_utc"] = received
        latest[(label, symbol)] = event


async def collect(url, token, streamer_symbols):
    try:
        import websockets
    except ImportError:
        raise SanitizedError("websockets package not installed")
    counts, latest = {}, {}
    channel = 3
    async with websockets.connect(url, ping_interval=None, max_size=2 ** 22) as ws:
        async def send(frame):
            await ws.send(json.dumps(frame))

        await send({"type": "SETUP", "channel": 0, "version": "0.1-DXF-JS/0.3.0",
                    "keepaliveTimeout": 60, "acceptKeepaliveTimeout": 60})
        authorized = opened = configured = subscribed = False
        deadline = None
        while True:
            timeout = 15
            if deadline is not None:
                timeout = max(0.1, deadline - asyncio.get_event_loop().time())
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
            except asyncio.TimeoutError:
                if deadline is not None and asyncio.get_event_loop().time() >= deadline:
                    break
                raise SanitizedError(
                    f"DXLink handshake timed out (authorized={authorized}, "
                    f"channel_opened={opened}, feed_configured={configured})")
            frame = json.loads(raw)
            ftype = frame.get("type")
            if ftype == "AUTH_STATE" and frame.get("state") == "UNAUTHORIZED" \
                    and not authorized:
                await send({"type": "AUTH", "channel": 0, "token": token})
            elif ftype == "AUTH_STATE" and frame.get("state") == "AUTHORIZED":
                authorized = True
                print("DXLink: authorized")
                await send({"type": "CHANNEL_REQUEST", "channel": channel,
                            "service": "FEED", "parameters": {"contract": "AUTO"}})
            elif ftype == "CHANNEL_OPENED" and frame.get("channel") == channel:
                opened = True
                await send({"type": "FEED_SETUP", "channel": channel,
                            "acceptAggregationPeriod": 0.1,
                            "acceptDataFormat": "COMPACT",
                            "acceptEventFields": EVENT_FIELDS})
            elif ftype == "FEED_CONFIG" and frame.get("channel") == channel:
                configured = True
                print(f"DXLink: feed configured format={frame.get('dataFormat')} "
                      f"aggregationPeriod={frame.get('aggregationPeriod')}")
                add = [{"type": etype, "symbol": sym}
                       for sym in streamer_symbols for etype in EVENT_FIELDS]
                await send({"type": "FEED_SUBSCRIPTION", "channel": channel,
                            "reset": True, "add": add})
                subscribed = True
                deadline = asyncio.get_event_loop().time() + COLLECT_SECONDS
                print(f"DXLink: subscribed Quote/Trade/Summary for "
                      f"{', '.join(streamer_symbols)}; collecting "
                      f"{COLLECT_SECONDS:.0f}s from {utcnow()}")
            elif ftype == "FEED_DATA":
                parse_feed_data(frame, counts, latest)
            elif ftype == "ERROR":
                raise SanitizedError(
                    "DXLink ERROR: " + _sanitize(
                        f"{frame.get('error')} {frame.get('message')}".strip()))
            # SETUP / KEEPALIVE and anything else: no action needed.
    return counts, latest


def report(counts, latest, contracts):
    print("\n=== Results ===")
    any_events = False
    for product in PRODUCTS:
        sym = contracts[product]["streamer-symbol"]
        print(f"\n{product} ({contracts[product].get('symbol')} / {sym}):")
        for etype in EVENT_FIELDS:
            n = counts.get((etype, sym), 0)
            event = latest.get((etype, sym))
            print(f"  {etype}: {n} events")
            if not event:
                continue
            any_events = True
            if etype == "Quote":
                print(f"    bid={event.get('bidPrice')} x{event.get('bidSize')} "
                      f"(bidTime {fmt_epoch_ms(event.get('bidTime'))})  "
                      f"ask={event.get('askPrice')} x{event.get('askSize')} "
                      f"(askTime {fmt_epoch_ms(event.get('askTime'))})")
            elif etype == "Trade":
                print(f"    last={event.get('price')} size={event.get('size')} "
                      f"dayVolume={event.get('dayVolume')} "
                      f"(trade time {fmt_epoch_ms(event.get('time'))})")
            elif etype == "Summary":
                print(f"    open={event.get('dayOpenPrice')} "
                      f"high={event.get('dayHighPrice')} "
                      f"low={event.get('dayLowPrice')} "
                      f"prevClose={event.get('prevDayClosePrice')} "
                      f"openInterest={event.get('openInterest')}")
            print(f"    received-at (our clock, UTC): {event['_received_at_utc']}")
    if any_events:
        print("\nVERDICT: PASS - live DXLink events received for ES/NQ.")
    else:
        print("\nVERDICT: connected and subscribed, but no events in the "
              "collection window (market closed/quiet, or data not entitled).")
    return 0 if any_events else 2


def main():
    print(f"tastytrade exact-CME test started {utcnow()}")
    access_token = mint_access_token()
    contracts = resolve_contracts(access_token)
    token, url = quote_token(access_token)
    symbols = [contracts[p]["streamer-symbol"] for p in PRODUCTS]
    counts, latest = asyncio.run(collect(url, token, symbols))
    return report(counts, latest, contracts)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SanitizedError as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        sys.exit(1)
