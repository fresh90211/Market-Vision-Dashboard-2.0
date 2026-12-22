#!/usr/bin/env python3
"""Read-only exact-CME collector for Market Vision (tastytrade/DXLink).

One-shot snapshot: OAuth (read scope) -> active ES/NQ contracts -> DXLink
Quote/Trade/Summary + Candle {=1m} history from the RTH session start.
Every Trade event in the collect window is also aggregated into an exact
tape block (quote-rule buy/sell classification vs prevailing top-of-book,
tick-rule fallback) for display-only pressure chips. This is top-of-book
+ trades only: NOT depth, NOT a footprint, and classification is inferred
aggressor side, not an exchange aggressor flag.
Writes exact_cme.json (derived market state only). Secrets come from env
only and are never printed; no order/account endpoints are touched.

Exit codes: 0 = exact quote/trade snapshot written (candles may be empty,
labeled); 2 = connected but no quote/trade events (nothing written, prior
file kept so the dashboard ages it out as STALE); 1 = sanitized failure.
"""
import asyncio
import json
import math
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

BASE = "https://api.tastyworks.com"
USER_AGENT = "market-vision/1.0"
PRODUCTS = ["ES", "NQ"]
_HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.environ.get("MV_EXACT_CME_FILE") or os.path.join(_HERE, "exact_cme.json")
DELTA_STATE = os.environ.get("MV_EXACT_DELTA_STATE") or os.path.join(
    _HERE, "exact_delta_state.json")
SHADOW_LOG = os.environ.get("MV_EXACT_SHADOW_LOG") or os.path.join(
    _HERE, "exact_shadow_log.json")
PROFILE_BUCKET = {"ES": 1.0, "NQ": 5.0}  # pts; tick is 0.25 both
COLLECT_SECONDS = float(os.environ.get("MV_EXACT_COLLECT_SECONDS", "45"))
ET = ZoneInfo("America/New_York")

# dxFeed QD field names. FEED_CONFIG may negotiate a subset/order; the
# collector re-maps columns by name from the negotiated list when present.
EVENT_FIELDS = {
    "Quote": ["eventType", "eventSymbol", "bidTime", "bidPrice", "bidSize",
              "askTime", "askPrice", "askSize"],
    "Trade": ["eventType", "eventSymbol", "time", "price", "size", "dayVolume"],
    "Summary": ["eventType", "eventSymbol", "openInterest", "dayOpenPrice",
                "dayHighPrice", "dayLowPrice", "prevDayClosePrice"],
    "Candle": ["eventType", "eventSymbol", "eventTime", "eventFlags", "index",
               "time", "sequence", "count", "open", "high", "low", "close",
               "volume", "vwap", "bidVolume", "askVolume", "openInterest"],
}
SNAPSHOT_END, SNAPSHOT_SNIP = 8, 16
QUOTE_STALE_MS = 5000      # older prevailing quote -> tick-rule fallback
TAPE_MAX_TRADES = 200000   # hard bound; overflow flag set, never silent
TAPE_MAX_LEVELS = 40       # volume-by-price levels kept (by total volume)


class SanitizedError(Exception):
    pass


def _sanitize(text, limit=300):
    return " ".join(str(text).split())[:limit]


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
                detail = _sanitize("%s %s" % (err.get("code") or "",
                                              err.get("message") or ""))
            if not detail:
                detail = _sanitize(parsed.get("error_description") or "")
        except Exception:
            detail = ""
        raise SanitizedError("%s %s -> HTTP %s%s" % (
            method, path, exc.code, (": " + detail) if detail else ""))
    except urllib.error.URLError as exc:
        raise SanitizedError("%s %s -> network error: %s" % (
            method, path, _sanitize(exc.reason)))
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        raise SanitizedError("%s %s -> non-JSON response" % (method, path))


def mint_access_token():
    missing = [n for n in ("TASTYTRADE_CLIENT_ID", "TASTYTRADE_CLIENT_SECRET",
                           "TASTYTRADE_REFRESH_TOKEN") if not os.environ.get(n)]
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
    return token


def resolve_contracts(access_token):
    resp = rest("GET", "/instruments/futures", access_token, params=[
        ("only-active-futures", "true"),
        ("product-code[]", "ES"), ("product-code[]", "NQ")])
    items = (resp.get("data") or {}).get("items") or []
    chosen = {}
    for product in PRODUCTS:
        rows = [r for r in items if r.get("product-code") == product]
        if not rows:
            raise SanitizedError("no active futures returned for %s" % product)
        active = [r for r in rows if r.get("active-month") is True]
        pool = active or rows
        pick = sorted(pool, key=lambda r: r.get("expiration-date") or "9999")[0]
        if not pick.get("streamer-symbol"):
            raise SanitizedError("%s contract has no streamer-symbol" % product)
        chosen[product] = pick
    return chosen


def quote_token(access_token):
    resp = rest("GET", "/api-quote-tokens", access_token)
    data = resp.get("data") or {}
    if not data.get("token") or not data.get("dxlink-url"):
        raise SanitizedError("GET /api-quote-tokens -> missing token or dxlink-url")
    return data["token"], data["dxlink-url"], data.get("level")


def session_from_ms(now=None):
    """Candle history start: prior trading day 9:25 AM ET, so one backfill
    covers prior RTH + overnight Globex + today. Coverage is measured in
    overnight_block; missing history is labeled, never faked."""
    now_ms = int((now or datetime.now(timezone.utc)).timestamp() * 1000)
    return session_windows(now_ms)["premarketStartMs"]  # snapshot budget on today; prior-day request snipped to ~80 sparse bars


class TapeAggregator:
    """Aggregate every Trade event for one symbol during the collect
    window. Side classification: quote rule vs prevailing bid/ask at
    receipt (price >= ask -> buy, price <= bid -> sell, strictly inside
    the spread -> unknown/midpoint). Missing or stale (>5s) quote falls
    back to the tick rule vs the prior trade (equal tick carries the
    prior classified side). Method coverage is tracked so the dashboard
    can label how much volume was quote-rule vs tick-rule vs unknown."""

    def __init__(self):
        self.bid = self.ask = None
        self.quote_at_ms = None
        self.prev_price = None
        self.prev_side = None
        self.trades = []          # (timeMs, price, size, side, method)
        self.overflow = False

    def on_quote(self, bid, ask, received_ms):
        if bid is not None and ask is not None and ask >= bid > 0:
            self.bid, self.ask, self.quote_at_ms = bid, ask, received_ms

    def on_trade(self, price, size, trade_ms, received_ms):
        if price is None or size is None or size <= 0 or price <= 0:
            return
        side, method = None, "unknown"
        quote_fresh = (self.bid is not None and self.quote_at_ms is not None
                       and received_ms - self.quote_at_ms <= QUOTE_STALE_MS)
        if quote_fresh:
            if price >= self.ask:
                side, method = "buy", "quote"
            elif price <= self.bid:
                side, method = "sell", "quote"
            else:
                side, method = "unknown", "midpoint"
        elif self.prev_price is not None:
            if price > self.prev_price:
                side, method = "buy", "tick"
            elif price < self.prev_price:
                side, method = "sell", "tick"
            elif self.prev_side in ("buy", "sell"):
                side, method = self.prev_side, "tick"
        if len(self.trades) < TAPE_MAX_TRADES:
            self.trades.append((trade_ms or received_ms, price, size,
                                side or "unknown", method))
        else:
            self.overflow = True
        self.prev_price = price
        if side in ("buy", "sell"):
            self.prev_side = side

    def summarize(self, window_start_ms, window_end_ms,
                  baseline_minute_volume=None):
        tr = self.trades
        def agg(rows):
            buy = sum(r[2] for r in rows if r[3] == "buy")
            sell = sum(r[2] for r in rows if r[3] == "sell")
            unk = sum(r[2] for r in rows if r[3] == "unknown")
            total = buy + sell + unk
            classified = buy + sell
            return {
                "tradeCount": len(rows), "totalVolume": total,
                "buyVolume": buy, "sellVolume": sell, "unknownVolume": unk,
                "buyCount": sum(1 for r in rows if r[3] == "buy"),
                "sellCount": sum(1 for r in rows if r[3] == "sell"),
                "unknownCount": sum(1 for r in rows if r[3] == "unknown"),
                "delta": buy - sell,
                "deltaPct": (round(100.0 * (buy - sell) / classified, 1)
                             if classified else None),
                "classifiedPct": (round(100.0 * classified / total, 1)
                                  if total else None),
            }
        out = agg(tr)
        span_ms = max(0, (window_end_ms or 0) - (window_start_ms or 0))
        mid_ms = (window_start_ms or 0) + span_ms // 2
        third = span_ms // 3
        out.update({
            "windowStartMs": window_start_ms, "windowEndMs": window_end_ms,
            "windowSeconds": round(span_ms / 1000.0, 1),
            "overflow": self.overflow,
            "methodVolume": {
                m: sum(r[2] for r in tr if r[4] == m)
                for m in ("quote", "tick", "midpoint", "unknown")},
            "priceStart": tr[0][1] if tr else None,
            "priceEnd": tr[-1][1] if tr else None,
            "priceHigh": max((r[1] for r in tr), default=None),
            "priceLow": min((r[1] for r in tr), default=None),
            "priceChangePts": (round(tr[-1][1] - tr[0][1], 2)
                               if tr else None),
            "firstHalf": agg([r for r in tr if r[0] < mid_ms]),
            "secondHalf": agg([r for r in tr if r[0] >= mid_ms]),
            "subWindows": [
                agg([r for r in tr
                     if (window_start_ms or 0) + i * third <= r[0]
                     < (window_start_ms or 0) + (i + 1) * third
                     or (i == 2 and r[0] >= (window_start_ms or 0) + 2 * third)])
                for i in range(3)],
            "largestPrints": [
                {"timeMs": r[0], "price": r[1], "size": r[2],
                 "side": r[3], "method": r[4]}
                for r in sorted(tr, key=lambda r: -r[2])[:5]],
            "baselineMinuteVolume": baseline_minute_volume,
            "volumePerMinute": (round(out["totalVolume"] * 60000.0 / span_ms, 1)
                                if span_ms else None),
            "relVolumeRate": (round(out["totalVolume"] * 60000.0 / span_ms
                                    / baseline_minute_volume, 2)
                              if span_ms and baseline_minute_volume else None),
        })
        levels = {}
        for _, price, size, side, _m in tr:
            lv = levels.setdefault(price, {"price": price, "buy": 0,
                                           "sell": 0, "unknown": 0,
                                           "total": 0})
            lv[side] += size
            lv["total"] += size
        out["volumeByPrice"] = sorted(
            levels.values(), key=lambda x: -x["total"])[:TAPE_MAX_LEVELS]
        out["priceLevelsTraded"] = len(levels)
        # Absorption inputs: heavy classified flow, strong delta share,
        # little favorable price progress. Thresholds uncalibrated.
        progress = out["priceChangePts"]
        delta = out["delta"]
        favorable = (progress if delta > 0 else -progress) \
            if progress is not None else None
        out["absorption"] = {
            "favorableProgressPts": favorable,
            "progressPer1000Contracts": (
                round(favorable * 1000.0 / out["totalVolume"], 3)
                if favorable is not None and out["totalVolume"] else None),
            "candidate": bool(
                out["relVolumeRate"] is not None
                and out["relVolumeRate"] >= 1.5
                and out["deltaPct"] is not None
                and abs(out["deltaPct"]) >= 35
                and favorable is not None and favorable <= 0.5),
            "note": ("uncalibrated: >=1.5x baseline volume rate, "
                     "|deltaPct|>=35, <=0.5pt favorable progress; "
                     "top-of-book+trades only, not depth"),
        }
        fh, sh = out["firstHalf"], out["secondHalf"]
        out["deltaFlip"] = {
            "candidate": bool(
                fh["deltaPct"] is not None and sh["deltaPct"] is not None
                and fh["delta"] * sh["delta"] < 0
                and abs(fh["deltaPct"]) >= 20 and abs(sh["deltaPct"]) >= 20),
            "fromDeltaPct": fh["deltaPct"], "toDeltaPct": sh["deltaPct"],
            "note": "first-half vs second-half classified delta; uncalibrated",
        }
        quote_vol = out["methodVolume"]["quote"]
        out["quoteRulePct"] = (round(100.0 * quote_vol / out["totalVolume"], 1)
                               if out["totalVolume"] else None)
        out["classification"] = (
            "quote-rule vs prevailing bid/ask (inferred aggressor, not an "
            "exchange flag); tick-rule fallback on missing/stale quote; "
            "inside-spread prints unknown")
        return out


def parse_feed_data(frame, fields_map, counts, latest, candles, snapshot_done,
                    tapes=None):
    """COMPACT rows (nested or flat) mapped by negotiated field names."""
    data = frame.get("data") or []
    if not data:
        return
    label = data[0]
    fields = fields_map.get(label)
    if not fields:
        return
    rest_items = data[1:]
    if rest_items and all(isinstance(r, list) for r in rest_items):
        rows = rest_items
    else:
        stride = len(fields)
        rows = [rest_items[i:i + stride]
                for i in range(0, len(rest_items) - stride + 1, stride)]
    received_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    for row in rows:
        event = dict(zip(fields, row))
        symbol = event.get("eventSymbol")
        if not symbol:
            continue
        counts[(label, symbol)] = counts.get((label, symbol), 0) + 1
        event["_receivedAtMs"] = received_ms
        if label == "Candle":
            candles.setdefault(symbol, {})[event.get("time")] = event
            flags = event.get("eventFlags") or 0
            try:
                flags = int(flags)
            except (TypeError, ValueError):
                flags = 0
            if flags & (SNAPSHOT_END | SNAPSHOT_SNIP):
                snapshot_done.add(symbol)
        else:
            latest[(label, symbol)] = event
            if tapes is not None:
                tape = tapes.setdefault(symbol, TapeAggregator())
                if label == "Quote":
                    tape.on_quote(_num(event.get("bidPrice")),
                                  _num(event.get("askPrice")), received_ms)
                elif label == "Trade":
                    tms = _num(event.get("time"))
                    tape.on_trade(_num(event.get("price")),
                                  _num(event.get("size")),
                                  int(tms) if tms else None, received_ms)


async def collect(url, token, contracts, from_ms):
    try:
        import websockets
    except ImportError:
        raise SanitizedError("websockets package not installed")
    counts, latest, candles, snapshot_done = {}, {}, {}, set()
    tapes = {}
    window = {"startMs": None, "endMs": None}
    fields_map = {k: list(v) for k, v in EVENT_FIELDS.items()}
    candle_symbols = {p: contracts[p]["streamer-symbol"] + "{=m,tho=false,a=m}"
                      for p in PRODUCTS}
    channel = 3
    async with websockets.connect(url, ping_interval=None,
                                  max_size=2 ** 22) as ws:
        async def send(frame):
            await ws.send(json.dumps(frame))

        await send({"type": "SETUP", "channel": 0,
                    "version": "0.1-DXF-JS/0.3.0",
                    "keepaliveTimeout": 60, "acceptKeepaliveTimeout": 60})
        authorized = False
        deadline = None
        while True:
            if deadline is not None:
                remaining = deadline - asyncio.get_event_loop().time()
                # No early exit: the tape aggregate needs the full collect
                # window (a 3s sample would make delta/absorption noise).
                if remaining <= 0:
                    break
                timeout = max(0.1, min(remaining, 5))
            else:
                timeout = 15
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
            except asyncio.TimeoutError:
                if deadline is not None:
                    if asyncio.get_event_loop().time() >= deadline:
                        break
                    continue
                raise SanitizedError("DXLink handshake timed out "
                                     "(authorized=%s)" % authorized)
            frame = json.loads(raw)
            ftype = frame.get("type")
            if ftype == "AUTH_STATE" and frame.get("state") == "UNAUTHORIZED" \
                    and not authorized:
                await send({"type": "AUTH", "channel": 0, "token": token})
            elif ftype == "AUTH_STATE" and frame.get("state") == "AUTHORIZED":
                authorized = True
                await send({"type": "CHANNEL_REQUEST", "channel": channel,
                            "service": "FEED",
                            "parameters": {"contract": "AUTO"}})
            elif ftype == "CHANNEL_OPENED" and frame.get("channel") == channel:
                await send({"type": "FEED_SETUP", "channel": channel,
                            "acceptAggregationPeriod": 0.1,
                            "acceptDataFormat": "COMPACT",
                            "acceptEventFields": EVENT_FIELDS})
            elif ftype == "FEED_CONFIG" and frame.get("channel") == channel:
                negotiated = frame.get("eventFields") or {}
                for label, fields in negotiated.items():
                    if isinstance(fields, list) and fields:
                        fields_map[label] = fields
                add = []
                for p in PRODUCTS:
                    sym = contracts[p]["streamer-symbol"]
                    for etype in ("Quote", "Trade", "Summary"):
                        add.append({"type": etype, "symbol": sym})
                    add.append({"type": "Candle",
                                "symbol": candle_symbols[p],
                                "fromTime": from_ms // 1000})  # DXLink fromTime = epoch SECONDS
                await send({"type": "FEED_SUBSCRIPTION", "channel": channel,
                            "reset": True, "add": add})
                deadline = asyncio.get_event_loop().time() + COLLECT_SECONDS
                window["startMs"] = int(datetime.now(timezone.utc)
                                        .timestamp() * 1000)
            elif ftype == "FEED_DATA":
                parse_feed_data(frame, fields_map, counts, latest, candles,
                                snapshot_done, tapes)
            elif ftype == "ERROR":
                raise SanitizedError("DXLink ERROR: " + _sanitize(
                    "%s %s" % (frame.get("error"), frame.get("message"))))
    window["endMs"] = int(datetime.now(timezone.utc).timestamp() * 1000)
    return counts, latest, candles, snapshot_done, candle_symbols, tapes, window


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and abs(f) != float("inf") else None


def volume_profile(bars, symbol, last=None):
    """Session volume profile from exact 1m OHLCV candles.

    APPROXIMATION: only OHLCV is available per candle, so each candle's
    volume is spread uniformly (overlap-weighted) across the price
    buckets its [low, high] range touches. This is NOT a trade-at-price
    profile; POC/value area are estimates whose error shrinks as candle
    ranges narrow. Labeled as such in output."""
    bucket = PROFILE_BUCKET[symbol]
    vols = {}
    total = 0.0
    for b in bars:
        _t, _o, h, l, _c, v = b[0], b[1], b[2], b[3], b[4], b[5] or 0
        if v <= 0 or h < l:
            continue
        lo_i = int(math.floor(l / bucket))
        hi_i = int(math.floor(h / bucket))
        span = max(h - l, 1e-9)
        for i in range(lo_i, hi_i + 1):
            overlap = min(h, (i + 1) * bucket) - max(l, i * bucket)
            if overlap <= 0 and hi_i > lo_i:
                continue
            share = v if hi_i == lo_i else v * max(overlap, 0) / span
            vols[i] = vols.get(i, 0.0) + share
        total += v
    if not vols or total <= 0:
        return None
    idx = sorted(vols)
    poc_i = max(idx, key=lambda i: vols[i])
    # 70% value area: expand from POC toward the larger neighbor.
    lo = hi = poc_i
    acc = vols[poc_i]
    while acc < 0.70 * total and (lo > idx[0] or hi < idx[-1]):
        below = vols.get(lo - 1, 0.0) if lo > idx[0] else -1
        above = vols.get(hi + 1, 0.0) if hi < idx[-1] else -1
        if above >= below:
            hi += 1; acc += vols.get(hi, 0.0)
        else:
            lo -= 1; acc += vols.get(lo, 0.0)
    poc_vol = vols[poc_i]
    def node(i):
        return {"price": round((i + 0.5) * bucket, 2),
                "low": round(i * bucket, 2), "high": round((i + 1) * bucket, 2),
                "volume": round(vols[i]), "pctOfPoc": round(100 * vols[i] / poc_vol)}
    # HVN: local maxima >=60% of POC (POC itself excluded); LVN: local
    # minima <=30% of POC strictly inside the traded range.
    hvn, lvn = [], []
    for i in idx:
        left, right = vols.get(i - 1, 0.0), vols.get(i + 1, 0.0)
        if i != poc_i and vols[i] >= 0.6 * poc_vol and vols[i] >= left and vols[i] >= right:
            hvn.append(node(i))
        if idx[0] < i < idx[-1] and vols[i] <= 0.3 * poc_vol \
                and vols[i] <= left and vols[i] <= right:
            lvn.append(node(i))
    hvn = sorted(hvn, key=lambda x: -x["volume"])[:5]
    lvn = sorted(lvn, key=lambda x: x["volume"])[:5]
    def nearest(nodes):
        if last is None or not nodes:
            return {"above": None, "below": None}
        above = [n for n in nodes if n["price"] > last]
        below = [n for n in nodes if n["price"] < last]
        return {"above": min(above, key=lambda n: n["price"]) if above else None,
                "below": max(below, key=lambda n: n["price"]) if below else None}
    dec = 1 if symbol == "ES" else 0
    return {
        "bucketPts": bucket, "totalVolume": round(total),
        "poc": round((poc_i + 0.5) * bucket, dec),
        "pocVolume": round(poc_vol),
        "valueAreaHigh": round((hi + 1) * bucket, dec),
        "valueAreaLow": round(lo * bucket, dec),
        "valueAreaPct": round(100 * acc / total, 1),
        "sessionHigh": round(max(b[2] for b in bars), dec),
        "sessionLow": round(min(b[3] for b in bars), dec),
        "candleCount": len(bars),
        "sessionStartMs": bars[0][0] if bars else None,
        "highVolumeNodes": hvn, "lowVolumeNodes": lvn,
        "nearestHvn": nearest(hvn), "nearestLvn": nearest(lvn),
        "method": ("OHLCV approximation: each exact 1m candle's volume "
                   "spread uniformly across buckets in its range; NOT "
                   "trade-at-price"),
        "source": "exact-cme-candles",
    }


def _ema_last(vals, n):
    if not vals:
        return None
    k = 2 / (n + 1); e = vals[0]
    for v in vals[1:]:
        e = v * k + e * (1 - k)
    return e


def shadow_signal(symbol, bars, px, vwap, orb, now_ms):
    """Shadow exact main-signal mirror (display/archive only, ungraded).

    Mirrors core regime weights/thresholds (5m stack 30, 1m stack 20,
    structure 25, VWAP side 15, efficiency<0.12 damp; TREND >=45,
    CHOP <=20) and core signal/grade branches, with trigger = FVG/BOS/
    sweep/ORB-confirmed simplified to BOS/sweep/streak and location =
    within loc pts of VWAP/ORB edge/session extreme/round. Environment
    gates are NOT applied (pre-environment shadow). Never feeds the
    live signal, grade, sizing, or alerts."""
    P = {"ES": {"loc": 15, "stopPad": 3, "target": 10, "bounce": 10, "round": 25},
         "NQ": {"loc": 40, "stopPad": 8, "target": 25, "bounce": 25, "round": 100}}[symbol]
    closed = [b for b in bars if b[0] + 60000 <= now_ms + 5000]
    if px is None or len(closed) < 30:
        return {"state": "UNAVAILABLE", "signal": None, "grade": None,
                "regime": None, "regimeScore": None,
                "reason": "insufficient exact candles (%d closed)" % len(closed),
                "source": "exact-cme-shadow", "ungraded": True}
    closes = [b[4] for b in closed]
    c5 = {}
    for b in closed:
        k = b[0] - b[0] % 300000
        a = c5.setdefault(k, [k, b[1], b[2], b[3], b[4], 0])
        a[2] = max(a[2], b[2]); a[3] = min(a[3], b[3]); a[4] = b[4]
        a[5] += b[5] or 0
    bars5 = [c5[k] for k in sorted(c5)]
    closes5 = [b[4] for b in bars5]
    def stack(vals):
        if any(v is None for v in vals):
            return "insufficient data"
        a, b_, c = vals
        if px > a > b_ > c: return "bullish stack"
        if px < a < b_ < c: return "bearish stack"
        if a > b_ > c: return "EMAs bullish, price pulled back"
        if a < b_ < c: return "EMAs bearish, price bouncing"
        return "EMAs tangled"
    s1 = stack([_ema_last(closes, n) for n in (9, 21, 50)]) \
        if len(closes) >= 50 else "insufficient data"
    s5 = stack([_ema_last(closes5, n) for n in (9, 21, 50)]) \
        if len(closes5) >= 20 else "insufficient data"
    def dir_of(s):
        return 1 if s.startswith("bullish") else -1 if s.startswith("bearish") \
            else 0.5 if "EMAs bullish" in s else -0.5 if "EMAs bearish" in s else 0
    swings_h, swings_l = [], []
    for i in range(2, len(bars5) - 2):
        c = bars5[i]
        if c[2] > bars5[i-1][2] and c[2] > bars5[i-2][2] and c[2] >= bars5[i+1][2] and c[2] >= bars5[i+2][2]:
            swings_h.append(c[2])
        if c[3] < bars5[i-1][3] and c[3] < bars5[i-2][3] and c[3] <= bars5[i+1][3] and c[3] <= bars5[i+2][3]:
            swings_l.append(c[3])
    struct = 0
    if len(swings_h) >= 2 and len(swings_l) >= 2:
        if swings_h[-1] > swings_h[-2] and swings_l[-1] > swings_l[-2]: struct = 1
        elif swings_h[-1] < swings_h[-2] and swings_l[-1] < swings_l[-2]: struct = -1
    win = closed[-60:]; eff = None
    if len(win) >= 20:
        path = sum(abs(win[i][4] - win[i-1][4]) for i in range(1, len(win)))
        eff = abs(win[-1][4] - win[0][4]) / path if path else None
    score = dir_of(s5) * 30 + dir_of(s1) * 20 + struct * 25
    if vwap is not None:
        score += (1 if px > vwap else -1) * 15
    if eff is not None and eff < 0.12:
        score *= 0.45
    score = max(-100, min(100, round(score)))
    regime = ("TREND UP" if score >= 45 else "TREND DOWN" if score <= -45
              else "CHOP" if abs(score) <= 20 else "TRANSITION")
    # Trigger: BOS / sweep on last closed candle (core rules), else
    # 3-candle streak in regime direction.
    trig, trig_name = 0, "no structure trigger yet"
    lc = closed[-1]
    if len(closed) > 21:
        prior = closed[-21:-1]
        ph = max(b[2] for b in prior); pl = min(b[3] for b in prior)
        body_pct = abs(lc[4] - lc[1]) / (lc[2] - lc[3]) if lc[2] > lc[3] else 0
        if lc[4] > ph and body_pct >= 0.6:
            trig, trig_name = 1, "bullish BOS"
        elif lc[4] < pl and body_pct >= 0.6:
            trig, trig_name = -1, "bearish BOS"
    if trig == 0:
        for i in range(max(30, len(closed) - 5), len(closed)):
            c = closed[i]
            if i < 30:
                continue
            prior = closed[i-30:i]
            ph = max(b[2] for b in prior); pl = min(b[3] for b in prior)
            if c[2] > ph and c[4] < ph:
                trig, trig_name = -1, "liquidity sweep above"
            elif c[3] < pl and c[4] > pl:
                trig, trig_name = 1, "liquidity sweep below"
    levels = [v for v in (vwap, (orb or {}).get("high"), (orb or {}).get("low"),
                          max(b[2] for b in bars), min(b[3] for b in bars))
              if v is not None]
    rnd = P["round"]
    levels += [math.ceil(px / rnd) * rnd, math.floor(px / rnd) * rnd]
    nearest = min(levels, key=lambda v: abs(v - px)) if levels else None
    location_ok = nearest is not None and abs(nearest - px) <= P["loc"]
    strong = regime in ("TREND UP", "TREND DOWN")
    tdir = 1 if regime == "TREND UP" else -1 if regime == "TREND DOWN" else 0
    et = datetime.fromtimestamp(now_ms / 1000, tz=ET)
    rth = 570 <= et.hour * 60 + et.minute < 960
    signal, grade = "WAIT", None
    if strong and trig and trig != tdir and location_ok:
        signal = "NO TRADE"
    elif strong and trig == tdir and location_ok:
        signal = "LONG SCALP OK" if tdir > 0 else "SHORT SCALP OK"
        grade = "A" if rth else "B"
    elif strong:
        signal = "TREND LONG" if tdir > 0 else "TREND SHORT"
        grade = "A" if abs(score) >= 65 else "B"
    elif location_ok and trig and not (regime == "TRANSITION"
                                      and abs(score) >= 35
                                      and trig != (1 if score > 0 else -1)):
        signal = "LONG SCALP OK" if trig > 0 else "SHORT SCALP OK"
        grade = "C"
    elif not location_ok and not trig:
        signal = "NO TRADE"
    direction = 1 if "LONG" in signal else -1 if "SHORT" in signal else 0
    dec = 1 if symbol == "ES" else 0
    target = round(px + direction * (P["target"] if strong else P["bounce"]), dec) \
        if direction else None
    inv = round(nearest - direction * P["stopPad"], dec) \
        if direction and nearest is not None else None
    return {"state": "OK", "signal": signal, "grade": grade,
            "regime": regime, "regimeScore": score, "direction": direction,
            "trigger": trig_name, "triggerDir": trig,
            "locationOk": location_ok, "nearestLevel": nearest,
            "price": px, "target": target, "invalidation": inv,
            "stack1m": s1, "stack5m": s5, "efficiency": eff,
            "asOfMs": now_ms, "source": "exact-cme-shadow",
            "ungraded": True,
            "note": ("shadow mirror of core thresholds on exact candles; "
                     "pre-environment; display/archive only, never votes")}


def _load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def _write_json_atomic(path, obj):
    tmp = path + ".tmp-%d" % os.getpid()
    with open(tmp, "w") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


def session_date_et(now_ms):
    return datetime.fromtimestamp(now_ms / 1000, tz=ET).strftime("%Y-%m-%d")


def update_cumulative_delta(snapshot, state):
    """Accumulate sampled exact tape into durable session state.

    Dedupe: a window overlapping an already-counted window for the same
    symbol/date/contract is skipped whole (never double-counted).
    Reset: new ET session date or contract roll starts fresh. Gaps
    between sampled windows are NOT filled; coverage is reported."""
    now_ms = snapshot["asOfMs"]
    date = session_date_et(now_ms)
    if not isinstance(state, dict) or state.get("dateET") != date:
        state = {"version": 1, "dateET": date, "symbols": {}}
    rth_start = datetime.fromtimestamp(now_ms / 1000, tz=ET).replace(
        hour=9, minute=30, second=0, microsecond=0)
    elapsed_rth_s = max(0.0, now_ms / 1000 - rth_start.timestamp())
    for sym in PRODUCTS:
        inst = snapshot["instruments"][sym]
        tape = inst.get("tape") or {}
        contract = inst.get("contract")
        cur = state["symbols"].get(sym)
        if not cur or cur.get("contract") != contract:
            cur = {"contract": contract, "windows": [], "buyVolume": 0,
                   "sellVolume": 0, "unknownVolume": 0, "tradeCount": 0,
                   "sampledSeconds": 0.0, "methodVolume": {},
                   "firstWindowStartMs": None, "lastWindowEndMs": None}
            state["symbols"][sym] = cur
        ws, we = tape.get("windowStartMs"), tape.get("windowEndMs")
        deduped = False
        if ws and we and tape.get("tradeCount") is not None:
            overlap = any(ws < e - 1000 and we > s + 1000
                          for s, e in cur["windows"])
            if overlap:
                deduped = True
            else:
                cur["windows"] = (cur["windows"] + [[ws, we]])[-2000:]
                cur["buyVolume"] += tape.get("buyVolume") or 0
                cur["sellVolume"] += tape.get("sellVolume") or 0
                cur["unknownVolume"] += tape.get("unknownVolume") or 0
                cur["tradeCount"] += tape.get("tradeCount") or 0
                cur["sampledSeconds"] += tape.get("windowSeconds") or 0
                for m, v in (tape.get("methodVolume") or {}).items():
                    cur["methodVolume"][m] = cur["methodVolume"].get(m, 0) + v
                if cur["firstWindowStartMs"] is None:
                    cur["firstWindowStartMs"] = ws
                cur["lastWindowEndMs"] = we
        buy, sell, unk = cur["buyVolume"], cur["sellVolume"], cur["unknownVolume"]
        classified, total = buy + sell, buy + sell + unk
        inst["cumDelta"] = {
            "delta": buy - sell, "buyVolume": buy, "sellVolume": sell,
            "unknownVolume": unk, "totalVolume": total,
            "tradeCount": cur["tradeCount"],
            "deltaPct": round(100.0 * (buy - sell) / classified, 1) if classified else None,
            "classifiedPct": round(100.0 * classified / total, 1) if total else None,
            "quoteRulePct": (round(100.0 * cur["methodVolume"].get("quote", 0) / total, 1)
                             if total else None),
            "sampledSeconds": round(cur["sampledSeconds"]),
            "windowCount": len(cur["windows"]),
            "coveragePctOfRth": (round(min(100.0, 100.0 * cur["sampledSeconds"]
                                           / elapsed_rth_s), 1)
                                 if elapsed_rth_s > 60 else None),
            "firstWindowStartMs": cur["firstWindowStartMs"],
            "lastWindowEndMs": cur["lastWindowEndMs"],
            "dateET": date, "contract": contract, "deduped": deduped,
            "sampled": True,
            "note": ("SAMPLED cumulative delta: only collector windows "
                     "counted, gaps excluded; quote-rule inferred "
                     "aggressor; display-only"),
            "source": "exact-cme-tape-sampled",
        }
    state["updatedAtMs"] = now_ms
    return state


def update_shadow_log(snapshot, log):
    """Append shadow state-change episodes (report-card-ready)."""
    if not isinstance(log, dict) or not isinstance(log.get("episodes"), list):
        log = {"version": 1, "episodes": []}
    date = session_date_et(snapshot["asOfMs"])
    for sym in PRODUCTS:
        inst = snapshot["instruments"][sym]
        sh = inst.get("shadow") or {}
        if sh.get("state") != "OK":
            continue
        key = "|".join(str(sh.get(k)) for k in ("signal", "grade", "regime"))
        prev = [e for e in reversed(log["episodes"])
                if e.get("symbol") == sym and e.get("dateET") == date]
        if prev and prev[0].get("key") == key:
            continue
        if any(e.get("symbol") == sym and e.get("atMs") == snapshot["asOfMs"]
               for e in log["episodes"][-10:]):
            continue
        log["episodes"].append({
            "dateET": date, "symbol": sym, "contract": inst.get("contract"),
            "atMs": snapshot["asOfMs"], "key": key,
            "signal": sh.get("signal"), "grade": sh.get("grade"),
            "regime": sh.get("regime"), "regimeScore": sh.get("regimeScore"),
            "direction": sh.get("direction"), "price": sh.get("price"),
            "target": sh.get("target"), "invalidation": sh.get("invalidation"),
            "trigger": sh.get("trigger"),
            "proxySignal": None, "source": "exact-cme-shadow",
            "ungraded": True})
    log["episodes"] = log["episodes"][-5000:]
    log["updatedAtMs"] = snapshot["asOfMs"]
    return log


# ---------------------------------------------------------------------------
# Approaching-area warnings (trap / accumulation / sweep), display-only.
#
# Context classification, NOT prediction: price near a key exact-CME area
# is labeled with what the tape/candles are doing there. Uncalibrated
# priors; no vote/grade/gate/sizing/alert-signal change. Episodes are
# archived (exact_area_warning_log.json) for forward grading; re-warning
# the same area+class inside the cooldown does not create a new episode.
# ---------------------------------------------------------------------------
AREA_WARN_LOG = os.environ.get("MV_EXACT_AREA_WARN_LOG") or os.path.join(
    _HERE, "exact_area_warning_log.json")
AREA_WARN_COOLDOWN_MS = 20 * 60000
AREA_WARN_EXPIRY_MS = 15 * 60000
# Approach distance: ATR-aware, ES/NQ scaled, env-tunable multiplier.
AREA_WARN_CFG = {
    "ES": {"floor": 4.0, "cap": 15.0, "round": 25.0, "sweepMin": 1.0},
    "NQ": {"floor": 12.0, "cap": 45.0, "round": 100.0, "sweepMin": 3.0},
}


def _atr(bars, n=14):
    """Mean true range of last n closed 1m bars (pts)."""
    closed = bars[-n - 1:]
    trs = []
    for i in range(1, len(closed)):
        c, p = closed[i], closed[i - 1]
        trs.append(max(c[2] - c[3], abs(c[2] - p[4]), abs(c[3] - p[4])))
    return sum(trs) / len(trs) if trs else None


def _exact_zones(bars, px, atr):
    """Python mirror of engine_extras recomputeZones (base+departure,
    5m + 1m scans, same thresholds) so zone edges can feed warnings and
    the episode archive. Returns live (unbroken) zones nearest-first."""
    if not bars or not atr:
        return []
    buckets = {}
    for c in bars:
        k = c[0] - c[0] % 300000
        b = buckets.setdefault(k, [k, c[1], c[2], c[3], c[4]])
        b[2] = max(b[2], c[2]); b[3] = min(b[3], c[3]); b[4] = c[4]
    c5 = [buckets[k] for k in sorted(buckets)]
    found = []

    def scan(lst, base_len, dep_len, max_base_atr, step_ms, tf, range_sub):
        for ix in range(0, len(lst) - range_sub):
            base = lst[ix:ix + base_len]
            hi = max(c[2] for c in base); lo = min(c[3] for c in base)
            if hi - lo > max_base_atr * atr or hi - lo <= 0:
                continue
            dep = lst[ix + base_len:ix + base_len + dep_len]
            if not dep:
                continue
            up = max(c[4] for c in dep) - hi
            dn = lo - min(c[4] for c in dep)
            if up >= 0.6 * atr and up > dn:
                kind, strength = "demand", up / atr
            elif dn >= 0.6 * atr:
                kind, strength = "supply", dn / atr
            else:
                continue
            created = dep[-1][0] + step_ms
            after = [c for c in bars if c[0] >= created]
            broken = any(c[4] < lo if kind == "demand" else c[4] > hi
                         for c in after)
            episodes, inside = 0, False
            for c in after:
                now_in = c[3] <= hi and c[2] >= lo
                if now_in and not inside:
                    episodes += 1
                inside = now_in
            found.append({"kind": kind, "low": lo, "high": hi,
                          "mid": (lo + hi) / 2, "createdAt": created,
                          "strengthAtr": round(strength, 2),
                          "tests": episodes, "broken": broken,
                          "timeframe": tf})

    scan(c5, 3, 2, 1.3, 300000, "5m", 4)
    scan(bars, 5, 3, 0.7, 60000, "1m", 8)
    found.sort(key=lambda z: (-z["strengthAtr"], -z["createdAt"]))
    kept = []
    for z in found:
        if not any(z["kind"] == k["kind"] and z["low"] <= k["high"]
                   and z["high"] >= k["low"] for k in kept):
            kept.append(z)
    live = [z for z in kept if not z["broken"]]
    for z in live:
        z["distPts"] = (z["low"] - px if px < z["low"]
                        else z["high"] - px if px > z["high"] else 0.0)
        z["inZone"] = z["low"] <= px <= z["high"]
    return sorted(live, key=lambda z: abs(z["distPts"]))[:6]


def area_warnings(symbol, bars, px, vwap, orb, profile, tape, cum_delta,
                  day_high, day_low, prev_close, now_ms, extra_areas=None):
    """Classify exact-CME areas price is approaching/testing.

    bars: exact 1m [t,o,h,l,c,v,...] RTH bars. Returns warning dicts
    (display-only, uncalibrated). Empty when inputs are insufficient —
    never estimated from proxy."""
    cfg = AREA_WARN_CFG[symbol]
    dec = 1 if symbol == "ES" else 0
    closed = [b for b in bars if b[0] + 60000 <= now_ms + 5000]
    if px is None or len(closed) < 20:
        return []
    atr1 = _atr(closed) or (2.0 if symbol == "ES" else 6.0)
    atr5 = atr1 * 2.2  # rough 5m scale for approach distance
    try:
        mult = float(os.environ.get("MV_AREA_WARN_ATR_MULT", "1.0"))
    except ValueError:
        mult = 1.0
    approach = max(cfg["floor"], min(cfg["cap"], 0.9 * atr5 * mult))
    # VWAP sigma bands from exact bars (volume-weighted, typical price).
    sigma = None
    if vwap is not None:
        tv = sum(b[5] or 0 for b in closed)
        if tv > 0:
            var = sum((b[5] or 0) * (((b[2] + b[3] + b[4]) / 3) - vwap) ** 2
                      for b in closed) / tv
            sigma = math.sqrt(var) if var > 0 else None
    areas = []

    def add(kind, label, level, low=None, high=None, sweepable=False,
            trap_prone=False):
        if level is None or not math.isfinite(level):
            return
        areas.append({"kind": kind, "label": label, "level": float(level),
                      "low": float(low if low is not None else level),
                      "high": float(high if high is not None else level),
                      "sweepable": sweepable, "trapProne": trap_prone})

    if profile:
        add("poc", "POC (volume shelf)", profile.get("poc"), sweepable=True, trap_prone=True)
        add("vah", "Value-area high (volume shelf)",
            profile.get("valueAreaHigh"), sweepable=True, trap_prone=True)
        add("val", "Value-area low (volume shelf)",
            profile.get("valueAreaLow"), sweepable=True, trap_prone=True)
        for n in profile.get("highVolumeNodes") or []:
            add("hvn", "HVN (volume shelf)", n.get("price"), n.get("low"),
                n.get("high"), sweepable=True, trap_prone=True)
        for n in profile.get("lowVolumeNodes") or []:
            add("lvn", "LVN (thin)", n.get("price"), n.get("low"),
                n.get("high"))
    for z in _exact_zones(closed, px, atr5):
        edge = z["high"] if z["kind"] == "demand" else z["low"]
        add(z["kind"] + "-zone",
            "%s zone %s–%s (%s, %s×ATR, tested ×%d)" % (
                z["kind"], round(z["low"], dec), round(z["high"], dec),
                z["timeframe"], z["strengthAtr"], z["tests"]),
            edge, z["low"], z["high"], trap_prone=True)
    if orb:
        add("orb-high", "ORB high", orb.get("high"), sweepable=True,
            trap_prone=True)
        add("orb-low", "ORB low", orb.get("low"), sweepable=True,
            trap_prone=True)
        if orb.get("high") is not None and orb.get("low") is not None:
            add("orb-mid", "ORB mid", (orb["high"] + orb["low"]) / 2)
    if vwap is not None:
        add("vwap", "VWAP", vwap, trap_prone=True)
        if sigma:
            add("vwap+1s", "VWAP +1σ", vwap + sigma)
            add("vwap-1s", "VWAP −1σ", vwap - sigma)
            add("vwap+2s", "VWAP +2σ", vwap + 2 * sigma, trap_prone=True)
            add("vwap-2s", "VWAP −2σ", vwap - 2 * sigma, trap_prone=True)
    sess_hi = max(b[2] for b in closed); sess_lo = min(b[3] for b in closed)
    add("session-high", "Session high", sess_hi, sweepable=True)
    add("session-low", "Session low", sess_lo, sweepable=True)
    # Summary day high/low span the Globex day (overnight included);
    # candle history starts 9:25 ET, so this is the overnight-extreme
    # reference available — labeled as day, not pure overnight.
    if day_high is not None and abs(day_high - sess_hi) > 0.25:
        add("day-high", "Day high (Globex)", day_high, sweepable=True)
    if day_low is not None and abs(day_low - sess_lo) > 0.25:
        add("day-low", "Day low (Globex)", day_low, sweepable=True)
    add("prev-close", "Prior close", prev_close)
    # Prior 5m swing extremes (fractal, excluding the forming tail).
    buckets = {}
    for c in closed:
        k = c[0] - c[0] % 300000
        b = buckets.setdefault(k, [k, c[1], c[2], c[3], c[4]])
        b[2] = max(b[2], c[2]); b[3] = min(b[3], c[3]); b[4] = c[4]
    c5 = [buckets[k] for k in sorted(buckets)]
    swings_h, swings_l = [], []
    for i in range(2, len(c5) - 2):
        c = c5[i]
        if c[2] > c5[i-1][2] and c[2] > c5[i-2][2] and \
                c[2] >= c5[i+1][2] and c[2] >= c5[i+2][2]:
            swings_h.append(c[2])
        if c[3] < c5[i-1][3] and c[3] < c5[i-2][3] and \
                c[3] <= c5[i+1][3] and c[3] <= c5[i+2][3]:
            swings_l.append(c[3])
    for v in swings_h[-2:]:
        if abs(v - sess_hi) > 0.25:
            add("swing-high", "Prior swing high", v, sweepable=True)
    for v in swings_l[-2:]:
        if abs(v - sess_lo) > 0.25:
            add("swing-low", "Prior swing low", v, sweepable=True)
    # Equal lows/highs: repeated 5m extremes = obvious stop shelf.
    for vals, kind, label in ((swings_l, "equal-low", "Equal lows"),
                              (swings_h, "equal-high", "Equal highs")):
        for v in vals:
            if sum(1 for x in vals if abs(x - v) <= 0.25 * atr1) >= 2:
                add(kind, label + " (stop shelf)", v, sweepable=True,
                    trap_prone=True)
                break
    # Round numbers only as confluence with another area.
    rnd = cfg["round"]
    for v in (math.floor(px / rnd) * rnd, math.ceil(px / rnd) * rnd):
        if v and any(abs(a["level"] - v) <= 0.35 * approach for a in areas):
            add("round", "Round %s" % round(v, dec), v, sweepable=True)

    for ea in extra_areas or []:
        add(ea["kind"], ea["label"], ea.get("level"), ea.get("low"),
            ea.get("high"), sweepable=ea.get("sweepable", False),
            trap_prone=ea.get("trapProne", False))
    # Merge confluence: areas within merge tolerance become one warning
    # carrying every label (strongest context, one chip — no spam).
    merge_tol = max(0.5, 0.35 * approach)
    areas.sort(key=lambda a: abs(a["level"] - px))
    groups = []
    for a in areas:
        g = next((g for g in groups
                  if abs(g["level"] - a["level"]) <= merge_tol), None)
        if g:
            g["confluence"].append(a["label"])
            g["kinds"].append(a["kind"])
            g["sweepable"] = g["sweepable"] or a["sweepable"]
            g["trapProne"] = g["trapProne"] or a["trapProne"]
            g["low"] = min(g["low"], a["low"]); g["high"] = max(g["high"], a["high"])
        else:
            groups.append(dict(a, confluence=[a["label"]],
                               kinds=[a["kind"]]))

    tape = tape or {}
    tape_dp = tape.get("deltaPct")
    tape_fresh = bool(tape.get("windowEndMs")
                      and now_ms - tape["windowEndMs"] <= 4 * 60000
                      and (tape.get("tradeCount") or 0) >= 10)
    absorption = bool((tape.get("absorption") or {}).get("candidate")) \
        and tape_fresh
    delta_flip = bool((tape.get("deltaFlip") or {}).get("candidate")) \
        and tape_fresh
    rel_vol = tape.get("relVolumeRate") if tape_fresh else None
    cum_dp = (cum_delta or {}).get("deltaPct")
    recent = closed[-15:]
    range15 = max(b[2] for b in recent) - min(b[3] for b in recent)
    compressed = range15 <= 6.5 * atr1
    last = closed[-1]
    warnings = []
    for g in groups:
        level = g["level"]
        dist = level - px
        adist = abs(dist)
        # Tested areas stay relevant slightly beyond approach distance
        # (acceptance/rejection/swept are post-test states).
        if adist > approach * 1.6:
            continue
        direction = 1 if dist > 0 else -1 if dist < 0 else 0
        # Approach side: which side price is coming from. For a level
        # above, breakout dir is +1; below, -1. Inside a zone band the
        # nearer edge decides.
        break_dir = direction if direction else (
            1 if px <= (g["low"] + g["high"]) / 2 else -1)
        # Already beyond the area: breakout direction is the side price
        # accepted on, opposite the sign of (level - px).
        closes_above = sum(1 for b in closed[-60:]
                           if b[4] - level > 0.1 * atr1)
        closes_below = sum(1 for b in closed[-60:]
                           if level - b[4] > 0.1 * atr1)
        if px > level and closes_above >= 2 and closes_below >= 2:
            break_dir = 1
        elif px < level and closes_below >= 2 and closes_above >= 2:
            break_dir = -1
        wick_beyond = 0.0
        closes_beyond = 0
        tests = 0
        inside = False
        for b in closed[-20:]:
            beyond_wick = (b[2] - level) if break_dir > 0 else (level - b[3])
            wick_beyond = max(wick_beyond, beyond_wick)
            if (b[4] - level) * break_dir > 0.1 * atr1:
                closes_beyond += 1
            touch = b[3] <= g["high"] and b[2] >= g["low"]
            if touch and not inside:
                tests += 1
            inside = touch
        last_beyond = (last[4] - level) * break_dir
        back_inside = -last_beyond
        swept_wick = wick_beyond >= max(cfg["sweepMin"], 0.35 * atr1)
        # Delta divergence vs the breakout/approach direction.
        divergence = tape_fresh and tape_dp is not None and \
            tape_dp * break_dir <= -15
        cum_divergence = cum_dp is not None and cum_dp * break_dir <= -20
        climax = rel_vol is not None and rel_vol >= 1.8
        progress_beyond = max(0.0, last_beyond)
        evidence = [
            "%s pts away (approach band %s pts, ATR1m %s)" % (
                round(adist, dec), round(approach, dec), round(atr1, dec))]
        if len(g["confluence"]) > 1:
            evidence.append("confluence: " + " + ".join(g["confluence"]))
        if tests:
            evidence.append("tested ×%d in last 20m" % tests)
        if tape_fresh:
            evidence.append(
                "exact tape delta %s%% (%ss window, %s%% quote-rule)" % (
                    tape_dp, tape.get("windowSeconds"),
                    tape.get("quoteRulePct")))
            if absorption:
                evidence.append("absorption candidate: heavy flow, "
                                "little progress (uncalibrated)")
            if delta_flip:
                evidence.append("delta flip in tape window")
            if climax:
                evidence.append("volume rate %s× baseline (climax zone)"
                                % rel_vol)
            big = (tape.get("largestPrints") or [None])[0]
            if big and tape.get("baselineMinuteVolume") and \
                    big.get("size", 0) >= 0.25 * tape["baselineMinuteVolume"]:
                evidence.append("largest print %s @ %s (%s side, inferred)"
                                % (big["size"], big["price"], big["side"]))
        if cum_delta and cum_dp is not None:
            evidence.append(
                "sampled cum. delta %s%% (coverage %s%% of RTH, gaps "
                "excluded)" % (cum_dp, cum_delta.get("coveragePctOfRth")))
        if compressed:
            evidence.append("range compression: 15m range %s pts"
                            % round(range15, dec))

        # Liquidity shelf: volume node / value edge / round / equal
        # extremes / overnight-session extreme confluence (Fresh Dec 22
        # 11 AM NQ: HVN+VAL+round shelf swept & reclaimed, warning had
        # read ACCEPTANCE). Shelf states outrank generic acceptance.
        shelf_kinds = {"poc", "vah", "val", "hvn", "round", "equal-low",
                       "equal-high", "session-high", "session-low",
                       "day-high", "day-low", "swing-high", "swing-low",
                       "overnight-high", "overnight-low", "orb-high",
                       "orb-low"}
        is_shelf = bool(shelf_kinds.intersection(g["kinds"]))
        move15 = closed[-1][4] - closed[-16][4] if len(closed) >= 16 else 0
        extended = abs(move15) >= 2.5 * atr1 and \
            (move15 * break_dir) > 0
        vols = sorted(b[5] or 0 for b in closed[-21:-1])
        med_vol = vols[len(vols) // 2] if vols else 0
        reclaim_bar = None
        for b in closed[-3:]:
            # Either side: wick through shelf, close back across it.
            swept_dn = level - b[3] >= max(cfg["sweepMin"], 0.2 * atr1) \
                and b[4] > level
            swept_up = b[2] - level >= max(cfg["sweepMin"], 0.2 * atr1) \
                and b[4] < level
            if (swept_dn or swept_up) and med_vol and \
                    (b[5] or 0) >= 1.8 * med_vol:
                reclaim_bar = b
        if is_shelf:
            evidence.append("liquidity shelf: " + " + ".join(
                sorted(shelf_kinds.intersection(g["kinds"]))) +
                " (stops likely beyond, inferred — not seen)")
        if extended:
            evidence.append("extended move into shelf: %s pts/15m"
                            % round(move15, dec))
        if reclaim_bar is not None:
            evidence.append("reclaim bar volume %s = %s× recent median"
                            % (round(reclaim_bar[5] or 0),
                               round((reclaim_bar[5] or 0) / med_vol, 1)))
        cls = state = None
        crossed = closes_above >= 2 and closes_below >= 2
        if is_shelf and reclaim_bar is not None:
            cls, state = ("SWEPT/RECLAIM",
                          "wick beyond shelf + reclaim on volume climax")
        elif is_shelf and adist <= approach and extended:
            cls, state = ("SWEEP WATCH",
                          "extended into liquidity shelf — sweep/reclaim "
                          "risk before acceptance")
        elif crossed and closes_beyond >= 2 and last_beyond > 0.1 * atr1:
            cls, state = "ACCEPTANCE", "accepted beyond area"
        elif swept_wick and back_inside >= 0.15 * atr1 and g["sweepable"]:
            cls, state = "SWEPT", "wick beyond + reclaim (stops likely run)"
        elif swept_wick and back_inside >= 0.15 * atr1 and \
                (absorption or delta_flip or divergence):
            cls, state = "REJECTION", "tested and rejected"
        elif adist <= approach and g["trapProne"] and \
                (divergence or cum_divergence or absorption or climax) and \
                progress_beyond <= 0.5 * atr1:
            cls, state = "TRAP RISK", "break/approach into defended area"
        elif adist <= approach and compressed and tests >= 2 and \
                (absorption or (cum_dp is not None and abs(cum_dp) >= 20)):
            cls = "ACCUMULATION WATCH" if break_dir < 0 or direction < 0 \
                else "DISTRIBUTION WATCH"
            state = "compression + repeated tests at area"
        elif adist <= approach and g["sweepable"]:
            cls, state = "SWEEP WATCH", "obvious extreme — stops likely beyond"
        elif adist <= approach:
            cls, state = "APPROACHING", "price entering key area"
        else:
            continue
        confirm = {
            "ACCEPTANCE": "holds beyond %s on retest with delta aligned"
                          % round(level, dec),
            "SWEPT": "follow-through away from %s; failure = acceptance "
                     "back beyond" % round(level, dec),
            "SWEPT/RECLAIM": "confirm: follow-through away from shelf %s "
                             "+ absorption/delta flip; invalidate: "
                             "acceptance (2 closes beyond %s)"
                             % (round(level, dec), round(level, dec)),
            "REJECTION": "continued closes away from %s" % round(level, dec),
            "TRAP RISK": "trap confirmed if break fails back through %s; "
                         "void if acceptance (2 closes beyond + delta "
                         "aligned)" % round(level, dec),
            "ACCUMULATION WATCH": "break of compression range with delta "
                                  "aligned; void on acceptance through %s"
                                  % round(level, dec),
            "DISTRIBUTION WATCH": "break of compression range with delta "
                                  "aligned; void on acceptance through %s"
                                  % round(level, dec),
            "SWEEP WATCH": "confirm: wick beyond shelf %s + reclaim close "
                           "back + volume climax/absorption; invalidate: "
                           "acceptance (2 closes beyond %s)"
                           % (round(level, dec), round(level, dec)),
            "APPROACHING": "watch acceptance vs rejection at %s"
                           % round(level, dec),
        }[cls]
        weight = {"SWEPT/RECLAIM": 95, "SWEPT": 90, "TRAP RISK": 85, "REJECTION": 80,
                  "ACCEPTANCE": 70, "SWEEP WATCH": 82,
                  "ACCUMULATION WATCH": 55, "DISTRIBUTION WATCH": 55,
                  "APPROACHING": 40}[cls]
        score = weight + 8 * (len(g["confluence"]) - 1) \
            - 20 * min(1.0, adist / approach)
        warnings.append({
            "key": "%s|%s|%s|%s" % (symbol, cls, g["kinds"][0],
                                    round(level / max(1.0, approach / 2))),
            "symbol": symbol, "class": cls, "state": state,
            "label": "%s — %s %s" % (cls, " + ".join(g["confluence"][:3]), round(level, dec)),
            "area": {"kind": g["kinds"][0], "kinds": g["kinds"],
                     "label": g["label"], "level": round(level, dec),
                     "low": round(g["low"], dec),
                     "high": round(g["high"], dec),
                     "confluence": g["confluence"], "shelf": is_shelf},
            "price": px, "distancePts": round(dist, dec),
            "absDistancePts": round(adist, dec),
            "direction": "above" if direction > 0 else
                         "below" if direction < 0 else "at",
            "approachBandPts": round(approach, dec),
            "atr1mPts": round(atr1, dec), "tests20m": tests,
            "evidence": evidence, "confirmation": confirm,
            "invalidation": confirm,
            "score": round(score, 1),
            "asOfMs": now_ms, "expiresAtMs": now_ms + AREA_WARN_EXPIRY_MS,
            "cooldownMins": AREA_WARN_COOLDOWN_MS // 60000,
            "source": "exact-cme-area-warnings", "uncalibrated": True,
            "note": ("display-only context, not a prediction; no vote/"
                     "grade/sizing effect until graded"),
        })
    warnings.sort(key=lambda w: -w["score"])
    return warnings[:4]


def attach_area_warnings(snapshot):
    """Compute warnings per instrument after cumDelta is attached."""
    now_ms = snapshot["asOfMs"]
    for sym in PRODUCTS:
        inst = snapshot["instruments"][sym]
        bars = [b for b in (inst.get("candles1m") or [])
                if datetime.fromtimestamp(b[0] / 1000, tz=ET).hour * 60
                + datetime.fromtimestamp(b[0] / 1000, tz=ET).minute >= 570]
        px = inst.get("last") if inst.get("last") is not None \
            else inst.get("bid")
        try:
            inst["keyLevels"] = key_levels(sym, inst, px, now_ms)
            extra = []
            for side in ("above", "below", "at"):
                for g in ((inst.get("keyLevels") or {}).get(side) or []):
                    if g["kind"].startswith(("overnight", "prior",
                                             "large-print")):
                        extra.append({"kind": g["kind"],
                                      "label": g["label"],
                                      "level": g["level"],
                                      "sweepable": g["sweepable"],
                                      "trapProne": g["trapProne"]})
            inst["areaWarnings"] = area_warnings(
                sym, bars, px, inst.get("sessionVwap"), inst.get("orb"),
                inst.get("volumeProfile"), inst.get("tape"),
                inst.get("cumDelta"), inst.get("dayHigh"),
                inst.get("dayLow"), inst.get("prevClose"), now_ms,
                extra_areas=extra)
        except Exception as exc:
            inst["areaWarnings"] = []
            print("area warnings degraded %s: %s" % (sym, _sanitize(exc)))
    return snapshot


def update_area_warning_log(snapshot, log):
    """Archive warning episodes; dedupe/cooldown per key (20m).

    Sets warning['episodeId'] + ['isNewEpisode'] so the dashboard can
    alert once per episode. State-class change = new key = new episode."""
    if not isinstance(log, dict) or not isinstance(log.get("episodes"), list):
        log = {"version": 1, "episodes": []}
    date = session_date_et(snapshot["asOfMs"])
    for sym in PRODUCTS:
        inst = snapshot["instruments"][sym]
        for w in inst.get("areaWarnings") or []:
            prev = [e for e in reversed(log["episodes"])
                    if e.get("key") == w["key"] and e.get("dateET") == date]
            if prev and snapshot["asOfMs"] - prev[0]["atMs"] \
                    < AREA_WARN_COOLDOWN_MS:
                w["episodeId"] = prev[0]["episodeId"]
                w["isNewEpisode"] = False
                continue
            episode_id = "%s:%s" % (w["key"], snapshot["asOfMs"])
            w["episodeId"] = episode_id
            w["isNewEpisode"] = True
            log["episodes"].append({
                "episodeId": episode_id, "dateET": date, "symbol": sym,
                "contract": inst.get("contract"),
                "atMs": snapshot["asOfMs"], "key": w["key"],
                "class": w["class"], "state": w["state"],
                "area": w["area"], "price": w["price"],
                "distancePts": w["distancePts"],
                "direction": w["direction"], "evidence": w["evidence"],
                "confirmation": w["confirmation"],
                "expiresAtMs": w["expiresAtMs"],
                "source": "exact-cme-area-warnings",
                "uncalibrated": True, "outcome": None})
    log["episodes"] = log["episodes"][-5000:]
    log["updatedAtMs"] = snapshot["asOfMs"]
    return log


# ---------------------------------------------------------------------------
# Overnight Globex + prior-day levels -> Key Level Watch (display-only).
# Candle history backfills from prior trading day 9:25 ET on each run, so
# the 8:30 AM workflow gate does not lose the overnight session IF DXLink
# serves the history. Coverage is measured and labeled; missing history
# yields null fields, never estimates.
# ---------------------------------------------------------------------------

def _prev_trading_day(d):
    d = d - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def session_windows(now_ms):
    """Reference RTH day + prior RTH + overnight Globex windows (ET).

    Overnight = prior calendar evening 18:00 ET (Sunday 18:00 for a
    Monday session) through reference-day 9:30 ET. Holidays are not
    modeled; coverage labels expose any shortfall."""
    now_et = datetime.fromtimestamp(now_ms / 1000, tz=ET)
    ref = now_et.date()
    if now_et.hour * 60 + now_et.minute < 565:  # before 9:25: prior session
        ref = _prev_trading_day(ref)
    while ref.weekday() >= 5:
        ref = _prev_trading_day(ref)
    prior = _prev_trading_day(ref)
    def ts(d, h, m):
        return int(datetime(d.year, d.month, d.day, h, m,
                            tzinfo=ET).timestamp() * 1000)
    on_start_day = ref - timedelta(days=1)
    return {
        "refDate": ref.isoformat(), "priorDate": prior.isoformat(),
        "priorRthStartMs": ts(prior, 9, 30), "priorRthEndMs": ts(prior, 16, 0),
        "overnightStartMs": ts(on_start_day, 18, 0),
        "overnightEndMs": ts(ref, 9, 30),
        "premarketStartMs": ts(ref, 9, 25), "rthStartMs": ts(ref, 9, 30),
        "historyFromMs": ts(prior, 9, 25),
    }


def _vwap_of(bars):
    den = sum(b[5] or 0 for b in bars)
    if not den:
        return None
    return round(sum((b[6] if len(b) > 6 and b[6] else b[4]) * (b[5] or 0)
                     for b in bars) / den, 2)


def overnight_block(symbol, bars, px, now_ms):
    """Overnight Globex + prior-day distribution from exact candles."""
    w = session_windows(now_ms)
    dec = 1 if symbol == "ES" else 0
    on = [b for b in bars if w["overnightStartMs"] <= b[0] < w["overnightEndMs"]]
    prior = [b for b in bars
             if w["priorRthStartMs"] <= b[0] < w["priorRthEndMs"]]
    expected_on = max(1, (min(now_ms, w["overnightEndMs"])
                          - w["overnightStartMs"]) // 60000)
    atr_on = _atr(on, 30) if len(on) > 30 else None
    zones = _exact_zones(on, px, atr_on * 2.2) if (on and px and atr_on) else []
    prof = volume_profile(on, symbol, px) if len(on) >= 30 else None
    prior_prof = volume_profile(prior, symbol, px) if len(prior) >= 30 else None
    return {
        "windows": w,
        "overnight": {
            "available": len(on) >= 30,
            "barCount": len(on), "expectedBars": int(expected_on),
            "coveragePct": round(min(100.0, 100.0 * len(on) / expected_on), 1),
            "windowLabel": "Globex %s 18:00 ET → %s 09:30 ET" % (
                (datetime.fromtimestamp(w["overnightStartMs"] / 1000, tz=ET)
                 .strftime("%a %m/%d")), w["refDate"]),
            "high": round(max(b[2] for b in on), dec) if on else None,
            "low": round(min(b[3] for b in on), dec) if on else None,
            "vwap": _vwap_of(on),
            "volume": round(sum(b[5] or 0 for b in on)) if on else None,
            "profile": prof,
            "zones": [{"kind": z["kind"], "low": round(z["low"], dec),
                       "high": round(z["high"], dec),
                       "strengthAtr": z["strengthAtr"],
                       "tests": z["tests"], "timeframe": z["timeframe"]}
                      for z in zones[:4]],
            "note": ("exact CME Globex candles backfilled from DXLink "
                     "history; profile is OHLCV approximation, not "
                     "trade-at-price; coverage labeled, gaps not filled"),
        },
        "priorDay": {
            "available": len(prior) >= 30, "dateET": w["priorDate"],
            "barCount": len(prior),
            "high": round(max(b[2] for b in prior), dec) if prior else None,
            "low": round(min(b[3] for b in prior), dec) if prior else None,
            "close": round(prior[-1][4], dec) if prior else None,
            "vwap": _vwap_of(prior),
            "poc": (prior_prof or {}).get("poc"),
            "valueAreaHigh": (prior_prof or {}).get("valueAreaHigh"),
            "valueAreaLow": (prior_prof or {}).get("valueAreaLow"),
            "note": "prior RTH exact candles; POC/value area OHLCV approx",
        },
    }


def key_levels(symbol, inst, px, now_ms):
    """Ranked Key Level Watch: overnight/prior/intraday/large-print
    levels above/below with state + scenario text. Possible scenarios
    only — confirmation/invalidation named, nothing guaranteed."""
    dec = 1 if symbol == "ES" else 0
    if px is None:
        return None
    on = (inst.get("overnight") or {}).get("overnight") or {}
    pd_ = (inst.get("overnight") or {}).get("priorDay") or {}
    prof = inst.get("volumeProfile") or {}
    on_prof = on.get("profile") or {}
    orb = inst.get("orb") or {}
    cand = []

    def add(kind, label, level, source, sweepable=False, trap=False,
            tapped=None):
        if level is None or not math.isfinite(level):
            return
        cand.append({"kind": kind, "label": label, "level": float(level),
                     "source": source, "sweepable": sweepable,
                     "trapProne": trap, "tappedAtMs": tapped})

    add("overnight-high", "Overnight high", on.get("high"),
        "overnight Globex", sweepable=True)
    add("overnight-low", "Overnight low", on.get("low"),
        "overnight Globex", sweepable=True)
    add("overnight-vwap", "Overnight VWAP", on.get("vwap"),
        "overnight Globex", trap=True)
    add("overnight-poc", "Overnight POC", on_prof.get("poc"),
        "overnight profile (OHLCV approx)", trap=True)
    add("overnight-vah", "Overnight VAH", on_prof.get("valueAreaHigh"),
        "overnight profile (OHLCV approx)", trap=True)
    add("overnight-val", "Overnight VAL", on_prof.get("valueAreaLow"),
        "overnight profile (OHLCV approx)", trap=True)
    for n in on_prof.get("highVolumeNodes") or []:
        add("overnight-hvn", "Overnight HVN", n.get("price"),
            "overnight profile (OHLCV approx)", trap=True)
    for n in on_prof.get("lowVolumeNodes") or []:
        add("overnight-lvn", "Overnight LVN (thin)", n.get("price"),
            "overnight profile (OHLCV approx)")
    for z in on.get("zones") or []:
        add("overnight-" + z["kind"] + "-zone",
            "Overnight %s zone %s–%s" % (z["kind"], z["low"], z["high"]),
            z["high"] if z["kind"] == "demand" else z["low"],
            "overnight distribution (base+departure)", trap=True)
    add("prior-high", "Prior day high", pd_.get("high"), "prior RTH",
        sweepable=True)
    add("prior-low", "Prior day low", pd_.get("low"), "prior RTH",
        sweepable=True)
    add("prior-close", "Prior close", pd_.get("close"), "prior RTH")
    add("prior-vwap", "Prior VWAP", pd_.get("vwap"), "prior RTH", trap=True)
    add("prior-poc", "Prior POC", pd_.get("poc"),
        "prior profile (OHLCV approx)", trap=True)
    add("poc", "Session POC", prof.get("poc"), "session profile", trap=True)
    add("vah", "Session VAH", prof.get("valueAreaHigh"),
        "session profile", trap=True)
    add("val", "Session VAL", prof.get("valueAreaLow"),
        "session profile", trap=True)
    add("orb-high", "ORB high", orb.get("high"), "session ORB",
        sweepable=True, trap=True)
    add("orb-low", "ORB low", orb.get("low"), "session ORB",
        sweepable=True, trap=True)
    add("vwap", "Session VWAP", inst.get("sessionVwap"), "session",
        trap=True)
    tape = inst.get("tape") or {}
    baseline = tape.get("baselineMinuteVolume")
    for p in tape.get("largestPrints") or []:
        if baseline and (p.get("size") or 0) >= 0.25 * baseline:
            add("large-print",
                "Large print %s (%s, inferred)" % (p["size"], p["side"]),
                p.get("price"), "exact tape sampled window",
                tapped=p.get("timeMs"))
    if not cand:
        return None
    atr1 = _atr([b for b in (inst.get("candles1m") or [])]) or \
        (2.0 if symbol == "ES" else 6.0)
    cfg = AREA_WARN_CFG[symbol]
    approach = max(cfg["floor"], min(cfg["cap"], 0.9 * atr1 * 2.2))
    merge_tol = max(0.5, 0.15 * approach)
    # Confluence count + merge near-duplicates (keep nearest label set).
    cand.sort(key=lambda c: abs(c["level"] - px))
    merged = []
    for c in cand:
        g = next((g for g in merged
                  if abs(g["level"] - c["level"]) <= merge_tol), None)
        if g:
            g["confluence"].append(c["label"])
            g["sources"].append(c["source"])
            g["sweepable"] = g["sweepable"] or c["sweepable"]
            g["trapProne"] = g["trapProne"] or c["trapProne"]
        else:
            merged.append(dict(c, confluence=[c["label"]],
                               sources=[c["source"]]))
    bars = [b for b in (inst.get("candles1m") or [])
            if b[0] + 60000 <= now_ms + 5000]
    for g in merged:
        level, dist = g["level"], g["level"] - px
        g["distancePts"] = round(dist, dec)
        g["confluenceCount"] = len(g["confluence"])
        break_dir = 1 if dist > 0 else -1
        closes_above = sum(1 for b in bars[-60:]
                           if b[4] - level > 0.1 * atr1)
        closes_below = sum(1 for b in bars[-60:]
                           if level - b[4] > 0.1 * atr1)
        if px > level and closes_above >= 2 and closes_below >= 2:
            break_dir = 1
        elif px < level and closes_below >= 2 and closes_above >= 2:
            break_dir = -1
        closes_beyond = sum(1 for b in bars[-20:]
                            if (b[4] - level) * break_dir > 0.1 * atr1)
        wick_beyond = max([((b[2] - level) if break_dir > 0
                            else (level - b[3])) for b in bars[-20:]]
                          or [0])
        tapped = [b[0] for b in bars if b[3] <= level <= b[2]]
        if g["tappedAtMs"] is None and tapped:
            g["tappedAtMs"] = tapped[-1]
        last_beyond = (bars[-1][4] - level) * break_dir if bars else 0
        if closes_above >= 2 and closes_below >= 2 and \
                closes_beyond >= 2 and last_beyond > 0.1 * atr1:
            state = "accepted"
        elif wick_beyond >= max(cfg["sweepMin"], 0.35 * atr1) \
                and last_beyond < -0.15 * atr1:
            state = "swept/rejected"
        elif tapped and now_ms - tapped[-1] <= 20 * 60000:
            state = "tested"
        elif abs(dist) <= approach:
            state = "approaching"
        else:
            state = "watching"
        g["state"] = state
        # Next level beyond (flush/squeeze reference), LVN preferred.
        beyond = [x for x in merged
                  if (x["level"] - level) * break_dir > merge_tol]
        beyond.sort(key=lambda x: abs(x["level"] - level))
        nxt = beyond[0] if beyond else None
        nxt_txt = ("%s %s" % (nxt["label"], round(nxt["level"], dec))
                   if nxt else "next unmarked area")
        if dist < 0:
            g["scenario"] = (
                "Support break: possible flush toward %s IF acceptance "
                "(2 closes below %s) + delta confirms; rejection/sweep "
                "back above = trap/reversal watch. Not guaranteed."
                % (nxt_txt, round(level, dec)))
        else:
            g["scenario"] = (
                "Resistance break: possible squeeze/continuation toward "
                "%s IF acceptance (2 closes above %s) + delta confirms; "
                "rejection/sweep back below = trap/reversal watch. "
                "Not guaranteed." % (nxt_txt, round(level, dec)))
        g["confirmation"] = ("acceptance: 2 closes beyond %s with exact "
                             "tape delta aligned" % round(level, dec))
        g["invalidation"] = ("rejection: wick beyond + reclaim of %s "
                             "with absorption/delta flip" % round(level, dec))
        g["level"] = round(level, dec)
    above = sorted([g for g in merged if g["distancePts"] > 0],
                   key=lambda g: g["distancePts"])[:4]
    below = sorted([g for g in merged if g["distancePts"] < 0],
                   key=lambda g: -g["distancePts"])[:4]
    at = [g for g in merged if g["distancePts"] == 0]
    return {"above": above, "below": below, "at": at,
            "approachBandPts": round(approach, dec),
            "overnightCoveragePct": on.get("coveragePct"),
            "overnightAvailable": bool(on.get("available")),
            "priorAvailable": bool(pd_.get("available")),
            "note": ("ranked exact-CME key levels; scenarios are possible "
                     "paths with confirmation/invalidation, never "
                     "guaranteed; display-only, uncalibrated"),
            "source": "exact-cme-key-levels", "uncalibrated": True}


def build_snapshot(contracts, counts, latest, candles, snapshot_done,
                   candle_symbols, level, from_ms, tapes=None, window=None):
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    instruments = {}
    for p in PRODUCTS:
        c = contracts[p]
        sym = c["streamer-symbol"]
        q = latest.get(("Quote", sym)) or {}
        t = latest.get(("Trade", sym)) or {}
        s = latest.get(("Summary", sym)) or {}
        raw_candles = sorted(
            (candles.get(candle_symbols[p]) or {}).values(),
            key=lambda e: _num(e.get("time")) or 0)
        bars = []
        for e in raw_candles:
            ts, o, h, l, cl = (_num(e.get(k)) for k in
                               ("time", "open", "high", "low", "close"))
            if None in (ts, o, h, l, cl) or cl <= 0:
                continue
            bars.append([int(ts), o, h, l, cl, _num(e.get("volume")) or 0,
                         _num(e.get("vwap"))])
        # Merge prior snapshot candles: DXLink history snapshot streams
        # slowly and a 45s collect cuts it (snapshotComplete=false), so
        # accumulate bars across loop passes by timestamp.
        try:
            prior = _load_json(OUT, {})
            for b in ((prior.get("instruments") or {}).get(p) or {}).get("candles1m") or []:
                if b and b[0] not in {x[0] for x in bars}:
                    bars.append(b)
            bars.sort(key=lambda b: b[0])
        except Exception:
            pass
        # RTH session VWAP + ORB from exact 1m candles (display/reference;
        # signal engine still runs on proxy candles until rewired+graded).
        win = session_windows(now_ms)
        rth = [b for b in bars if b[0] >= win["rthStartMs"]]
        today_bars = [b for b in bars if b[0] >= win["premarketStartMs"]]
        vwap_num = sum((b[6] if b[6] else b[4]) * b[5] for b in rth)
        vwap_den = sum(b[5] for b in rth)
        orb_bars = [b for b in rth
                    if datetime.fromtimestamp(b[0] / 1000, tz=ET).hour * 60
                    + datetime.fromtimestamp(b[0] / 1000, tz=ET).minute < 585]
        received = max([e.get("_receivedAtMs") or 0 for e in (q, t, s)]
                       + [0]) or None
        # Baseline minute volume from exact RTH candles (median of the
        # last 60 closed minutes) for tape relVolumeRate/absorption.
        vols = sorted(b[5] for b in rth[-61:-1] if b[5] > 0)
        baseline = (vols[len(vols) // 2] if vols else None)
        tape = (tapes or {}).get(sym)
        tape_block = tape.summarize(
            (window or {}).get("startMs"), (window or {}).get("endMs"),
            baseline) if tape is not None else None
        instruments[p] = {
            "contract": c.get("symbol"), "streamerSymbol": sym,
            "expiration": c.get("expiration-date"),
            "bid": _num(q.get("bidPrice")), "bidSize": _num(q.get("bidSize")),
            "ask": _num(q.get("askPrice")), "askSize": _num(q.get("askSize")),
            "last": _num(t.get("price")), "lastSize": _num(t.get("size")),
            "dayVolume": _num(t.get("dayVolume")),
            "tradeTimeMs": int(_num(t.get("time"))) if _num(t.get("time")) else None,
            "receivedAtMs": received,
            "dayOpen": _num(s.get("dayOpenPrice")),
            "dayHigh": _num(s.get("dayHighPrice")),
            "dayLow": _num(s.get("dayLowPrice")),
            "prevClose": _num(s.get("prevDayClosePrice")),
            "openInterest": _num(s.get("openInterest")),
            "candles1m": today_bars[-420:],
            "candleCount": len(bars),
            "candleSnapshotComplete": candle_symbols[p] in snapshot_done,
            "sessionVwap": round(vwap_num / vwap_den, 2) if vwap_den else None,
            "orb": ({"high": max(b[2] for b in orb_bars),
                     "low": min(b[3] for b in orb_bars),
                     "bars": len(orb_bars)} if orb_bars else None),
            "eventCounts": {et: counts.get((et, sym), 0)
                            for et in ("Quote", "Trade", "Summary")},
            "tape": tape_block,
            "volumeProfile": volume_profile(rth, p, _num(t.get("price"))),
            "overnight": overnight_block(
                p, bars, _num(t.get("price")) or _num(q.get("bidPrice")),
                now_ms),
            "shadow": shadow_signal(
                p, today_bars, _num(t.get("price")) or _num(q.get("bidPrice")),
                round(vwap_num / vwap_den, 2) if vwap_den else None,
                ({"high": max(b[2] for b in orb_bars),
                  "low": min(b[3] for b in orb_bars)} if orb_bars else None),
                now_ms),
        }
    return {
        "asOfMs": now_ms,
        "source": "tastytrade DXLink (dxFeed) exact CME front contract",
        "quoteTokenLevel": level,
        "candleFromMs": from_ms,
        "provenance": ("Exact CME print via personal tastytrade read-only "
                       "grant; display/headline only, no signal vote. "
                       "Public redistribution rights not confirmed."),
        "instruments": instruments,
    }


def main():
    access_token = mint_access_token()
    contracts = resolve_contracts(access_token)
    token, url, level = quote_token(access_token)
    from_ms = session_from_ms()
    counts, latest, candles, done, candle_symbols, tapes, window = \
        asyncio.run(collect(url, token, contracts, from_ms))
    snapshot = build_snapshot(contracts, counts, latest, candles, done,
                              candle_symbols, level, from_ms, tapes, window)
    have = [p for p in PRODUCTS
            if snapshot["instruments"][p]["last"] is not None
            or snapshot["instruments"][p]["bid"] is not None]
    for p in PRODUCTS:
        i = snapshot["instruments"][p]
        tp = i.get("tape") or {}
        print("%s %s last=%s bid=%s ask=%s dayVolume=%s candles=%d "
              "snapshotComplete=%s tapeTrades=%s tapeDeltaPct=%s "
              "quoteRulePct=%s" % (
                  p, i["contract"], i["last"], i["bid"], i["ask"],
                  i["dayVolume"], i["candleCount"],
                  i["candleSnapshotComplete"], tp.get("tradeCount"),
                  tp.get("deltaPct"), tp.get("quoteRulePct")))
    if not have:
        print("No quote/trade events; keeping prior exact_cme.json "
              "(dashboard will age it out as STALE).")
        return 2
    try:
        delta_state = update_cumulative_delta(
            snapshot, _load_json(DELTA_STATE, {}))
        _write_json_atomic(DELTA_STATE, delta_state)
    except Exception as exc:
        print("cumDelta state degraded: %s" % _sanitize(exc))
    try:
        attach_area_warnings(snapshot)
        warn_log = update_area_warning_log(
            snapshot, _load_json(AREA_WARN_LOG, {}))
        _write_json_atomic(AREA_WARN_LOG, warn_log)
    except Exception as exc:
        print("area warnings degraded: %s" % _sanitize(exc))
    try:
        shadow_log = update_shadow_log(snapshot, _load_json(SHADOW_LOG, {}))
        _write_json_atomic(SHADOW_LOG, shadow_log)
    except Exception as exc:
        print("shadow log degraded: %s" % _sanitize(exc))
    tmp = OUT + ".tmp-%d" % os.getpid()
    with open(tmp, "w") as f:
        json.dump(snapshot, f)
    os.replace(tmp, OUT)
    print("wrote", OUT)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SanitizedError as exc:
        print("FAILED: %s" % exc, file=sys.stderr)
        sys.exit(1)
