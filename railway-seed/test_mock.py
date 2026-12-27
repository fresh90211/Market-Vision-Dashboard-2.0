#!/usr/bin/env python3
"""No-keys smoke test: health + seed shape + CORS + degraded labeling."""
import json, os, subprocess, sys, time, urllib.request

PORT = "18099"
env = {k: v for k, v in os.environ.items()
       if k not in ("FINNHUB_API_KEY", "TRADIER_TOKEN")}
env.update(PORT=PORT, MV_SEED_LOOP_SECONDS="5")
proc = subprocess.Popen([sys.executable, "server.py"],
                        cwd=os.path.dirname(os.path.abspath(__file__)),
                        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        text=True)
fails = []
def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond: fails.append(name)

try:
    base = "http://127.0.0.1:" + PORT
    for _ in range(50):
        try:
            urllib.request.urlopen(base + "/health", timeout=2); break
        except Exception: time.sleep(0.2)
    req = urllib.request.Request(base + "/health",
                                 headers={"Origin": "https://fresh90211.github.io"})
    with urllib.request.urlopen(req, timeout=5) as r:
        h = json.load(r)
        check("health 200 + CORS origin echoed",
              r.headers.get("Access-Control-Allow-Origin") == "https://fresh90211.github.io")
    check("health degraded without keys (labeled, not crash)",
          h["status"] == "degraded" and h["stale"] is True)
    check("finnhub missing-key labeled", h["sources"]["finnhub"] == "missing-key")
    check("tradier missing-key labeled", "missing-key" in h["sources"]["tradier"])
    check("seed age reported", isinstance(h["seedAgeSeconds"], int))
    with urllib.request.urlopen(base + "/seed.json", timeout=5) as r:
        seed = json.load(r)
        check("seed status header degraded",
              r.headers.get("X-MV-Seed-Status") == "degraded")
    check("seed shape exact keys",
          set(seed) == {"build", "payload", "pnl", "todayStats", "log"})
    check("payload instruments present",
          bool(seed["payload"].get("instruments")))
    time.sleep(6)  # one loop pass, still no keys
    with urllib.request.urlopen(base + "/health", timeout=5) as r:
        h2 = json.load(r)
    check("loop ran and recorded degraded pass",
          h2["runs"] >= 1 and "FINNHUB_API_KEY" in (h2["lastError"] or ""))
    check("no secret values in health (names only)",
          all(v not in json.dumps(h2) for v in
              [os.environ.get("FINNHUB_API_KEY", "\0"), os.environ.get("TRADIER_TOKEN", "\0")]))
finally:
    proc.terminate()
    out = proc.communicate(timeout=10)[0]
    print("--- server log ---\n" + out[-500:])
print("ALL PASS" if not fails else "FAILURES: %s" % fails)
sys.exit(1 if fails else 0)
