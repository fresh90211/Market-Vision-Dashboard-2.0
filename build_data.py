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
    p["asOf"] = int(time.time() * 1000)
    data["build"] = data.get("build", 0) + 1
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
