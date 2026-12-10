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
from parity_data import SampleError, load_v2_visits, read_psv, url_host_of  # noqa: E402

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


# A raw sample with the host column (sql/parity_sample.sql) gives each event its own host (CodeRabbit #321). Built from
# copies of the visits whose entry URL has a host (a visit without one can only load from a sample with the column),
# whether or not the sample given has the column: a copy without it is the baseline (every event on its entry URL's
# host, as for the files of 4-7 Dec); a copy with the column, every event on that same host, loads the same visits;
# with the first event of one visit on another host, that event neither starts the visit nor gives its fields, and the
# other visits stay as they were. And a row added beside one of another visit, with the same timestamp, event and
# fields: refused on another host, since the clock file gives offsets by order, and loaded on the same host.
KEY = {"raw_events_sample.psv": "k", "raw_events_clock_sample.psv": "k", "entry_urls_sample.psv": "k",
       "browser_clock_expected_sample.psv": "visit_key", "visit_starts_sample.psv": "visit_key"}
urls = {r["k"]: r["first_url"] for r in read_psv(os.path.join(sys.argv[1], "entry_urls_sample.psv"))}
usable = {k for k, u in urls.items() if url_host_of(u)}
raw = [r for r in read_psv(os.path.join(sys.argv[1], "raw_events_sample.psv")) if r["k"] in usable]
base_head = [h for h in raw[0] if h != "host"]
for r in raw:
    r["host"] = url_host_of(urls[r["k"]])
with tempfile.TemporaryDirectory() as tmp:
    for f, key in KEY.items():   # every file holds the same visits, or the loader refuses the sample
        with open(os.path.join(sys.argv[1], f), encoding="utf-8") as src, open(os.path.join(tmp, f), "w", encoding="utf-8") as out:
            head = src.readline()
            col = head.rstrip("\n").split("|").index(key)
            out.write(head + "".join(x for x in src if x.strip() and x.rstrip("\n").split("|")[col] in usable))

    def write_raw(rows, head):
        with open(os.path.join(tmp, "raw_events_sample.psv"), "w", encoding="utf-8") as fh:
            fh.write("|".join(head) + "\n" + "".join("|".join(r[h] for h in head) + "\n" for r in rows))

    write_raw(raw, base_head)
    legacy = rebuilt(tmp)
    write_raw(raw, base_head + ["host"])
    same_hosts = rebuilt(tmp) == legacy
    k0 = min(usable)
    min((r for r in raw if r["k"] == k0), key=lambda r: (int(r["ts"]), r["ev"]))["host"] = "checkout.example.com"
    write_raw(raw, base_head + ["host"])
    moved = rebuilt(tmp)

    clock_path = os.path.join(tmp, "raw_events_clock_sample.psv")
    clock_text = open(clock_path, encoding="utf-8").read()

    def with_twin(host):
        """The rows with one more beside the first row of another visit than k0, on `host`, and the clock with its
        offset at the same place in that visit's order: whether the sample loads."""
        k1 = min(usable - {k0})
        mine = sorted((r for r in raw if r["k"] == k1), key=lambda r: (int(r["ts"]), r["ev"]))
        twin = dict(mine[0], host=host)
        lines = clock_text.split("\n")
        for i, line in enumerate(lines):
            if line.split("|")[0] == k1:
                offsets = line.split("|")[1].split()
                lines[i] = k1 + "|" + " ".join(offsets[:1] + offsets[:1] + offsets[1:])
        with open(clock_path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines))
        write_raw(raw + [twin], base_head + ["host"])
        try:
            load_v2_visits(tmp)
            return "loaded"
        except SampleError as e:
            return "refused for its host" if "different hosts" in str(e) else f"refused: {e}"

    twin_refused = with_twin("checkout.example.com")
    twin_loaded = with_twin(url_host_of(urls[min(usable - {k0})]))

    # a visit whose entry URL is empty: without the column no event's host is known and the sample is refused by
    # name; with it the visit loads, its start and sequence as before (its entry fields come from the URL)
    with open(clock_path, "w", encoding="utf-8") as fh:
        fh.write(clock_text)
    k2 = max(usable)
    urls_path = os.path.join(tmp, "entry_urls_sample.psv")
    url_lines = open(urls_path, encoding="utf-8").read().splitlines(keepends=True)
    with open(urls_path, "w", encoding="utf-8") as fh:
        fh.write("".join(k2 + "|\n" if x.split("|")[0] == k2 else x for x in url_lines))
    write_raw(raw, base_head)
    try:
        load_v2_visits(tmp)
        no_url = "loaded without the host column"
    except SampleError as e:
        no_url = "refused" if "no entry URL and no host column" in str(e) else f"refused: {e}"
    write_raw(raw, base_head + ["host"])
    no_url_column = rebuilt(tmp)
host_ok = (same_hosts and moved[k0][0] > legacy[k0][0] and moved[k0] != legacy[k0]
           and all(moved[k] == legacy[k] for k in legacy if k != k0)
           and twin_refused == "refused for its host" and twin_loaded == "loaded"
           and no_url == "refused" and no_url_column[k2][:2] == moved[k2][:2]
           and all(no_url_column[k] == moved[k] for k in moved if k != k2))
print(f"raw sample with a host per event ({len(usable)} visits with an entry URL): the same hosts load the same visits, "
      f"an event on another host does not start its visit, a row tied to another on a different host is refused, "
      f"and on the same host loaded; a visit with an empty entry URL is refused without the column and loaded with "
      f"it: {host_ok}")
sys.exit(0 if seq_same == start_same == static_same == n and host_ok else 1)
