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
OUT = os.environ.get("MV_EXACT_CME_FILE") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "exact_cme.json")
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
