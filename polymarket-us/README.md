# Polymarket US Monitor
Analysis/paper only. No orders, no API key. Public gateway https://gateway.polymarket.us (CORS `*`, verified 2026-12-30).
- Search: GET /v1/search?query=BTC%20Up%20or%20Down  (param is `query`, not `q`)
- BTC windows verified live Dec 30 2026 ~8:37 PM ET: 5m, 15m, 1h, 1d up/down.
  Slug: cpc-btc-updown-{5m|15m|1h|1d}-YYYY-MM-DD-HHMMz (event slug drops cpc-)
  Target: market.assetPriceTerms.priceToBeat.value; windowStart/windowEnd; horizon.
  Settlement: CF BRTI 60s average at start vs end; Up if end >= start.
  Also strike markets exist hourly (btc-above-hr-... 101 strikes) - up/down is single-target.
- BBO: GET /v1/markets/{slug}/bbo -> marketData longQuote=Up, shortQuote=Down, bestBid/Ask, bid/askDepth, sharesTraded, openInterest.
- Book: GET /v1/markets/{slug}/book. Rate ~25 req/s.
- Sports: search sample; marketType moneyline/drawable_outcome; team.league nba/nfl/epl/nhl.
  NOTE marketSides[].price is NOT each side's probability; use /bbo long/shortQuote.
Edge hypotheses (uncalibrated): late-window distance vs price; stale target after BTC move;
thin spread/depth; single-target vs Kalshi strike ladder (no safer rung, timing is the choice).
probe.py prints live windows + sports sample.
