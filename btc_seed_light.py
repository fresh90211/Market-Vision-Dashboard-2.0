#!/usr/bin/env python3
"""Light BTC seed for Market Vision (Fresh Dec 16, 2026).

The standalone BTC Companion + Gold dashboards are paused to save the
Hyperliquid budget. This keeps the BTC section's slow layer fresh without
them: bounce Fib (Fresh template), Kalshi hourly lens, BTC news, levels,
technicals, regime, alerts — computed here from Binance US / Kalshi public
/ RSS, the same sources and rules the companion used (ported from
ts-spaces/btc-companion-dashboard/server/src/actions.ts). No Hyperliquid
calls. Cached 5 minutes on disk; fail-open to the prior seed.
Analysis only — never a trade instruction.
"""
import json, math, os, re, time, urllib.request
from datetime import datetime, timezone

BASE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(BASE, "btc_seed_cache.json")
UA = {"User-Agent": "Mozilla/5.0 (Market Vision seed)"}
BINANCE = "https://api.binance.us"
KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
FEEDS = [("CoinDesk", "https://www.coindesk.com/arc/outboundfeeds/rss/"),
         ("Cointelegraph", "https://cointelegraph.com/rss"),
         ("Decrypt", "https://decrypt.co/feed")]


def _get(url, timeout=15):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")


def _json(url):
    return json.loads(_get(url))


def _klines(interval, limit):
    raw = _json("%s/api/v3/klines?symbol=BTCUSD&interval=%s&limit=%d"
                % (BINANCE, interval, limit))
    return [{"t": int(r[0]), "o": float(r[1]), "h": float(r[2]),
             "l": float(r[3]), "c": float(r[4]), "v": float(r[5])}
            for r in raw]


def _ncdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def detect_bounce_fib(bars, spot):
    """Fresh template, ported 1:1: drop >=0.75% and >=$500 within 3h, low in
    last 4h; 0.618 confirmation = two consecutive completed 1m candles with
    full bodies above the line; double wick rejection in 90m voids."""
    empty = {"active": False, "status": "none", "high": None, "low": None,
             "dropDollars": None, "dropPct": None, "levels": [],
             "confirmationLine": None, "rejectionCount90m": 0,
             "note": "No active drop currently clears both the 0.75% and "
                     "$500 setup thresholds."}
    if len(bars) < 12:
        return empty
    latest = bars[-1]["t"]
    low_cutoff = latest - 4 * 3600 * 1000
    best = None
    for li in range(3, len(bars)):
        lb = bars[li]
        if lb["t"] < low_cutoff:
            continue
        nearby = bars[max(0, li - 3):li + 4]
        if lb["l"] > min(b["l"] for b in nearby):
            continue
        high_cutoff = lb["t"] - 3 * 3600 * 1000
        hi, high = -1, -math.inf
        for i in range(li - 1, -1, -1):
            if bars[i]["t"] < high_cutoff:
                break
            if bars[i]["h"] > high:
                high, hi = bars[i]["h"], i
        if hi < 0:
            continue
        drop = high - lb["l"]
        drop_pct = drop / high * 100
        if drop < 500 or drop_pct < 0.75:
            continue
        if (not best or drop_pct > best["dropPct"]
                or (drop_pct == best["dropPct"]
                    and lb["t"] > bars[best["lowIndex"]]["t"])):
            best = {"highIndex": hi, "lowIndex": li, "high": high,
                    "low": lb["l"], "dropPct": drop_pct}
    if not best:
        return empty
    rng = best["high"] - best["low"]
    defs = [(0, "Drop low", "white"), (0.5, "Midpoint", "gray"),
            (0.618, "Confirmation", "green"),
            (0.786, "Upper retracement", "blue"),
            (1, "Pre-drop high", "yellow"),
            (1.618, "Extension target", "red")]
    levels = [{"ratio": r, "label": l, "color": c,
               "price": round(best["low"] + rng * r, 2)} for r, l, c in defs]
    line = best["low"] + rng * 0.618
    complete = bars[best["lowIndex"] + 1:-1]
    conf = []
    for i in range(1, len(complete)):
        a, b = complete[i - 1], complete[i]
        if a["o"] > line and a["c"] > line and b["o"] > line and b["c"] > line:
            conf = [a["t"], b["t"]]
    rej_cut = latest - 90 * 60 * 1000
    rej = [b["t"] for b in complete
           if b["t"] >= rej_cut and b["h"] >= line
           and b["o"] < line and b["c"] < line]
    closes = [b["c"] for b in complete]
    if any(c >= best["low"] + rng * 1.618 for c in closes):
        status = "extension_hit"
    elif any(c >= best["high"] for c in closes):
        status = "prior_high_hit"
    elif len(conf) == 2 and conf[1] > (rej[-1] if rej else 0):
        status = "confirmed"
    elif len(rej) >= 2:
        status = "double_rejection"
    elif spot < line and (line - spot) / line <= 0.003:
        status = "approaching"
    else:
        status = "building"
    notes = {
        "building": "Bounce is rebuilding below the 61.8% confirmation line.",
        "approaching": "Price is within 0.3% below the 61.8% confirmation line.",
        "confirmed": "Two consecutive completed 1-minute candles have full "
                     "bodies above the 61.8% confirmation line.",
        "double_rejection": "Two or more 1-minute wicks tested the "
                            "confirmation line and closed with their bodies "
                            "below it within 90 minutes.",
        "prior_high_hit": "The bounce reached the yellow pre-drop high.",
        "extension_hit": "The bounce reached the red 1.618 extension target.",
    }
    return {"active": True, "status": status,
            "detectedAt": datetime.fromtimestamp(
                bars[best["lowIndex"]]["t"] / 1000,
                timezone.utc).isoformat(),
            "highTime": bars[best["highIndex"]]["t"],
            "lowTime": bars[best["lowIndex"]]["t"],
            "high": round(best["high"], 2), "low": round(best["low"], 2),
            "dropDollars": round(rng, 2),
            "dropPct": round(best["dropPct"], 2), "levels": levels,
            "confirmationLine": round(line, 2),
            "confirmationCandles": conf, "rejectionCandles": rej,
            "rejectionCount90m": len(rej), "note": notes[status]}


def kalshi_lens(spot, vol):
    now_ms = int(time.time() * 1000)
    out = []
    for series in ("KXBTCD", "KXBTC15M"):
        markets, cursor = [], ""
        for _ in range(3):
            url = ("%s/markets?series_ticker=%s&status=open&limit=200%s"
                   % (KALSHI, series,
                      "&cursor=" + cursor if cursor else ""))
            raw = _json(url)
            markets += raw.get("markets") or []
            cursor = raw.get("cursor") or ""
            if not cursor:
                break
        for m in markets:
            try:
                close_ms = int(datetime.fromisoformat(
                    m["close_time"].replace("Z", "+00:00")).timestamp() * 1000)
                strike = float(m["floor_strike"])
                bid = float(m["yes_bid_dollars"])
                ask = float(m["yes_ask_dollars"])
            except Exception:
                continue
            if (close_ms <= now_ms - 5 * 60 * 1000
                    or close_ms > now_ms + 3 * 3600 * 1000
                    or abs(strike - spot) / spot > 0.03):
                continue
            minutes = (close_ms - now_ms) / 60000
            tau = max(minutes / (365 * 24 * 60), 1 / (365 * 24 * 60))
            sigma = max(vol, 0.05)
            d2 = (math.log(spot / strike) - sigma * sigma / 2 * tau) \
                / (sigma * math.sqrt(tau))
            model_p = _ncdf(d2)
            mid = (bid + ask) / 2
            yes_edge, no_edge = model_p - mid, (1 - model_p) - (1 - mid)
            side = "YES" if yes_edge >= no_edge else "NO"
            net = max(yes_edge, no_edge) - 0.05
            spread = ask - bid
            vol24 = float(m.get("volume_24h_fp") or 0)
            out.append({
                "ticker": m.get("ticker"), "series": series,
                "title": m.get("title"), "strike": strike,
                "closeTime": m.get("close_time"),
                "minutes": round(minutes, 1), "yesBid": bid, "yesAsk": ask,
                "mid": round(mid, 4), "spread": round(spread, 4),
                "volume24h": vol24,
                "openInterest": float(m.get("open_interest_fp") or 0),
                "modelP": round(model_p, 4), "side": side,
                "netEdgePp": round(net * 100, 2),
                "tier": ("HIGH" if net >= 0.15 else "MEDIUM" if net >= 0.10
                         else "LOW" if net >= 0.05 else "WATCH"),
                "value": bool(minutes > 5 and spread <= 0.1 and vol24 > 0
                              and net >= 0.05)})
    out.sort(key=lambda k: (not k["value"], -k["netEdgePp"], k["minutes"]))
    return out[:40]


def _score(title):
    t = " " + title.lower() + " "
    pos = sum(w in t for w in ("bull", "rally", "surge", "breakout",
                               "inflow", "approval", "adoption", "demand",
                               "soar", "jump"))
    neg = sum(w in t for w in ("bear", "crash", "plunge", "sell-off",
                               "hack", "lawsuit", "crackdown", "outflow",
                               "liquidation", "drop", "decline"))
    high = any(w in t for w in ("fed", "federal reserve", "cpi",
                                "inflation", "interest rate", "etf", "sec",
                                "hack", "liquidation", "treasury", "powell",
                                "tariff", "regulation"))
    return {"signal": "positive" if pos > neg else
            "negative" if neg > pos else "neutral",
            "impact": 3 if high and pos + neg else
            2 if high or pos + neg else 1}


def _clean(s):
    s = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", s or "", flags=re.S)
    s = (s.replace("&amp;", "&").replace("&quot;", '"')
          .replace("&#39;", "'").replace("&apos;", "'")
          .replace("&lt;", "<").replace("&gt;", ">"))
    return re.sub(r"<[^>]+>", "", s).strip()


def news():
    rows = []
    for name, url in FEEDS:
        try:
            xml = _get(url)
        except Exception:
            continue
        for item in re.findall(r"<item(?:\s[^>]*)?>(.*?)</item>", xml,
                               re.S)[:12]:
            def tag(t):
                m = re.search(r"<%s(?:\s[^>]*)?>(.*?)</%s>" % (t, t),
                              item, re.S)
                return _clean(m.group(1)) if m else ""
            title = tag("title")
            if title:
                rows.append({"title": title, "link": tag("link"),
                             "published": tag("pubDate"), "source": name,
                             **_score(title)})
    return rows[:24]


def _ema(vals, span):
    if not vals:
        return None
    a = 2 / (span + 1)
    out = vals[0]
    for v in vals[1:]:
        out = a * v + (1 - a) * out
    return out


def _rsi(vals, period=14):
    if len(vals) <= period:
        return None
    tail = vals[-(period + 1):]
    gains = sum(max(tail[i] - tail[i - 1], 0) for i in range(1, len(tail)))
    losses = sum(max(tail[i - 1] - tail[i], 0) for i in range(1, len(tail)))
    if losses == 0:
        return 100
    return 100 - 100 / (1 + (gains / period) / (losses / period))


def build_seed():
    """Return fresh seed dict, or cached one younger than 5 min.
    Raises on fetch failure so caller can fall back."""
    try:
        cached = json.load(open(CACHE))
        if time.time() * 1000 - cached["asOf"] < 5 * 60 * 1000:
            return cached
    except Exception:
        pass
    ticker = _json(BINANCE + "/api/v3/ticker/24hr?symbol=BTCUSD")
    spot = float(ticker["lastPrice"])
    minute = _klines("1m", 500)
    daily = _klines("1d", 220)
    closes = [b["c"] for b in daily]
    rets = [math.log(closes[i] / closes[i - 1])
            for i in range(1, len(closes)) if closes[i - 1] > 0]
    def std(v):
        if len(v) < 2:
            return 0.0
        m = sum(v) / len(v)
        return math.sqrt(sum((x - m) ** 2 for x in v) / len(v))
    vol30 = std(rets[-30:]) * math.sqrt(365)
    fib = detect_bounce_fib(minute, spot)
    kal = kalshi_lens(spot, vol30)
    kal15 = [k for k in kal if k["series"] == "KXBTC15M"][:2]
    kald = sorted([k for k in kal if k["series"] != "KXBTC15M"],
                  key=lambda k: abs(k["strike"] - spot))[:6]
    nw = news()
    # levels-lite: prior day/week/month + round numbers near spot
    levels = []
    if len(daily) >= 2:
        levels += [("Prior day high", daily[-2]["h"]),
                   ("Prior day low", daily[-2]["l"])]
    if len(daily) >= 8:
        wk = daily[-8:-1]
        levels += [("Prior week high", max(b["h"] for b in wk)),
                   ("Prior week low", min(b["l"] for b in wk))]
    if len(daily) >= 32:
        mo = daily[-32:-1]
        levels += [("Prior month high", max(b["h"] for b in mo)),
                   ("Prior month low", min(b["l"] for b in mo))]
    base = math.floor((spot - 15000) / 2500) * 2500
    p = base
    while p <= spot + 15000:
        if p > 0:
            levels.append(("Round %dk" % round(p / 1000), float(p)))
        p += 2500
    levels = sorted(
        [{"label": l, "price": round(v),
          "distancePct": round((v - spot) / spot * 100, 2)}
         for l, v in levels],
        key=lambda x: abs(x["distancePct"]))[:8]
    tech = {"rsi14": _rsi(closes), "ema20": _ema(closes, 20),
            "ema50": _ema(closes, 50), "ema200": _ema(closes, 200),
            "realizedVol30": round(vol30, 4)}
    e20, e50, e200 = tech["ema20"] or spot, tech["ema50"] or spot, \
        tech["ema200"] or spot
    trend = ("TREND UP" if spot > e20 > e50 > e200 else
             "TREND DOWN" if spot < e20 < e50 < e200 else "RANGE")
    alerts = []
    if fib["active"] and fib["status"] in ("confirmed", "double_rejection",
                                           "approaching"):
        alerts.append({
            "severity": "HIGH" if fib["status"] != "approaching" else "MEDIUM",
            "type": "BOUNCE FIB",
            "text": "Bounce Fib %s — confirmation line $%s (drop $%s → $%s)."
                    % (fib["status"].replace("_", " "),
                       format(fib["confirmationLine"], ",.0f"),
                       format(fib["high"], ",.0f"),
                       format(fib["low"], ",.0f"))})
    seed = {
        "asOf": int(time.time() * 1000),
        "source": "Market Vision builder light seed (Binance US / Kalshi "
                  "public / RSS, 5-min cache) — standalone companion paused",
        "btc": {"spot": round(spot),
                "high24h": float(ticker["highPrice"]),
                "low24h": float(ticker["lowPrice"]),
                "change24hPct": round(float(ticker["priceChangePercent"]), 2)},
        "regime": {"label": trend + " / NORMAL VOL",
                   "parts": {"trend": trend, "vol": "NORMAL VOL",
                             "risk": "BTC-SPECIFIC"},
                   "reasons": ["Price %s EMA20 · %s"
                               % ("above" if spot >= e20 else "below",
                                  round(e20)),
                               "30d realized vol %.1f%% annualized"
                               % (vol30 * 100)]},
        "bounceFib": fib, "levels": levels, "technicals": tech,
        "macro": [], "news": nw[:12],
        "newsCounts": {
            "positive": sum(r["signal"] == "positive" for r in nw),
            "negative": sum(r["signal"] == "negative" for r in nw),
            "neutral": sum(r["signal"] == "neutral" for r in nw),
            "impact3": sum(r["impact"] == 3 for r in nw)},
        "kalshi": kal15 + kald, "backtest": None, "alerts": alerts,
        "sources": ["Binance US", "Kalshi", "CoinDesk", "Cointelegraph",
                    "Decrypt"],
        "disclaimer": "Analysis only. Historical tendencies and proxy fair "
                      "values are not predictions or trade instructions. "
                      "No trades are placed.",
    }
    try:
        json.dump(seed, open(CACHE, "w"))
    except Exception:
        pass
    return seed


if __name__ == "__main__":
    s = build_seed()
    print("seed asOf", s["asOf"], "spot", s["btc"]["spot"],
          "fib", s["bounceFib"]["status"], "kalshi", len(s["kalshi"]),
          "news", len(s["news"]))
