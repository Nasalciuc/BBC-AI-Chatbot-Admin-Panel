"""Write the fixtures that tests/test_js_vs_python.js checks the browser code against.

Usage: python -I tests/make_fixtures.py <full_visits.csv.gz> <parity dir> <out dir>
       python -I tests/make_fixtures.py - <parity dir> <out dir>    (no export: only parity_browser_clock.json, as CI runs it)

parity_browser_clock.json  the parity visits as browser events (tests/parity_data.py), the browser-clock export's values,
                      and what gen3_features.Visit makes of them
features_sample.json  3,000 visits from 25 Nov 01:00 UTC (all of them when the export has fewer) at 0, 15, 30, 60
                      and 120 s: inputs and the Python feature vector (NaN written as null). A features_sample.json
                      from an earlier run is removed first, so the JS test never reads cases of another export.
"""
import csv
import gzip
import json
import math
import os
import random
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from dataclasses import asdict  # noqa: E402

from gen3_features import (Visit, VisitorHistory, VisitStatic, eligible_at, features_at,  # noqa: E402
                           parse_sequence, tokens_to_string)
from parity_data import load_v2_visits  # noqa: E402

EXPORT, PARITY, OUT = sys.argv[1], sys.argv[2], sys.argv[3]
os.makedirs(OUT, exist_ok=True)
CASES = os.path.join(OUT, "features_sample.json")
if os.path.exists(CASES):
    os.remove(CASES)


def read_psv(path):
    with open(path, encoding="utf-8") as fh:
        head = fh.readline().rstrip("\n").split("|")
        return [dict(zip(head, line.rstrip("\n").split("|"))) for line in fh if line.strip()]


visits = load_v2_visits(PARITY)
for v in visits:
    visit = Visit()
    for e in v["events"]:
        visit.add(e["uuid"], e["event"], e["props"], e["chain"])
    v["python"] = {"sequence": tokens_to_string(visit.tokens()), "start_ms": visit.start_ms(), "static": asdict(visit.static())}
json.dump(visits, open(os.path.join(OUT, "parity_browser_clock.json"), "w"), indent=0)
if EXPORT == "-":
    sys.exit(0)

csv.field_size_limit(10**8)
with gzip.open(EXPORT, "rt", encoding="utf-8", newline="") as fh:
    rows = list(csv.DictReader(fh))

# visitor history as in train.py
human = sorted((r for r in rows if r["bot_rule"] == ""), key=lambda r: int(r["start_unix"]))
hist, seen_by = {}, {}
for r in human:
    st = int(r["start_unix"])
    seen = seen_by.setdefault(r["visitor_key"], [])
    hist[r["visit_key"]] = {"visit_no": len(seen) + 1,
                            "prior_contact": int(any(c is not None and c < st for _, c in seen)),
                            "prev_gap_h": (st - seen[-1][0]) / 3600 if seen else None}
    seen.append((st, st + float(r["t_first_contact_s"]) if r["t_first_contact_s"] else None))

window_start = int(datetime(2026, 11, 25, 1, tzinfo=timezone.utc).timestamp())
win = [r for r in human if int(r["start_unix"]) >= window_start]
if not win:
    sys.exit("no visit from 25 Nov 01:00 UTC in the export: no feature cases written")
random.seed(11)
sample = random.sample(win, min(3000, len(win)))
cases = []
for r in sample:
    static = {"start_unix": int(r["start_unix"]), "utm_source": r["utm_source"], "utm_campaign": r["utm_campaign"],
              "landing_path": r["landing_path"], "site": r["site"], "device": r["device"], "os": r["os"],
              "browser": r["browser"], "viewport_width": float(r["viewport_width"]) if r["viewport_width"] else None,
              "country": r["country"], "channel_type": r["channel_type"], "has_gclid": int(r["has_gclid"]),
              "has_msclkid": int(r["has_msclkid"])}
    toks = parse_sequence(r["sequence_from_start"])
    for t in (0, 15, 30, 60, 120):
        if not eligible_at(toks, t):
            continue
        f = features_at(toks, t, VisitStatic(**static), VisitorHistory(**hist[r["visit_key"]]))
        f = {k: (None if isinstance(v, float) and math.isnan(v) else v) for k, v in f.items()}
        cases.append({"visit_key": r["visit_key"], "t": t, "static": static, "sequence": r["sequence_from_start"],
                      "history": hist[r["visit_key"]], "expected": f})
json.dump(cases, open(CASES, "w"))
print(f"parity visits {len(visits)}, feature cases {len(cases)}")
