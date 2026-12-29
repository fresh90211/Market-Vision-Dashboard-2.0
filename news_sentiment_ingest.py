#!/usr/bin/env python3
"""Hourly Discord news -> Market Vision News/Sentiment card ingest.

Reads #news (Trader.News embeds) + #newsfeed (FinancialJuice) via the Vision
bot helper, watermark per channel (last message id/time in state file),
dedupe by normalized headline, only messages newer than the watermark and
inside the last ~70 minutes. Classifies category + direction (keyword
heuristic, labeled), decays 90-min half-life, blends with the morning brief
tone, POSTs payload to Railway seed /news (same vault credential as brief).
Shadow/display only — no vote. Safe to re-run: watermark prevents recounts.
"""
import json, math, os, re, subprocess, sys, time, urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

HOME = os.path.expanduser("~")
STATE = os.path.join(HOME, "workspace/goals/vision-trader-desk/hidden_files/news_watermark.json")
BRIEF = os.path.join(HOME, "workspace/market-vision-github/railway-seed/brief_latest.json")
HELPER = os.path.join(HOME, "workspace/custom-connectors/custom.discord-bot/bin/discord_bot.py")
HOST = "seed-production-5efb4d15.up.railway.app"
CHANNELS = {"news": "813880141146357760", "newsfeed": "1501987741834154014"}
WINDOW_SEC = 70 * 60

CATS = [
    ("Tech/AI", r"\b(ai|nvidia|nvda|chip|semiconductor|apple|aapl|microsoft|msft|google|alphabet|meta|amazon|amzn|tesla|tsla|broadcom|avgo|amd|intel|intc|openai|software|tech)\b"),
    ("Energy", r"\b(oil|crude|wti|brent|opec|energy|gasoline|natural gas|hormuz|tanker|exxon|chevron)\b"),
    ("Macro/Rates", r"\b(fed|fomc|powell|inflation|cpi|ppi|jobs|payroll|unemployment|gdp|treasury|yield|auction|rate|tariff|dollar|bond)\b"),
    ("Geopolitics", r"\b(war|strike|missile|china|russia|ukraine|iran|israel|cuba|taiwan|sanction|military|diplomatic|tension)\b"),
    ("Crypto", r"\b(bitcoin|btc|crypto|ethereum|eth|coinbase|stablecoin)\b"),
    ("Earnings", r"\b(earnings|revenue|guidance|eps|quarter|profit|forecast raises|beats|misses)\b"),
]
BULL = r"\b(surge|soar|rally|rises|rise|gains|gain|jumps|jump|beats|beat|upgrade|record high|extends gains|climbs|higher|bullish|deal|approval|approved|growth|strong)\b"
BEAR = r"\b(falls|fall|drops|drop|slides|slide|slips|losses|misses|miss|downgrade|cut|warns|warning|weak|decline|tumbles|plunges|lower|bearish|risk-off|jitters|tension|strike|curb|ban|probe|lawsuit)\b"

def clean(t):
    t = re.sub(r"\\([.\-])", r"\1", t or "")
    t = re.sub(r"\s+", " ", t).strip()
    return t

def classify(title):
    low = title.lower()
    cat = "Markets"
    for name, pat in CATS:
        if re.search(pat, low):
            cat = name; break
    b, s = len(re.findall(BULL, low)), len(re.findall(BEAR, low))
    direction = "bullish" if b > s else "bearish" if s > b else "unclear"
    return cat, direction

def tone_score(tone):
    t = (tone or "").lower()
    if "cautious-bearish" in t or "cautiously bearish" in t: return -30
    if "cautious-bullish" in t or "cautiously bullish" in t: return 30
    if "very bullish" in t: return 70
    if "very bearish" in t: return -70
    if "bullish" in t or "risk-on" in t: return 50
    if "bearish" in t or "risk-off" in t: return -50
    if "cautious" in t: return -15
    return 0

def fetch(channel_id, limit=100):
    out = subprocess.run([sys.executable, HELPER, "messages", "--channel", channel_id,
                          "--limit", str(limit)], capture_output=True, text=True, timeout=60)
    d = json.loads(out.stdout)
    if d.get("status") != 200:
        raise RuntimeError(f"discord {channel_id} status {d.get('status')}")
    return d["result"]

def main():
    now = time.time()
    today = datetime.now(ZoneInfo("America/New_York")).date().isoformat()
    state = {}
    if os.path.exists(STATE):
        try: state = json.load(open(STATE))
        except Exception: state = {}
    if state.get("dateET") != today:
        state = {"dateET": today, "channels": {}, "headlines": [], "snapshots": []}
    seen = {re.sub(r"[^a-z0-9]", "", h["title"].lower())[:90] for h in state["headlines"]}
    new_count = 0
    for name, cid in CHANNELS.items():
        msgs = fetch(cid)
        wm = state["channels"].get(name, {})
        last_id = int(wm.get("lastId") or 0)
        newest_id, newest_ts = last_id, wm.get("lastTime")
        for m in msgs:
            mid = int(m["id"])
            ts = datetime.fromisoformat(m["timestamp"].replace("Z", "+00:00")).timestamp()
            if mid > newest_id:
                newest_id, newest_ts = mid, m["timestamp"]
            if mid <= last_id:  # watermark: already counted
                continue
            if now - ts > WINDOW_SEC:  # only the new hour
                continue
            emb = (m.get("embeds") or [{}])[0]
            raw = clean(m.get("content") or emb.get("title") or emb.get("description") or "")
            if len(raw) < 25:
                continue
            title = raw[:220]
            key = re.sub(r"[^a-z0-9]", "", title.lower())[:90]
            if key in seen:
                continue
            seen.add(key)
            cat, direction = classify(title)
            state["headlines"].append({
                "id": str(mid), "title": title,
                "blurb": (raw[:160] + "…") if len(raw) > 160 else raw,
                "category": cat, "direction": direction,
                "at": int(ts * 1000), "source": name,
                "author": (m.get("author") or {}).get("username", ""),
            })
            new_count += 1
        state["channels"][name] = {"lastId": str(newest_id), "lastTime": newest_ts}
    state["headlines"] = sorted(state["headlines"], key=lambda h: -h["at"])[:200]

    # Morning brief initial sentiment
    tone, initial = "no brief tone", 0
    try:
        md = json.load(open(BRIEF)).get("markdown", "")
        m = re.search(r"\*\*Tone:\s*([^*.\n]+)", md, re.I)
        if m:
            tone = m.group(1).strip(); initial = tone_score(tone)
    except Exception:
        pass

    def decayed(items):
        num = den = 0.0
        for h in items:
            age_h = max(0.0, (now - h["at"] / 1000) / 3600)
            w = 0.5 ** (age_h / 1.5)
            d = 1 if h["direction"] == "bullish" else -1 if h["direction"] == "bearish" else 0
            num += d * w; den += w * (1 if d else 0.5)
        return round(100 * num / den) if den else 0

    live = decayed(state["headlines"])
    morning_eff = round(initial * math.exp(-max(0, now - (now // 86400) * 86400) / 86400))  # placeholder, replaced below
    # Morning weight fades over the session: full at 9am ET, ~40% by 4pm.
    et = datetime.now(ZoneInfo("America/New_York"))
    hrs_since_9 = max(0.0, (et.hour + et.minute / 60) - 9)
    morning_eff = round(initial * math.exp(-hrs_since_9 / 8))
    score = round(0.5 * morning_eff + 0.5 * live) if state["headlines"] else morning_eff
    traffic = "green" if score >= 15 else "red" if score <= -15 else "yellow"
    cats = {}
    for cat, _ in CATS + [("Markets", "")]:
        items = [h for h in state["headlines"] if h["category"] == cat]
        if items:
            cats[cat] = {"score": decayed(items), "n": len(items)}
    top = sorted(state["headlines"],
                 key=lambda h: -(0.5 ** (max(0, (now - h["at"] / 1000) / 3600) / 1.5)))[:10]
    payload = {
        "asOf": int(now * 1000), "dateET": today,
        "initial": {"tone": tone, "score": initial},
        "morningEff": morning_eff, "liveScore": live, "score": score,
        "shift": score - initial, "traffic": traffic,
        "categories": cats, "headlines": top,
        "counts": {"today": len(state["headlines"]), "newThisHour": new_count},
        "snapshots": (state["snapshots"] + [{"at": int(now * 1000), "score": score}])[-12:],
        "note": "Discord #news + #newsfeed, watermarked/deduped, 90-min decay. Keyword heuristic. Shadow, no vote.",
    }
    state["snapshots"] = payload["snapshots"]
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    with open(STATE, "w") as f:
        json.dump(state, f)
    local = os.path.join(os.path.dirname(STATE), "news_latest.json")
    with open(local, "w") as f:
        json.dump(payload, f)

    # POST to seed /news (vault surrogate, same credential as brief ingest)
    body = json.dumps(payload).encode()
    sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
    req = urllib.request.Request(f"https://{HOST}/news", data=body,
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        from dynamic_credentials import add_surrogate_to_request
        add_surrogate_to_request(req, "custom.market-vision-brief", allowed_hosts=[HOST])
    except Exception as e:
        print(f"vault credential unavailable ({e}); local payload saved, NOT posted")
        print(json.dumps({k: payload[k] for k in ("score", "shift", "traffic", "counts")}))
        return 2
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a): raise RuntimeError("redirect refused")
    opener = urllib.request.build_opener(NoRedirect())
    try:
        with opener.open(req, timeout=25) as r:
            print("POST /news", r.status, r.read().decode()[:200])
    except Exception as e:
        print(f"POST /news failed ({e}); local payload saved")
        return 1
    print(json.dumps({k: payload[k] for k in ("score", "shift", "traffic", "counts", "categories")}))
    return 0

if __name__ == "__main__":
    sys.exit(main())
