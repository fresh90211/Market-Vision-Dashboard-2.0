#!/usr/bin/env python3
"""POST gex_walls.json to Railway seed /gex (same vault auth as brief).
Token never printed. Usage: push_gex.py [gex_walls.json]"""
import json, os, sys, urllib.request
sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
HOST = "seed-production-5efb4d15.up.railway.app"
path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "gex_walls.json")
body = open(path, "rb").read()
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a): raise RuntimeError("redirect refused")
opener = urllib.request.build_opener(NoRedirect())
req = urllib.request.Request(f"https://{HOST}/gex", data=body,
    headers={"Content-Type": "application/json"}, method="POST")
try:
    from dynamic_credentials import add_surrogate_to_request
    add_surrogate_to_request(req, "custom.market-vision-brief", allowed_hosts=[HOST])
except Exception as e:
    token = os.environ.get("MV_BRIEF_INGEST_TOKEN", "")
    if not token:
        print(f"no vault credential ({e}) and MV_BRIEF_INGEST_TOKEN not set — gex NOT pushed")
        sys.exit(2)
    req.add_header("Authorization", "Bearer " + token)
with opener.open(req, timeout=25) as r:
    print(r.status, r.read().decode())
