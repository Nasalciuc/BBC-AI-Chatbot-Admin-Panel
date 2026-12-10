"""The browser-clock export on real PostHog events: gen3_features.Visit against sql/full_visits_browser_clock.sql.

Usage: python -I tests/test_browser_clock_parity.py <parity dir>
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from gen3_features import Visit, parse_sequence, tokens_to_string  # noqa: E402
from parity_data import load_v2_visits  # noqa: E402

FIELDS = ("site", "start_unix", "device", "os", "browser", "viewport_width", "utm_source", "utm_campaign",
          "has_gclid", "has_msclkid", "landing_path")


visits = load_v2_visits(sys.argv[1])
if not visits:   # header-only samples would compare nothing and pass
    sys.exit("no visits in the parity sample: nothing compared")
seq_same = start_same = static_same = 0
for v in visits:
    visit = Visit()
    for e in v["events"]:
        visit.add(e["uuid"], e["event"], e["props"], e["chain"])
    exp = v["expected"]
    # in the export's order: the loader refuses a sample in which two different codes share a millisecond, the one case
    # whose order the sample cannot rebuild, so codes that round to the same tenth of a second still compare in order
    if visit.tokens() == parse_sequence(exp["sequence_from_start"]):
        seq_same += 1
    else:
        print("sequence differs", v["visit_key"], "\n  python:", tokens_to_string(visit.tokens()), "\n  export:", exp["sequence_from_start"])
    start_same += visit.start_ms() == int(exp["s0_ms"])
    st = visit.static()
    mine = {f: str(int(getattr(st, f)) if f in ("viewport_width",) else getattr(st, f)) for f in FIELDS}
    if all(mine[f] == exp[f] for f in FIELDS):
        static_same += 1
    else:
        print("entry fields differ", v["visit_key"], {f: (mine[f], exp[f]) for f in FIELDS if mine[f] != exp[f]})
n = len(visits)
print(f"browser clock, {n} visits: sequence identical {seq_same}, visit start identical {start_same}, first-event fields identical {static_same}")
sys.exit(0 if seq_same == start_same == static_same == n else 1)
