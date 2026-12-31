#!/usr/bin/env python3
"""Polymarket US public gateway probe. Analysis/paper only - no orders, no key."""
import urllib.request, urllib.parse, json, datetime
BASE="https://gateway.polymarket.us"
def get(p):
 req=urllib.request.Request(BASE+p,headers={"User-Agent":"Mozilla/5.0"})
 with urllib.request.urlopen(req,timeout=20) as r: return json.load(r)
def btc():
 d=get("/v1/search?query="+urllib.parse.quote("BTC Up or Down"))
 seen=set()
 for e in d.get("events",[]):
  if not e["slug"].startswith("btc-updown-"): continue
  m=e["markets"][0]; t=m.get("assetPriceTerms") or {}
  if m["slug"] in seen: continue
  seen.add(m["slug"])
  b=get(f"/v1/markets/{m['slug']}/bbo")["marketData"]
  print(m["slug"],"window",t.get("windowStart"),"->",t.get("windowEnd"),
        "priceToBeat",(t.get("priceToBeat") or {}).get("value"),
        "Up(long)Quote",b["longQuote"]["value"],"Down(short)Quote",b["shortQuote"]["value"],
        "bid/ask",b["bestBid"]["value"],b["bestAsk"]["value"],
        "depth",b["bidDepth"],b["askDepth"],"sharesTraded",b["sharesTraded"],"OI",b["openInterest"])
def sports(q,league):
 d=get("/v1/search?query="+urllib.parse.quote(q)); n=0
 for e in d.get("events",[]):
  for m in e.get("markets",[]):
   if m.get("marketType") in ("moneyline","drawable_outcome") and not m.get("closed"):
    leagues={(s.get("team") or {}).get("league") for s in m.get("marketSides",[])}
    if league in leagues:
     n+=1; print(league,m["slug"],m["question"],m.get("gameStartTime"))
 print(league,"count in search results",n)
if __name__=="__main__":
 print(datetime.datetime.now(datetime.timezone.utc).isoformat())
 print("BTC spot (Coinbase, reference only - settlement is BRTI):",
       get.__wrapped__ if False else "")
 req=urllib.request.Request("https://api.coinbase.com/v2/prices/BTC-USD/spot",headers={"User-Agent":"Mozilla/5.0"})
 print(json.load(urllib.request.urlopen(req))["data"]["amount"])
 btc()
 for q,l in [("Knicks","nba"),("Eagles","nfl"),("Arsenal","epl"),("Bruins","nhl")]: sports(q,l)
