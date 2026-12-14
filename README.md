# Market Vision Dashboard

ES/NQ scalping assistant — graded LONG/SHORT SCALP OK / TREND / NO TRADE / WAIT banners,
environment composite, Daily Goal & Stops, 15-min ORB, Finnhub real-time SPY/QQQ/MAG-7
confirming tape, Hyperliquid xyz index-perp proxies for ES/NQ structure.

- Static GitHub Pages frontend; `data.json` refreshed by a builder running in Muse
  (Smackers Dashboard pattern). API keys never live in this repo or page.
- Delayed data (Yahoo anchors/VIX) is display-only and never votes.
- Greeks/dealer-flow panels are awaiting-data placeholders until Tradier approval;
  nothing is estimated or faked.
- Analysis only — never places trades. Custom domain later.
