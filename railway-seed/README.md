# Market Vision Railway seed service

Always-on replacement for the GitHub Actions refresh chain. Runs the
existing collector (`collectors/build_data.py`, vendored verbatim from
repo root — re-copy it here whenever the root copy changes) every 60s
and serves `GET /seed.json` in the exact shape `index.html` consumes,
plus `GET /health` with per-source status and honest stale labeling.
Exact CME ticks stay with `railway-relay/`; this service is the seed
(tape, MAG-7, BTC, greeks, macro). No GitHub writes. Analysis only.

## Deploy (Fresh, one step at a time)

1. In the same Railway project as the relay: **New Service →
   GitHub Repo → Market-Vision-Dashboard-2.0**.
2. Service **Settings → Source → Add Root Directory:** `railway-seed`
3. **Variables** tab — add these two (same values as the GitHub
   secrets; paste them yourself, never in chat):
   - `FINNHUB_API_KEY` (required — without it the service serves the
     last seed labeled degraded, never fakes data)
   - `TRADIER_TOKEN` (greeks; without it the prior greeks block is
     kept and age-labeled)
4. **Settings → Networking → Generate Domain.**
5. Open `https://<domain>/health` — want `"status":"up"` and a
   `seedAgeSeconds` under ~120 after the first minute.
6. Send Vision the domain. Vision sets `MV_SEED_URL` in
   `dashboard-seed.patch` (page fetches Railway seed first, falls
   back to the GitHub `data.json`) and pushes the dashboard change.
   After that, the GitHub chain is backup only — nothing to start.

Optional variables: `MV_SEED_LOOP_SECONDS` (default 60),
`MV_SEED_ALLOWED_ORIGINS` (default fresh90211.github.io + localhost).

## Local test

`python3 test_mock.py` — no-keys smoke test: health, seed shape,
CORS, degraded labeling. All pass required before deploy changes.

## D.O.S. Morning Brief auto-push (Dec 28, 2026)
Seed serves `GET /brief.json` and merges it into `/seed.json`
(`payload.dayBrief.dosBrief`), stale-labeled vs today ET. Dashboard also
fetches `/brief.json` directly; fetch failure keeps prior brief, labeled stale.
Initial `brief_latest.json` seeds the first deploy. Daily ingest:
`POST /brief` with `Authorization: Bearer $MV_BRIEF_INGEST_TOKEN`
(Fresh sets same value in Railway seed Variables + secure vault; never chat).
Cron runs `push_brief.py <brief.md> <date>` — no Share-sync tap after setup.
