"""The browser-clock export on real PostHog events: gen3_features.Visit against sql/full_visits_browser_clock.sql.

Usage: python -I tests/test_browser_clock_parity.py <parity dir>
"""
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from gen3_features import Visit, parse_sequence, tokens_to_string  # noqa: E402
from parity_data import load_v2_visits, read_psv  # noqa: E402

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


def rebuilt(parity_dir):
    out = {}
    for v in load_v2_visits(parity_dir):
        x = Visit()
        for e in v["events"]:
            x.add(e["uuid"], e["event"], e["props"], e["chain"])
        out[v["visit_key"]] = (x.start, x.tokens(), x.static())
    return out


# A raw sample with the host column (sql/parity_sample.sql) gives each event its own host (CodeRabbit #321). With the
# hosts the loader gives the files of 4-7 Dec, which lack the column, it loads the same visits; with the first event of
# one visit on another host, that event neither starts the visit nor gives its fields, where the files without the
# column count it in, and the other visits stay as they were.
legacy = rebuilt(sys.argv[1])
raw = read_psv(os.path.join(sys.argv[1], "raw_events_sample.psv"))
urls = {r["k"]: r["first_url"] for r in read_psv(os.path.join(sys.argv[1], "entry_urls_sample.psv"))}
head = list(raw[0]) + ["host"]
for r in raw:
    r["host"] = urls[r["k"]].split("/")[2]
with tempfile.TemporaryDirectory() as tmp:
    for f in os.listdir(sys.argv[1]):
        if f.endswith(".psv"):
            shutil.copy(os.path.join(sys.argv[1], f), tmp)

    def write_raw():
        with open(os.path.join(tmp, "raw_events_sample.psv"), "w", encoding="utf-8") as fh:
            fh.write("|".join(head) + "\n" + "".join("|".join(r[h] for h in head) + "\n" for r in raw))

    write_raw()
    same_hosts = rebuilt(tmp) == legacy
    k0 = min(urls)
    min((r for r in raw if r["k"] == k0), key=lambda r: (int(r["ts"]), r["ev"]))["host"] = "checkout.example.com"
    write_raw()
    moved = rebuilt(tmp)
host_ok = (same_hosts and moved[k0][0] > legacy[k0][0] and moved[k0] != legacy[k0]
           and all(moved[k] == legacy[k] for k in legacy if k != k0))
print(f"raw sample with a host per event: the same hosts load the same visits, an event on another host does not "
      f"start its visit: {host_ok}")
sys.exit(0 if seq_same == start_same == static_same == n and host_ok else 1)
