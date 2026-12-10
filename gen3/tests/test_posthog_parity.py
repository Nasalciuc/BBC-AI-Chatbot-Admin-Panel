"""Rebuild sequence_from_start from raw PostHog events and compare with the export, visit by visit.

The server-time export (PostHog `timestamp`). Inputs (fetched read-only from PostHog project 348558 with sql/parity_sample.sql):
    parity/raw_events_sample.psv     every event of a sample of visits, only the fields the encoder reads
    parity/visit_starts_sample.psv   each visit's first event on a businessclass host (s0)
and the export full_visits.csv.gz.

Usage: python -I tests/test_posthog_parity.py <full_visits.csv.gz> <dir with the two .psv files>
"""
import csv
import gzip
import os
import sys
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from gen3_features import VisitClock, encode_event, parse_sequence, tokens_to_string  # noqa: E402

EXPORT, DIR = sys.argv[1], sys.argv[2]


def read_psv(path):
    with open(path, encoding="utf-8") as fh:
        head = fh.readline().rstrip("\n").split("|")
        return [dict(zip(head, line.rstrip("\n").split("|"))) for line in fh if line.strip()]


starts = {r["visit_key"]: int(r["s0_ms"]) for r in read_psv(os.path.join(DIR, "visit_starts_sample.psv"))}
if not starts:   # header-only samples would compare nothing and pass
    sys.exit("no visits in visit_starts_sample.psv: nothing compared")
clocks = {k: VisitClock(s0) for k, s0 in starts.items()}
n_events, n_tokens = 0, 0
for r in read_psv(os.path.join(DIR, "raw_events_sample.psv")):
    props = {"field": r["fld"] or None, "$event_type": r["et"] or None, "empty_press": r["ep"] or None,
             "fields": r["fls"] or None, "trigger": r["tr"] or None}
    # the query returns the two substring tests of elements_chain; rebuild a chain that passes the same tests
    chain = ("form.qf " if r["fq"] == "1" else "") + ("bbc-widget" if r["wg"] == "1" else "")
    code = encode_event(r["ev"], props, chain)
    clocks[r["k"]].add(int(r["ts"]), code)
    n_events += 1
    n_tokens += bool(code)

csv.field_size_limit(10**8)
with gzip.open(EXPORT, "rt", encoding="utf-8", newline="") as fh:
    export = {r["visit_key"]: r for r in csv.DictReader(fh) if r["visit_key"] in starts}


def canon(tokens):
    # codes that share one millisecond may come out in either order from the SQL; compare in a fixed order
    return sorted(tokens, key=lambda ct: (ct[1], ct[0]))


same, diffs = 0, []
for k, clock in clocks.items():
    mine = clock.tokens()
    theirs = parse_sequence(export[k]["sequence_from_start"])
    if canon(mine) == canon(theirs):
        same += 1
    else:
        diffs.append((k, tokens_to_string(mine), export[k]["sequence_from_start"]))

print(f"visits {len(clocks)} | events read {n_events} | tokens made {n_tokens}")
print(f"sequence_from_start identical: {same} of {len(clocks)}")
for k, a, b in diffs[:10]:
    print(f"  {k}\n    mine:   {a}\n    export: {b}")
assert len(export) == len(starts), "every sampled visit must be in the export"
sys.exit(0 if same == len(clocks) else 1)
