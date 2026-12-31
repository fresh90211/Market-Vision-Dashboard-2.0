#!/usr/bin/env python3
"""Webull GEX walls collector (Fresh approved Dec 31 2026, shadow/display).

Pulls SPY/QQQ option chains via the read-only custom.webull connector
(get_option_contracts + get_option_snapshot only; no account data, no
orders), computes dealer-gamma walls/flip + IV expected move, writes
gex_walls.json next to this file and grades wall rejections forward in
gex_wall_log.json. SPY->ES, QQQ->NQ ratio-translated estimates.
Sign convention ASSUMED (dealers long calls / short puts), labeled.
OI is daily; volume/gamma/IV update intraday. Stale >45m = neutral.
Shadow only: no vote/grade/sizing anywhere.
Usage: webull_gex.py [--force]  (market-hours gate unless --force)
"""
import json, math, os, subprocess, sys, time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

BASE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(BASE, "gex_walls.json")
LOG = os.path.join(BASE, "gex_wall_log.json")
CLIENT = os.path.expanduser("~/workspace/custom-connectors/custom.webull/bin/client.py")
ET = ZoneInfo("America/New_York")

def call(tool, args, _try=0):
    import tempfile
    fd, tmp = tempfile.mkstemp(suffix=".json")
    with os.fdopen(fd, "w") as f:
        json.dump(args, f)
    r = subprocess.run(["python3", CLIENT, "call-tool", "--name", tool,
                        "--arguments-file", tmp],
                       capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise RuntimeError(tool + " failed: " + (r.stderr or r.stdout)[:300])
    try:
        d = json.loads(r.stdout)
    except Exception:
        if _try < 3:
            time.sleep(5 * (_try + 1)); return call(tool, args, _try + 1)
        raise
    return json.loads(d["content"][0]["text"])

def spot(sym):
    rows = call("get_stock_snapshot", {"symbols": sym, "category": "US_ETF",
                "extend_hour_required": True, "overnight_required": False})
    r = rows[0] if isinstance(rows, list) else rows
    for k in ("price", "close", "last_price", "lastPrice"):
        if r.get(k):
            return float(r[k])
    raise RuntimeError("no spot for " + sym + ": " + str(r)[:200])

def expiries(today):
    out, d = [], today
    while len(out) < 2:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out

def chain(sym, exp, lo, hi):
    rows, last = [], None
    for _ in range(6):
        args = {"category": "US_OPTION", "underlying_symbols": sym,
                "start_date": exp, "page_size": 1000,
                "strike_price_gte": str(round(lo, 2)),
                "strike_price_lte": str(round(hi, 2))}
        if last:
            args["last_instrument_id"] = last
        page = call("get_option_contracts", args)
        if not page:
            break
        rows += [r for r in page if r.get('expiration_date') == exp]
        if len(page) < 1000:
            break
        last = page[-1]["instrument_id"]
    return rows

def build(sym, fut, today):
    px = spot(sym)
    exps = expiries(today)
    contracts = []
    for exp in exps:
        contracts += chain(sym, exp, px * 0.96, px * 1.04)
    by_sym = {c["symbol"]: c for c in contracts}
    syms = list(by_sym)
    from concurrent.futures import ThreadPoolExecutor
    batches = [",".join(syms[i:i+20]) for i in range(0, len(syms), 20)]
    snaps = []
    with ThreadPoolExecutor(max_workers=2) as ex:
        for part in ex.map(lambda b: call("get_option_snapshot",
                           {"symbols": b, "category": "US_OPTION"}), batches):
            snaps += part
    by_strike, rows = {}, []
    for s in snaps:
        c = by_sym.get(s["symbol"])
        if not c:
            continue
        try:
            gamma = float(s.get("gamma") or 0); oi = float(s.get("open_interest") or 0)
            vol = float(s.get("volume") or 0); iv = float(s.get("imp_vol") or 0)
            k = float(c["strike_price"])
        except (TypeError, ValueError):
            continue
        sgn = 1 if c["option_type"] == "CALL" else -1
        row = by_strike.setdefault(k, {"call": 0.0, "put": 0.0, "callVol": 0.0, "putVol": 0.0})
        row["call" if sgn > 0 else "put"] += gamma * oi * 100
        row["callVol" if sgn > 0 else "putVol"] += gamma * vol * 100
        t_exp = datetime.fromisoformat(c["expiration_date"] + "T16:00:00").replace(tzinfo=ET)
        yrs = max((t_exp.timestamp() - time.time()) / (365.25 * 86400), 1e-4)
        bid, ask = float(s.get("bid") or 0), float(s.get("ask") or 0)
        rows.append({"k": k, "iv": iv, "yrs": yrs, "sgn": sgn, "oi": oi,
                     "exp": c["expiration_date"],
                     "mid": (bid + ask) / 2 if bid and ask else None})
    if not by_strike:
        raise RuntimeError(sym + ": empty chain")
    strikes = sorted(by_strike)
    call_wall = max(strikes, key=lambda k: by_strike[k]["call"])
    put_wall = max(strikes, key=lambda k: by_strike[k]["put"])
    net = {k: by_strike[k]["call"] - by_strike[k]["put"] for k in strikes}
    def total_gex(s):
        tot = 0.0
        for r in rows:
            if r["iv"] <= 0 or not r["oi"]:
                continue
            d1 = (math.log(s / r["k"]) + 0.5 * r["iv"]**2 * r["yrs"]) / (r["iv"] * math.sqrt(r["yrs"]))
            g = math.exp(-d1 * d1 / 2) / (s * r["iv"] * math.sqrt(r["yrs"]) * math.sqrt(2 * math.pi))
            tot += r["sgn"] * g * r["oi"] * 100
        return tot
    flip, crossings = None, []
    step = max(px * 0.001, 0.05); s_prev, g_prev = px * 0.92, total_gex(px * 0.92)
    s = s_prev + step
    while s <= px * 1.08:
        g = total_gex(s)
        if (g_prev < 0) != (g < 0) and g != g_prev:
            crossings.append(s_prev + step * abs(g_prev) / (abs(g_prev) + abs(g)))
        s_prev, g_prev, s = s, g, s + step
    if crossings:
        flip = round(min(crossings, key=lambda x: abs(x - px)), 2)
    atm_k = min(strikes, key=lambda k: abs(k - px))
    atm = [r for r in rows if r["k"] == atm_k and r["exp"] == exps[0]]
    atm_iv = round(sum(r["iv"] for r in atm) / len(atm) * 100, 1) if atm else None
    mids = [r["mid"] for r in atm if r["mid"]]
    exp_move = round(sum(mids), 2) if len(mids) == 2 else None
    return {"futures": fut, "spot": px, "expirations": exps,
            "callWall": call_wall, "putWall": put_wall, "zeroGamma": flip,
            "netGex": round(sum(net.values())),
            "callGex": round(sum(v["call"] for v in by_strike.values())),
            "putGex": round(sum(v["put"] for v in by_strike.values())),
            "atmIv": atm_iv, "expMove": exp_move,
            "expMovePct": round(exp_move / px * 100, 2) if exp_move else None,
            "contracts": len(snaps),
            "topStrikes": [{"strike": k, "net": round(net[k]),
                            "call": round(by_strike[k]["call"]),
                            "put": round(by_strike[k]["put"])}
                           for k in sorted(strikes, key=lambda k: -abs(net[k]))[:6]]}

def grade(block):
    """Forward-grade wall touches from successive spot prints in the log.
    Touch = spot within 0.15% of wall; rejection = later print >=0.25%
    away on the inside; acceptance = print >=0.15% through. Priors."""
    try:
        log = json.load(open(LOG))
    except Exception:
        log = {"prints": [], "events": []}
    now = block["asOf"]
    for sym, v in block["symbols"].items():
        log["prints"].append({"t": now, "sym": sym, "spot": v["spot"],
                              "callWall": v["callWall"], "putWall": v["putWall"]})
    log["prints"] = log["prints"][-4000:]
    open_ev = {(e["sym"], e["wall"], e["level"]) for e in log["events"] if e["outcome"] == "pending"}
    for p in log["prints"][-2:]:
        for wall, lvl in (("call", p["callWall"]), ("put", p["putWall"])):
            if abs(p["spot"] - lvl) <= lvl * 0.0015 and (p["sym"], wall, lvl) not in open_ev:
                log["events"].append({"t": p["t"], "sym": p["sym"], "wall": wall,
                                      "level": lvl, "outcome": "pending"})
    for e in log["events"]:
        if e["outcome"] != "pending":
            continue
        later = [p for p in log["prints"] if p["sym"] == e["sym"] and p["t"] > e["t"]]
        for p in later:
            d = (p["spot"] - e["level"]) / e["level"]
            if e["wall"] == "call":
                if d >= 0.0015: e["outcome"] = "accepted-through"; break
                if d <= -0.0025: e["outcome"] = "rejected"; break
            else:
                if d <= -0.0015: e["outcome"] = "accepted-through"; break
                if d >= 0.0025: e["outcome"] = "rejected"; break
        if e["outcome"] == "pending" and now - e["t"] > 6 * 3600 * 1000:
            e["outcome"] = "unresolved"
    log["events"] = log["events"][-1000:]
    done = [e for e in log["events"] if e["outcome"] in ("rejected", "accepted-through")]
    block["grading"] = {"touches": len(done),
                        "rejected": sum(1 for e in done if e["outcome"] == "rejected"),
                        "acceptedThrough": sum(1 for e in done if e["outcome"] == "accepted-through"),
                        "note": "Forward shadow log; touch/rejection thresholds are uncalibrated priors."}
    with open(LOG, "w") as f:
        json.dump(log, f)

def main():
    now = datetime.now(ET)
    if "--force" not in sys.argv:
        mins = now.hour * 60 + now.minute
        if now.weekday() >= 5 or not (9 * 60 <= mins <= 16 * 60 + 15):
            print("outside market hours — skip"); return 0
    block = {"asOf": int(time.time() * 1000),
             "source": "Webull option chains (read-only, 15-min pull)",
             "staleAfterMin": 45, "symbols": {},
             "note": ("Dealer gamma from Webull chains (0DTE + next expiry). "
                      "Sign convention assumed: dealers long calls / short puts "
                      "(call gamma +, put gamma −). GEX = gamma × OI × 100. "
                      "OI daily; gamma/IV/volume intraday. ES/NQ levels are "
                      "ratio-translated estimates. Shadow/display only — no "
                      "vote, grade, or sizing. Stale >45 min = neutral.")}
    for sym, fut in (("SPY", "ES"), ("QQQ", "NQ")):
        block["symbols"][sym] = build(sym, fut, now.date())
    grade(block)
    with open(OUT, "w") as f:
        json.dump(block, f)
    print(json.dumps({s: {k: v[k] for k in ("spot", "callWall", "putWall", "zeroGamma", "atmIv", "expMove", "contracts")}
                      for s, v in block["symbols"].items()}))
    return 0

if __name__ == "__main__":
    sys.exit(main())
