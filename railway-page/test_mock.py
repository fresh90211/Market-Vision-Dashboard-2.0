#!/usr/bin/env python3
"""Local test: bundled fallback + health + headers. No secrets."""
import json
import os
import subprocess
import sys
import time
import urllib.request

PORT = "18099"
env = dict(os.environ, PORT=PORT, MV_PAGE_RAW_BASE="http://127.0.0.1:9/nope")
proc = subprocess.Popen([sys.executable, "server.py"], env=env,
                        cwd=os.path.dirname(os.path.abspath(__file__)))
try:
    base = f"http://127.0.0.1:{PORT}"
    for _ in range(50):
        try:
            urllib.request.urlopen(base + "/health", timeout=2)
            break
        except Exception:
            time.sleep(0.2)
    checks = []
    with urllib.request.urlopen(base + "/health", timeout=5) as r:
        h = json.loads(r.read())
    checks.append(("health up", h["status"] == "up"))
    with urllib.request.urlopen(base + "/", timeout=5) as r:
        html = r.read()
        checks.append(("index served (bundled fallback)", b"MV_SEED_URL" in html))
        checks.append(("no-cache header", "no-store" in r.headers.get("Cache-Control", "")))
        checks.append(("source header bundled", r.headers.get("X-MV-Page-Source") == "bundled"))
    with urllib.request.urlopen(base + "/index.html", timeout=5) as r:
        checks.append(("/index.html 200", r.status == 200))
    try:
        urllib.request.urlopen(base + "/../server.py", timeout=5)
        checks.append(("traversal blocked", False))
    except Exception:
        checks.append(("traversal blocked", True))
    for name, ok in checks:
        print(("PASS" if ok else "FAIL"), name)
    print("ALL PASS" if all(ok for _, ok in checks) else "FAILURES")
    sys.exit(0 if all(ok for _, ok in checks) else 1)
finally:
    proc.terminate()
