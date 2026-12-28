#!/usr/bin/env python3
"""Morning cron: POST today's brief to Railway seed. Token from env
MV_BRIEF_INGEST_TOKEN only (secure vault / Fresh-set); never printed.
Usage: push_brief.py <brief.md> <YYYY-MM-DD>"""
import json, os, sys, urllib.request
path, date = sys.argv[1], sys.argv[2]
token = os.environ.get("MV_BRIEF_INGEST_TOKEN", "")
if not token:
    print("MV_BRIEF_INGEST_TOKEN not set — brief NOT pushed"); sys.exit(2)
body = json.dumps({"dateET": date, "markdown": open(path).read()[:24000],
                   "sourceFile": os.path.basename(path)}).encode()
req = urllib.request.Request(
    "https://seed-production-5efb4d15.up.railway.app/brief", data=body,
    headers={"Content-Type": "application/json",
             "Authorization": "Bearer " + token}, method="POST")
with urllib.request.urlopen(req, timeout=20) as r:
    print(r.status, r.read().decode())
