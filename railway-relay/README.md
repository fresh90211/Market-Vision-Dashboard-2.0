# Market Vision Railway Relay

Live exact-CME ticks for the dashboard. The page stays on GitHub Pages;
this small always-on service on Fresh's Railway Hobby account holds the
tastytrade read-only connection and pushes ES/NQ ticks to the page over a
websocket, instead of the page waiting 1–2 minutes on GitHub file refreshes.

- **Read-only, analysis/display only.** No order or account endpoints.
- Secrets live only in Railway Variables. Never in code, never in chat.
- If tastytrade auth or the feed fails, the relay stays up, reports
  `feed:"down"`, and the dashboard keeps its GitHub seed +
  `exact_cme.json` polling path exactly as today. Nothing breaks.
- Signals still confirm on 1-minute candle closes (by design — no
  tick-flipping). What goes live is the exact headline/bid/ask/age, and
  candle closes trigger the engine immediately instead of on the minute
  timer.
- Public-page CME redistribution rights are still unconfirmed (same open
  item as the collector). Keep the relay URL unadvertised; optional
  `MV_RELAY_TOKEN` locks the websocket to token holders.

## What it serves

| Route | What |
|---|---|
| `GET /health` | feed status (`up`/`stale`/`down`/`mock`), last-event age, contracts, client count |
| `GET /snapshot` | current exact snapshot, same instrument shape as `exact_cme.json` |
| `WS /ws` | `snapshot` on connect, then coalesced `tick` pushes (≤10/sec), `candleClose`, `status` |

CORS/origin allowlist defaults to `https://fresh90211.github.io` + localhost
(`MV_ALLOWED_ORIGINS` to change). Auto-reconnect with backoff re-mints the
OAuth token and re-resolves front contracts each attempt (handles rolls).
No DXLink event for 30s ⇒ feed labeled `stale`, age shown honestly.

## Deploy — Fresh, one step at a time

Do these in order; stop and tell Vision what you see if a screen differs.

1. **Push this folder to GitHub** (Vision does this on your tap — it is
   NOT pushed yet). The relay deploys from the `railway-relay/` folder of
   the Market-Vision-Dashboard-2.0 repo.
2. In Railway: **New Project → Deploy from GitHub repo** → pick
   `fresh90211/Market-Vision-Dashboard-2.0`.
3. Open the new service → **Settings → Root Directory** → set
   `railway-relay` → save. (Railway then reads `railway.json` here:
   start `node server.js`, healthcheck `/health`.)
4. Service → **Variables** → add these three yourself (same values as the
   GitHub Actions secrets; paste them only into Railway, never chat):
   - `TASTYTRADE_CLIENT_ID`
   - `TASTYTRADE_CLIENT_SECRET`
   - `TASTYTRADE_REFRESH_TOKEN`
   Note: tastytrade exact has been frozen since the Dec 23 password-reset
   wave — if the refresh token is stale, do the tastytrade reset/re-grant
   first and put the NEW values in both Railway and GitHub secrets.
5. Service → **Settings → Networking → Generate Domain**. Railway gives
   you something like `market-vision-relay-production.up.railway.app`.
6. Open `https://<that-domain>/health` in your browser. You want
   `"feed":"up"` with ES/NQ contracts listed. `"feed":"down"` + a
   `feedDetail` tells us exactly what to fix; the dashboard is unaffected
   either way.
7. Send Vision the domain. Vision then sets `MV_RELAY_URL` in the
   prepared dashboard patch (`dashboard-relay.patch`, applies to
   `site/index.html` after `pollExact()`), pushes it on your tap, and
   verifies the rendered page ticking live with the seed fallback intact.

Optional hardening: set `MV_RELAY_TOKEN` in Railway Variables and Vision
appends `?token=…` to the dashboard's relay URL. Trade-off: the token is
visible in the public page source, so it only stops casual scanning.

## Local test (no creds, synthetic feed)

```sh
cd railway-relay && npm install && npm test   # mock ticks + feed-down fallback
npm run mock                                   # then open localhost:8080/health
```

Mock prices are synthetic and labeled `feed:"mock"` everywhere — never
mistake them for real prints.
