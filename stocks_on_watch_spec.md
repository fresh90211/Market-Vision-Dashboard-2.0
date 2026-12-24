# Stocks on Watch — daily update spec (Fresh, Dec 23, 2026)

Card on Market Vision Dashboard directly under Environment composite.
Names in the moment that can give a move THAT day. Display only, no vote,
sentiment/heat uncalibrated, analysis only — never a buy/sell call.

## Daily update path (tied to D.O.S. Morning Brief)
1. Morning brief run (8:45 AM ET) regenerates `stocks_on_watch.json`
   (repo root / publish/) with `asOf` = today ET.
2. Seed builder (`build_data.py: build_stocks_on_watch`, fail-open) loads it
   into `payload.stocksOnWatch` on the next refresh; card renders seed block,
   else dated curated fallback embedded in index.html.
3. If brief run cannot push the JSON, update the fallback list in index.html
   in the same push as the brief seed. Never leave as-of stale without label.

## Sources / groups (cap 12 names, no padding)
- **Daily Brief**: sentiment names from today's brief (sectors & tickers).
- **Sympathy**: environment/market-driven sympathy plays from brief
  (e.g. Bitcoin running → COIN; oil spike → energy; yields up → housing short side).
- **Week Narrative**: hot narrative of the week (AI/chips, rare earths, etc.).
- **Meme/Penny**: hot meme/penny pumps with current headlines, Reddit/WSB
  chatter (label source + mention count). Pump-risk warning mandatory.
- **Options Flow**: heavy/unusual options volume past couple days
  (vol/OI multiple, premium, call/put lean; label scan source + date).
- **Earnings**: reporting that day or next few days, Tier 1/2 from Earnings
  Playbook only; reaction/IV watch after print.
- **Biotech**: nearing approval end (PDUFA/FDA), Phase 2→3 headlines,
  heavy-options biotech from Biotech dashboard/flow.

## Each name
`ticker, source (group), sentiment (bullish/bearish/neutral), heat 1-3 (🔥),
why (one sentence), catalyst (date/event), sourceDate`.
Heat 3 = can move today (headline/flow/pump live), 2 = this week, 1 = watch.
Verify every name/catalyst from source; no invented sentiment. Drop names
whose story died (e.g. rare-earth dump on truce headline = downgrade same day).
