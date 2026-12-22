# MOC imbalance in the daily Report Card (Fresh, Dec 22 2026)

Every Market Vision Report Card carries an **MOC imbalance** section for that
session. It is never omitted: a missing print renders as **no capture**.

## Sources (merged, later wins per date)
1. `moc/moc_history.json` + `publish/moc/moc_history.json` — durable
   per-session archive (written by `moc_monitor.py record()` and by
   `report_card.js buildMoc()`; committed by moc.yml / report-card push).
2. `moc/moc_log.json` + `publish/moc/moc_log.json` — capture log.
3. `moc/moc_state.json` + `publish/moc/moc_state.json` — latest print.
4. Seed `publish/data.json` → `payload.moc`.

Values are $ millions as parsed from FinancialJuice public posts.

## Section contents
- Date, verdict (**EXECUTE CALL / EXECUTE PUT / SKIP**) + reason + source.
- SPX / NDX / combined (SPX+NDX) / Dow 30 / Mag 7 dollar values.
- Alignment (SPX & NDX same sign — mandatory).
- Thresholds triggered: solo |SPX| ≥ $1.50B; combined |SPX+NDX| ≥ $2.50B.
  Either triggers (with alignment); both are labeled when both fire.
  Thresholds are Fresh's guide rules, uncalibrated — filter discipline,
  not proven edge.
- Print time 3:50 PM ET, captured timestamp, latency vs 3:50:00 when the
  capture stamp allows it (a stamp at/before 3:50:00 reads "≤0s as
  recorded", never dressed up as a measured latency).
- Flat-by 3:55–3:56 PM ET.
- Sessions tracked in history.

## Outcome grading (proxy/replay, labeled)
- Graded on the same Hyperliquid xyz index-perp 1m proxy candles as the
  replay (ES = xyz:SP500, NQ = XYZ100) — **not CME/SPY/QQQ prints**.
- Reference: 3:50 PM candle open. Endpoints: 3:55 PM (close of 3:54
  candle), 3:56 PM flat-window end (close of 3:55 candle), 4:00 PM close
  (close of 3:59 candle). Points + % move per instrument.
- EXECUTE CALL hit = move up; EXECUTE PUT hit = move down; opposite =
  miss; zero = flat. SKIP = no-trade: move shown, ungraded.
- Direction grade only — no options P&L is claimed. If proxy candles for
  the window are unavailable, outcome reads "not graded"; never invented.

## Backfill
`node report_card.js --date=YYYY-MM-DD --moc-backfill` injects/refreshes
the MOC block on an existing card (archived candles preferred) without
re-running the full replay. Normal daily runs include MOC automatically
and log `moc:{captured,verdict,latencySec,outcome}` in the summary JSON.
The archive index shows each card's MOC verdict.

Analysis only — nothing places trades.
