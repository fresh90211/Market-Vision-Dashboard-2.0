#!/usr/bin/env python3
"""Earnings Playbook weekly builder (Fresh Dec 21, 2026).

Generates earnings.json for the current Mon-Fri ET week:
  - Earnings calendar: Finnhub /calendar/earnings (FINNHUB_API_KEY env in
    GitHub Actions; locally the custom.finnhub surrogate helper pattern).
    Keys never land in the output or the page.
  - Quotes/liquidity + options: Tradier (TRADIER_TOKEN env in Actions;
    locally the custom.tradier helper). Implied move = ATM straddle mid /
    spot from the first expiry on/after the report date; IV from Tradier
    greeks when present. Anything unfetchable is null -> page shows n/a.
    Nothing is fabricated.

Tiering (computed, UNCALIBRATED priors — Fresh's playbook labels, mechanized):
  TIER1  avg dollar volume >= $100M/day (mega/liquid scalpable)
  TIER2  avg dollar volume >= $10M/day  (solid, tradeable)
  DUD    below that, or no quote (illiquid / wide-spread trap risk)
Implied move is displayed, not a tier input, until graded forward.

Sympathy: sector-peer map seeded from Fresh's July-27/Aug-24 playbook,
extensible below. Unknown names get sympathy=null (page: n/a), never invented.

Usage: build_earnings.py [--date YYYY-MM-DD] [--out PATH]
Default out: ../publish/earnings.json relative to this file when run from
the workspace copy; in the repo (publish/earnings/) default is ../earnings.json.
Analysis only — never place trades.
"""
import argparse, json, os, re, subprocess, sys, urllib.parse, urllib.request
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
TIER1_DOLLAR_VOL = 100_000_000
TIER2_DOLLAR_VOL = 10_000_000
MAX_CHAIN_LOOKUPS = 48  # Tradier chain calls per run (T1/T2 first)

# Sympathy peers seeded from Fresh's source playbook (Dec 21, 2026).
SYMPATHY = {
    "NVDA": "SMCI, AMD, AVGO, MRVL, VRT, ARM, DELL", "AMD": "NVDA, AVGO, MRVL, SMCI",
    "AVGO": "NVDA, MRVL, ANET", "MRVL": "NVDA, AVGO, ALAB, SMTC",
    "SMCI": "NVDA, DELL, VRT", "CRM": "MSFT, NOW, WDAY, ORCL",
    "MSFT": "GOOGL, AMZN, CRM, NOW", "AAPL": "QCOM, AVGO, SWKS, CRUS",
    "AMZN": "MSFT, GOOGL, SHOP", "GOOGL": "META, MSFT, AMZN",
    "META": "GOOGL, SNAP, PINS", "TSLA": "RIVN, LCID, NIO, LI",
    "CRWD": "PANW, S, FTNT, OKTA, ZS", "PANW": "CRWD, FTNT, ZS",
    "OKTA": "CRWD, PANW, S", "S": "CRWD, PANW, FTNT", "RBRK": "CRWD, CVLT, S",
    "ESTC": "MDB, DDOG, SNOW", "MDB": "SNOW, DDOG, ESTC",
    "SNOW": "MDB, DDOG, PLTR", "PLTR": "SNOW, AI, SOUN",
    "ADSK": "PTC, ANSS, CRM", "WDAY": "CRM, NOW, ADSK", "INTU": "CRM, ADSK, NOW",
    "ZM": "DOCU, TEAM, RING", "BOX": "DBX, ZM", "NCNO": "Q2, FISV",
    "SNPS": "CDNS, ANSS", "VEEV": "CRM, IQV", "NTNX": "CSCO, ANET",
    "HPQ": "DELL, BBY, STX", "DELL": "HPQ, SMCI, ANET", "BBY": "HPQ, AAPL, DELL",
    "PDD": "BABA, JD, SE, BILI", "BABA": "PDD, JD, BILI", "BILI": "PDD, NTES",
    "XPEV": "NIO, LI, TSLA", "LI": "NIO, XPEV", "NIO": "XPEV, LI",
    "GRRR": "BBAI, SOUN", "IREN": "CORZ, CIFR, APLD, WULF, MARA",
    "MARA": "RIOT, CLSK, COIN", "COIN": "MSTR, HOOD, MARA",
    "AFRM": "UPST, SOFI, PYPL", "SOFI": "AFRM, UPST, HOOD",
    "DKS": "NKE, HIBB", "NKE": "DKS, FL, LULU", "ANF": "GAP, URBN, AEO",
    "GAP": "ANF, AEO, URBN", "WSM": "RH, W", "BBWI": "ULTA, COTY",
    "ULTA": "ELF, COTY", "KSS": "M, JWN, DDS", "DG": "DLTR, WMT, TGT",
    "DLTR": "DG, WMT, FIVE", "WMT": "TGT, COST, DG", "TGT": "WMT, COST",
    "BURL": "TJX, ROST", "TJX": "ROST, BURL", "COST": "WMT, BJ",
    "FDX": "UPS", "UPS": "FDX", "DAL": "UAL, AAL, LUV", "UAL": "DAL, AAL",
    "JPM": "BAC, WFC, GS", "BAC": "JPM, WFC, C", "GS": "MS, JPM",
    "XOM": "CVX, COP", "CVX": "XOM, COP", "WDS": "LNG, EQNR",
    "GFI": "NEM, GOLD", "NEM": "GFI, GOLD", "JKS": "ENPH, CSIQ",
    "ENPH": "SEDG, FSLR, JKS", "HEI": "TDG, BA", "BA": "RTX, LMT, NOC",
    "LMT": "RTX, NOC, GD", "UNH": "ELV, CI, HUM", "LLY": "NVO, AMGN",
    "NVO": "LLY", "PFE": "MRK, BMY", "A": "TMO, MTD", "TMO": "DHR, A",
    "SJM": "GIS, K", "GIS": "K, CPB", "MCD": "SBUX, YUM, CMG",
    "SBUX": "MCD, YUM", "CMG": "MCD, CAVA", "DIS": "NFLX, CMCSA",
    "NFLX": "DIS, ROKU", "TUYA": "IOT", "DY": "PWR, EME, MTZ",
    "VIPS": "PDD, BABA", "QFIN": "FINV", "CHA": "LKNCY",
    "BNS": "BMO, TD", "BMO": "RY, TD", "RY": "TD, BMO", "TD": "BMO, BNS",
    "SMTC": "MRVL, ALAB, NVDA, COHR", "ALAB": "MRVL, SMTC, NVDA",
}


def _get_json(url, headers=None, timeout=30):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as f:
        return json.load(f)


def finnhub_calendar(frm, to):
    key = os.environ.get("FINNHUB_API_KEY")
    url = ("https://finnhub.io/api/v1/calendar/earnings?from=%s&to=%s"
           % (frm, to))
    if key:  # GitHub Actions repo secret
        return _get_json(url + "&token=" + key)
    # Local: surrogate credential via connector helper pattern (no raw key).
    sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
    from dynamic_credentials import (add_surrogate_to_request,
        read_json_response, url_with_surrogate_query_param,
        dynamic_credential_entry)
    entry = dynamic_credential_entry("custom.finnhub")
    placement = entry.get("placement")
    if isinstance(placement, dict) and "query_param" in placement:
        url = url_with_surrogate_query_param(url, "custom.finnhub",
                                            allowed_hosts=["finnhub.io"])
        req = urllib.request.Request(url)
    else:
        req = urllib.request.Request(url)
        add_surrogate_to_request(req, "custom.finnhub",
                                 allowed_hosts=["finnhub.io"])
    with urllib.request.urlopen(req, timeout=30) as r:
        return read_json_response(r)


def tradier(*args):
    token = os.environ.get("TRADIER_TOKEN")
    if token:  # GitHub Actions repo secret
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
        else:
            raise RuntimeError("tradier cmd " + cmd)
        return _get_json("https://api.tradier.com/v1" + path + "?"
                         + urllib.parse.urlencode(params),
                         {"Authorization": "Bearer " + token,
                          "Accept": "application/json"})
    r = subprocess.run(["python3", os.path.expanduser(
        "~/workspace/custom-connectors/custom.tradier/bin/tradier.py")]
        + list(args), capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError("tradier helper failed: " + r.stderr.strip()[:300])
    return json.loads(r.stdout)


def _as_list(x):
    if x is None:
        return []
    return x if isinstance(x, list) else [x]


def implied_move(sym, spot, report_date):
    """ATM straddle implied move from Tradier; None fields when unavailable."""
    out = {"movePct": None, "ivPct": None, "atmSpread": None,
           "atmOI": None, "expiry": None}
    try:
        exps = _as_list((tradier("expirations", sym).get("expirations")
                         or {}).get("date"))
        exp = next((e for e in exps if e >= report_date), None)
        if not exp or not spot:
            return out
        opts = _as_list(((tradier("chain", sym, exp, "--greeks")
                          .get("options") or {}).get("option")))
        calls = [o for o in opts if o.get("option_type") == "call"]
        puts = [o for o in opts if o.get("option_type") == "put"]
        if not calls or not puts:
            return out
        atm_c = min(calls, key=lambda o: abs(float(o["strike"]) - spot))
        atm_p = min(puts, key=lambda o: abs(float(o["strike"]) - spot))

        def mid(o):
            b, a = o.get("bid"), o.get("ask")
            return (float(b) + float(a)) / 2 if b and a else None
        mc, mp = mid(atm_c), mid(atm_p)
        if mc and mp:
            out["movePct"] = round((mc + mp) / spot * 100, 1)
        g = atm_c.get("greeks") or {}
        if g.get("mid_iv"):
            out["ivPct"] = round(float(g["mid_iv"]) * 100)
        if atm_c.get("bid") is not None and atm_c.get("ask") is not None:
            out["atmSpread"] = round(float(atm_c["ask"])
                                     - float(atm_c["bid"]), 2)
        out["atmOI"] = atm_c.get("open_interest")
        out["expiry"] = exp
    except Exception as e:
        print("chain failed", sym, e)
    return out


def week_bounds(d):
    mon = d - timedelta(days=d.weekday())
    return mon, mon + timedelta(days=4)


def build(ref=None):
    today = ref or datetime.now(ET).date()
    mon, fri = week_bounds(today)
    cal = finnhub_calendar(mon.isoformat(), fri.isoformat())
    rows, seen = [], set()
    for r in cal.get("earningsCalendar") or []:
        sym = (r.get("symbol") or "").strip().upper()
        if not re.fullmatch(r"[A-Z]{1,6}(\.[A-Z])?", sym):
            continue
        if (sym, r.get("date")) in seen:
            continue
        seen.add((sym, r.get("date")))
        rows.append(r)
    # Tradier quotes in batches for name/price/liquidity.
    quotes = {}
    syms = sorted({r["symbol"].upper() for r in rows})
    for i in range(0, len(syms), 50):
        batch = syms[i:i + 50]
        try:
            q = tradier("quote", ",".join(batch))
            for item in _as_list((q.get("quotes") or {}).get("quote")):
                quotes[item["symbol"]] = item
        except Exception as e:
            print("quote batch failed", batch[:3], e)
    stocks = []
    for r in rows:
        sym = r["symbol"].upper()
        q = quotes.get(sym) or {}
        price = q.get("last") or q.get("close")
        avg_vol = q.get("average_volume") or 0
        dollar_vol = (price or 0) * avg_vol
        tier = ("TIER1" if dollar_vol >= TIER1_DOLLAR_VOL else
                "TIER2" if dollar_vol >= TIER2_DOLLAR_VOL else "DUD")
        d = date.fromisoformat(r["date"])
        hour = (r.get("hour") or "").lower()
        session = "BMO" if hour == "bmo" else "AMC" if hour == "amc" else "TBD"
        stocks.append({
            "ticker": sym, "name": q.get("description") or sym,
            "price": round(float(price), 2) if price else None,
            "date": r["date"], "day": d.strftime("%a").upper(),
            "session": session, "tier": tier,
            "sector": None, "move": None, "movePct": None, "ivPct": None,
            "atmSpread": None, "atmOI": None, "expiry": None,
            "epsEstimate": r.get("epsEstimate"),
            "avgDollarVol": int(dollar_vol) if dollar_vol else None,
            "sympathy": SYMPATHY.get(sym),
            "reason": None, "setup": None,
        })
    # Implied move for the liquid names first (bounded chain calls).
    ranked = sorted(stocks, key=lambda s: -(s["avgDollarVol"] or 0))
    for s in ranked[:MAX_CHAIN_LOOKUPS]:
        if s["tier"] == "DUD":
            continue
        s.update(implied_move(s["ticker"], s["price"], s["date"]))
        if s["movePct"] is not None:
            s["move"] = "%s%%" % s["movePct"]
    for s in stocks:
        mv = ("±%s implied" % s["move"]) if s["move"] else "implied move n/a"
        eps = (" · EPS est %s" % s["epsEstimate"]
               if s["epsEstimate"] is not None else "")
        s["reason"] = ("Reports %s %s (%s)%s. Auto-generated from calendar + "
                       "liquidity; no hand-written thesis this week."
                       % (s["day"], s["session"], mv, eps))
        if s["tier"] == "DUD":
            s["setup"] = ("Dud by liquidity gate — skip unless spreads "
                          "tighten; wide-spread trap risk.")
        elif s["session"] == "BMO":
            s["setup"] = ("BMO: wait for 9:30 open, mark 5-min ORB, scalp "
                          "clean breakout; sympathy names avoid IV crush.")
        elif s["session"] == "AMC":
            s["setup"] = ("AMC: never hold naked weeklies through print; "
                          "scalp next-morning 5-min ORB continuation.")
        else:
            s["setup"] = ("Timing TBD — confirm BMO/AMC before planning; "
                          "trade the reaction, not the print.")
    order = {"TIER1": 0, "TIER2": 1, "DUD": 2}
    stocks.sort(key=lambda s: (s["date"], order[s["tier"]],
                               -(s["avgDollarVol"] or 0)))
    counts = {t: sum(1 for s in stocks if s["tier"] == t)
              for t in ("TIER1", "TIER2", "DUD")}
    return {
        "weekOf": mon.isoformat(), "weekEnd": fri.isoformat(),
        "generatedAt": datetime.now(ET).isoformat(),
        "source": "Finnhub earnings calendar + Tradier quotes/options",
        "tiering": ("TIER1 avg $vol >= $100M/day; TIER2 >= $10M/day; "
                    "else DUD. Uncalibrated priors."),
        "counts": counts, "stocks": stocks,
    }


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--date")
    ap.add_argument("--out")
    a = ap.parse_args()
    ref = date.fromisoformat(a.date) if a.date else None
    data = build(ref)
    out = a.out
    if not out:
        here = os.path.dirname(os.path.abspath(__file__))
        cand = os.path.join(here, "..", "publish", "earnings.json")
        out = cand if os.path.isdir(os.path.join(here, "..", "publish")) \
            else os.path.join(here, "..", "earnings.json")
    with open(out, "w") as f:
        json.dump(data, f, indent=1)
    print("earnings week", data["weekOf"], "counts", data["counts"],
          "->", out)
