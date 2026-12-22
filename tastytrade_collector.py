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
    """Candle history start: 9:25 AM ET of the current/most-recent RTH day."""
    now_et = (now or datetime.now(timezone.utc)).astimezone(ET)
    day = now_et.date()
    start = datetime(day.year, day.month, day.day, 9, 25, tzinfo=ET)
    if now_et < start:  # premarket: yesterday's RTH session is the reference
        start -= timedelta(days=1)
    while start.weekday() >= 5:
        start -= timedelta(days=1)
    return int(start.timestamp() * 1000)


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
    candle_symbols = {p: contracts[p]["streamer-symbol"] + "{=1m}"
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
                                "fromTime": from_ms})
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
        # RTH session VWAP + ORB from exact 1m candles (display/reference;
        # signal engine still runs on proxy candles until rewired+graded).
        rth = [b for b in bars
               if datetime.fromtimestamp(b[0] / 1000, tz=ET).hour * 60
               + datetime.fromtimestamp(b[0] / 1000, tz=ET).minute >= 570]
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
            "candles1m": bars[-420:],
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
            "shadow": shadow_signal(
                p, bars, _num(t.get("price")) or _num(q.get("bidPrice")),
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
