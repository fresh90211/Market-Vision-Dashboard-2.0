# Market Vision — Railway page host (service #3)

Hosts the dashboard page itself on Railway instead of GitHub Pages, so page
updates show without the Pages deploy lag. The page still pulls live data
from the Railway relay (exact ES/NQ ticks) and Railway seed service, with
GitHub `data.json` as fallback — nothing about signals changes.

How freshness works: `server.py` fetches the newest `site/index.html` from
GitHub raw `main` with a 60-second cache, so a pushed page change lands
within ~a minute, no redeploy. If GitHub is unreachable it serves the
bundled `index.html` copy in this folder (fail-open, never blank).
Relative paths (`data.json`, `exact_cme.json`, `trading-plan.html`,
`report-cards/`, …) proxy from GitHub raw repo root so links keep working.

Note: the bundled `index.html` is a snapshot — re-copy `site/index.html`
over it whenever the page changes materially, so the fallback stays current.
(The live path doesn't need it; raw fetch is primary.)

## Whop membership gate (added 2026-12-27, staged locally — not pushed)

The Railway page is gated by Whop membership; GitHub Pages stays open.
Unauthenticated visitors get a locked page ($19.99/month, checkout link,
"Log in with Whop"). Login is Whop OAuth 2.1 + PKCE; access is checked
server-side against the product (`GET /api/v1/users/{id}/access/{prod_id}`,
`customer` or `admin` passes) and re-checked at most every 5 minutes, so
cancelled/expired memberships lose the page. Fail-closed on any Whop error
or missing config; `/health` always open and reports gate config booleans.

Railway page-service Variables required:
- `WHOP_API_KEY` — account API key, read-only (Fresh set this 2026-12-27)
- `WHOP_CLIENT_ID` — OAuth app client id (`app_…`) from Whop Developer → Apps
- `WHOP_CLIENT_SECRET` — OAuth app client secret (same place; app needs the
  `oauth:token_exchange` permission)
- `WHOP_PRODUCT_ID` — product id (`prod_…`) for Market Vision Dashboard
- Register redirect URI on the OAuth app, exact match:
  `https://marketvision.up.railway.app/auth/callback`

Owner test: log in with Fresh's own Whop account — `admin` access level
passes without buying. Discord: attach Whop's Discord app to the same
product in Whop; the same membership then grants the Discord role. The page
checks Whop membership only, not Discord directly.

## Deploy (Fresh, one step at a time)

1. Railway project (same one as relay + seed) → **+ New → GitHub Repo →
   Market-Vision-Dashboard-2.0**.
2. New service → Settings → Root Directory: `railway-page` → save, let it deploy.
3. No variables needed — this service holds no secrets.
4. Settings → Networking → **Generate Domain**. Send Vision the domain.
5. Open the domain: that's the dashboard. Bookmark / home-screen it.
   GitHub Pages stays up as backup; nothing is removed.

## Files

- `server.py` — stdlib-only host (`/`, `/index.html`, `/health`, raw proxy).
- `market-vision-hero.png` — v1 logo hero shown on the locked page (`/hero.png`).
- `index.html` — bundled fallback copy of `site/index.html`.
- `railway.json` — Nixpacks, `python3 server.py`, healthcheck `/health`.
- `test_mock.py` — local test, no network needed for the fallback checks.
