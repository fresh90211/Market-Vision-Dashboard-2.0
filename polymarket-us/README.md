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

## Paper automated trader (2026-12-30)
Page order: Polymarket BTC offerings (5m/15m/1h/1d + hourly strikes) ->
paper bot -> BTC framework -> sports.
Paper bot (localStorage log, kill switch, default ON paper): 5m/15m/1h,
one entry/window, min edge after fee >=8pts (fee~coeff*p*(1-p), coeff~0.095),
price 15-85c, framework bias agrees (or WAIT + edge>=12), >=40% window left,
distance >=0.5x vol-remaining ($35/min prior). Stake $25 / day stop -$75 are
PLACEHOLDERS for Fresh to set. Settlement vs spot proxy (official BRTI 60s avg).
Grades P&L/win% by window + edge bucket. Uncalibrated, no +EV claim.
Bug fixed: bbo shortQuote/bestBid can be null at window end -> crashed BTC cards.

## Live execution skeleton: client.py (DRY-RUN default)
api.polymarket.us Ed25519 (X-PM-Access-Key/Timestamp/Signature over
timestamp+METHOD+path). POST /v1/orders (+Idempotency-Key), POST
/v1/order/preview, POST /v1/orders/open/cancel, GET /v1/portfolio/positions,
GET /v1/account/balances. Refuses live unless POLYMARKET_LIVE=1 +
POLYMARKET_FRESH_AUTHORIZED=1 + keys in env.
Fresh creates Key ID/Secret at polymarket.us/developer (verified app account,
same sign-in method; secret shown once) and enters them HIMSELF via secure
entry / Railway env vars. NEVER in chat, GitHub, or the static page - a secret
in GitHub Pages is public to anyone. Live bot must run on a server (Railway),
not GitHub Pages (static, no secrets, no scheduler). Paper-grade first.

## Selective strategy (Fresh, 2026-12-30)
All windows 5m/15m/1h ranked by edge; take ONLY best qualifying, pass others
with reason shown. Gates: Grade A/B (C=pass), node not INTO WALL, bias agrees,
fair > price+fees by >=8pts, price 10-85c, depth, >=40% window left.
Bankroll-relative: start $20 example (20 or 100, strategy over dollars);
tiers <1x 5%, 1-1.5x 7.5%, 1.5-2.5x 10%, >2.5x 12.5% (more aggressive as
balance grows), min $1, cap 20% balance, edge>=15 +50% within tier.
Day stop -25% start, cooldown 15m after 2 losses, one open position,
exit/hedge on fair collapse/flip through target, compounding % of balance.
Price-behavior logger: samples/refresh to localStorage (cap 2000) + export;
buckets price-vs-fair by time-left/distance/price. Noticed: Up+Down>100c,
thin/skewed depth. Hypotheses uncalibrated until sample graded.
