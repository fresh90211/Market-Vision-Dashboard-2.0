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
  add --push to publish data.json (and index.html/README.md when changed)
"""
import json, os, re, subprocess, sys, time, urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
SITE = os.path.join(BASE, "site")
DATA = os.path.join(SITE, "data.json")
SYNC = os.path.join(BASE, "site.muse-github-snapshot-sync.json")
OWNER, REPO, BRANCH = "fresh90211", "Market-Vision-Dashboard-2.0", "main"
SYMS = ["SPY", "QQQ", "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "TSLA"]


def finnhub():
    r = subprocess.run(["python3", os.path.expanduser(
        "~/workspace/custom-connectors/custom.finnhub/bin/finnhub_quote.py")] + SYMS,
        capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError("finnhub helper failed: " + r.stderr.strip()[:300])
    return json.loads(r.stdout)


def hl_candles(coin, interval, hours):
    now = int(time.time() * 1000)
    req = urllib.request.Request("https://api.hyperliquid.xyz/info",
        data=json.dumps({"type": "candleSnapshot", "req": {"coin": coin,
            "interval": interval, "startTime": now - hours * 3600 * 1000,
            "endTime": now}}).encode(),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as f:
        d = json.load(f)
    return [[c["t"], float(c["o"]), float(c["h"]), float(c["l"]), float(c["c"])] for c in d]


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
    return {"build": old.get("build", 0) + 1, "payload": p, "pnl": d["pnl"],
            "todayStats": d["outcomes"]["todayStats"], "log": d["log"][:8]}


def refresh_tape(data):
    q = finnhub()
    quotes = [{"symbol": s, "price": q[s]["c"], "change": q[s]["d"],
               "changePct": q[s]["dp"], "dayHigh": q[s]["h"], "dayLow": q[s]["l"],
               "dayOpen": q[s]["o"], "prevClose": q[s]["pc"],
               "quoteAt": q[s]["t"] * 1000, "error": None} for s in SYMS if s in q]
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
        recompute_orb(_i)
    recompute_derived(data)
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
        req = urllib.request.Request("https://api.hyperliquid.xyz/info",
            data=json.dumps({"type": "candleSnapshot", "req": {"coin": i["proxyCoin"],
                "interval": "1m", "startTime": start,
                "endTime": int(time.time() * 1000)}}).encode(),
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as f:
            candles = json.load(f)
    except Exception as e:
        print("orb scan failed", i["symbol"], e)
        return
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
            o["statusLabel"] = f"ORB COMPLETE {word} — PLAYED OUT · DONE"
            o["phase"] = "complete"; o["inPlay"] = False
            o["outcome"] = f"1x extension reached (max {o['extensionMultiple']}x)"
            o["detail"] = (f"Confirmed {word.lower()} {when} (two healthy 1m candles, builder scan); "
                           f"1x range extension reached — ORB play finished, don't chase it as an ORB trade.")
        else:
            o["statusLabel"] = f"ORB CONFIRMED {word} — IN PLAY"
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


def recompute_derived(data):
    """Recompute goal/sizing/entry-zone math from CURRENT proxy price each
    build (seed values go stale within minutes). Signal/grade/regime/env
    still come from the artifact engine seed — labeled on the page."""
    p = data["payload"]
    goal = (data.get("pnl") or {}).get("settings", {}).get("goal", 500)
    remaining = (data.get("pnl") or {}).get("remaining", goal)
    cap = (data.get("pnl") or {}).get("settings", {}).get("perTradeCap", 100)
    for i in p["instruments"]:
        px, dec = i["price"], (1 if i["symbol"] == "ES" else 0)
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
            sz["waitGuidance"] = ("Target already reached/passed on the proxy — this plan is played out. "
                "Wait for a fresh engine setup; don't chase the move already made.")
            sz["recommendedNow"] = 0
        elif fav and i["signal"] not in ("NO TRADE", "WAIT"):
            sz["waitGuidance"] = (f"WAIT for the pullback — best place to place it is {fav['name']} "
                f"{fav['price']:,.{dec}f} ({abs(fav['distPts'])} pts {'above' if fav['distPts']>0 else 'below'}); "
                f"planned {plan} micros only when a trigger confirms there. "
                f"Chasing mid-range risks the goal for a worse entry.")
        try:  # delayed Yahoo futures anchor, refreshed each build
            anch, anch_at = yahoo_anchor("ES=F" if i["symbol"] == "ES" else "NQ=F")
            i["futuresAnchor"], i["futuresAnchorAt"] = anch, anch_at
            i["basis"] = round(px - anch, dec)
            candles = i.get("candles1m") or []
            past = [c for c in candles if c[0] <= anch_at]
            if past:  # anchor + proxy move since anchor time (basis assumed constant)
                i["futuresEstimate"] = round(anch + (px - past[-1][4]), dec)
                i["futuresShift"] = round(i["futuresEstimate"] - px, dec)
                age_min = (time.time() * 1000 - anch_at) / 60000
                i["futuresUncertainty"] = ("±a few pts" if age_min <= 15 else
                    "±10+ pts — anchor stale, treat as rough zone only")
                i["futuresEstimateNote"] = "delayed anchor + proxy move since anchor time; basis assumed constant — estimate, not a CME print"
        except Exception as e:
            print("yahoo anchor failed", i["symbol"], e)
        sz["goalNote"] = (f"${goal} goal: {plan} micros = ${plan*pv}/pt · "
            f"{sz['pointsToGoal']} pts = goal in one trade "
            f"(grade {i.get('grade') or '—'} band {band[0]}–{band[1]} micros, "
            f"cap ${cap}/trade allows {max_by_cap} at this invalidation distance).")
    return data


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


if __name__ == "__main__":
    if "--state-file" in sys.argv:
        data = seed_from_state(sys.argv[sys.argv.index("--state-file") + 1])
    else:
        data = refresh_tape(json.load(open(DATA)))
    json.dump(data, open(DATA, "w"))
    print("build", data["build"], "tape ok", data["payload"]["cross"]["tape"]["ok"])
    if "--push" in sys.argv:
        push()
