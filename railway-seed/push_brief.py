#!/usr/bin/env python3
"""Morning cron: POST today's brief to Railway seed.
Auth: Muse vault connector custom.market-vision-brief (surrogate, swapped
by Sentinel on approved request to seed host); env MV_BRIEF_INGEST_TOKEN
fallback. Token never printed. Usage: push_brief.py <brief.md> <YYYY-MM-DD>
Self-heal: retries transient failures, then verifies /brief.json date."""
import json, os, sys, time, urllib.request
sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
HOST = "seed-production-5efb4d15.up.railway.app"
path, date = sys.argv[1], sys.argv[2]
body = json.dumps({"dateET": date, "markdown": open(path).read()[:24000],
                   "sourceFile": os.path.basename(path)}).encode()
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a): raise RuntimeError("redirect refused")
opener = urllib.request.build_opener(NoRedirect())
last = None
for attempt in range(4):
    req = urllib.request.Request(f"https://{HOST}/brief", data=body,
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        from dynamic_credentials import add_surrogate_to_request
        add_surrogate_to_request(req, "custom.market-vision-brief", allowed_hosts=[HOST])
    except Exception as e:
        token = os.environ.get("MV_BRIEF_INGEST_TOKEN", "")
        if not token:
            print(f"no vault credential ({e}) and MV_BRIEF_INGEST_TOKEN not set — brief NOT pushed"); sys.exit(2)
        req.add_header("Authorization", "Bearer " + token)
    try:
        with opener.open(req, timeout=25) as r:
            print(r.status, r.read().decode()); break
    except Exception as e:
        last = e; print(f"attempt {attempt+1} failed: {e}"); time.sleep(5*(attempt+1))
else:
    print(f"brief push failed after retries: {last}"); sys.exit(1)
# verify
for attempt in range(4):
    try:
        with opener.open(f"https://{HOST}/brief.json", timeout=25) as r:
            d = json.load(r)
        print("verify brief.json dateET", d.get("dateET"), "stale", d.get("stale"))
        sys.exit(0 if d.get("dateET") == date else 3)
    except Exception as e:
        print(f"verify attempt {attempt+1}: {e}"); time.sleep(5)
sys.exit(3)
