#!/usr/bin/env python3
"""Footprint evidence collector (Fresh Dec 27 2026) — shadow, no vote.

Polls the Railway relay GET /footprint-grades and merges fired-flag
grades into footprint_grade_log.json next to this file (durable record
report_card.js reads). Same pattern as spring_meter_logger.py: run on
a 5-minute cadence Fresh approves; no schedule installed by this build.
Merge by grade id; a later, more-graded copy wins. Suppressed
(cooldown/flicker) counts are stored as the max seen per instrument —
relay restarts reset its counter, so max is the honest floor, labeled.
Outcomes are never fabricated: pending stays pending.
"""
import json, os, sys, urllib.request
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
LOG = os.path.join(HERE, "footprint_grade_log.json")
RELAY = os.environ.get(
    "MV_RELAY_URL",
    "https://market-vision-dashboard-20-production.up.railway.app")


def load():
    try:
        with open(LOG) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {"grades": [], "suppressed": {}}
    except Exception:
        return {"grades": [], "suppressed": {}}


def merge(store, payload):
    by_id = {g["id"]: g for g in store.get("grades", [])}
    added = updated = 0
    for g in payload.get("grades", []):
        old = by_id.get(g["id"])
        if old is None:
            by_id[g["id"]] = g; added += 1
        elif old.get("outcome") == "pending" and g != old:
            by_id[g["id"]] = g; updated += 1
    sup = store.get("suppressed", {})
    for k, v in (payload.get("suppressed") or {}).items():
        sup[k] = max(sup.get(k, 0), v)
    store["grades"] = sorted(by_id.values(), key=lambda g: g["firedAtMs"])
    store["suppressed"] = sup
    store["suppressedNote"] = ("cooldown/flicker-suppressed re-fires, counted "
                               "not graded; max seen (relay restart resets)")
    store["shadow"] = True
    store["vote"] = False
    return added, updated


def main():
    url = RELAY.rstrip("/") + "/footprint-grades"
    try:
        with urllib.request.urlopen(url, timeout=20) as r:
            payload = json.load(r)
    except Exception as e:
        print("collector: relay unreachable (%s) — log untouched" % e)
        return 1
    store = load()
    added, updated = merge(store, payload)
    store["lastCollectedAt"] = datetime.now(timezone.utc).isoformat()
    tmp = LOG + ".tmp"
    with open(tmp, "w") as f:
        json.dump(store, f, indent=1)
    os.replace(tmp, LOG)
    print("collector: +%d new, %d updated, %d total grades -> %s"
          % (added, updated, len(store["grades"]), LOG))
    return 0


if __name__ == "__main__":
    sys.exit(main())
