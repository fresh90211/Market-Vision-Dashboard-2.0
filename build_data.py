#!/usr/bin/env python3
"""Market Vision GitHub builder (Smackers pattern).

Refreshes site/data.json and (with --push) pushes it to
fresh90211/Market-Vision-Dashboard via the github connector snapshot push.
Keys never enter the repo: Finnhub quotes are fetched here via the
custom.finnhub connector helper (surrogate credential) and only quote
values land in data.json.

Modes:
  build_data.py                tape+price refresh only (Finnhub + Hyperliquid mids)
  build_data.py --state-file F full engine re-seed from an artifact getstate JSON dump
  add --refresh after --state-file to re-seed then live tape/bounce refresh in one run
  add --push to publish data.json (and index.html/README.md when changed)
"""
import json, os, re, subprocess, sys, time, urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
SITE = os.path.join(BASE, "site")
DATA = os.path.join(SITE, "data.json")
SYNC = os.path.join(BASE, "site.muse-github-snapshot-sync.json")
OWNER, REPO, BRANCH = "fresh90211", "Market-Vision-Dashboard-2.0", "main"
SYMS = ["SPY", "QQQ", "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "TSLA"]
# Railway seed light mode: skip Tradier chain blocks + news that
# OOM/timeout a small container; prior blocks kept age-labeled.
LIGHT = os.environ.get("MV_SEED_LIGHT") == "1"

def _norm_candle(c, ratio=1.0):
    """Normalize a raw proxy candle; None if unusable. Missing volume -> 0
    (Hyperliquid drops/429s can yield partial candles; never crash a build)."""
    try:
        return {"t": int(c["t"]), "o": float(c["o"]) * ratio,
                "h": float(c["h"]) * ratio, "l": float(c["l"]) * ratio,
                "c": float(c["c"]) * ratio,
                "v": float(c.get("v") or 0)}
    except Exception:
        return None


def finnhub():
    key = os.environ.get("FINNHUB_API_KEY")
    if key:  # GitHub Actions: direct REST with repo secret
        out = {}
        for sym in SYMS:
            try:
                req = urllib.request.Request(
                    "https://finnhub.io/api/v1/quote?symbol=%s&token=%s"
                    % (sym, key))
                with urllib.request.urlopen(req, timeout=20) as f:
                    out[sym] = json.load(f)
            except Exception as e:
                out[sym] = {"error": str(e)}
        return out
    r = subprocess.run(["python3", os.path.expanduser(
        "~/workspace/custom-connectors/custom.finnhub/bin/finnhub_quote.py")] + SYMS,
        capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError("finnhub helper failed: " + r.stderr.strip()[:300])
    return json.loads(r.stdout)


_CANDLE_CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "candle_cache.json")
def hl_candles_cached(coin, start_ms, end_ms, interval="1m"):
    """Incremental candle fetch (Fresh Dec 16 throttle): Hyperliquid budget is
    1200 weight/min/IP; candleSnapshot weighs 20 + 1/60 candles. Re-pulling
    history every build blew the budget and caused 429s/truncation. Cache raw
    candles on disk; each build fetches only since the last cached minute
    (2-min overlap) and merges. Same candles into the engine, ~10x less weight."""
    try:
        cache = json.load(open(_CANDLE_CACHE))
    except Exception:
        cache = {}
    key = coin + "|" + interval
    by_t = {int(k): v for k, v in (cache.get(key) or {}).items()}
    fetch_from = start_ms
    if by_t and min(by_t) <= start_ms + 3600000:
        fetch_from = max(start_ms, max(by_t) - 120000)
    if fetch_from < end_ms:
        for _try in range(3):
            try:
                req = urllib.request.Request("https://api.hyperliquid.xyz/info",
                    data=json.dumps({"type": "candleSnapshot", "req": {"coin": coin,
                        "interval": interval, "startTime": fetch_from,
                        "endTime": end_ms}}).encode(),
                    headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=20) as f:
                    for c in (json.load(f) or []):
                        by_t[c["t"]] = c
                break
            except Exception:
                time.sleep(3 * (_try + 1))
    cutoff = end_ms - 3 * 86400000
    by_t = {t: c for t, c in by_t.items() if t >= cutoff}
    cache[key] = {str(t): c for t, c in by_t.items()}
    try:
        json.dump(cache, open(_CANDLE_CACHE, "w"))
    except Exception:
        pass
    return [by_t[t] for t in sorted(by_t) if start_ms - 3600000 <= t <= end_ms]


def hl_candles(coin, interval, hours):
    now = int(time.time() * 1000)
    d = hl_candles_cached(coin, now - hours * 3600 * 1000, now, interval)
    return [[n["t"], n["o"], n["h"], n["l"], n["c"], n["v"]] for n in (_norm_candle(c) for c in (d or [])) if n]


def hl_mids():
    req = urllib.request.Request("https://api.hyperliquid.xyz/info",
        data=json.dumps({"type": "allMids", "dex": "xyz"}).encode(),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as f:
        m = json.load(f)
    return {"ES": float(m["xyz:SP500"]), "NQ": float(m["xyz:XYZ100"])}


def seed_from_state(path):
    d = json.load(open(path))["data"]
    p = json.loads(d["payloadJson"])
    for i in p["instruments"]:
        for k in ("candles1m", "candles5m", "ema9_1m", "ema21_1m", "vwapSeries"):
            i.pop(k, None)
    old = json.load(open(DATA)) if os.path.exists(DATA) else {"build": 0}
    p["engineAsOf"] = p.get("asOf")
    if (old.get("payload") or {}).get("btcSeed"):
        p["btcSeed"] = old["payload"]["btcSeed"]
    if (old.get("payload") or {}).get("greeks"):
        p["greeks"] = old["payload"]["greeks"]  # hourly Tradier block survives re-seed
    if (old.get("payload") or {}).get("gexWalls"):
        p["gexWalls"] = old["payload"]["gexWalls"]  # Webull walls survive re-seed
    prev_bounce = {i["symbol"]: i.get("bounce") for i in
                   (old.get("payload") or {}).get("instruments", [])}
    for i in p["instruments"]:
        if prev_bounce.get(i["symbol"]):
            i["bounce"] = prev_bounce[i["symbol"]]  # state-change tracking survives re-seed
    return {"build": old.get("build", 0) + 1, "payload": p, "pnl": d["pnl"],
            "todayStats": d["outcomes"]["todayStats"], "log": d["log"][:8]}


def refresh_tape(data):
    q = finnhub()
    quotes = [{"symbol": s, "price": q[s]["c"], "change": q[s]["d"],
               "changePct": q[s]["dp"], "dayHigh": q[s]["h"], "dayLow": q[s]["l"],
               "dayOpen": q[s]["o"], "prevClose": q[s]["pc"],
               "quoteAt": q[s]["t"] * 1000, "error": None} for s in SYMS
              if isinstance(q.get(s), dict) and q[s].get("c") is not None]
    # Finnhub websocket volume (collector state; absent/stale = neutral, never faked)
    vol = None
    vpath = os.path.join(BASE, "volume_state.json")
    if os.path.exists(vpath):
        try:
            v = json.load(open(vpath))
            if time.time() * 1000 - v.get("updatedAt", 0) <= 180_000:
                vol = v
        except Exception:
            vol = None
    for x in quotes:
        vs = (vol or {}).get("symbols", {}).get(x["symbol"])
        x["volume"] = vs if vs and vs.get("prints") else None  # SPY silent on free WS feed -> —
    p = data["payload"]
    p["cross"]["tape"] = {"ok": bool(quotes), "fetchedAt": int(time.time() * 1000),
                          "quoteAt": max((x["quoteAt"] for x in quotes), default=None),
                          "quotes": quotes, "error": None if quotes else "no quotes",
                          "volumeSource": "Finnhub websocket trades" if vol else None,
                          "volumeConnectedAt": (vol or {}).get("connectedAt")}
    mag = [x for x in quotes if x["symbol"] not in ("SPY", "QQQ")]
    if mag:
        up = sum(1 for x in mag if x["changePct"] > 0.05)
        down = sum(1 for x in mag if x["changePct"] < -0.05)
        p["cross"]["mag7"].update(up=up, down=down, flat=len(mag) - up - down,
                                  total=len(mag), source="Finnhub real-time")
    try:
        mids = hl_mids()
        for i in p["instruments"]:
            if i["symbol"] in mids:
                i["price"] = mids[i["symbol"]]
            try:  # live proxy candles for charts (public, no key)
                i["candles1m"] = hl_candles(i["proxyCoin"], "1m", 2)[-90:]
                i["candles5m"] = hl_candles(i["proxyCoin"], "5m", 8)[-72:]
                closes = [c[4] for c in i["candles1m"]]
                def ema_series(vals, n):
                    k, out, e = 2 / (n + 1), [], None
                    for v in vals:
                        e = v if e is None else v * k + e * (1 - k)
                        out.append(round(e, 2))
                    return out
                i["emaSeries9"] = ema_series(closes, 9)
                i["emaSeries21"] = ema_series(closes, 21)
            except Exception as e:
                print("candles failed", i["symbol"], e)
    except Exception as e:  # keep last prices, labeled by snapshot age on page
        print("hyperliquid mids failed:", e)
    for x in quotes:
        if x["symbol"] == "SPY":
            p["cross"]["spyPct"] = x["changePct"]
        if x["symbol"] == "QQQ":
            p["cross"]["qqqPct"] = x["changePct"]
    if mag:
        p["cross"]["mag7"]["moves"] = [{"symbol": x["symbol"], "price": x["price"],
            "changePct": x["changePct"]} for x in mag]
    try:
        from zoneinfo import ZoneInfo
        from datetime import datetime
        p["session"]["etClock"] = datetime.now(ZoneInfo("America/New_York")).strftime("%-I:%M %p ET")
    except Exception:
        pass
    for _i in p["instruments"]:
        for _fn in (recompute_orb, recompute_bounce):
            try:
                _fn(_i)
            except Exception as e:  # degraded layer, never kill the build
                print(_fn.__name__, "failed (degraded, prior values kept)",
                      _i.get("symbol"), e)
        _i.pop("_sessionCandles", None)
    try:
        build_mag7(data, quotes)
    except Exception as e:
        print("mag7 build failed:", e)
    build_session_clock(data)
    recompute_derived(data)
    try:
        merge_exact_cme(data)
    except Exception as e:  # exact layer degraded, proxy estimate stands
        print("exact CME merge failed (keeping proxy estimate):", e)
    try:
        build_gex_walls(data)
    except Exception as e:
        print("gex walls load failed (keeping prior block, age-labeled):", e)
    try:
        build_greeks(data)
    except Exception as e:
        print("greeks build failed (keeping prior block, age-labeled):", e)
    try:
        build_biotech_flow(data)
    except Exception as e:
        print("biotech flow failed (keeping prior block):", e)
    try:
        build_stocks_on_watch(data)
    except Exception as e:
        print("stocks on watch failed (keeping prior block):", e)
    build_day_brief(data)
    build_catalysts(data)
    try:
        build_moc(data)
    except Exception as e:  # fail-open: keep prior moc block, never kill build
        print("moc build failed (keeping prior block):", e)
    build_btc_seed(data)
    p["asOf"] = int(time.time() * 1000)
    data["build"] = data.get("build", 0) + 1
    return data


GRADE_BAND = {"A": (15, 20), "B": (8, 12), "C": (3, 5)}

def yahoo_anchor(sym):
    import urllib.parse
    u = ("https://query1.finance.yahoo.com/v8/finance/chart/"
         + urllib.parse.quote(sym) + "?interval=1m&range=1d")
    req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=15) as f:
        m = json.load(f)["chart"]["result"][0]["meta"]
    return float(m["regularMarketPrice"]), int(m["regularMarketTime"]) * 1000


def recompute_orb(i):
    """Recompute ORB confirmation/extension from today's full 1m proxy
    candles (seed state goes stale; NQ confirmed 12:05 PM ET Dec 14 while
    seed still said TESTING 0/2 with price 200+ pts through the low)."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    o = i.get("orb") or {}
    if not o.get("high") or not o.get("low"):
        return
    px, dec = i["price"], (1 if i["symbol"] == "ES" else 0)
    o["distToHigh"] = round(px - o["high"], dec)
    o["distToLow"] = round(px - o["low"], dec)
    rng = o["range"] or (o["high"] - o["low"])
    try:
        et = ZoneInfo("America/New_York")
        now_et = datetime.now(et)
        start = int(now_et.replace(hour=9, minute=25, second=0, microsecond=0).timestamp() * 1000)
        # Chunked backfill (Fresh Dec 16): one big request truncates/429s and
        # the ORB rescan never runs. 30m chunks, merge whatever lands; the
        # full-session rescan below then logs confirmation retroactively.
        end_ms = int(time.time() * 1000)
        raw = hl_candles_cached(i["proxyCoin"], start, end_ms)
        candles = [n for n in (_norm_candle(c) for c in raw) if n and n["t"] >= start]
        if not candles:
            raise RuntimeError("no session candles landed")
        i["_sessionCandles"] = candles
    except Exception as e:
        print("orb scan failed", i["symbol"], e)
        # Never regress a known ORB read to NO DATA on a failed fetch:
        # carry the previous build's ORB block for this symbol.
        try:
            old = json.load(open(DATA))
            for oi in (old.get("payload") or {}).get("instruments", []):
                if oi.get("symbol") == i["symbol"] and oi.get("orb") and \
                        "NO DATA" not in (oi["orb"].get("statusLabel") or ""):
                    i["orb"] = oi["orb"]
        except Exception:
            pass
        return
    # ORB range must be TODAY's 9:30-9:45 window (Fresh Dec 22: seed carried
    # Dec 16 range forward, cards read IN PLAY on a completed ORB).
    orb_start = int(now_et.replace(hour=9, minute=30, second=0, microsecond=0).timestamp() * 1000)
    orb_end = orb_start + 15 * 60000
    orb_bars = [c for c in candles if orb_start <= c["t"] < orb_end]
    if len(orb_bars) >= 10:
        stale = not o.get("markedAt") or abs(o["markedAt"] - orb_end) > 3600000
        o["high"] = round(max(float(c["h"]) for c in orb_bars), dec)
        o["low"] = round(min(float(c["l"]) for c in orb_bars), dec)
        o["mid"] = round((o["high"] + o["low"]) / 2, dec)
        o["range"] = round(o["high"] - o["low"], dec)
        rng = o["range"]
        o["markedAt"] = orb_end
        o["isCurrentSession"] = True
        o["dateLabel"] = now_et.strftime("%a, %b %-d 9:30–9:45 AM ET")
        o["distToHigh"] = round(px - o["high"], dec)
        o["distToLow"] = round(px - o["low"], dec)
        for side, sign in (("upTargets", 1), ("downTargets", -1)):
            base = o["high"] if sign > 0 else o["low"]
            o[side] = [{"multiple": m, "price": round(base + sign * rng * m, dec),
                        "reached": False} for m in (0.5, 1, 1.5, 2)]
        o["targetUpHalf"] = o["upTargets"][0]["price"]
        o["targetUp1"] = o["upTargets"][1]["price"]
        o["targetDownHalf"] = o["downTargets"][0]["price"]
        o["targetDown1"] = o["downTargets"][1]["price"]
        if stale:
            for k in ("confirmedAt", "confirmationPrice", "completedAt",
                      "outcome", "extremePrice", "events"):
                o.pop(k, None)
            o["attempt"] = 0; o["direction"] = 0; o["confirmCount"] = 0
            o["phase"] = "armed"; o["inPlay"] = True
            o["statusLabel"] = o["state"] = "ORB IN PLAY — levels marked, awaiting confirmation"
            o["detail"] = "Levels marked 9:45 AM ET; awaiting two healthy candles."
            o["maxExtensionPts"] = None; o["currentExtensionPts"] = None
            o["extensionMultiple"] = None; o["confirmCandles"] = []
            o["confirmDirection"] = 0
    def healthy(c, direction):
        op, hi, lo, cl = (float(c[k]) for k in ("o", "h", "l", "c"))
        if hi - lo <= 0 or abs(cl - op) / (hi - lo) < 0.60:
            return False
        return (cl < op and op < o["low"] and cl < o["low"]) if direction < 0 else \
               (cl > op and op > o["high"] and cl > o["high"])
    marked = o.get("markedAt") or (start + 20 * 60000)
    found = None
    for direction in (-1, 1):
        run = []
        for c in candles:
            if c["t"] < marked:
                continue
            run = run + [c] if healthy(c, direction) else []
            if len(run) >= 2:
                found = (direction, run[-2:])
                break
        if found:
            break
    if found:
        direction, pair = found
        o["direction"] = direction
        o["confirmCount"] = 2
        o["confirmDirection"] = direction
        if not o.get("confirmedAt") or abs((o.get("confirmDirection") or 0)) != 1:
            o["confirmedAt"] = pair[-1]["t"] + 60000
            o["confirmationPrice"] = float(pair[-1]["c"])
        o["confirmCandles"] = [{"at": c["t"], "close": float(c["c"]),
            "bodyPct": round(abs(float(c["c"]) - float(c["o"])) /
                             max(1e-9, float(c["h"]) - float(c["l"])) * 100)}
            for c in pair]
        o["confirmQuality"] = ("Confirmation quality — bodies " +
            " / ".join(f"{c['bodyPct']}%" for c in o["confirmCandles"]) +
            " of range (builder candle scan)")
        extreme = (min(float(c["l"]) for c in candles) if direction < 0
                   else max(float(c["h"]) for c in candles))
        ext_pts = (o["low"] - extreme) if direction < 0 else (extreme - o["high"])
        o["extremePrice"] = extreme
        o["maxExtensionPts"] = round(max(0, ext_pts), dec)
        cur = (o["low"] - px) if direction < 0 else (px - o["high"])
        o["currentExtensionPts"] = round(cur, dec)
        o["extensionMultiple"] = round(max(0, ext_pts) / rng, 2) if rng else None
        o["targetMultipleReached"] = (1 if o["extensionMultiple"] >= 1 else
                                      0.5 if o["extensionMultiple"] >= 0.5 else None)
        for t in (o.get("downTargets") if direction < 0 else o.get("upTargets")) or []:
            t["reached"] = bool(extreme <= t["price"]) if direction < 0 else bool(extreme >= t["price"])
        word = "DOWN" if direction < 0 else "UP"
        when = datetime.fromtimestamp(o["confirmedAt"] / 1000, et).strftime("%-I:%M %p ET")
        if o["extensionMultiple"] >= 1:
            o["statusLabel"] = o["state"] = f"ORB COMPLETE {word} — PLAYED OUT · DONE"
            o["phase"] = "complete"; o["inPlay"] = False
            o["outcome"] = f"1x extension reached (max {o['extensionMultiple']}x)"
            o["detail"] = (f"Confirmed {word.lower()} {when} (two healthy 1m candles, builder scan); "
                           f"1x range extension reached — ORB play finished, don't chase it as an ORB trade.")
        else:
            o["statusLabel"] = o["state"] = f"ORB CONFIRMED {word} — IN PLAY"
            o["phase"] = "confirmed"; o["inPlay"] = True
            o["detail"] = (f"Confirmed {word.lower()} {when} (two healthy 1m candles, builder scan); "
                           f"max extension {o['extensionMultiple']}x range so far.")
    elif px < o["low"] or px > o["high"]:
        # Sustained beyond line but no healthy pair in data: say so honestly.
        direction = -1 if px < o["low"] else 1
        o["direction"] = direction
        cur = (o["low"] - px) if direction < 0 else (px - o["high"])
        o["currentExtensionPts"] = round(cur, dec)
        o["extensionMultiple"] = round(max(0, cur) / rng, 2) if rng else None
        o["statusLabel"] = ("ORB BEYOND LOW — confirmation missed/unconfirmed"
                            if direction < 0 else "ORB BEYOND HIGH — confirmation missed/unconfirmed")
        o["detail"] = ("Price is sustained beyond the ORB line but no two consecutive healthy "
                       "1m candles printed in the proxy data — flagged honestly, not confirmed.")


def _ema_last(vals, n):
    if not vals:
        return None
    k, e = 2 / (n + 1), vals[0]
    for v in vals[1:]:
        e = v * k + e * (1 - k)
    return e


def recompute_zones(i, sess, atr, dec, now_ms):
    """Supply/demand zones from proxy candles (Fresh Dec 14 12:43 PM ET).

    Base consolidation (3x 5m candles, tight range) + strong departure
    (>=0.6 ATR close beyond base within 2 candles). Demand = base before
    an up-departure, supply = base before a down-departure. Freshness:
    untested / tested xN / broken (close through far side). Proxy-derived,
    uncalibrated proposal — grade forward, never a CME level claim.
    """
    # aggregate session 1m -> 5m
    buckets = {}
    for c in sess:
        k = c["t"] - c["t"] % 300000
        b = buckets.setdefault(k, {"t": k, "o": c["o"], "h": c["h"],
                                   "l": c["l"], "c": c["c"]})
        b["h"] = max(b["h"], c["h"]); b["l"] = min(b["l"], c["l"]); b["c"] = c["c"]
    c5 = [buckets[k] for k in sorted(buckets)]
    px = i["price"]
    found = []
    for ix in range(len(c5) - 4):
        base = c5[ix:ix + 3]
        hi = max(c["h"] for c in base); lo = min(c["l"] for c in base)
        if hi - lo > 1.3 * atr or hi - lo <= 0:
            continue
        dep = c5[ix + 3:ix + 5]
        up = max(c["c"] for c in dep) - hi
        dn = lo - min(c["c"] for c in dep)
        if up >= 0.6 * atr and up > dn:
            kind, strength = "demand", up / atr
        elif dn >= 0.6 * atr:
            kind, strength = "supply", dn / atr
        else:
            continue
        created = dep[-1]["t"] + 300000
        after = [c for c in sess if c["t"] >= created]
        tests = sum(1 for c in after if c["l"] <= hi and c["h"] >= lo)
        # count distinct test episodes (entries into zone), not minutes
        episodes, inside = 0, False
        for c in after:
            now_in = c["l"] <= hi and c["h"] >= lo
            if now_in and not inside:
                episodes += 1
            inside = now_in
        broken = any((c["c"] < lo) if kind == "demand" else (c["c"] > hi)
                     for c in after)
        found.append({"kind": kind, "low": round(lo, dec), "high": round(hi, dec),
                      "mid": round((lo + hi) / 2, dec), "createdAt": created,
                      "strengthAtr": round(strength, 2),
                      "freshness": "broken" if broken else
                                   ("untested" if episodes == 0 else f"tested x{episodes}"),
                      "tests": episodes, "broken": broken})
    # 1m bases too (5-candle base, tighter) — trend days form few 5m bases
    for ix in range(len(sess) - 8):
        base = sess[ix:ix + 5]
        hi = max(c["h"] for c in base); lo = min(c["l"] for c in base)
        if hi - lo > 0.7 * atr or hi - lo <= 0:
            continue
        dep = sess[ix + 5:ix + 8]
        up = max(c["c"] for c in dep) - hi
        dn = lo - min(c["c"] for c in dep)
        if up >= 0.6 * atr and up > dn:
            kind, strength = "demand", up / atr
        elif dn >= 0.6 * atr:
            kind, strength = "supply", dn / atr
        else:
            continue
        created = dep[-1]["t"] + 60000
        after = [c for c in sess if c["t"] >= created]
        episodes, inside = 0, False
        for c in after:
            now_in = c["l"] <= hi and c["h"] >= lo
            if now_in and not inside:
                episodes += 1
            inside = now_in
        broken = any((c["c"] < lo) if kind == "demand" else (c["c"] > hi) for c in after)
        found.append({"kind": kind, "low": round(lo, dec), "high": round(hi, dec),
                      "mid": round((lo + hi) / 2, dec), "createdAt": created,
                      "strengthAtr": round(strength, 2), "timeframe": "1m",
                      "freshness": "broken" if broken else
                                   ("untested" if episodes == 0 else f"tested x{episodes}"),
                      "tests": episodes, "broken": broken})
    for z in found:
        z.setdefault("timeframe", "5m")
    # dedupe overlapping same-kind zones: keep strongest, then newest
    found.sort(key=lambda z: (z["strengthAtr"], z["createdAt"]), reverse=True)
    kept = []
    for z in found:
        if any(z["kind"] == k["kind"] and z["low"] <= k["high"] and z["high"] >= k["low"]
               for k in kept):
            continue
        kept.append(z)
    live = [z for z in kept if not z["broken"]]
    for z in live:
        z["distPts"] = round((z["low"] - px) if px < z["low"] else
                             (z["high"] - px) if px > z["high"] else 0, dec)
        z["inZone"] = z["low"] <= px <= z["high"]
    demand = sorted([z for z in live if z["kind"] == "demand" and z["high"] <= px + 0.1 * atr],
                    key=lambda z: abs(z["distPts"]))
    supply = sorted([z for z in live if z["kind"] == "supply" and z["low"] >= px - 0.1 * atr],
                    key=lambda z: abs(z["distPts"]))
    i["zones"] = {
        "demand": demand[:3], "supply": supply[:3],
        "nearestDemand": demand[0] if demand else None,
        "nearestSupply": supply[0] if supply else None,
        "all": sorted(live, key=lambda z: z["createdAt"])[-8:],
        "asOf": now_ms,
        "note": "Proxy-derived supply/demand (base + departure, 5m) — uncalibrated proposal, grade forward. Levels are proxy; futures estimate = proxy + shift.",
    }
    return i["zones"]


def recompute_bounce(i):
    """Countertrend bounce / mean-reversion alert layer (Fresh Dec 14).

    TREND SHORT can stay correct on the higher timeframe while a real
    bounce scalp sets up against it. This never flips the main signal:
    it flags distance off the session extreme, green-candle streaks,
    higher-low / sweep / BOS structure, and VWAP reclaim progress, with
    smaller size + tight invalidation. Proxy candles, analysis only.
    """
    from datetime import datetime
    from zoneinfo import ZoneInfo
    et = ZoneInfo("America/New_York")
    now_ms = int(time.time() * 1000)
    dec = 1 if i["symbol"] == "ES" else 0
    px = i["price"]
    raw = i.get("_sessionCandles") or []
    sess = [n for n in (_norm_candle(c) for c in raw) if n]
    def _arr(rows):
        out = []
        for c in rows or []:
            try:
                out.append({"t": int(c[0]), "o": float(c[1]), "h": float(c[2]),
                            "l": float(c[3]), "c": float(c[4]),
                            "v": float(c[5]) if len(c) > 5 and c[5] is not None else 0})
            except Exception:
                continue
        return out
    c1 = _arr(i.get("candles1m"))
    c5 = _arr(i.get("candles5m"))
    if not sess:
        sess = c1
    if not sess or not c1:
        return
    # --- live VWAP + EMAs (seed values freeze; recompute every build) ---
    tv = sum(((c["h"] + c["l"] + c["c"]) / 3) * (c.get("v") or 0) for c in sess)
    vv = sum((c.get("v") or 0) for c in sess)
    if vv > 0:
        i["vwap"] = round(tv / vv, dec)
        i["vwapSide"] = "above VWAP" if px >= i["vwap"] else "below VWAP"
        vb = i.get("vwapBands") or {}
        sigma = (vb.get("upper1") or 0) - (vb.get("vwap") or i["vwap"])
        if sigma > 0:
            vb.update(vwap=i["vwap"], distPts=round(px - i["vwap"], dec),
                      z=round((px - i["vwap"]) / sigma, 2),
                      upper1=round(i["vwap"] + sigma, dec),
                      lower1=round(i["vwap"] - sigma, dec),
                      upper2=round(i["vwap"] + 2 * sigma, dec),
                      lower2=round(i["vwap"] - 2 * sigma, dec))
            i["vwapBands"] = vb
    ema = i.setdefault("ema", {})
    for key, candles in (("m1", c1), ("m5", c5)):
        closes = [c["c"] for c in candles]
        if len(closes) >= 50:
            ema[key] = [round(_ema_last(closes, n), dec) for n in (9, 21, 50)]
    def stack(vals):
        if not vals or len(vals) < 3:
            return ema.get("stack5m", "")
        if px < vals[0] < vals[1] < vals[2]:
            return "bearish stack (price<9<21<50)"
        if px > vals[0] > vals[1] > vals[2]:
            return "bullish stack (price>9>21>50)"
        return "mixed / transitioning stack"
    if ema.get("m1"):
        ema["stack1m"] = stack(ema["m1"]) + (" — price bouncing" if len(c1) >= 6 and px > c1[-6]["c"] else "")
    if ema.get("m5"):
        ema["stack5m"] = stack(ema["m5"])
    # --- bounce direction: against the prevailing trend ---
    down_trend = "DOWN" in (i.get("regime") or "") or "SHORT" in (i.get("signal") or "")
    up_trend = "UP" in (i.get("regime") or "") or "LONG" in (i.get("signal") or "")
    if not (down_trend or up_trend):
        i["bounce"] = {"state": "NONE", "label": "No trend — no countertrend bounce layer",
                       "detail": "Regime is not trending; bounce layer stands down.",
                       "asOf": now_ms}
        return
    d = 1 if down_trend else -1  # bounce direction
    atr = (i.get("rangeAtr") or {}).get("atr5m") or (10 if dec else 50)
    extreme_c = min(sess, key=lambda c: c["l"]) if d > 0 else max(sess, key=lambda c: c["h"])
    extreme = extreme_c["l"] if d > 0 else extreme_c["h"]
    off = round((px - extreme) * d, dec)
    # recent extreme (last 60m) — the bounce is measured off the push low/high
    recent = [c for c in sess if c["t"] >= now_ms - 3600_000] or sess
    rec_c = min(recent, key=lambda c: c["l"]) if d > 0 else max(recent, key=lambda c: c["h"])
    rec_extreme = rec_c["l"] if d > 0 else rec_c["h"]
    off_recent = round((px - rec_extreme) * d, dec)
    def streak(candles, mins):
        closed = [c for c in candles if c["t"] + mins * 60000 <= now_ms]
        n = 0
        for c in reversed(closed):
            if (c["c"] - c["o"]) * d > 0:
                n += 1
            else:
                break
        return n, closed
    green1, closed1 = streak(c1, 1)
    green5, closed5 = streak(c5, 5)
    # swing structure on closed 1m (fractal, 2 bars each side)
    swings_lo, swings_hi = [], []
    for ix in range(2, len(closed1) - 2):
        w = closed1[ix - 2:ix + 3]
        if closed1[ix]["l"] == min(c["l"] for c in w):
            swings_lo.append(closed1[ix])
        if closed1[ix]["h"] == max(c["h"] for c in w):
            swings_hi.append(closed1[ix])
    higher_low = bool(d > 0 and len(swings_lo) >= 2 and
                      swings_lo[-1]["l"] > swings_lo[-2]["l"] and
                      swings_lo[-1]["t"] >= now_ms - 1800_000)
    lower_high = bool(d < 0 and len(swings_hi) >= 2 and
                      swings_hi[-1]["h"] < swings_hi[-2]["h"] and
                      swings_hi[-1]["t"] >= now_ms - 1800_000)
    hl = higher_low if d > 0 else lower_high
    hl_price = (swings_lo[-1]["l"] if higher_low else
                swings_hi[-1]["h"] if lower_high else None)
    # sweep: wick through prior swing extreme, close back inside (last 20m)
    sweep = None
    for ix, c in enumerate(closed1):
        if c["t"] < now_ms - 1200_000 or ix < 5:
            continue
        prior = closed1[max(0, ix - 30):ix]
        if d > 0 and c["l"] < min(x["l"] for x in prior) and c["c"] > min(x["l"] for x in prior):
            sweep = {"at": c["t"], "price": round(c["l"], dec),
                     "note": "liquidity sweep of prior low, closed back above"}
        if d < 0 and c["h"] > max(x["h"] for x in prior) and c["c"] < max(x["h"] for x in prior):
            sweep = {"at": c["t"], "price": round(c["h"], dec),
                     "note": "liquidity sweep of prior high, closed back below"}
    # BOS: close through most recent opposing swing
    bos = None
    if d > 0 and swings_hi and closed1 and closed1[-1]["c"] > swings_hi[-1]["h"]:
        bos = {"at": closed1[-1]["t"], "level": round(swings_hi[-1]["h"], dec),
               "note": "BOS up — closed above last lower high"}
    if d < 0 and swings_lo and closed1 and closed1[-1]["c"] < swings_lo[-1]["l"]:
        bos = {"at": closed1[-1]["t"], "level": round(swings_lo[-1]["l"], dec),
               "note": "BOS down — closed below last higher low"}
    # VWAP reclaim progress
    vwap = i.get("vwap")
    vwap_dist = round((px - vwap) * d, dec) if vwap else None  # >0 = reclaimed
    crossed = bool(vwap and any((c["c"] - vwap) * d > 0 for c in closed1[-15:]))
    if vwap_dist is not None and vwap_dist >= 0:
        vwap_state = "VWAP reclaimed"
    elif crossed:
        vwap_state = "VWAP reclaim attempted, not held"
    elif vwap_dist is not None and vwap_dist >= -0.5 * atr:
        vwap_state = "VWAP reclaim attempt in range"
    else:
        vwap_state = "no VWAP reclaim attempt yet"
    zones = recompute_zones(i, sess, atr, dec, now_ms)
    nd, ns = zones["nearestDemand"], zones["nearestSupply"]
    # bounce quality: recent extreme tested demand / supply overhead caps target
    demand_test = bool(nd and rec_extreme <= nd["high"] + 0.3 * atr and d > 0)
    supply_overhead = bool(ns and d > 0)
    # --- state machine ---
    watch_pts = max(0.75 * atr, 6 if dec else 25)
    structure_ok = bool(hl or sweep or bos)
    candles_ok = green1 >= 3 or green5 >= 2
    if off_recent < watch_pts and not candles_ok:
        state = "NONE"
    elif bos and candles_ok and off_recent >= watch_pts:
        state = "TRIGGERED"
    elif off_recent >= watch_pts and candles_ok and structure_ok:
        state = "ALERT"
    elif off_recent >= watch_pts or candles_ok:
        state = "WATCH"
    else:
        state = "NONE"
    prev = i.get("bounce") or {}
    # failed: was alerting, price made a fresh session extreme against bounce
    if prev.get("state") in ("ALERT", "TRIGGERED") and off <= 0:
        state = "FAILED"
    changed = prev.get("state") != state
    label = {"NONE": "No countertrend bounce",
             "WATCH": "COUNTERTREND BOUNCE — WATCH",
             "ALERT": "COUNTERTREND BOUNCE — ALERT",
             "TRIGGERED": "COUNTERTREND BOUNCE — TRIGGERED",
             "FAILED": "COUNTERTREND BOUNCE — FAILED"}[state]
    if d < 0:
        label = label.replace("BOUNCE", "DIP")
    buf = 3 if dec else 10
    inv = round((hl_price if hl_price is not None else rec_extreme) - d * buf, dec)
    risk_pts = round(abs(px - inv), dec)
    pv = 5 if dec else 2
    micros = max(1, min(2, int(100 // (risk_pts * pv)) if risk_pts else 1))
    tgt_pts = 10 if dec else 25
    target = round(px + d * tgt_pts, dec)
    if d > 0 and ns and px < ns["low"] < target:
        target = round(ns["low"], dec); tgt_pts = round(target - px, dec)
    if d < 0 and nd and px > nd["high"] > target:
        target = round(nd["high"], dec); tgt_pts = round(px - target, dec)
    trend_word = "TREND DOWN" if down_trend else "TREND UP"
    detail = (
        f"{off_recent} pts off the {'low' if d>0 else 'high'} "
        f"({fmt_et(rec_c['t'], et)} ET, session extreme {round(extreme, dec)}); "
        f"{green1} green 1m / {green5} green 5m closed candles; "
        f"{'higher low ' + str(round(hl_price, dec)) if higher_low else 'lower high ' + str(round(hl_price, dec)) if lower_high else 'no higher low yet'}; "
        f"{sweep['note'] if sweep else 'no sweep'}; "
        f"{bos['note'] if bos else 'no BOS yet'}; {vwap_state}"
        f"{' (' + str(abs(vwap_dist)) + ' pts from VWAP)' if vwap_dist is not None else ''}. "
        f"{'Bounce off demand zone ' + str(nd['low']) + '–' + str(nd['high']) + ' (' + nd['freshness'] + ') — higher-quality countertrend scalp. ' if demand_test else ''}"
        f"{'Supply overhead ' + str(ns['low']) + '–' + str(ns['high']) + ' (' + ns['freshness'] + ', ' + str(abs(ns['distPts'])) + ' pts up) caps the bounce target. ' if supply_overhead else ''}"
        f"Trend still {trend_word} until regime flips — scalp only, smaller size "
        f"({micros} micros), tight invalidation {inv}, first target {target} "
        f"({tgt_pts} pts). Never fade size into the trend.")
    i["bounce"] = {
        "state": state, "label": label, "direction": d, "detail": detail,
        "offExtremePts": off, "offRecentExtremePts": off_recent,
        "sessionExtreme": round(extreme, dec),
        "sessionExtremeAt": extreme_c["t"],
        "recentExtreme": round(rec_extreme, dec), "recentExtremeAt": rec_c["t"],
        "green1m": green1, "green5m": green5,
        "higherLow": higher_low, "lowerHigh": lower_high,
        "structureLevel": round(hl_price, dec) if hl_price is not None else None,
        "sweep": sweep, "bos": bos,
        "vwap": vwap, "vwapDistPts": vwap_dist, "vwapState": vwap_state,
        "invalidation": inv, "target": target, "targetPts": tgt_pts,
        "riskPts": risk_pts, "suggestedMicros": micros,
        "watchThresholdPts": round(watch_pts, dec),
        "stateChangedAt": now_ms if changed else prev.get("stateChangedAt", now_ms),
        "prevState": prev.get("state"), "asOf": now_ms,
        "demandTest": demand_test, "supplyOverhead": supply_overhead,
        "nearestDemand": nd, "nearestSupply": ns,
        "note": "Countertrend layer only — main signal/regime unchanged until engine flips it. Uncalibrated priors, proxy prices, analysis only.",
    }


def fmt_et(ms, et):
    from datetime import datetime
    return datetime.fromtimestamp(ms / 1000, et).strftime("%-I:%M %p")


MAG7_NAMES = ["AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "TSLA", "QQQ"]
MAG7_PROXY = {s: "xyz:" + s for s in MAG7_NAMES}
MAG7_PROXY["QQQ"] = "xyz:XYZ100"  # no xyz:QQQ; XYZ100 scaled to QQQ price


def _agg5(sess):
    buckets = {}
    for c in sess:
        k = c["t"] - c["t"] % 300000
        b = buckets.setdefault(k, {"t": k, "o": c["o"], "h": c["h"], "l": c["l"], "c": c["c"], "v": 0})
        b["h"] = max(b["h"], c["h"]); b["l"] = min(b["l"], c["l"]); b["c"] = c["c"]; b["v"] += (c.get("v") or 0)
    return [buckets[k] for k in sorted(buckets)]


def _mag_orb(n, sess, et, now_et):
    """15m ORB from scaled proxy 1m candles; same rules as index ORB."""
    from datetime import datetime
    def hm(ms):
        return datetime.fromtimestamp(ms / 1000, et).strftime("%H:%M")
    orb_c = [c for c in sess if "09:30" <= hm(c["t"]) < "09:45"]
    px = n["price"]
    if len(orb_c) < 10:
        n["orb"] = {"statusLabel": "ORB AWAITING DATA", "detail": "Opening-range candles unavailable from proxy feed — not faked from delayed data.",
                    "high": None, "low": None, "mid": None, "range": None, "direction": 0,
                    "confirmCount": 0, "inPlay": False, "dateLabel": now_et.strftime("%b %-d"),
                    "official": False, "downTargets": [], "upTargets": []}
        return
    hi = max(c["h"] for c in orb_c); lo = min(c["l"] for c in orb_c); rng = hi - lo
    marked = int(now_et.replace(hour=9, minute=45, second=0, microsecond=0).timestamp() * 1000)
    o = {"high": round(hi, 2), "low": round(lo, 2), "mid": round((hi + lo) / 2, 2),
         "range": round(rng, 2), "markedAt": marked, "dateLabel": now_et.strftime("%b %-d"),
         "official": now_et.strftime("%H:%M") >= "09:45",
         "distToHigh": round(px - hi, 2), "distToLow": round(px - lo, 2),
         "targetUpHalf": round(hi + .5 * rng, 2), "targetUp1": round(hi + rng, 2),
         "targetDownHalf": round(lo - .5 * rng, 2), "targetDown1": round(lo - rng, 2),
         "upTargets": [{"multiple": m, "price": round(hi + m * rng, 2), "reached": False} for m in (.5, 1)],
         "downTargets": [{"multiple": m, "price": round(lo - m * rng, 2), "reached": False} for m in (.5, 1)],
         "healthyRule": "Healthy = full body beyond the line, body ≥60% of candle; a mostly-wick/struggling candle does not count.",
         "events": []}
    def healthy(c, d):
        if c["h"] - c["l"] <= 0 or abs(c["c"] - c["o"]) / (c["h"] - c["l"]) < 0.60:
            return False
        return (c["c"] < c["o"] and c["o"] < lo and c["c"] < lo) if d < 0 else \
               (c["c"] > c["o"] and c["o"] > hi and c["c"] > hi)
    found = None
    for d in (-1, 1):
        run = []
        for c in sess:
            if c["t"] < marked:
                continue
            run = run + [c] if healthy(c, d) else []
            if len(run) >= 2:
                found = (d, run[-2:]); break
        if found:
            break
    if found:
        d, pair = found
        extreme = min(c["l"] for c in sess) if d < 0 else max(c["h"] for c in sess)
        ext = (lo - extreme) if d < 0 else (extreme - hi)
        o.update(direction=d, confirmDirection=d, confirmCount=2,
                 confirmedAt=pair[-1]["t"] + 60000, confirmationPrice=round(pair[-1]["c"], 2),
                 confirmCandles=[{"at": c["t"], "close": round(c["c"], 2),
                                  "bodyPct": round(abs(c["c"] - c["o"]) / max(1e-9, c["h"] - c["l"]) * 100)} for c in pair],
                 extremePrice=round(extreme, 2), maxExtensionPts=round(max(0, ext), 2),
                 currentExtensionPts=round((lo - px) if d < 0 else (px - hi), 2),
                 extensionMultiple=round(max(0, ext) / rng, 2) if rng else None,
                 pointsTraveled=round(abs(px - pair[-1]["c"]), 2))
        o["targetMultipleReached"] = 1 if o["extensionMultiple"] >= 1 else .5 if o["extensionMultiple"] >= .5 else None
        for t in (o["downTargets"] if d < 0 else o["upTargets"]):
            t["reached"] = bool(extreme <= t["price"]) if d < 0 else bool(extreme >= t["price"])
        o["confirmQuality"] = "Confirmation quality — bodies " + " / ".join(
            f"{c['bodyPct']}%" for c in o["confirmCandles"]) + " of range (proxy candle scan)"
        word = "DOWN" if d < 0 else "UP"
        when = datetime.fromtimestamp(o["confirmedAt"] / 1000, et).strftime("%-I:%M %p ET")
        if o["extensionMultiple"] >= 1:
            o.update(statusLabel=f"ORB COMPLETE {word} — PLAYED OUT · DONE", phase="complete", inPlay=False,
                     outcome=f"1x extension reached (max {o['extensionMultiple']}x)",
                     detail=f"Confirmed {word.lower()} {when} (two healthy 1m candles, scaled proxy scan); 1x range extension reached — ORB play finished, don't chase it as an ORB trade.")
        else:
            o.update(statusLabel=f"ORB CONFIRMED {word} — IN PLAY", phase="confirmed", inPlay=True,
                     outcome="in play",
                     detail=f"Confirmed {word.lower()} {when} (two healthy 1m candles, scaled proxy scan); max extension {o['extensionMultiple']}x range so far.")
    elif px < lo or px > hi:
        d = -1 if px < lo else 1
        cur = (lo - px) if d < 0 else (px - hi)
        o.update(direction=d, confirmCount=0, inPlay=False, phase="beyond",
                 currentExtensionPts=round(cur, 2),
                 extensionMultiple=round(max(0, cur) / rng, 2) if rng else None,
                 statusLabel="ORB BEYOND LOW — confirmation missed/unconfirmed" if d < 0 else "ORB BEYOND HIGH — confirmation missed/unconfirmed",
                 detail="Price is sustained beyond the ORB line but no two consecutive healthy 1m candles printed in the proxy data — flagged honestly, not confirmed.")
    else:
        o.update(direction=0, confirmCount=0, inPlay=False, phase="testing",
                 statusLabel="ORB TESTING — inside opening range",
                 detail="Price inside the 9:30–9:45 range; no confirmed break yet.")
    n["orb"] = o


MAG7_NEWS_KEYS = {"AAPL": ["apple", "aapl"], "MSFT": ["microsoft", "msft"],
    "NVDA": ["nvidia", "nvda"], "AMZN": ["amazon", "amzn"],
    "GOOGL": ["google", "alphabet", "googl"], "META": ["meta", "facebook"],
    "TSLA": ["tesla", "tsla"], "QQQ": ["qqq", "nasdaq-100", "nasdaq 100"]}


def mag7_news(sym, prev_news):
    if LIGHT:
        return prev_news or []
    """Finnhub company-news (free tier, tested Dec 14) filtered to
    headlines naming the company; fail-open to previous list."""
    try:
        from datetime import date, timedelta
        today = date.today()
        url = (f"https://finnhub.io/api/v1/company-news?symbol={sym}"
               f"&from={today - timedelta(days=2)}&to={today}")
        key = os.environ.get("FINNHUB_API_KEY")
        if key:
            req = urllib.request.Request(url + "&token=" + key)
            with urllib.request.urlopen(req, timeout=15) as r:
                items = json.load(r)
        else:
            sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
            from dynamic_credentials import (add_surrogate_to_request,
                                             read_json_response)
            req = urllib.request.Request(url)
            add_surrogate_to_request(req, "custom.finnhub",
                                     allowed_hosts=["finnhub.io"])
            with urllib.request.urlopen(req, timeout=15) as r:
                items = read_json_response(r)
        keys = MAG7_NEWS_KEYS.get(sym, [sym.lower()])
        out = []
        for x in items if isinstance(items, list) else []:
            h = (x.get("headline") or "").strip()
            if h and any(k in h.lower() for k in keys):
                out.append({"headline": h[:220], "source": x.get("source"),
                            "at": int(x.get("datetime") or 0) * 1000,
                            "url": x.get("url")})
            if len(out) >= 5:
                break
        return out or prev_news or []
    except Exception as e:
        print("mag7 news failed", sym, e)
        return prev_news or []


def build_mag7(data, quotes):
    """MAG-7 mode (Fresh Dec 14 1:16 PM ET): per-name cards + env.

    Price/day H-L: Finnhub real-time. Volume: Finnhub WS sampled prints.
    Candles/ORB/zones/bounce/VWAP/EMA: Hyperliquid xyz stock-perp 1m
    candles (real-time), scaled by Finnhub/proxy ratio so levels read in
    underlying dollars — labeled proxy, never underlying prints.
    Finnhub candle endpoint is 403 on free tier (tested Dec 14).
    Signal read is an uncalibrated builder proposal, analysis only.
    """
    from datetime import datetime
    from zoneinfo import ZoneInfo
    et = ZoneInfo("America/New_York"); now_et = datetime.now(et)
    now_ms = int(time.time() * 1000)
    qmap = {q["symbol"]: q for q in quotes}
    prev = {n["symbol"]: n for n in ((data["payload"].get("mag7") or {}).get("names") or [])}
    goal = (data.get("pnl") or {}).get("settings", {}).get("goal", 500)
    cap = (data.get("pnl") or {}).get("settings", {}).get("perTradeCap", 100)
    start = int(now_et.replace(hour=9, minute=25, second=0, microsecond=0).timestamp() * 1000)
    names = []
    for sym in MAG7_NAMES:
        q = qmap.get(sym)
        if not q:
            continue
        n = {"symbol": sym, "dec": 2, "price": q["price"], "change": q["change"],
             "changePct": q["changePct"], "dayHigh": q["dayHigh"], "dayLow": q["dayLow"],
             "dayOpen": q["dayOpen"], "prevClose": q["prevClose"], "quoteAt": q["quoteAt"],
             "volume": q.get("volume"), "proxyCoin": MAG7_PROXY[sym]}
        sess = []
        try:
            raw = [c for c in hl_candles_cached(n["proxyCoin"], start, now_ms)
                   if c["t"] >= start]
            proxy_px = float(raw[-1]["c"]) if raw else None
            ratio = (q["price"] / proxy_px) if proxy_px else 1.0
            n["proxyPrice"] = round(proxy_px, 2) if proxy_px else None
            n["proxyBasisPct"] = round((proxy_px / q["price"] - 1) * 100, 3) if proxy_px else None
            sess = [n for n in (_norm_candle(c, ratio) for c in raw) if n]
        except Exception as e:
            print("mag7 candles failed", sym, e)
            n["candleError"] = str(e)[:160]
        if sess:
            c5 = _agg5(sess)
            n["candles1m"] = [[c["t"], round(c["o"], 2), round(c["h"], 2), round(c["l"], 2), round(c["c"], 2), c.get("v") or 0] for c in sess[-90:]]
            n["candles5m"] = [[c["t"], round(c["o"], 2), round(c["h"], 2), round(c["l"], 2), round(c["c"], 2), c.get("v") or 0] for c in c5[-72:]]
            closes = [c["c"] for c in sess]; closes5 = [c["c"] for c in c5]
            def ema_series(vals, k):
                kk, out, e = 2 / (k + 1), [], None
                for v in vals:
                    e = v if e is None else v * kk + e * (1 - kk); out.append(round(e, 2))
                return out
            n["emaSeries9"] = ema_series(closes, 9)[-90:]
            n["emaSeries21"] = ema_series(closes, 21)[-90:]
            n["ema"] = {"m1": [round(_ema_last(closes, k), 2) for k in (9, 21, 50)],
                        "m5": [round(_ema_last(closes5, k), 2) for k in (9, 21, 50)]}
            tv = sum(((c["h"] + c["l"] + c["c"]) / 3) * (c.get("v") or 0) for c in sess); vv = sum((c.get("v") or 0) for c in sess)
            n["vwap"] = round(tv / vv, 2) if vv > 0 else None
            n["vwapSide"] = ("above VWAP" if q["price"] >= n["vwap"] else "below VWAP") if n["vwap"] else None
            atr = sum(c["h"] - c["l"] for c in c5[-14:]) / max(1, len(c5[-14:]))
            n["atr5m"] = round(atr, 2)
            n["sessionHigh"] = round(max(c["h"] for c in sess), 2)
            n["sessionLow"] = round(min(c["l"] for c in sess), 2)
            past30 = [c for c in sess if c["t"] <= now_ms - 1800_000]
            n["mom30Pct"] = round((q["price"] / past30[-1]["c"] - 1) * 100, 2) if past30 else None
            _mag_orb(n, sess, et, now_et)
            zones = recompute_zones(n, sess, atr, 2, now_ms)
            zones["note"] = "Proxy-derived supply/demand (base + departure), scaled to underlying $ — uncalibrated proposal, grade forward."
            # --- trend/scalp read (uncalibrated builder proposal) ---
            px = q["price"]; score = 0; reasons = []
            score += max(-30, min(30, q["changePct"] * 12))
            reasons.append(f"Day {q['changePct']:+.2f}% (Finnhub real-time)")
            e5 = n["ema"]["m5"]
            if px > e5[0] > e5[1] > e5[2]:
                score += 25; reasons.append("5m EMA bullish stack (price>9>21>50)")
            elif px < e5[0] < e5[1] < e5[2]:
                score -= 25; reasons.append("5m EMA bearish stack (price<9<21<50)")
            else:
                reasons.append("5m EMA mixed / transitioning")
            if n["vwap"]:
                score += 15 if px >= n["vwap"] else -15
                reasons.append(f"{n['vwapSide']} {n['vwap']}")
            o = n["orb"]
            if o.get("direction"):
                score += 20 * o["direction"] if o.get("inPlay") else 8 * o["direction"]
                reasons.append(o["statusLabel"])
            if n["mom30Pct"] is not None:
                score += max(-15, min(15, n["mom30Pct"] * 20))
                reasons.append(f"30m momentum {n['mom30Pct']:+.2f}% (proxy)")
            rel = (q.get("volume") or {}).get("relVolume")
            if rel:
                reasons.append(f"Rel volume {rel}x (Finnhub WS sampled prints)")
            score = max(-100, min(100, round(score)))
            n["score"] = score
            n["grade"] = "A" if abs(score) >= 55 else "B" if abs(score) >= 35 else "C"
            closed = [c for c in sess if c["t"] + 60000 <= now_ms]
            streak_up = streak_dn = 0
            for c in reversed(closed):
                if c["c"] > c["o"] and streak_dn == 0: streak_up += 1
                elif c["c"] < c["o"] and streak_up == 0: streak_dn += 1
                else: break
            trigger_up = bool((o.get("direction") == 1 and o.get("inPlay")) or streak_up >= 3)
            trigger_dn = bool((o.get("direction") == -1 and o.get("inPlay")) or streak_dn >= 3)
            if score >= 35 and trigger_up: sig = "LONG SCALP OK"
            elif score >= 20: sig = "TREND LONG"
            elif score <= -35 and trigger_dn: sig = "SHORT SCALP OK"
            elif score <= -20: sig = "TREND SHORT"
            else: sig = "WAIT"
            n["signal"] = sig
            n["regime"] = "TREND UP" if score >= 20 else "TREND DOWN" if score <= -20 else "MIXED"
            n["reasons"] = reasons
            d = 1 if score >= 0 else -1
            nd, ns = zones["nearestDemand"], zones["nearestSupply"]
            if d > 0:
                target = ns["low"] if ns and ns["low"] > px else round(px + 1.5 * atr, 2)
                inv = nd["high"] if nd and nd["high"] < px else round(px - atr, 2)
            else:
                target = nd["high"] if nd and nd["high"] < px else round(px - 1.5 * atr, 2)
                inv = ns["low"] if ns and ns["low"] > px else round(px + atr, 2)
            n["target"] = round(target, 2); n["invalidation"] = round(inv, 2)
            n["targetNote"] = ("Nearest supply overhead caps target." if d > 0 and ns and ns["low"] > px else
                               "Nearest demand below is target." if d < 0 and nd and nd["high"] < px else
                               "ATR-based target (no live zone in the way).")
            n["archetype"] = ("MAG-7 options scalp read — pullback to zone, sweep/react, 0DTE slightly OTM "
                              + ("calls" if d > 0 else "puts") + "; paper/analysis only.")
            n["killConditions"] = ["regime flips against the read", "close through invalidation",
                                   "supply/demand zone breaks against position",
                                   "15:30 ET time-stop (placeholder, unconfirmed)"]
            n["options"] = {
                "contract": "0DTE slightly OTM " + ("calls" if d > 0 else "puts"),
                "premiumTargetsPct": [25, 50],
                "stopNote": "-50% premium OR 15:30 ET time-stop — placeholder, Fresh has not confirmed",
                "riskCap": cap, "dailyGoal": goal,
                "underlyingMoveToTargetPct": round(abs(target - px) / px * 100, 2),
                "note": "Tradier chain/Greeks live (hourly, age-labeled on the gamma card) — contract/premium sizing still manual; never estimated. Risk cap $%d/trade toward $%d goal; take +25%% then +50%% premium and repeat." % (cap, goal)}
            # --- countertrend bounce (against trend read) ---
            bd = -d
            recent = [c for c in sess if c["t"] >= now_ms - 3600_000] or sess
            rec = min(recent, key=lambda c: c["l"]) if bd > 0 else max(recent, key=lambda c: c["h"])
            rec_ext = rec["l"] if bd > 0 else rec["h"]
            off = round((px - rec_ext) * bd, 2)
            green = streak_up if bd > 0 else streak_dn
            watch = max(0.75 * atr, px * 0.0015)
            if abs(score) < 20:
                bstate = "NONE"
            elif off >= watch and green >= 3:
                bstate = "ALERT"
            elif off >= watch or green >= 2:
                bstate = "WATCH"
            else:
                bstate = "NONE"
            prev_b = (prev.get(sym) or {}).get("bounce") or {}
            if prev_b.get("state") in ("ALERT", "TRIGGERED") and off <= 0:
                bstate = "FAILED"
            btgt = round(px + bd * max(atr, px * 0.002), 2)
            if bd > 0 and ns and px < ns["low"] < btgt: btgt = round(ns["low"], 2)
            if bd < 0 and nd and px > nd["high"] > btgt: btgt = round(nd["high"], 2)
            binv = round(rec_ext - bd * 0.25 * atr, 2)
            blabel = {"NONE": "No countertrend bounce", "WATCH": "COUNTERTREND BOUNCE — WATCH",
                      "ALERT": "COUNTERTREND BOUNCE — ALERT", "FAILED": "COUNTERTREND BOUNCE — FAILED"}[bstate]
            if bd < 0: blabel = blabel.replace("BOUNCE", "DIP")
            n["bounce"] = {
                "state": bstate, "label": blabel, "direction": bd,
                "detail": (f"{off} pts off the {'low' if bd>0 else 'high'} ({round(rec_ext,2)}); "
                           f"{green} {'green' if bd>0 else 'red'} 1m closed candles; trend still "
                           f"{n['regime']} — countertrend scalp only, small size, tight invalidation "
                           f"{binv}, first target {btgt}. Zone context on card."),
                "offRecentExtremePts": off, "recentExtreme": round(rec_ext, 2),
                "recentExtremeAt": rec["t"], "green1m": green, "green5m": None,
                "higherLow": False, "lowerHigh": False, "structureLevel": None,
                "sweep": None, "bos": None, "vwap": n["vwap"],
                "vwapDistPts": round((px - n["vwap"]) * bd, 2) if n["vwap"] else None,
                "vwapState": n["vwapSide"] or "", "invalidation": binv, "target": btgt,
                "targetPts": round(abs(btgt - px), 2), "sizeLabel": "small · 0DTE scalp",
                "stateChangedAt": now_ms if prev_b.get("state") != bstate else prev_b.get("stateChangedAt", now_ms),
                "asOf": now_ms,
                "note": "Countertrend layer only — main read unchanged. Uncalibrated, proxy candles, analysis only."}
        else:
            n.update(signal="WAIT", grade="C", score=0, regime="MIXED",
                     reasons=["Proxy candles unavailable — price/volume only, no read faked."],
                     target=None, invalidation=None, killConditions=[],
                     bounce={"state": "NONE", "label": "No countertrend bounce", "detail": "Candles unavailable."})
            _mag_orb(n, [], et, now_et)
        n["news"] = mag7_news(sym, (prev.get(sym) or {}).get("news"))
        rng_pct = (q["dayHigh"] - q["dayLow"]) / q["price"] * 100 if q["price"] else 0
        atr_pct = (n.get("atr5m") or 0) / q["price"] * 100 if q["price"] else 0
        pos = ((q["price"] - q["dayLow"]) / (q["dayHigh"] - q["dayLow"]) * 100
               if q["dayHigh"] > q["dayLow"] else 50)
        vol_label = "HIGH" if rng_pct >= 4 or atr_pct >= 0.35 else "MEDIUM" if rng_pct >= 2 else "LOW"
        n["risk"] = {"volatility": vol_label, "dayRangePct": round(rng_pct, 2),
                     "atr5mPct": round(atr_pct, 3), "dayRangePositionPct": round(pos),
                     "relVolume": (q.get("volume") or {}).get("relVolume"),
                     "read": (f"{vol_label} volatility name today — day range {rng_pct:.1f}%, "
                              f"price at {pos:.0f}% of day range; "
                              + ("risk-on lean" if (n.get("score") or 0) >= 20 else
                                 "risk-off lean" if (n.get("score") or 0) <= -20 else "mixed / no lean")
                              + ". Size down on HIGH, tight invalidation always.")}
        names.append(n)
    mag = [n for n in names if n["symbol"] != "QQQ"]
    up = sum(1 for n in mag if n["changePct"] > 0.05)
    down = sum(1 for n in mag if n["changePct"] < -0.05)
    avg = round(sum(n["changePct"] for n in mag) / len(mag), 2) if mag else 0
    mom = [n["mom30Pct"] for n in mag if n.get("mom30Pct") is not None]
    avg_mom = round(sum(mom) / len(mom), 2) if mom else None
    rels = [(n.get("volume") or {}).get("relVolume") for n in mag]
    rels = [r for r in rels if r]
    env_score = max(-100, min(100, round((up - down) / max(1, len(mag)) * 45 + avg * 10 +
                                         (avg_mom or 0) * 25)))
    state = ("RISK-ON — MAG-7 BID" if env_score >= 25 else
             "RISK-OFF — MAG-7 OFFERED" if env_score <= -25 else "MIXED — MAG-7 SPLIT")
    data["payload"]["mag7"] = {
        "asOf": now_ms, "names": names,
        "env": {"score": env_score, "state": state, "up": up, "down": down,
                "flat": len(mag) - up - down, "avgPct": avg, "avgMom30Pct": avg_mom,
                "avgRelVolume": round(sum(rels) / len(rels), 2) if rels else None,
                "summary": (f"MAG-7 breadth {up} up / {down} down, avg {avg:+.2f}% on the day"
                            + (f", 30m momentum avg {avg_mom:+.2f}%" if avg_mom is not None else "")
                            + ". Environment rewired to MAG-7 breadth/momentum in MAG 7 mode; "
                              "index environment unchanged in Index mode.")},
        "note": ("Price/day H-L Finnhub real-time · volume Finnhub WS sampled prints · "
                 "candles/ORB/zones/bounce Hyperliquid xyz stock-perp proxy scaled to underlying $ "
                 "(Finnhub candles 403 free tier, tested Dec 14) · options chain/Greeks from Tradier hourly. "
                 "Uncalibrated builder read, paper/analysis only.")}
    return data["payload"]["mag7"]


def build_session_clock(data):
    """Refined session map Dec 22, 2026. Silver Bullet secondary."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    et = ZoneInfo("America/New_York"); now = datetime.now(et)
    mins = now.hour * 60 + now.minute
    windows = [
        (570, 585, "CAUTIOUS / SELECTIVE — ORB FORMING", "9:30-9:45", "ORB forming — watch pump-fakes, mark levels, avoid bad options pricing/spreads. No drastic move unless preplanned. Size 0-50% of plan max."),
        (585, 630, "ORB HUNT", "9:45-10:30", "Hunt only after two healthy confirmation candles; then follow volume/crowd. If unconfirmed, stay armed beyond 10:30 rather than forcing it. Size up to 100% of plan max."),
        (630, 660, "REACTION / COOL OFF", "10:30-11:00", "Possible mean-reversion/dead-cat bounce only at predefined levels, smaller. Then cooldown — no emotional chain trades. Size 50% of plan max."),
        (660, 690, "LATE-MORNING SELECTIVE", "11:00-11:30", "Do not kill a confirmed trend just because lunch is near; still require structure. Size 50-100% of plan max."),
        (690, 780, "EURO CLOSE / LUNCH — SIT HANDS", "11:30-1:00", "Sit on hands or A-only. Noon was the clearest chop pocket; boredom is not a setup. Size 0-50% of plan max."),
        (780, 810, "TURNAROUND WATCH", "1:00-1:30", "Hunt only if lunch faded/chopped down AND buyers reclaim structure: higher low, VWAP/EMA reclaim, pressure/breadth flip. Size 50-100% of plan max."),
        (810, 900, "SELECTIVE / PROTECT", "1:30-3:00", "Mostly mixed/chop in report cards. Protect gains; no make-back or boredom trades. Size 0-50% of plan max."),
        (900, 960, "POWER HOUR / MOC", "3:00-4:00", "Volume returns, but late day can be solid or chop-heavy. Confirmed hunt or protect; MOC only if planned, flat 3:55-3:56. Size 50-100% of plan max."),
        (960, 975, "CLOSE", "4:00-4:15", "Cash close — flatten scalp risk, 0DTE expiry mechanics dominate. Protect the day."),
    ]
    cur, nxt = None, None
    for ix, w in enumerate(windows):
        if w[0] <= mins < w[1]:
            cur = w; nxt = windows[ix + 1] if ix + 1 < len(windows) else None; break
        if mins < w[0]:
            nxt = w; break
    if cur is None:
        cur = (0, 570, "PREMARKET", "before 9:30", "Premarket — plan the day, set risk/budget/cooldowns; 9:30-9:45 starts cautious/selective while the ORB forms.") if mins < 570 else \
              (975, 1440, "POSTMARKET", "after 4:15", "Session done — protect/review, grade the day, no new scalp risk.")
    def at(m):
        return int(now.replace(hour=m // 60, minute=m % 60, second=0, microsecond=0).timestamp() * 1000)
    sb = data["payload"].get("session", {}).get("silverBullet")
    data["payload"]["sessionClock"] = {
        "phase": cur[2], "window": cur[3], "detail": cur[4],
        "startsAt": at(cur[0]) if cur[0] else None, "endsAt": at(cur[1]) if cur[1] < 1440 else None,
        "next": ({"phase": nxt[2], "window": nxt[3], "at": at(nxt[0])} if nxt else None),
        "orbDrawn": mins >= 585, "orbDrawnAt": at(585),
        "silverBullet": sb,
        "windows": [{"phase": w[2], "window": w[3], "active": w is cur} for w in windows],
        "asOf": int(time.time() * 1000),
        "note": "Refined session map Dec 22; live confirmation and plan state override the clock. Silver Bullet (3-4, 10-11, 14-15 ET) secondary."}
    return data["payload"]["sessionClock"]


def build_catalysts(data):
    """Catalyst heads-up strip (Fresh Dec 14 1:22 PM ET): scheduled movers
    from seeded engine calendar/Day Brief only — never invented. Fed
    speakers/briefings/auctions/earnings appear only if in feed."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    et = ZoneInfo("America/New_York"); now = datetime.now(et)
    today = now.date().isoformat(); now_ms = int(time.time() * 1000)
    p = data["payload"]
    cal = (p.get("environment") or {}).get("calendar") or {}
    seen, events = set(), []
    for ev in (cal.get("upcoming") or []) + ([cal["next"]] if cal.get("next") else []):
        key = (ev.get("title"), ev.get("at"))
        if key in seen or not ev.get("at"):
            continue
        seen.add(key)
        d = datetime.fromtimestamp(ev["at"] / 1000, et)
        events.append({"title": ev.get("title"), "at": ev["at"],
                       "dateET": d.date().isoformat(),
                       "timeET": d.strftime("%-I:%M %p ET"),
                       "dayLabel": d.strftime("%a %b %-d"),
                       "impact": ev.get("impact"), "category": ev.get("category"),
                       "forecast": ev.get("forecast"), "previous": ev.get("previous"),
                       "past": ev["at"] < now_ms, "today": d.date().isoformat() == today})
    events.sort(key=lambda e: e["at"])
    nxt = next((e for e in events if not e["past"]), None)
    engine_at = p.get("engineAsOf")
    engine_date = (datetime.fromtimestamp(engine_at / 1000, et).date().isoformat()
                   if engine_at else None)
    p["catalysts"] = {
        "dateET": today, "events": events[:10], "next": nxt,
        "todayEvents": [e for e in events if e["today"]],
        "state": cal.get("state"), "stateNote": cal.get("stateNote"),
        # Stale only when the catalyst data itself doesn't cover today;
        # a calendar seeded yesterday that lists today's events is current.
        "stale": not any(e["dateET"] >= today for e in events),
        "engineStale": engine_date != today, "engineDateET": engine_date,
        "source": cal.get("sourceNote") or "Engine calendar / Day Brief seed",
        "note": ("Scheduled movers from this morning's Daily Brief/calendar seed. "
                 "Fed speakers, press briefings, auctions and earnings show only when in the feed — "
                 "MAG-7 earnings are not in this feed and are never invented.")}
    return p["catalysts"]




def _moc_live_poll(prev):
    """Dec 22 fix: moc.yml scheduled start never fired (same GitHub
    schedule failure as refresh hourly), so the seed builder itself polls
    FinancialJuice during the print window. The hourly loop rebuilds the
    seed every 2 passes, so capture rides a job that is actually running.
    Window 3:49-4:10 PM ET weekdays; only when today's print is missing;
    rejects values identical to the prior print (stale page guard)."""
    try:
        from datetime import datetime
        from zoneinfo import ZoneInfo
        now = datetime.now(ZoneInfo("America/New_York"))
    except Exception:
        return None
    if now.weekday() >= 5 or not (949 <= now.hour * 60 + now.minute <= 970):
        return None
    if str(prev.get("date") or "") == now.date().isoformat():
        return None
    import html as _html, urllib.request as _rq
    try:
        req = _rq.Request("https://t.me/s/financialjuice",
                          headers={"User-Agent": "Mozilla/5.0"})
        raw = _rq.urlopen(req, timeout=12).read().decode("utf-8", "ignore")
    except Exception as e:
        print("moc live poll fetch failed:", e)
        return None
    t = _html.unescape(re.sub(r"\s+", " ", re.sub("<[^>]+>", " ", raw)))
    pat = (r"MOC\s*IMBALANCE.*?S&P 500:?\s*([+-]?[\d,]+\.?\d*)\s*(MLN|BLN|M|B)"
           r".*?NASDAQ 100:?\s*([+-]?[\d,]+\.?\d*)\s*(MLN|BLN|M|B)"
           r".*?DOW 30:?\s*([+-]?[\d,]+\.?\d*)\s*(MLN|BLN|M|B)"
           r".*?MAG 7:?\s*([+-]?[\d,]+\.?\d*)\s*(MLN|BLN|M|B)")
    ms = list(re.finditer(pat, t, re.I | re.S))
    if not ms:
        print("moc live poll: no print on page yet")
        return None
    m = ms[-1]  # latest post on the preview page
    vals = []
    for i in (1, 3, 5, 7):
        v = float(m.group(i).replace(",", ""))
        if m.group(i + 1).upper() in ("BLN", "B"):
            v *= 1000
        vals.append(v)
    if prev.get("spx") is not None and vals == [prev.get("spx"), prev.get("ndx"),
                                               prev.get("dow"), prev.get("mag7")]:
        print("moc live poll: values match prior print, treating as stale")
        return None
    print("moc live poll captured:", vals)
    return {"date": now.date().isoformat(), "captured_et": now.isoformat(),
            "source": "financialjuice-telegram-livepoll",
            "spx": vals[0], "ndx": vals[1], "dow": vals[2], "mag7": vals[3]}

def build_moc(data):
    """MOC imbalance box (Fresh Dec 21): 3:50 PM ET FinancialJuice print
    (SPX/NDX/Dow30/Mag7 $M) parsed by moc/moc_monitor.py into
    moc/moc_state.json. Live capture depends on that monitor running
    3:49-3:56 PM ET (scheduled separately; this builder only reads the
    state file). Fail-open: state file absent (e.g. GitHub Actions, where
    moc/ is not in the repo) keeps the prior payload.moc block so the
    5-min Actions refresh never erases the last print. Verdict math is
    recomputed in-page from the four numbers; stored verdict is a label.
    Rules (Fresh's guide, uncalibrated): SPX/NDX sign alignment mandatory;
    |SPX| >= $1.5B solo OR |SPX+NDX| >= $2.5B combined; EXECUTE CALL/PUT
    else SKIP; hard flat 3:55-3:56 PM ET. Analysis only."""
    p = data["payload"]
    prev = p.get("moc") or {}
    state = None
    for cand in (os.path.join(BASE, "moc", "moc_state.json"),
                 os.path.join(BASE, "..", "moc", "moc_state.json")):
        try:
            with open(cand) as f:
                state = json.load(f)
            break
        except Exception:
            state = None
    live = _moc_live_poll(prev)
    if live and (not state or str(live["date"]) > str(state.get("date", ""))):
        state = live
        for cand in (os.path.join(BASE, "moc", "moc_state.json"),
                     os.path.join(BASE, "..", "moc", "moc_state.json")):
            try:
                if os.path.isdir(os.path.dirname(cand)):
                    with open(cand, "w") as f:
                        json.dump(state, f, indent=1)
                    break
            except Exception:
                pass
    if state and all(isinstance(state.get(k), (int, float))
                     for k in ("spx", "ndx", "dow", "mag7")):
        if not prev.get("date") or str(state.get("date", "")) >= str(prev["date"]):
            spx, ndx = float(state["spx"]), float(state["ndx"])
            comb = spx + ndx
            aligned = spx != 0 and ndx != 0 and (spx > 0) == (ndx > 0)
            solo, combined = abs(spx) >= 1500, abs(comb) >= 2500
            if not aligned:
                verdict, reason = "SKIP", "SPX/NDX divergence"
            elif solo or combined:
                verdict = "EXECUTE CALL" if spx > 0 else "EXECUTE PUT"
                reason = ("both thresholds" if solo and combined else
                          "solo threshold" if solo else "combined threshold")
            else:
                verdict = "SKIP"
                reason = ("sub-threshold (solo short $%sM, combined short $%sM)"
                          % (f"{1500 - abs(spx):,.0f}", f"{2500 - abs(comb):,.0f}"))
            p["moc"] = {
                "date": state.get("date"), "capturedEt": state.get("captured_et"),
                "source": state.get("source") or "financialjuice-public",
                "spx": spx, "ndx": ndx,
                "dow": float(state["dow"]), "mag7": float(state["mag7"]),
                "combined": comb, "aligned": aligned, "solo": solo,
                "combinedGate": combined, "verdict": verdict, "reason": reason,
                "note": ("Fresh MOC guide rules, uncalibrated. Print 3:50 PM ET; "
                         "hard flat 3:55-3:56 PM ET. Analysis only.")}
            return p["moc"]
    if not prev:  # no print captured yet — armed placeholder, never faked
        p["moc"] = {"date": None, "spx": None, "ndx": None, "dow": None,
                    "mag7": None, "combined": None, "aligned": None,
                    "solo": None, "combinedGate": None, "verdict": None,
                    "reason": "no print captured yet",
                    "source": "financialjuice-public",
                    "note": ("Fresh MOC guide rules, uncalibrated. Print 3:50 PM ET; "
                             "hard flat 3:55-3:56 PM ET. Analysis only.")}
    return p["moc"]


def build_btc_seed(data):
    """BTC mode slow layer (Fresh Dec 14 6:08 PM ET): trim the latest BTC
    Companion snapshot (app.db dashboard_snapshots, 5-min refresh) into
    payload.btcSeed — news feed, bounce Fib, backtested levels, technicals,
    macro correlations, Kalshi lens. Live BTC signal/env compute in-page;
    this seed is age-labeled on the page and stale votes drop neutral.
    Fail-open: keep prior seed, never fabricate headlines/levels."""
    import sqlite3
    from datetime import datetime
    p = data["payload"]
    if LIGHT:
        return p.get("btcSeed")  # light mode: prior BTC seed, age-labeled
    # Dec 16: companion paused — light seed computed in-builder first
    # (Binance/Kalshi/RSS, 5-min cache, no Hyperliquid); DB snapshot is
    # only a fallback now.
    try:
        import btc_seed_light
        p["btcSeed"] = btc_seed_light.build_seed()
        return p["btcSeed"]
    except Exception as e:
        print("light btc seed failed (falling back to companion DB):", e)
    db = os.path.expanduser("~/workspace/ts-spaces/btc-companion-dashboard/app.db")
    try:
        con = sqlite3.connect("file:%s?mode=ro" % db, uri=True, timeout=10)
        row = con.execute(
            "select as_of, payload from dashboard_snapshots "
            "where status='ok' order by id desc limit 1").fetchone()
        con.close()
        if not row:
            raise RuntimeError("no companion snapshot")
        d = json.loads(row[1])
        as_of = int(datetime.fromisoformat(
            d["asOf"].replace("Z", "+00:00")).timestamp() * 1000)
        fib = dict(d.get("bounceFib") or {})
        fib.pop("chart", None)
        kal = d.get("kalshi") or []
        kal15 = [k for k in kal if k.get("series") == "KXBTC15M"][:2]
        kald = sorted([k for k in kal if k.get("series") != "KXBTC15M"],
                      key=lambda k: abs((k.get("strike") or 0) -
                                        (d.get("btc") or {}).get("spot", 0)))[:6]
        p["btcSeed"] = {
            "asOf": as_of,
            "source": "BTC Companion snapshot (5-min refresh) via server seed",
            "btc": d.get("btc"), "regime": d.get("regime"),
            "bounceFib": fib,
            "levels": sorted(d.get("levels") or [],
                             key=lambda l: abs(l.get("distancePct") or 999))[:8],
            "fibonacci": d.get("fibonacci"),
            "technicals": d.get("technicals"),
            "macro": d.get("macro"),
            "news": (d.get("news") or [])[:12],
            "newsCounts": d.get("newsCounts"),
            "kalshi": kal15 + kald,
            "backtest": d.get("backtest"),
            "alerts": d.get("alerts") or [],
            "sources": [x.get("name") for x in (d.get("sources") or [])],
            "disclaimer": d.get("disclaimer"),
        }
    except Exception as e:
        print("btc seed failed (keeping prior):", e)
    return p.get("btcSeed")


ANCHOR_STATE = os.path.join(BASE, "anchor_state.json")


def tradier_anchor_quotes():
    """Real-time SPY/QQQ mid prints from Tradier (production, read-only).
    Returns {sym: {price, at}} or {} on failure — caller falls back to the
    Yahoo-delayed + proxy-move estimate, labeled. Tradier has NO futures:
    this anchors the ETF leg only; CME basis still comes from Yahoo."""
    d = _tradier("quote", "SPY,QQQ")
    q = d["quotes"]["quote"]
    if isinstance(q, dict):
        q = [q]
    out = {}
    for x in q:
        bid, ask, last = x.get("bid"), x.get("ask"), x.get("last")
        mid = (bid + ask) / 2 if bid and ask else last
        if mid:
            out[x["symbol"]] = {"price": float(mid), "last": last,
                                "at": int(x.get("trade_date") or time.time() * 1000)}
    return out


def etf_price_at(sym, at_ms):
    """Tradier 1m close for sym nearest at_ms (the delayed Yahoo anchor
    timestamp), so futures/ETF ratio pairs contemporaneous prints."""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    et = ZoneInfo("America/New_York")
    t = datetime.fromtimestamp(at_ms / 1000, et)
    fmt = "%Y-%m-%d %H:%M"
    d = _tradier("timesales", sym, (t - timedelta(minutes=3)).strftime(fmt),
                 (t + timedelta(minutes=3)).strftime(fmt))
    rows = (d.get("series") or {}).get("data") or []
    if isinstance(rows, dict):
        rows = [rows]
    best = None
    for r in rows:
        ts = int(r["timestamp"]) * 1000
        if best is None or abs(ts - at_ms) < abs(best[0] - at_ms):
            best = (ts, float(r["close"]))
    if best and abs(best[0] - at_ms) <= 120_000:
        return best[1], best[0]
    return None, None


def anchor_ratio_stats(sym, ratio, correction):
    """Track futures/ETF ratio samples; uncertainty from ratio drift."""
    try:
        st = json.load(open(ANCHOR_STATE)) if os.path.exists(ANCHOR_STATE) else {}
    except Exception:
        st = {}
    now = int(time.time() * 1000)
    rows = [r for r in st.get(sym, []) if now - r["t"] < 24 * 3600 * 1000]
    if not rows or now - rows[-1]["t"] >= 50_000:
        rows.append({"t": now, "k": ratio, "corr": correction})
    st[sym] = rows[-600:]
    try:
        tmp = "%s.tmp-%d" % (ANCHOR_STATE, os.getpid())
        json.dump(st, open(tmp, "w"))
        os.replace(tmp, ANCHOR_STATE)
    except Exception:
        pass
    ks = [r["k"] for r in rows[-60:]]
    if len(ks) >= 5:
        m = sum(ks) / len(ks)
        sd = (sum((k - m) ** 2 for k in ks) / len(ks)) ** 0.5
        return sd, len(ks)
    return None, len(ks)


def recompute_derived(data):
    """Recompute goal/sizing/entry-zone math from CURRENT proxy price each
    build (seed values go stale within minutes). Signal/grade/regime/env
    still come from the artifact engine seed — labeled on the page."""
    p = data["payload"]
    goal = (data.get("pnl") or {}).get("settings", {}).get("goal", 500)
    remaining = (data.get("pnl") or {}).get("remaining", goal)
    cap = (data.get("pnl") or {}).get("settings", {}).get("perTradeCap", 100)
    try:
        tq = tradier_anchor_quotes()  # real-time SPY/QQQ anchor prints
    except Exception as e:
        print("tradier anchor quotes failed (Yahoo+proxy fallback):", e)
        tq = {}
    for i in p["instruments"]:
        px = (i["exactCme"]["last"] if i.get("levelsSource") == "exact-cme"
              and (i.get("exactCme") or {}).get("last") is not None
              else i["price"])
        dec = (1 if i["symbol"] == "ES" else 0)
        if px is None:
            print("derived skip, no price", i["symbol"]); continue
        short = "SHORT" in i["signal"]
        for lv in i.get("levels", []):
            lv["dist"] = round(lv["price"] - px, dec)
        above = [l for l in i.get("levels", []) if l["price"] > px]
        below = [l for l in i.get("levels", []) if l["price"] < px]
        if above: i["nearestAbove"] = min(above, key=lambda l: l["price"])
        if below: i["nearestBelow"] = max(below, key=lambda l: l["price"])
        sz = i.setdefault("sizing", {})
        pv = sz.get("pointValuePerMicro") or (5 if i["symbol"] == "ES" else 2)
        band = GRADE_BAND.get(i.get("grade"), (1, 2))
        zones = sz.get("entryZones") or []
        for z in zones:
            z["distPts"] = round(z["price"] - px, dec)
            z["side"] = "above" if z["price"] > px else "below"
        pullback = [z for z in zones if (z["price"] > px) == short] or zones
        fav = min(pullback, key=lambda z: abs(z["price"] - px)) if pullback else None
        for z in zones: z["favored"] = z is fav
        entry = fav["price"] if fav else px
        risk_pts = abs(i["invalidation"] - entry) if i.get("invalidation") else 0
        max_by_cap = int(cap // (risk_pts * pv)) if risk_pts else band[1]
        plan = max(1, min(band[1], max_by_cap or 1, sz.get("planMicros") or band[0]))
        if max_by_cap >= band[0]:
            plan = max(band[0], min(plan, band[1])) if (sz.get("planMicros") or 0) >= band[0] else plan
        sz.update(dailyGoal=goal, pointValuePerMicro=pv, planMicros=plan,
                  plannedRange=[min(plan, band[0]) if max_by_cap < band[0] else band[0], band[1]],
                  dollarsPerPoint=plan * pv,
                  pointsToGoal=round(remaining / (plan * pv), 1) if plan else None,
                  riskDollars=round(risk_pts * plan * pv),
                  rewardDollars=round(abs(entry - i["target"]) * plan * pv) if i.get("target") else None,
                  maxMicrosByCap=max_by_cap, perTradeCap=cap)
        if sz["rewardDollars"] is not None:
            sz["rewardGoalPct"] = round(sz["rewardDollars"] / goal * 100)
            sz["tradesAtTargetToGoal"] = max(1, round(goal / sz["rewardDollars"])) if sz["rewardDollars"] else None
        sz["goalPriceLong"] = round(px + remaining / (plan * pv), dec)
        sz["goalPriceShort"] = round(px - remaining / (plan * pv), dec)
        for pth in sz.get("paths", []):
            dpp = pth["micros"] * pv
            pth["dollarsPerPoint"] = dpp
            pth["pointsOneTrade"] = round(remaining / dpp, 2)
            pth["pointsPerTradeTwo"] = round(remaining / dpp / 2, 2)
            pth["pointsPerTradeThree"] = round(remaining / dpp / 3, 2)
        i["targetPassed"] = bool(i.get("target") and ((short and px <= i["target"]) or (not short and px >= i["target"] and "LONG" in i["signal"])))
        if i["targetPassed"]:
            sz["waitGuidance"] = ("Target already reached/passed on "
                + ("exact CME price" if i.get("levelsSource") == "exact-cme" else "the proxy")
                + " — this plan is played out. "
                "Wait for a fresh engine setup; don't chase the move already made.")
            sz["recommendedNow"] = 0
        elif fav and i["signal"] not in ("NO TRADE", "WAIT"):
            sz["waitGuidance"] = (f"WAIT for the pullback — best place to place it is {fav['name']} "
                f"{fav['price']:,.{dec}f} ({abs(fav['distPts'])} pts {'above' if fav['distPts']>0 else 'below'}); "
                f"planned {plan} micros only when a trigger confirms there. "
                f"Chasing mid-range risks the goal for a worse entry.")
        try:  # Futures estimate anchor (Fresh Dec 15): Tradier real-time
            # SPY/QQQ print × futures/ETF ratio. Ratio pairs the delayed
            # Yahoo futures print with the Tradier ETF print from that same
            # moment (timesales), so the live leg is the real ETF move, not
            # Hyperliquid proxy drift. Tradier has no CME data — basis still
            # comes from Yahoo; estimate, never a CME print. Stale Tradier
            # print (>5m in RTH) or ETF closed => self-neutralize to the old
            # Yahoo+proxy method, labeled.
            from datetime import datetime
            from zoneinfo import ZoneInfo
            etf = "SPY" if i["symbol"] == "ES" else "QQQ"
            anch, anch_at = yahoo_anchor("ES=F" if i["symbol"] == "ES" else "NQ=F")
            i["futuresAnchor"], i["futuresAnchorAt"] = anch, anch_at
            i["basis"] = round(px - anch, dec)
            candles = i.get("candles1m") or []
            past = [c for c in candles if c[0] <= anch_at]
            old_est = round(anch + (px - past[-1][4]), dec) if past else None
            now_ms = time.time() * 1000
            now_et = datetime.now(ZoneInfo("America/New_York"))
            rth = now_et.weekday() < 5 and (9, 30) <= (now_et.hour, now_et.minute) < (16, 0)
            q = tq.get(etf) or {}
            etf_age_min = (now_ms - q["at"]) / 60000 if q.get("at") else None
            i["anchorEtf"] = etf
            i["anchorEtfPrice"] = round(q["price"], 2) if q.get("price") else None
            i["anchorEtfAt"] = q.get("at")
            i["anchorProxyPrice"] = px
            i["anchorSource"] = "Tradier %s real-time" % etf
            est, method = None, None
            if rth and q.get("price") and etf_age_min is not None and etf_age_min <= 5:
                etf_then, etf_then_at = etf_price_at(etf, anch_at)
                if etf_then:
                    ratio = anch / etf_then
                    est = round(q["price"] * ratio, dec)
                    method = "tradier"
                    corr = round(est - old_est, dec) if old_est is not None else None
                    sd, n = anchor_ratio_stats(i["symbol"], ratio, corr)
                    unc_pts = round(2 * sd * q["price"], dec) if sd else None
                    # Explicit drift-correction check (Fresh Dec 15): the
                    # Yahoo-delayed re-anchor above runs every build; stamp
                    # a recorded check at least every ~15 min so basis drift
                    # vs Tradier live + proxy is auditable. Delayed Yahoo is
                    # anchor/display only, zero signal vote, age-labeled.
                    try:
                        _st = json.load(open(ANCHOR_STATE)) if os.path.exists(ANCHOR_STATE) else {}
                    except Exception:
                        _st = {}
                    _dk = i["symbol"] + "_drift"
                    _last = (_st.get(_dk) or {}).get("t", 0)
                    if now_ms - _last >= 15 * 60 * 1000:
                        _st[_dk] = {"t": int(now_ms), "ratio": ratio, "corr": corr,
                                    "yahooAgeMin": round((now_ms - anch_at) / 60000, 1)}
                        try:
                            _tmp = "%s.tmp-%d" % (ANCHOR_STATE, os.getpid())
                            json.dump(_st, open(_tmp, "w")); os.replace(_tmp, ANCHOR_STATE)
                        except Exception:
                            pass
                    i["driftCheckAt"] = _st[_dk]["t"]
                    i["driftCheckCorrectionPts"] = _st[_dk].get("corr")
                    i["anchorRatio"] = round(ratio, 5)
                    i["anchorEtfThen"] = round(etf_then, 2)
                    i["anchorEtfThenAt"] = etf_then_at
                    i["anchorCorrectionPts"] = corr
                    i["basisEstimate"] = round(est - px, dec)
                    i["futuresUncertainty"] = (
                        "±%s pts (2σ ratio drift, n=%d)" % (unc_pts, n)
                        if unc_pts is not None else "±a few pts (ratio history building)")
                    i["futuresEstimateNote"] = (
                        "Tradier %s real-time × futures/%s ratio %.4f (ratio from "
                        "delayed Yahoo futures + Tradier %s at anchor time) — "
                        "estimate, not a CME print" % (etf, etf, ratio, etf))
            if est is None and old_est is not None:
                est, method = old_est, "yahoo-proxy"
                age_min = (now_ms - anch_at) / 60000
                why = ("Tradier %s print stale (%.0fm) — anchor neutralized" % (etf, etf_age_min)
                       if rth and etf_age_min is not None and etf_age_min > 5
                       else "ETF closed / Tradier anchor unavailable" if not rth
                       else "Tradier anchor unavailable")
                i["anchorRatio"] = None
                i["anchorCorrectionPts"] = None
                i["basisEstimate"] = round(est - px, dec)
                i["futuresUncertainty"] = ("±a few pts" if age_min <= 15 else
                    "±10+ pts — anchor stale, treat as rough zone only")
                i["futuresEstimateNote"] = (
                    "%s; delayed Yahoo anchor + proxy move since anchor time; "
                    "basis assumed constant — estimate, not a CME print" % why)
            if est is not None:
                i["futuresEstimate"] = est
                i["futuresShift"] = round(est - px, dec)
                i["anchorMethod"] = method
        except Exception as e:
            print("futures anchor failed", i["symbol"], e)
        sz["goalNote"] = (f"${goal} goal: {plan} micros = ${plan*pv}/pt · "
            f"{sz['pointsToGoal']} pts = goal in one trade "
            f"(grade {i.get('grade') or '—'} band {band[0]}–{band[1]} micros, "
            f"cap ${cap}/trade allows {max_by_cap} at this invalidation distance).")
    return data

EXACT_FRESH_MS = 7 * 60 * 1000  # 5-min Actions cadence + build/Pages lag

def apply_exact_levels(i, ex, now_ms):
    """Seed mirror of engine_extras applyExactLevels: fresh exact CME
    candles/price/VWAP/ORB/extremes drive zones/levels/entry-zones/
    invalidation/target with core formulas (stopPad ES3/NQ8, target
    ES10/NQ25, ORB extension). Signal/grade/regime untouched.
    Returns True when exact path applied."""
    bars_raw = ex.get("candles1m") or []
    bars = [{"t": b[0], "o": b[1], "h": b[2], "l": b[3], "c": b[4],
             "v": b[5] if len(b) > 5 else 0}
            for b in bars_raw if len(b) >= 5 and b[4] and b[4] > 0]
    bars.sort(key=lambda c: c["t"])
    px = ex.get("last")
    if px is None or len(bars) < 30 or now_ms - bars[-1]["t"] > 600000:
        return False
    dec = 1 if i["symbol"] == "ES" else 0
    P = ({"loc": 15, "stopPad": 3, "target": 10, "roundStep": 25}
         if i["symbol"] == "ES" else
         {"loc": 40, "stopPad": 8, "target": 25, "roundStep": 100})
    atr = ((i.get("rangeAtr") or {}).get("atr5m")) or (10 if dec else 50)
    clone = {"price": px}
    zones = recompute_zones(clone, bars, atr, dec, int(now_ms))
    zones["source"] = "exact-cme"
    zones["note"] = ("Exact CME supply/demand (base + departure, exact "
                     "1m/5m candles) — uncalibrated proposal, grade "
                     "forward. Levels are exact CME prices.")
    i["zones"] = zones
    levels = []
    def add(name, price):
        if price is not None:
            levels.append({"name": name, "price": round(price, dec),
                           "dist": round(price - px, dec),
                           "source": "exact CME (tastytrade DXLink)"})
    add("VWAP", ex.get("sessionVwap"))
    orb = ex.get("orb") or {}
    if orb:
        add("ORB high", orb.get("high"))
        if orb.get("high") is not None and orb.get("low") is not None:
            add("ORB mid", (orb["high"] + orb["low"]) / 2)
        add("ORB low", orb.get("low"))
    add("Session high", max(c["h"] for c in bars))
    add("Session low", min(c["l"] for c in bars))
    add("Prior day close", ex.get("prevClose"))
    import math
    up = math.ceil(px / P["roundStep"]) * P["roundStep"]
    dn = math.floor(px / P["roundStep"]) * P["roundStep"]
    add("Round %s" % (up + P["roundStep"] if up == px else up),
        up + P["roundStep"] if up == px else up)
    add("Round %s" % dn, dn)
    levels.sort(key=lambda l: abs(l["dist"]))
    i["levels"] = levels
    i["levelsSource"] = "exact-cme"
    above = sorted([l for l in levels if l["dist"] > 0], key=lambda l: l["dist"])
    below = sorted([l for l in levels if l["dist"] < 0], key=lambda l: -l["dist"])
    i["nearestAbove"] = above[0] if above else None
    i["nearestBelow"] = below[0] if below else None
    signal = i.get("signal") or ""
    direction = 1 if "LONG" in signal else -1 if "SHORT" in signal else 0
    if direction and i.get("invalidation") is not None:
        anchor = i["nearestBelow"] if direction > 0 else i["nearestAbove"]
        if anchor:
            i["invalidation"] = round(anchor["price"] - direction * P["stopPad"], dec)
        i["invalidationSource"] = "exact-cme"
        import re as _re
        i["killConditions"] = [
            _re.sub(r"invalidation [\d,]+(\.\d+)?",
                    "invalidation %s" % i["invalidation"], k)
            for k in (i.get("killConditions") or [])]
    if direction and i.get("target") is not None:
        tgt, note = px + direction * P["target"], None
        if "extension" in (i.get("targetNote") or "") and orb.get("high") is not None:
            rng = orb["high"] - orb["low"]
            exts = ([orb["high"] + 0.5 * rng, orb["high"] + rng] if direction > 0
                    else [orb["low"] - 0.5 * rng, orb["low"] - rng])
            nxt = [t for t in exts if (t > px if direction > 0 else t < px)]
            if nxt:
                tgt = nxt[0]
                note = ("ORB extension target from exact CME ORB "
                        "(range %s pts)" % round(rng, dec))
        i["target"] = round(tgt, dec)
        i["targetSource"] = "exact-cme"
        i["targetNote"] = ((note or ("standard %spt scalp target from "
                                      "exact CME price" % P["target"]))
                           + " · exact CME levels")
    sz = i.setdefault("sizing", {})
    points_goal = sz.get("pointsToGoal") or 0
    scalp_ok = signal in ("LONG SCALP OK", "SHORT SCALP OK")
    trend_state = signal in ("TREND LONG", "TREND SHORT")
    zones_out = []
    for l in levels:
        dist = round(l["price"] - px, dec)
        side = "at" if abs(dist) < 0.25 else "above" if dist > 0 else "below"
        aligned = (direction == 0 or (direction > 0 and side != "above")
                   or (direction < 0 and side != "below"))
        goal_px = l["price"] + (points_goal if direction >= 0 else -points_goal)
        beyond = [x for x in levels
                  if (x["price"] >= goal_px if direction >= 0
                      else x["price"] <= goal_px)]
        beyond.sort(key=lambda x: abs(x["price"] - goal_px))
        zones_out.append({
            "name": l["name"], "price": l["price"], "distPts": dist,
            "side": side, "favored": False, "source": "exact-cme",
            "note": ("inside trigger zone" if aligned and abs(dist) <= P["loc"]
                     else "%s pts away — wait for price to come to it" % abs(dist)
                     if aligned else
                     "against current direction — breakout level, not a pullback entry"),
            "longGoalPrice": round(l["price"] + points_goal, dec),
            "shortGoalPrice": round(l["price"] - points_goal, dec),
            "reachesLevel": ("%s %s" % (beyond[0]["name"], beyond[0]["price"])
                             if beyond else None),
            "_aligned": aligned})
    zones_out.sort(key=lambda z: (not z["_aligned"], abs(z["distPts"])))
    zones_out = zones_out[:6]
    for ix, z in enumerate(zones_out):
        z["favored"] = bool(ix == 0 and z.pop("_aligned")
                            and (scalp_ok or trend_state))
    sz["entryZones"] = zones_out
    fav = next((z for z in zones_out if z["favored"]), None)
    entry = fav["price"] if fav else px
    pv = sz.get("pointValuePerMicro") or (5 if i["symbol"] == "ES" else 2)
    plan = sz.get("planMicros") or 1
    if i.get("invalidation") is not None:
        sz["riskDollars"] = round(abs(i["invalidation"] - entry) * plan * pv)
    if i.get("target") is not None:
        sz["rewardDollars"] = round(abs(i["target"] - entry) * plan * pv)
    return True


def apply_exact_orb_env_seed(data, i, ex, now_ms):
    """Seed mirror of applyExactOrbEnv ORB + env provenance: exact 1m
    candles drive ORB range/confirmation/failure/extensions (core
    two-healthy-full-body rule) and the orb env read vote; other exact
    env components (regime/VWAP/ATR/flow/tape) apply on first live tick.
    Env score recomputed from directional reads after patching."""
    import datetime as _dt
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("America/New_York")
    except Exception:
        return False
    bars = [{"t": b[0], "o": b[1], "h": b[2], "l": b[3], "c": b[4],
             "v": b[5] if len(b) > 5 else 0}
            for b in (ex.get("candles1m") or []) if len(b) >= 5 and b[4]]
    bars.sort(key=lambda c: c["t"])
    def hm(t):
        d = _dt.datetime.fromtimestamp(t / 1000, tz)
        return "%02d:%02d" % (d.hour, d.minute)
    orb_bars = [c for c in bars if "09:30" <= hm(c["t"]) < "09:45"]
    if not i.get("orb") or not bars:
        return False
    if len(orb_bars) >= 10:
        high = max(c["h"] for c in orb_bars); low = min(c["l"] for c in orb_bars)
    elif ex.get("last") is not None and i.get("price") is not None \
            and i["orb"].get("high") and i["orb"].get("low"):
        # Exact ORB window thin (collector gaps, Fresh Dec 22: ORB completed
        # DOWN but stale Dec 16 COMPLETE UP stood). Shift today's proxy
        # range by basis and scan exact candles against it chronologically;
        # first healthy pair either direction wins, never stale opposite.
        basis = ex["last"] - i["price"]
        high = i["orb"]["high"] + basis; low = i["orb"]["low"] + basis
    else:
        return False
    rng = high - low; mid = (high + low) / 2
    marked = i["orb"].get("markedAt") or (orb_bars[0]["t"] + 15 * 60000
                                          if orb_bars else bars[0]["t"])
    dec = 1 if i["symbol"] == "ES" else 0
    phase = "forming" if now_ms < marked else "armed"
    direction = up = down = fail = opp = 0
    pending = []; pending_dir = 0; extreme = None; max_ext = None
    confirmed_at = confirmation = broken = completed = outcome = None
    test_note = None; attempt = 0; retest = 0
    beyond_dir = beyond_streak = 0; beyond_since = None
    def healthy(c, d, atr):
        body = abs(c["c"] - c["o"]); r = c["h"] - c["l"]
        if d > 0 and c["c"] <= c["o"]: return None
        if d < 0 and c["c"] >= c["o"]: return None
        if r <= 0 or body / r < 0.60: return None
        if atr and body < 0.25 * atr: return None
        return {"t": c["t"], "o": c["o"], "h": c["h"], "l": c["l"],
                "c": c["c"], "bodyPct": round(body / r * 100),
                "bodyPts": round(body, 2)}
    def confirm(c, d):
        nonlocal phase, direction, confirmed_at, confirmation, broken
        nonlocal completed, outcome, extreme, max_ext, fail, opp
        nonlocal pending, pending_dir, test_note, attempt, retest
        attempt += 1; direction = d; phase = "confirmed"
        confirmed_at = c["t"] + 60000; confirmation = c["c"]
        broken = high if d > 0 else low; completed = outcome = None
        extreme = c["h"] if d > 0 else c["l"]
        max_ext = c["h"] - high if d > 0 else low - c["l"]
        fail = opp = 0; retest = 0
        i["_exactConfirmCandles"] = pending[-2:]
        pending = []; pending_dir = 0; test_note = None
        if max_ext >= rng:
            phase = "complete"; completed = confirmed_at
            outcome = ("completed %s — 1× range extension reached on the "
                       "confirmation candle" % ("up" if d > 0 else "down"))
    if phase != "forming":
        for ci, c in enumerate(bars):
            if c["t"] < marked or c["t"] + 60000 > now_ms + 5000:
                continue
            body_lo = min(c["o"], c["c"]); body_hi = max(c["o"], c["c"])
            above = body_lo > high; below = body_hi < low
            prior = bars[max(0, ci - 14):ci]
            atr = (sum(x["h"] - x["l"] for x in prior) / len(prior)
                   if len(prior) >= 5 else None)
            if phase in ("armed", "testing", "failed"):
                test_dir = 1 if above else -1 if below else 0
                close_dir = 1 if c["c"] > high else -1 if c["c"] < low else 0
                if close_dir and close_dir == beyond_dir:
                    beyond_streak += 1
                elif close_dir:
                    beyond_dir = close_dir; beyond_streak = 1
                    beyond_since = c["t"]
                else:
                    beyond_dir = beyond_streak = 0; beyond_since = None
                if test_dir:
                    if pending_dir and pending_dir != test_dir:
                        up = down = 0; pending = []; pending_dir = 0
                    chk = healthy(c, test_dir, atr)
                    if chk:
                        if pending and c["t"] - pending[-1]["t"] > 300000:
                            up = down = 0; pending = []
                        pending_dir = test_dir
                        if test_dir > 0: up += 1; down = 0
                        else: down += 1; up = 0
                        pending = [x for x in pending if x["t"] != c["t"]][-1:] + [chk]
                        test_note = None
                    else:
                        test_note = ("weak/struggling candle beyond the line "
                                     "— not counted")
                        pending = []; pending_dir = test_dir; up = down = 0
                else:
                    up = down = 0; pending = []; pending_dir = 0
                    test_note = None
                if up >= 2:
                    confirm(c, 1); up = down = 0
                elif down >= 2:
                    confirm(c, -1); up = down = 0
                elif phase != "failed":
                    phase = "testing" if test_dir else "armed"
                continue
            if phase == "confirmed":
                d = direction
                extreme = (max(extreme, c["h"]) if d > 0
                           else min(extreme, c["l"]))
                max_ext = extreme - high if d > 0 else low - extreme
                if max_ext >= rng:
                    phase = "complete"; completed = c["t"] + 60000
                    outcome = ("completed %s — 1× range extension reached"
                               % ("up" if d > 0 else "down"))
                    continue
                if d > 0 and c["l"] <= high and c["c"] > high: retest += 1
                if d < 0 and c["h"] >= low and c["c"] < low: retest += 1
                back = body_hi < high if d > 0 else body_lo > low
                through = body_hi < mid if d > 0 else body_lo > mid
                opp_beyond = below if d > 0 else above
                fail = fail + 1 if back else 0
                if opp_beyond:
                    chk = healthy(c, -d, atr)
                    if chk:
                        if pending and c["t"] - pending[-1]["t"] > 300000:
                            opp = 0; pending = []
                        opp += 1; pending_dir = -d
                        pending = [x for x in pending if x["t"] != c["t"]][-1:] + [chk]
                    else:
                        opp = 0; pending = []; pending_dir = -d
                else:
                    opp = 0
                    if not back:
                        pending = []; pending_dir = 0
                if opp >= 2:
                    confirm(c, -d); up = down = 0
                elif through or fail >= 2:
                    phase = "failed"; completed = c["t"] + 60000
                    outcome = ("failed %s — %s" % (
                        "up" if d > 0 else "down",
                        "full-body close through the ORB mid" if through
                        else "two full-body candles back inside the range"))
                    up = down = 0; pending = []; pending_dir = 0
                    fail = opp = 0
                continue
            if phase == "complete":
                d = direction
                extreme = (max(extreme, c["h"]) if d > 0
                           else min(extreme, c["l"]))
                max_ext = extreme - high if d > 0 else low - extreme
    # Gap reconstruction (Fresh Dec 22): collector missed the confirmation
    # window, so no healthy pair survives in exact bars, yet price extended
    # >=1x the exact ORB range beyond a line with sustained closes beyond
    # it. Reconstruct completion from exact extremes vs the collector's
    # exact ORB high/low, labeled as gap reconstruction in detail — never
    # leave a stale opposite-direction COMPLETE standing.
    gap_note = None
    exo = ex.get("orb") or {}
    if phase in ("armed", "testing") and exo.get("high") and exo.get("low") \
            and (exo.get("bars") or 0) < 10:
        eh, el = float(exo["high"]), float(exo["low"]); erng = eh - el
        post = [c for c in bars if c["t"] >= marked]
        if erng > 0 and post:
            dn_ext = el - min(c["l"] for c in post)
            up_ext = max(c["h"] for c in post) - eh
            for d, ext, line in ((-1, dn_ext, el), (1, up_ext, eh)):
                closes_beyond = [c for c in post
                                 if (c["c"] < line if d < 0 else c["c"] > line)]
                if ext >= erng and len(closes_beyond) >= 2 and \
                        ext >= (up_ext if d < 0 else dn_ext):
                    direction = d; phase = "complete"
                    high, low, rng, mid = eh, el, erng, (eh + el) / 2
                    extreme = (min(c["l"] for c in post) if d < 0
                               else max(c["h"] for c in post))
                    max_ext = ext
                    confirmed_at = closes_beyond[1]["t"] + 60000
                    confirmation = closes_beyond[1]["c"]
                    broken = line
                    hit = next(c for c in post if
                               (c["l"] <= line - erng if d < 0
                                else c["h"] >= line + erng))
                    completed = hit["t"] + 60000
                    outcome = ("completed %s — 1× exact range extension "
                               "reached (gap reconstruction: confirmation "
                               "candles missing in collector gap, sustained "
                               "closes beyond the line + exact extremes)"
                               % ("down" if d < 0 else "up"))
                    i["_exactConfirmCandles"] = [
                        {"t": c["t"], "o": c["o"], "h": c["h"], "l": c["l"],
                         "c": c["c"],
                         "bodyPct": round(abs(c["c"] - c["o"]) /
                                          max(1e-9, c["h"] - c["l"]) * 100)}
                        for c in closes_beyond[:2]]
                    gap_note = outcome
                    break
    px = ex.get("last")
    confirm_count = 2 if phase in ("confirmed", "complete") else min(1, max(up, down, 0))
    confirm_dir = (direction if direction and phase != "failed"
                   else 1 if up else -1 if down else pending_dir)
    broken_dir = beyond_dir if phase in ("testing", "armed", "failed") and beyond_streak >= 2 else 0
    status = {
        "forming": "ORB FORMING — range building (exact CME)",
        "armed": "ORB IN PLAY — levels marked, awaiting confirmation (exact CME)",
        "testing": "ORB TESTING %s — %d of 2 healthy candles, NOT confirmed (exact CME)"
                   % ("UP" if confirm_dir > 0 else "DOWN", confirm_count),
        "confirmed": "ORB CONFIRMED %s · IN PLAY (exact CME)" % ("UP" if direction > 0 else "DOWN"),
        "complete": "ORB COMPLETE %s — PLAYED OUT · DONE" % ("UP" if direction > 0 else "DOWN"),
        "failed": "ORB FAILED %s — DONE (exact CME)" % ("UP" if direction > 0 else "DOWN"),
    }.get(phase, "ORB %s (exact CME)" % phase.upper())
    live_window = bool(i["orb"].get("isCurrentSession")) and now_ms >= marked
    vote_weight = 8 if live_window and phase in ("confirmed", "testing", "failed") else 0
    vote_score = (0 if not vote_weight else direction * 8 if phase == "confirmed"
                  else confirm_dir * 3 if phase == "testing" else -direction * 4)
    ext_mult = round(max_ext / rng, 2) if max_ext is not None and rng else None
    def targets(side):
        return [{"multiple": m,
                 "price": round((high + rng * m) if side > 0 else (low - rng * m), dec),
                 "reached": bool(direction == side and max_ext is not None
                                 and max_ext >= rng * m)}
                for m in (0.5, 1, 1.5, 2)]
    i["orb"].update({
        "high": round(high, dec), "low": round(low, dec),
        "mid": round(mid, dec), "range": round(rng, dec),
        "phase": phase, "statusLabel": status, "state": status,
        "detail": "Exact CME candle scan via tastytrade DXLink. " +
                  (("Confirmed %s %s (%s, exact CME scan); " % (
                        "up" if direction > 0 else "down",
                        _dt.datetime.fromtimestamp(
                            confirmed_at / 1000, tz).strftime("%-I:%M %p ET"),
                        "gap reconstruction, sustained closes beyond line"
                        if gap_note else
                        "two healthy full-body 1m candles"))
                   if confirmed_at else "") +
                  (outcome or "Two healthy full-body 1m candles beyond a "
                              "line confirm; weak/wick candles do not count."),
        "direction": direction, "confirmCount": confirm_count,
        "confirmDirection": confirm_dir, "confirmedAt": confirmed_at,
        "confirmationPrice": confirmation, "brokenLevel": broken,
        "attempt": attempt, "completedAt": completed, "outcome": outcome,
        "extremePrice": extreme,
        "maxExtensionPts": round(max_ext, 2) if max_ext is not None else None,
        "currentExtensionPts": (round(px - high, dec) if direction > 0
                                else round(low - px, dec)) if direction and px else None,
        "extensionMultiple": ext_mult,
        "targetUpHalf": round(high + rng * 0.5, dec),
        "targetUp1": round(high + rng, dec),
        "targetDownHalf": round(low - rng * 0.5, dec),
        "targetDown1": round(low - rng, dec),
        "upTargets": targets(1), "downTargets": targets(-1),
        "distToHigh": round(px - high, dec) if px else None,
        "distToLow": round(px - low, dec) if px else None,
        "confirmCandles": pending if phase in ("testing", "armed", "failed")
                          else i.pop("_exactConfirmCandles", []),
        "testNote": test_note, "brokenDirection": broken_dir,
        "beyondStreak": beyond_streak, "beyondSince": beyond_since,
        "inPlay": phase in ("armed", "testing", "confirmed"),
        "official": now_ms >= marked, "markedAt": marked,
        "voteWeight": vote_weight, "voteScore": vote_score,
        "vote": ("sit" if phase == "complete" and live_window else
                 "bullish" if vote_score > 0 else
                 "bearish" if vote_score < 0 else "neutral"),
        "source": "exact-cme"})
    i["envSource"] = "exact-cme"
    env = data["payload"].get("environment") or {}
    for r in env.get("reads", []):
        rid = r.get("id") or ""
        if rid == "orb-" + i["symbol"]:
            r.update({"weight": vote_weight, "score": vote_score,
                      "vote": i["orb"]["vote"],
                      "source": "exact CME (tastytrade DXLink candles)",
                      "title": r["title"] + " · exact CME",
                      "reading": "%s · high %s / mid %s / low %s (%s pts) · %s"
                                 % (i["orb"].get("dateLabel"), i["orb"]["high"],
                                    i["orb"]["mid"], i["orb"]["low"],
                                    i["orb"]["range"], status)})
        elif rid in ("vwap-", "pressure-", "range-", "volume-"):
            pass
        elif any(rid == k + i["symbol"] for k in
                 ("vwap-", "pressure-", "range-", "volume-")):
            r["source"] = "exact CME on first live tick (seed proxy)"
    directional = [r for r in env.get("reads", []) if (r.get("weight") or 0) > 0]
    total_w = sum(r["weight"] for r in directional)
    if total_w:
        env["score"] = round(sum(r.get("score") or 0 for r in directional)
                             / total_w * 100)
    return True


def merge_exact_cme(data):
    """Attach tastytrade exact-CME snapshot (exact_cme.json, written by
    tastytrade_collector.py in the same Actions run) to ES/NQ instruments.
    Headline/provenance only: i['price'] stays the Hyperliquid proxy the
    signal engine levels are built on. When the exact print is fresh it
    replaces the futures *estimate* anchor (shift = exact - proxy at seed
    time, held constant in-page); when stale it is labeled and never
    anchors or votes."""
    candidates = [os.environ.get("MV_EXACT_CME_FILE"),
                  os.path.join(BASE, "exact_cme.json"),
                  os.path.join(SITE, "exact_cme.json")]
    snap = None
    for path in candidates:
        if path and os.path.exists(path):
            try:
                snap = json.load(open(path))
                break
            except Exception:
                snap = None
    if not snap or not isinstance(snap.get("instruments"), dict):
        return data
    now_ms = time.time() * 1000
    for i in data["payload"]["instruments"]:
        ex = snap["instruments"].get(i["symbol"])
        if not ex:
            continue
        ex = dict(ex)
        # Candles are reference data; cap seed size (page charts stay proxy).
        ex["candles1m"] = (ex.get("candles1m") or [])[-120:]
        received = ex.get("receivedAtMs") or snap.get("asOfMs")
        ex["ageMsAtBuild"] = int(now_ms - received) if received else None
        ex["freshAtBuild"] = bool(received and now_ms - received <= EXACT_FRESH_MS
                                  and (ex.get("last") is not None
                                       or ex.get("bid") is not None))
        ex["source"] = snap.get("source")
        ex["provenance"] = snap.get("provenance")
        i["exactCme"] = ex
        dec = 1 if i["symbol"] == "ES" else 0
        if ex["freshAtBuild"] and ex.get("last") is not None \
                and i.get("price") is not None:
            i["futuresEstimate"] = round(ex["last"], dec)
            i["futuresShift"] = round(ex["last"] - i["price"], dec)
            i["basisEstimate"] = i["futuresShift"]
            i["anchorMethod"] = "tastytrade-exact"
            i["anchorProxyPrice"] = i["price"]
            i["futuresUncertainty"] = "exact CME anchor; levels proxy-shifted"
            i["futuresEstimateNote"] = (
                "exact CME print %s via tastytrade DXLink; zones/levels/"
                "invalidation/target exact CME — signal/regime still "
                "proxy-engine" % ex.get("contract"))
            try:
                apply_exact_levels(i, ex, now_ms)
                apply_exact_orb_env_seed(data, i, ex, now_ms)
            except Exception as e:
                print("exact levels degraded (proxy levels stand):",
                      i.get("symbol"), e)
    data["payload"]["exactCmeMeta"] = {
        "asOfMs": snap.get("asOfMs"), "source": snap.get("source"),
        "freshWindowMs": EXACT_FRESH_MS}
    # Shadow exact-signal episode archive (collector-appended state
    # changes, report-card-ready; ungraded, display only).
    for path in [os.environ.get("MV_EXACT_SHADOW_LOG"),
                 os.path.join(BASE, "exact_shadow_log.json"),
                 os.path.join(SITE, "exact_shadow_log.json")]:
        if path and os.path.exists(path):
            try:
                log = json.load(open(path))
                eps = log.get("episodes") or []
                data["payload"]["shadowArchive"] = {
                    "episodes": eps[-200:], "totalEpisodes": len(eps),
                    "updatedAtMs": log.get("updatedAtMs"),
                    "note": ("exact-candle shadow signal state changes; "
                             "ungraded, never votes")}
                break
            except Exception:
                pass

    # Approaching-area warning episode archive (collector-appended,
    # deduped/cooldown; report-card-ready, ungraded, display only).
    for path in [os.environ.get("MV_EXACT_AREA_WARN_LOG"),
                 os.path.join(BASE, "exact_area_warning_log.json"),
                 os.path.join(SITE, "exact_area_warning_log.json")]:
        if path and os.path.exists(path):
            try:
                log = json.load(open(path))
                eps = log.get("episodes") or []
                data["payload"]["areaWarningArchive"] = {
                    "episodes": eps[-200:], "totalEpisodes": len(eps),
                    "updatedAtMs": log.get("updatedAtMs"),
                    "note": ("exact-CME approaching-area warning episodes "
                             "(trap/accumulation/sweep/acceptance/"
                             "rejection); uncalibrated, never votes")}
                break
            except Exception:
                pass
    return data

def _tradier(*args):
    token = os.environ.get("TRADIER_TOKEN")
    if token:  # GitHub Actions: direct REST with repo secret
        import urllib.parse
        cmd = args[0]
        if cmd == "quote":
            path, params = "/markets/quotes", {"symbols": args[1],
                                               "greeks": "false"}
        elif cmd == "expirations":
            path, params = "/markets/options/expirations", {"symbol": args[1]}
        elif cmd == "chain":
            path = "/markets/options/chains"
            params = {"symbol": args[1], "expiration": args[2],
                      "greeks": "true" if "--greeks" in args else "false"}
        elif cmd == "timesales":
            path = "/markets/timesales"
            params = {"symbol": args[1], "interval": "1min",
                      "start": args[2], "end": args[3]}
        else:
            raise RuntimeError("tradier cmd " + cmd)
        req = urllib.request.Request(
            "https://api.tradier.com/v1" + path + "?"
            + urllib.parse.urlencode(params),
            headers={"Authorization": "Bearer " + token,
                     "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as f:
            return json.load(f)
    r = subprocess.run(["python3", os.path.expanduser(
        "~/workspace/custom-connectors/custom.tradier/bin/tradier.py")] + list(args),
        capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError("tradier helper failed: " + r.stderr.strip()[:300])
    return json.loads(r.stdout)


# Curated biotech names (pipeline_seed.json tickers, Dec 21 2026; 81 names).
BIOTECH_TICKERS = (
    "ABBV ABEO ABVX ADCT AGIO ALNY AMGN ANAB ANNX APLS ARGX ARWR AURA AZN "
    "BCRX BIIB BMY BNTX CAPR CGON CLDX CMPS CORT CRNX CYTK DAWN DBVT DNLI "
    "ERAS EXEL FOLD GERN GILD GSK HCM IBRX IDYA IMMP INCY INSM IONS JAGX "
    "JAZZ KOD LLY LQDA MDGL MIRM MLTX MLYS MRK MRNA NBIX NTLA NVCR NVO NVS "
    "OCUL ONC PFE PRAX PTCT PTGX RARE REGN RGNX RVMD RYTM SLGL SMMT SNY "
    "SRPT STOK TGTX VERA VIR VNDA VRDN VRTX VTRS ZLAB").split()


def _biotech_flow_row(ticker, price):
    """One name's nearest-expiry flow + ATM straddle from Tradier.
    Thresholds mirror biotech-streamlit app.py exactly (uncalibrated)."""
    import math
    from datetime import date, datetime
    if not price:
        return {"ticker": ticker, "error": "no share price"}
    exps = _tradier("expirations", ticker)["expirations"]["date"]
    if isinstance(exps, str):
        exps = [exps]
    today = date.today()
    expiry = dte = None
    for e in exps or []:
        d = datetime.strptime(e, "%Y-%m-%d").date()
        if (d - today).days >= 0:
            expiry, dte = e, (d - today).days
            break
    if not expiry:
        return {"ticker": ticker, "error": "chain fetch failed "
                "(no expirations returned)"}
    opts = _tradier("chain", ticker, expiry)["options"]["option"]
    if isinstance(opts, dict):
        opts = [opts]
    calls = [o for o in opts if o.get("option_type") == "call"]
    puts = [o for o in opts if o.get("option_type") == "put"]
    if not calls and not puts:
        return {"ticker": ticker, "error": "chain fetch failed (empty chain)"}

    def side(rows):
        vol = sum(max(float(o.get("volume") or 0), 0) for o in rows)
        oi = sum(max(float(o.get("open_interest") or 0), 0) for o in rows)
        premium, best = 0.0, None
        for o in rows:
            v = max(float(o.get("volume") or 0), 0)
            o_i = max(float(o.get("open_interest") or 0), 0)
            bid, ask = float(o.get("bid") or 0), float(o.get("ask") or 0)
            mid = (bid + ask) / 2.0
            if bid > 0 and ask >= bid and mid > 0:
                premium += v * mid * 100.0
            if o_i > 0 and v > 0:
                ratio = v / o_i
                if best is None or ratio > best["ratio"]:
                    best = {"ratio": ratio, "volume": v,
                            "strike": float(o.get("strike") or 0)}
        return vol, oi, premium, best

    cv, coi, cprem, cbest = side(calls)
    pv, poi, pprem, pbest = side(puts)
    total_vol, total_oi = cv + pv, coi + poi
    cp = (cv / pv) if pv > 0 else None
    agg = (total_vol / total_oi) if total_oi > 0 else None
    best, best_side = None, None
    for cand, label in ((cbest, "C"), (pbest, "P")):
        if cand and (best is None or cand["ratio"] > best["ratio"]):
            best, best_side = cand, label
    skew = abs(math.log2(cp)) if cp and cp > 0 else 0.0
    score = (agg or 0.0) + (0.5 * min(best["ratio"], 5.0) if best else 0.0)
    score += 0.5 * min(skew, 3.0)
    score += math.log10(total_vol) if total_vol > 0 else 0.0
    heavy = bool(total_vol >= 1000 and (
        (agg is not None and agg >= 1.0)
        or (best and best["ratio"] >= 3.0 and best["volume"] >= 500)
        or (cp is not None and (cp >= 3.0 or cp <= 0.33))))
    elevated = bool(total_vol >= 500 and (
        (agg is not None and agg >= 0.5)
        or (best and best["ratio"] >= 1.5 and best["volume"] >= 250)
        or (cp is not None and (cp >= 2.0 or cp <= 0.5))))
    row = {
        "ticker": ticker, "expiry": expiry, "dte": dte, "price": price,
        "call_vol": cv, "put_vol": pv, "cp_ratio": cp, "vol_oi": agg,
        "max_vol_oi": best["ratio"] if best else None,
        "max_contract": (f"${best['strike']:,.0f}{best_side} "
                         f"({best['volume']:,.0f} contracts)"
                         if best else None),
        "call_premium": cprem, "put_premium": pprem,
        "net_premium": cprem - pprem, "flow_score": score,
        "flow_flag": "🔥" if heavy else ("⚠️" if elevated else ""),
    }

    def atm(rows):
        cands = []
        for o in rows:
            bid, ask = float(o.get("bid") or 0), float(o.get("ask") or 0)
            mid = (bid + ask) / 2.0
            if mid > 0 and o.get("strike") is not None:
                cands.append((abs(float(o["strike"]) - price),
                              float(o["strike"]), mid,
                              (ask - bid) / mid))
        if not cands:
            return None
        _, strike, mid, spread_ratio = min(cands)
        return {"strike": strike, "mid": mid, "spread_ratio": spread_ratio}

    call, put = atm(calls), atm(puts)
    if call is None or put is None:
        row["error"] = ("no reliably priceable ATM strike "
                        "(spread too wide or no quotes)")
        return row
    straddle = call["mid"] + put["mid"]
    pct = straddle / price * 100.0
    if pct > 50.0 and (call["spread_ratio"] > 1.5
                       or put["spread_ratio"] > 1.5):
        row["error"] = ("expected move above 50% but ATM spreads "
                        "too wide to price reliably")
        return row
    row.update({"atm_strike": call["strike"], "call_mid": call["mid"],
                "put_mid": put["mid"], "call_iv": None, "put_iv": None,
                "straddle_usd": straddle, "straddle_pct": pct})
    return row


def build_biotech_flow(data, force=False):
    """Biotech options flow via Tradier, for the Streamlit Biotech
    Pipeline dashboard (Yahoo chains return nothing from Streamlit
    Cloud IPs, verified Dec 21 2026). Embedded in payload.biotechFlow
    so the existing 5-min Actions refresh commits it inside data.json
    with no workflow change; also written to biotech_flow.json beside
    data.json. Rebuild gate: missing, or >45 min old during ET market
    hours (Mon-Fri 8:30 AM-4:15 PM). Fail-open: prior block kept,
    never breaks the MV seed. ~2 Tradier calls/name hourly, bounded."""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    from datetime import datetime
    from zoneinfo import ZoneInfo
    p = data["payload"]
    prev = p.get("biotechFlow") or {}
    now_ms = int(time.time() * 1000)
    now_et = datetime.now(ZoneInfo("America/New_York"))
    mins = now_et.hour * 60 + now_et.minute
    market = now_et.weekday() < 5 and 510 <= mins <= 975
    fresh = prev.get("generatedAt") and \
        now_ms - prev["generatedAt"] < 45 * 60 * 1000
    if LIGHT and prev.get("rows"):
        return prev  # light mode: prior biotech block, age-labeled
    if not force and prev.get("rows") and (fresh or not market):
        _write_biotech_flow_file(prev)
        return prev
    prices = {}
    for i in range(0, len(BIOTECH_TICKERS), 40):
        chunk = BIOTECH_TICKERS[i:i + 40]
        q = _tradier("quote", ",".join(chunk))["quotes"]["quote"]
        if isinstance(q, dict):
            q = [q]
        for row in q or []:
            if row.get("last"):
                prices[row["symbol"]] = float(row["last"])
    rows = []
    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = {ex.submit(_biotech_flow_row, t, prices.get(t)): t
                for t in BIOTECH_TICKERS}
        for f in as_completed(futs):
            try:
                rows.append(f.result())
            except Exception as e:  # fail-open per name
                rows.append({"ticker": futs[f],
                             "error": f"chain fetch failed: {e}"[:160]})
    rows.sort(key=lambda r: r.get("flow_score") or 0, reverse=True)
    block = {"generatedAt": now_ms,
             "generatedAtET": now_et.strftime("%b %-d, %Y %-I:%M %p ET"),
             "source": "Tradier chains via Market Vision Actions "
                       "(hourly gate, market hours)",
             "rows": rows}
    p["biotechFlow"] = block
    _write_biotech_flow_file(block)
    flagged = sum(1 for r in rows if r.get("flow_flag"))
    print("biotech flow:", len(rows), "rows,", flagged, "flagged")
    return block


def _write_biotech_flow_file(block):
    for path in (os.path.join(SITE, "biotech_flow.json"),
                 os.path.join(BASE, "biotech_flow.json")):
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                json.dump(block, f)
        except Exception as e:
            print("biotech_flow.json write failed", path, e)


def build_gex_walls(data):
    """Webull GEX walls block (webull_gex.py, 15-min local pull) into
    payload.gexWalls. Shadow/display only. Keeps prior block age-labeled
    when the file is missing/older; never fabricates."""
    path = os.path.join(BASE, "gex_walls.json")
    try:
        block = json.load(open(path))
    except Exception:
        return data["payload"].get("gexWalls")
    prev = data["payload"].get("gexWalls") or {}
    if block.get("asOf", 0) >= prev.get("asOf", 0) and block.get("symbols"):
        data["payload"]["gexWalls"] = block
    return data["payload"].get("gexWalls")


def build_greeks(data):
    """Tradier option-chain Greeks for SPY (ES) + QQQ (NQ), refreshed hourly.

    Display/annotation only — Greeks do NOT vote in signals yet (uncalibrated,
    grade forward). Sign convention is an ASSUMPTION, labeled on the page:
    dealers long calls / short puts, so call gamma counts +, put gamma −.
    GEX per strike = gamma × open interest × 100 (approx. $ delta change per
    $1 underlying move). Token stays server-side via the connector helper;
    only computed values land in data.json.
    """
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    p = data["payload"]
    now_ms = int(time.time() * 1000)
    prev = p.get("greeks") or {}
    if (LIGHT or (prev.get("asOf") and now_ms - prev["asOf"] < 55 * 60 * 1000)) \
            and (prev.get("symbols") or {}):
        # Hourly cadence — Tradier Greeks update ~hourly. Still refresh the
        # ES/NQ ratio translation against current proxy prices.
        inst = {i["symbol"]: i for i in p["instruments"]}
        for v in prev["symbols"].values():
            fut = v.get("futures")
            _i = inst.get(fut) or {}
            px = (_i.get("futuresEstimate") or _i.get("price")) if fut else None
            if px and v.get("spot"):
                ratio = px / v["spot"]
                for src_k, dst_k in (("callWall", "callWallFut"),
                                     ("putWall", "putWallFut"),
                                     ("zeroGamma", "zeroGammaFut")):
                    v[dst_k] = round(v[src_k] * ratio) if v.get(src_k) else None
        return prev
    et = ZoneInfo("America/New_York")
    today = datetime.now(et).date().isoformat()
    quotes = {x["symbol"]: x for x in
              (p.get("cross", {}).get("tape", {}).get("quotes") or [])}
    inst = {i["symbol"]: i for i in p["instruments"]}
    out = {}
    for sym, fut in (("SPY", "ES"), ("QQQ", "NQ"), ("AAPL", None), ("MSFT", None),
                     ("NVDA", None), ("AMZN", None), ("GOOGL", None),
                     ("META", None), ("TSLA", None)):
        exps = _tradier("expirations", sym)["expirations"]["date"]
        exps = [e for e in exps if e >= today][:2]  # 0DTE + next
        spot = (quotes.get(sym) or {}).get("price")
        if not spot:
            q = _tradier("quote", sym)["quotes"]["quote"]
            spot = q["last"] if isinstance(q, dict) else q[0]["last"]
        by_strike, pc_oi, pc_vol, updated, contracts = {}, [0, 0], [0, 0], None, []
        exp_move = None
        atm_iv = skew = None
        for ei, exp in enumerate(exps):
            opts = _tradier("chain", sym, exp, "--greeks")["options"]["option"]
            if isinstance(opts, dict):
                opts = [opts]
            for o in opts:
                g = o.get("greeks") or {}
                gamma, oi = g.get("gamma"), o.get("open_interest") or 0
                if gamma is None:
                    continue
                k = float(o["strike"])
                sgn = 1 if o["option_type"] == "call" else -1
                row = by_strike.setdefault(k, {"call": 0.0, "put": 0.0})
                row["call" if sgn > 0 else "put"] += gamma * oi * 100
                pc_oi[0 if sgn < 0 else 1] += oi
                pc_vol[0 if sgn < 0 else 1] += o.get("volume") or 0
                if g.get("updated_at"):
                    updated = max(updated or "", g["updated_at"])
                if g.get("mid_iv") and oi:
                    from datetime import datetime as _dt
                    t_exp = _dt.fromisoformat(exp + "T16:00:00").replace(tzinfo=et)
                    yrs = max((t_exp.timestamp() - time.time()) / (365.25 * 86400), 1e-4)
                    contracts.append((k, g["mid_iv"], yrs, sgn, oi))
            if ei == 0:  # ATM IV + 25Δ skew from nearest expiry
                near = min(opts, key=lambda o: abs(float(o["strike"]) - spot))
                atm = [o for o in opts if float(o["strike"]) == float(near["strike"])
                       and (o.get("greeks") or {}).get("mid_iv")]
                if atm:
                    atm_iv = round(sum(o["greeks"]["mid_iv"] for o in atm)
                                   / len(atm) * 100, 1)
                    mids = [((o.get("bid") or 0) + (o.get("ask") or 0)) / 2
                            for o in atm if o.get("bid") and o.get("ask")]
                    if len(mids) == 2:
                        exp_move = round(sum(mids), 2)  # ATM straddle mid
                def iv_at(target, typ):
                    c = [o for o in opts if o["option_type"] == typ
                         and (o.get("greeks") or {}).get("delta") is not None
                         and o["greeks"].get("mid_iv")]
                    if not c:
                        return None
                    o = min(c, key=lambda o: abs(o["greeks"]["delta"] - target))
                    return o["greeks"]["mid_iv"] * 100
                piv, civ = iv_at(-0.25, "put"), iv_at(0.25, "call")
                if piv is not None and civ is not None:
                    skew = round(piv - civ, 1)
        strikes = sorted(by_strike)
        call_wall = max(strikes, key=lambda k: by_strike[k]["call"])
        put_wall = max(strikes, key=lambda k: by_strike[k]["put"])
        net = {k: by_strike[k]["call"] - by_strike[k]["put"] for k in strikes}
        # Zero-gamma flip: re-price every contract's gamma (Black-Scholes,
        # its own IV/expiry) at hypothetical spots; flip = spot where total
        # signed GEX crosses zero, nearest to current spot. Estimate only.
        import math
        def total_gex(s):
            tot = 0.0
            for k, iv, yrs, sgn, oi in contracts:
                if iv <= 0:
                    continue
                d1 = (math.log(s / k) + 0.5 * iv * iv * yrs) / (iv * math.sqrt(yrs))
                gamma = math.exp(-d1 * d1 / 2) / (s * iv * math.sqrt(yrs)
                                                  * math.sqrt(2 * math.pi))
                tot += sgn * gamma * oi * 100
            return tot
        flip, crossings = None, []
        step = max(spot * 0.001, 0.05)
        s_prev, g_prev = spot * 0.85, total_gex(spot * 0.85)
        s = s_prev + step
        while s <= spot * 1.15:
            g = total_gex(s)
            if (g_prev < 0) != (g < 0) and g != g_prev:
                crossings.append(s_prev + step * abs(g_prev) / (abs(g_prev) + abs(g)))
            s_prev, g_prev, s = s, g, s + step
        if crossings:
            flip = round(min(crossings, key=lambda x: abs(x - spot)), 2)
        i = inst.get(fut) or {}
        # Translate via proxy/spot ratio so wall levels sit on the same
        # scale as the ES/NQ banner levels (delayed-anchor estimate drifts).
        fut_px = i.get("futuresEstimate") or i.get("price")
        ratio = (fut_px / spot) if fut_px and spot else None
        def tr(x):
            return round(x * ratio) if (x is not None and ratio) else None
        upd_ms = None
        if updated:  # Tradier greeks.updated_at is UTC (verified Dec 15)
            upd_ms = int(datetime.strptime(updated, "%Y-%m-%d %H:%M:%S")
                         .replace(tzinfo=timezone.utc).timestamp() * 1000)
        out[sym] = {
            "futures": fut, "spot": spot, "expirations": exps,
            "callWall": call_wall, "putWall": put_wall, "zeroGamma": flip,
            "callWallFut": tr(call_wall), "putWallFut": tr(put_wall),
            "zeroGammaFut": tr(flip),
            "netGex": round(sum(net.values())),
            "callGex": round(sum(v["call"] for v in by_strike.values())),
            "putGex": round(sum(v["put"] for v in by_strike.values())),
            "pcOiRatio": round(pc_oi[0] / pc_oi[1], 2) if pc_oi[1] else None,
            "pcVolRatio": round(pc_vol[0] / pc_vol[1], 2) if pc_vol[1] else None,
            "atmIv": atm_iv, "skew25": skew, "expMove": exp_move,
            "greeksUpdatedAt": upd_ms,
            "topStrikes": [{"strike": k, "net": round(net[k]),
                            "call": round(by_strike[k]["call"]),
                            "put": round(by_strike[k]["put"])}
                           for k in sorted(strikes, key=lambda k: -abs(net[k]))[:6]],
        }
    p["greeks"] = {
        "asOf": now_ms, "source": "Tradier production option chains (real-time)",
        "staleAfterMin": 90, "symbols": out,
        "note": ("Dealer gamma from Tradier chains (0DTE + next expiry). Sign "
                 "convention is an assumption: dealers long calls / short puts "
                 "(call gamma +, put gamma −). GEX = gamma × OI × 100 per "
                 "strike. ES/NQ levels are ratio-translated estimates, not CME "
                 "prints. Display only — Greeks do not vote in signals yet; "
                 "uncalibrated, graded forward. Stale >90 min = neutral."),
    }
    return p["greeks"]


def latest_dos_brief(today):
    """Fresh's existing D.O.S. Morning Brief (~8:45 AM ET daily) — embed the
    latest dated brief file; stale-labeled when it is not today's. Public
    link re-shared daily under Fresh's Nov 5 standing approval."""
    import glob, re
    roots = [".", os.path.expanduser("~/workspace/goals/d-o-s-morning-brief/briefs"),
             os.path.expanduser("~/workspace/goals/d-o-s-morning-brief/hidden_files")]
    best = None
    for root in roots:
        for path in glob.glob(os.path.join(root, "*.md")):
            m = re.search(r"(20\d\d-\d\d-\d\d)", os.path.basename(path))
            if not m or "run_log" in os.path.basename(path):
                continue
            if best is None or m.group(1) > best[0]:
                best = (m.group(1), path)
    if not best:
        # CI (GitHub Actions) has no brief files: carry the prior seed's
        # brief forward instead of blanking it.
        try:
            old = json.load(open(DATA))
            prev = ((old.get("payload") or {}).get("dayBrief") or {}).get("dosBrief")
            if prev and prev.get("markdown"):
                prev = dict(prev)
                prev["stale"] = prev.get("dateET") != today
                return prev
        except Exception:
            pass
        return {"dateET": None, "markdown": "", "stale": True,
                "staleNote": "No D.O.S. Morning Brief file found.",
                "url": "https://muse.ai/s/d-o-s-morning-brief-yh6xcxtxv3qxvxbe/gHR2NWd4csT1GZzKVz6-dzrU1bPAOAExfoMLYH6Z76E"}
    date, path = best
    try:
        md = open(path, encoding="utf-8", errors="replace").read()[:24000]
    except Exception:
        md = ""
    return {"dateET": date, "markdown": md, "sourceFile": os.path.basename(path),
            "stale": date != today,
            "staleNote": None if date == today else
                         f"Latest D.O.S. Morning Brief is {date} ET — not today's yet.",
            "url": "https://muse.ai/s/d-o-s-morning-brief-yh6xcxtxv3qxvxbe/gHR2NWd4csT1GZzKVz6-dzrU1bPAOAExfoMLYH6Z76E"}


def build_stocks_on_watch(data):
    """Stocks on Watch (spec stocks_on_watch_spec.md): load curated
    stocks_on_watch.json into payload.stocksOnWatch. Fail-open: keep prior
    block; card falls back to dated embedded list. Tiny file read, so NOT
    light-mode gated. Picks the newest asOf among candidate copies (repo
    root / site / publish / railway-seed collectors layouts differ)."""
    p = data["payload"]
    cands = [os.path.join(BASE, "stocks_on_watch.json"),
             os.path.join(SITE, "stocks_on_watch.json"),
             os.path.join(BASE, "publish", "stocks_on_watch.json"),
             os.path.join(BASE, "..", "stocks_on_watch.json"),
             os.path.join(BASE, "railway-seed", "collectors", "stocks_on_watch.json"),
             os.path.join(BASE, "railway-seed", "stocks_on_watch.json")]
    best = None
    for path in cands:
        try:
            w = json.load(open(path))
            if isinstance(w, dict) and w.get("names"):
                if best is None or str(w.get("asOf") or "") > str(best.get("asOf") or ""):
                    best = w
        except Exception:
            continue
    if best is None:
        return p.get("stocksOnWatch")
    try:
        from zoneinfo import ZoneInfo
        from datetime import datetime
        today = datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d")
        best = dict(best)
        best["stale"] = str(best.get("asOf") or "") != today
    except Exception:
        pass
    p["stocksOnWatch"] = best
    return best


def build_day_brief(data):
    """Day Brief regenerated every build (premarket + intraday), date-stamped.

    Composed from live builder data + latest engine re-seed (macro/overnight/
    calendar). Stale-labeled when the engine seed is not from today ET.
    """
    from datetime import datetime
    from zoneinfo import ZoneInfo
    et = ZoneInfo("America/New_York")
    now = datetime.now(et)
    p = data["payload"]; e = p["environment"]
    engine_at = p.get("engineAsOf")
    engine_date = (datetime.fromtimestamp(engine_at / 1000, et).date().isoformat()
                   if engine_at else None)
    today = now.date().isoformat()
    phase = ("premarket" if (now.hour, now.minute) < (9, 30) else
             "intraday" if (now.hour, now.minute) < (16, 0) else "postmarket")
    overnight = e.get("overnight") or []
    overnight = [m for m in overnight if m.get("changePct") is not None]
    ov_avg = (round(sum(m["changePct"] for m in overnight) / len(overnight), 2)
              if overnight else None)
    macro = sorted(e.get("macro") or [], key=lambda m: -abs(m.get("changePct") or 0))[:4]
    cal = e.get("calendar") or {}
    plans = []
    for i in p["instruments"]:
        dec = 1 if i["symbol"] == "ES" else 0
        b = i.get("bounce") or {}; z = i.get("zones") or {}
        plans.append({
            "symbol": i["symbol"], "price": i["price"], "signal": i["signal"],
            "grade": i.get("grade"), "regime": i.get("regime"),
            "regimeScore": i.get("regimeScore"), "vwap": i.get("vwap"),
            "orb": {k: (i.get("orb") or {}).get(k) for k in
                    ("high", "low", "mid", "statusLabel")},
            "target": i.get("target"), "invalidation": i.get("invalidation"),
            "killConditions": i.get("killConditions") or [],
            "bounce": {k: b.get(k) for k in ("state", "label", "detail")},
            "nearestDemand": z.get("nearestDemand"),
            "nearestSupply": z.get("nearestSupply"),
            "plan": (f"{i['signal']} grade {i.get('grade') or '—'} — "
                     f"{i.get('archetype') or ''} Target {i.get('target')} / "
                     f"invalidation {i.get('invalidation')} (proxy levels). "
                     f"{b.get('label') or ''}: {b.get('detail') or ''}"),
        })
    summary = (
        f"{e.get('dayType') or 'Day type forming'} · Environment {e.get('score')} "
        f"{e.get('state')}. Overnight proxies avg {ov_avg}% "
        f"({sum(1 for m in overnight if m['changePct'] > 0)} up / "
        f"{sum(1 for m in overnight if m['changePct'] < 0)} down). "
        f"Calendar: {cal.get('state') or 'unknown'}"
        f"{' — next ' + cal['next']['title'] if cal.get('next') else ''}. "
        + " ".join(f"{pl['symbol']} {pl['signal']} ({pl['regime']} {pl['regimeScore']})."
                   for pl in plans))
    p["dayBrief"] = {
        "dateET": today, "generatedAt": int(time.time() * 1000), "phase": phase,
        "headline": e.get("dayType") or "Market Vision Day Brief",
        "summary": summary, "brief": e.get("dayBrief") or "",
        "environment": {"score": e.get("score"), "state": e.get("state"),
                        "summary": e.get("summary")},
        "overnight": overnight, "overnightAvgPct": ov_avg, "macro": macro,
        "calendar": {"state": cal.get("state"), "stateNote": cal.get("stateNote"),
                     "next": cal.get("next"),
                     "upcoming": (cal.get("upcoming") or [])[:6]},
        "headlines": (e.get("headlines") or [])[:6],
        "plans": plans, "engineAsOf": engine_at, "engineDateET": engine_date,
        # Brief is generated fresh each build and dated today; only the
        # macro/calendar inputs inherit engine-seed age (engineStale).
        "stale": False, "engineStale": engine_date != today,
        "staleNote": (None if engine_date == today else
                      f"Macro/calendar inputs from {engine_date or 'unknown date'} "
                      "engine seed; brief itself generated today, tape/bounce/zones live."),
        "dosBrief": latest_dos_brief(today),
        "note": "Daily Brief = Fresh's D.O.S. Morning Brief (8:45 AM ET) embedded automatically + live Market Vision plan below. Proxy levels, analysis only.",
    }
    return p["dayBrief"]


def gh_read(tool, args):
    r = subprocess.run(["github", "call-read-tool", "--name", tool,
                        "--arguments-json", json.dumps(args)],
                       capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise RuntimeError("github %s failed: %s" % (tool, r.stderr.strip()[:300]))
    return json.loads(r.stdout)


def push():
    rec = json.load(open(SYNC)) if os.path.exists(SYNC) else []
    entries = [e for e in rec if e.get("repo") == REPO and "data.json" in (e.get("paths") or [])]
    changed = ["data.json", "index.html", "README.md"] if not entries else ["data.json"]
    if entries:  # verify head has not moved under us
        commits = gh_read("list_commits", {"owner": OWNER, "repo": REPO,
                                           "branch": BRANCH, "per_page": 1})
        items = commits.get("commits") or commits.get("items") or []
        live = items and (items[0].get("sha") or items[0].get("commit_sha"))
        if live and live != entries[-1]["commit_sha"]:
            raise RuntimeError("branch head moved %s -> %s; reconcile" % (entries[-1]["commit_sha"], live))
    paths_file = "/tmp/market_vision_paths.txt"
    with open(paths_file, "wb") as f:
        f.write("\x00".join(changed).encode() + b"\x00")
    r = subprocess.run(["github", "push-files", "--owner", OWNER, "--repo", REPO,
                        "--branch", BRANCH, "--message", "Market Vision refresh (auto builder)",
                        "--source-dir", SITE, "--paths-file", paths_file],
                       capture_output=True, text=True, timeout=300)
    if r.returncode != 0:
        raise RuntimeError("push-files failed: " + (r.stderr.strip()[:500] or r.stdout.strip()[:500]))
    m = re.search(r"\b([0-9a-f]{40})\b", r.stdout or "")
    if not m:
        raise RuntimeError("push ok but no SHA in output; not recording")
    rec.append({"owner": OWNER, "repo": REPO, "branch": BRANCH, "source_dir": SITE,
                "commit_sha": m.group(1), "paths": sorted(set(changed) | {"data.json"})})
    tmp = "%s.tmp-%d" % (SYNC, os.getpid())
    json.dump(rec, open(tmp, "w"), indent=1)
    os.replace(tmp, SYNC)
    print("pushed", m.group(1), changed)


if __name__ == "__main__" and os.environ.get("GITHUB_ACTIONS") and not (
        os.environ.get("FINNHUB_API_KEY") and os.environ.get("TRADIER_TOKEN")):
    # Secrets not added yet (Dec 16): do not overwrite the good local seed
    # with a keyless CI build. Exit clean; workflow commits nothing.
    print("CI secrets missing; skipping build")
    raise SystemExit(0)

if __name__ == "__main__":
    if "--state-file" in sys.argv:
        data = seed_from_state(sys.argv[sys.argv.index("--state-file") + 1])
        if "--refresh" in sys.argv:
            data = refresh_tape(data)
    else:
        data = refresh_tape(json.load(open(DATA)))
    json.dump(data, open(DATA, "w"))
    print("build", data["build"], "tape ok", data["payload"]["cross"]["tape"]["ok"])
    if "--push" in sys.argv:
        push()
