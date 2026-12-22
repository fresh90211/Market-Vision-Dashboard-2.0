# Exact CME (tastytrade) — Market Vision spec (local, not pushed)

Verified Dec 22, 2026: read-only OAuth + DXLink Quote/Trade/Summary live for
/ESH7 (/ESH27:XCME) and /NQH7 (/NQH27:XCME), sub-second trade timestamps,
unfunded account. Collector: `tastytrade_collector.py` → `exact_cme.json`;
`build_data.merge_exact_cme` embeds it in the seed; banner renders exact
headline/bid/ask/last/day-volume + age/provenance when fresh (≤7 min),
else STALE-labeled and neutralized (proxy headline, no vote).

## Cadence — three different clocks (Fresh's question)
1. **Exact price display**: collector loops ~60s inside the 5-min Actions
   job, committing `exact_cme.json` each pass; page polls it every 15s and
   updates headline/bid/ask/age only. Achievable latency ≈ collector
   interval + GitHub Pages deploy per commit (typically ~30–90s) + ≤15s
   poll ⇒ **roughly 1–2 minutes**, shown honestly as exact age on card.
   Not tick-by-tick; GitHub cron minimum is 5 min and Pages is a static
   publish pipeline, not a streaming channel.
2. **Signal/grade recomputation**: stays on the in-page 1-minute candle
   engine (`liveTick`, 60s). By design it does NOT flip on every tick —
   votes/ORB/VWAP are candle-structure reads; tick-flipping would whipsaw.
   Exact session VWAP/ORB from DXLink 1m candles are displayed as exact
   reference; signal math still runs on Hyperliquid proxy candles until
   rewired and graded.
3. **Seed/publishing**: `data.json` rebuilds on the 5-min refresh; page
   reloads it every 30s. Exact block also rides the seed as fallback.

## True tick-by-tick would require (not built, needs Fresh approval)
- A hosted always-on backend (small VM/container) holding tastytrade
  secrets server-side (never in browser), maintaining the DXLink
  websocket, and relaying Quote/Trade to browsers over its own
  WebSocket/SSE with auth/rate limits.
- CME/dxFeed **redistribution licensing** for public display — personal
  tastytrade data rights do not automatically cover republishing exact
  prices on a public page. Confirm before presenting as a public product.
- Reconnect/roll/stale handling, abuse controls, hosting cost/uptime.

## Open verification items
- Candle subscription form `/ESH27:XCME{=1m}` + `fromTime` epoch-ms and
  snapshot flags: implemented per tastytrade/dxFeed docs, needs first
  live collector run to confirm candle count > 0 (snapshot still succeeds
  on Quote/Trade alone, candles labeled empty — never faked).
- Front-contract roll follows `active-month=true` each run.
- Non-professional classification / data-fee status unconfirmed.

## Exact tape pressure (local, not pushed)
Collector aggregates **every** DXLink Trade event in its collect window
(default 45s, `MV_EXACT_COLLECT_SECONDS`) per ES/NQ into `tape` inside
`exact_cme.json`: window start/end, trade count, buy/sell/unknown volume
+ counts, delta/deltaPct, first/second-half + third sub-windows, largest
prints (top 5), volume-by-price (top 40 levels), price start/end/high/low,
baseline minute volume (median exact RTH candle), relVolumeRate, and
absorption/delta-flip candidate inputs.

Classification: **quote rule** vs prevailing bid/ask at receipt
(price ≥ ask = buy, ≤ bid = sell, strictly inside spread = unknown/
midpoint); missing/stale (>5s) quote → **tick rule** vs prior trade
(equal tick carries prior side). `methodVolume` + `quoteRulePct` label
coverage on every snapshot.

Dashboard: ES/NQ pressure chips use exact tape when the tape window ended
≤4 min ago (collector cadence + Pages lag + 15s poll), labeled
"exact CME tape · Ns window · X% quote-rule · age · inferred aggressor,
not footprint". Stale/absent/thin (<10 trades) tape falls back to the
existing Hyperliquid proxy chips, labeled proxy. Display-only: no
vote/grade/gate/sizing change; the core pressure vote in engine_core
remains proxy until exact tape is graded. Detectors: delta flip
(half-vs-half, both |deltaPct| ≥20), absorption (≥1.5× baseline volume
rate, |deltaPct| ≥35, ≤0.5pt favorable progress), stacked imbalance
approximation (3 adjacent trade-at-price tick levels ≥3:1), whale
(largest print ≥25% of baseline minute volume). All thresholds
uncalibrated priors.

### Validity limits (read before trusting a chip)
- Quote-rule side is **inferred aggressor**, not an exchange aggressor
  flag. Prints at/through the quote can be misclassified when the quote
  moved between trade and receipt; midpoint/inside-spread volume is
  unknown, and tick-rule volume is weaker still. Trust scales with
  `quoteRulePct` and `classifiedPct`.
- **Top-of-book + trades only. No depth.** Stacked imbalance here is
  trade-at-price dominance, not resting-order footprint imbalance;
  absorption is heavy classified flow with little progress, not proof
  of a passive wall. Never label either as CME footprint.
- **Sampling gaps:** workflow runs 4 passes per 5-min job; each pass is
  45s collect + auth/instruments/candle-snapshot/push overhead + 10s
  sleep ⇒ tape covers roughly 60–70% of wall time during the job, with
  gaps between passes and between cron jobs. A chip describes its
  labeled 45s window only — absence of a chip does not mean absence of
  flow in the gaps.
- One 45s window is a small sample: delta flip/absorption on a single
  window are hints to watch, not graded signals. Promotion to any vote
  requires forward grading against outcomes (Fresh's call).
- Exact prices/tape on a public page still need CME/dxFeed
  redistribution-rights confirmation (see above); personal tastytrade
  rights do not automatically cover republishing.

## Exact bounce, zones/targets, ORB, environment (2026-12-22)

- **Countertrend bounce/dip**: exact 1m candles/price/session VWAP/EMA/
  zones/extremes drive WATCH/ALERT/TRIGGERED/FAILED when fresh (≤7m,
  ≥30 bars); exact tape delta/absorption annotates confirmation/caution.
  State machine/thresholds unchanged; ATR input still proxy-derived.
  Stale/absent → proxy bounce, labeled proxy. Main signal independent.
- **Zones/levels/invalidation/target/entry-zones**: exact candles/price/
  VWAP/ORB/extremes/prevClose drive supply/demand zones, level list,
  nearest above/below, invalidation (anchor ∓ stopPad ES3/NQ8), target
  (exact px ± ES10/NQ25 or exact ORB extension), entry zones (exact
  levels only; proxy FVG CE excluded on exact path), sizing dollars.
  Formulas preserved. Live (`applyExactLevels`) + seed mirror
  (`apply_exact_levels`). Exact levels do not drift on proxy ticks.
- **ORB**: range/break/confirmation/failure/extensions from exact 1m
  candles, core two-healthy-full-body rule preserved (body ≥60% range,
  color match, body ≥0.25× trailing ATR, full body beyond line; failure
  = full-body through mid or 2 full bodies back inside; complete = 1×
  extension). Live + seed mirror; vote ±8/±3/∓4 as core.
- **Environment score**: exact components = ORB votes (ES/NQ), ES/NQ
  regime-agreement score (EMA stacks/structure/VWAP side/efficiency,
  core weights), VWAP-band gate, tape-pressure gate (exact tape, core
  ±20/divergence thresholds), range/ATR, relative volume/climax.
  External/proxy components unchanged: macro, overnight, copper/gold,
  oil (xyz proxy), MAG-7 breadth, SPY/QQQ tape, volume confirmation
  (Finnhub), breadth scanner (proxy universe), headlines, calendar,
  session clock. Reads labeled exact vs proxy; stale exact → proxy.
- **Cadence**: environment/ORB recompute on the 1m in-page tick, but
  exact inputs change only at collector cadence (~65–75s cycle +
  Pages lag; exact age shown). Score cannot flip faster than 1m candle
  closes / new exact snapshots — no tick-level flipping. Signal/grade/
  regime label remain proxy-engine (separate decision, not yet graded).

## Volume profile, sampled cumulative delta, shadow signal (2026-12-22)

Fresh-approved, display-only. No vote/grade/gate/sizing/alert change.

- **Exact volume profile** (`volumeProfile` in `exact_cme.json`):
  session RTH profile from exact 1m candles, ES 1pt / NQ 5pt buckets.
  **OHLCV approximation**: each candle's volume is spread uniformly
  (overlap-weighted) across buckets in its [low, high] range — this is
  NOT a trade-at-price profile and POC/value area are estimates.
  POC, 70% value area (expand from POC toward larger neighbor),
  HVN (local maxima ≥60% POC volume), LVN (local minima ≤30% POC,
  interior), nearest HVN/LVN above/below last, total volume, coverage.
  These are **futures volume nodes (HVN/POC)** — never label them
  "dark pool": dark pools are off-exchange equity (TRF) prints for
  SPY/QQQ/stocks, not ES/NQ CME tape. No TRF/off-exchange source
  exists in this repo (Finnhub quotes/WS sampled prints carry no
  venue/condition flags we capture; Tradier is chains/timesales).
  True SPY/QQQ dark-pool levels would need a licensed equity tape
  with exchange/condition codes (e.g. SIP CTA/UTP via a vendor, or
  FINRA TRF aggregates — delayed/aggregated, not print-level levels),
  filtering TRF prints (exchange codes D/F etc. per vendor) and
  clustering by price; redistribution rights would need confirming.
  Not built; nothing invented.
- **Sampled session cumulative delta** (`cumDelta`): classified exact
  tape accumulated across collector passes in durable
  `exact_delta_state.json` (committed by the refresh workflow each
  pass). Dedupe: any window overlapping an already-counted window
  (same symbol/date/contract) is skipped whole. Reset on new ET
  session date or contract roll. **Sampled, not complete**: gaps
  between passes/jobs are excluded and coverage (% of elapsed RTH),
  window count, classified %, quote-rule %, unknown volume are
  reported on every snapshot. Quote-rule aggressor is inferred.
- **Shadow exact main signal** (`shadow` + `exact_shadow_log.json`):
  mirror of core regime weights/thresholds and signal/grade branches
  on exact candles (trigger simplified to BOS/sweep; location within
  loc pts of VWAP/ORB edge/extreme/round; **pre-environment**, env
  gates not applied). Displayed beside the live proxy signal with
  agree/one-sided/DISAGREE. State changes append to
  `exact_shadow_log.json` (committed by workflow; seed embeds tail
  200 as `payload.shadowArchive`, report-card-ready). Ungraded;
  promotion requires forward grading + Fresh's call. Live proxy
  signal/grade/sizing/alerts untouched.
- Stale exact (>7m): profile/delta/shadow block renders STALE-hidden,
  never estimated from proxy.

## Approaching-area warnings + overnight Key Level Watch (2026-12-22)

Fresh-approved, display-only, uncalibrated priors. No vote/grade/gate/
sizing change; labels are context, not predictions.

- **Overnight Globex**: candle history backfills from prior trading day
  9:25 ET each collector run (prior RTH + overnight 18:00→09:30 ET +
  today), so the 8:30 AM workflow gate does not lose the overnight
  session *if DXLink serves the history*. Coverage % (bars received /
  expected minutes) is reported; unavailable history → overnight fields
  null and labeled, never faked. Holidays are not modeled — coverage
  exposes shortfalls. Overnight high/low/VWAP/volume, POC/VAH/VAL/
  HVN/LVN (OHLCV approximation, same method/limits as session profile),
  distribution zones (base+departure mirror on overnight candles).
  Prior day high/low/close/VWAP/POC/VA from prior RTH candles.
  Large-print levels come only from sampled tape windows (≥25% of
  baseline minute volume, inferred side, timestamped).
- **Key Level Watch**: ranked merged levels above/below (overnight,
  prior, session profile/ORB/VWAP, large prints) with source(s),
  confluence count, distance, last tapped time, and state
  approaching/tested/swept-rejected/accepted/watching. Scenario text
  is conditional: support break → possible flush to next level IF
  acceptance (2 closes beyond) + delta confirms; resistance break →
  possible squeeze/continuation on the same terms; rejection/sweep →
  trap/reversal watch. Never guaranteed.
- **Area warnings** (`areaWarnings`): APPROACHING within an ATR-aware
  approach band (ES floor 4/cap 15 pts, NQ 12/45, ~0.9×ATR5m,
  `MV_AREA_WARN_ATR_MULT` tunable) of POC/VAH/VAL/HVN/LVN, supply/
  demand zone edges (exact zones mirrored in collector), ORB high/
  low/mid, VWAP/±1σ/±2σ, session/day extremes, prior swings, round-
  number confluence, overnight/prior key levels. Classification:
  TRAP RISK (approach/break into defended area + delta divergence/
  absorption/climax, little progress), ACCUMULATION/DISTRIBUTION
  WATCH (compression + repeated tests + absorption or cum-delta
  building), SWEEP WATCH (obvious extreme, stops likely beyond),
  SWEPT (wick beyond + reclaim), REJECTION (test + absorption/flip/
  divergence + back inside), ACCEPTANCE (crossing + 2 closes beyond).
  Confluent areas merge into one warning. Each carries evidence
  (distance/ATR, tape delta + quote-rule %, absorption/flip/climax,
  sampled cum-delta + coverage, bounce/pressure context in-page),
  confirmation/invalidation, 15m expiry, 20m episode cooldown.
- **Archive/alerts**: episodes append to `exact_area_warning_log.json`
  (workflow-committed; seed embeds tail 200 as
  `payload.areaWarningArchive`, report-card-ready, outcome ungraded).
  New TRAP/SWEPT/REJECTION/ACCEPTANCE/SWEEP episodes emit one deduped
  Trading Plan sound/visual alert (existing alert hook, only when plan
  alerts enabled; localStorage dedupe by episodeId).
- **Limits**: profile levels are OHLCV approximations; tape delta is
  quote-rule inferred and sampled (gaps excluded); cum-delta coverage
  labeled; overnight history depends on DXLink backfill depth (first
  live run must confirm bar counts/coverage); thresholds uncalibrated
  until episodes are graded. Stale exact (>7m): warnings/Key Level
  Watch stand down labeled STALE, never proxy-estimated.
