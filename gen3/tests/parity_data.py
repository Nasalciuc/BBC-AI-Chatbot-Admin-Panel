"""Load the PostHog parity sample (31 visits of 4-7 Dec) as browser events, for the browser-clock tests.

parity/raw_events_sample.psv        every event of the visits: the fields the encoder reads, PostHog `timestamp` in ms
parity/raw_events_clock_sample.psv  per visit, uuid time minus `timestamp` for each event, in (timestamp, event, uuid) order
parity/entry_urls_sample.psv        each visit's first $current_url (ad click ids replaced; only their presence counts)
parity/browser_clock_expected_sample.psv  sql/full_visits_browser_clock.sql run on the same visits: s0_ms, entry fields, sequence

The event uuids here are rebuilt from the uuid time (UUIDv7 layout, same order as the real ones); the real uuids are not
kept. Fetched read-only with the queries in sql/parity_sample.sql.
"""
import os


def read_psv(path):
    with open(path, encoding="utf-8") as fh:
        head = fh.readline().rstrip("\n").split("|")
        return [dict(zip(head, line.rstrip("\n").split("|"))) for line in fh if line.strip()]


def fake_uuid7(ms, seq, idx):
    h = f"{ms:012x}"
    return f"{h[:8]}-{h[8:]}-7{seq:03x}-8{idx % 4096:03x}-{idx:012x}"


def load_v2_visits(parity_dir):
    raw = read_psv(os.path.join(parity_dir, "raw_events_sample.psv"))
    clock = {r["k"]: [int(x) for x in r["uuid_minus_timestamp_ms"].split()] for r in read_psv(os.path.join(parity_dir, "raw_events_clock_sample.psv"))}
    urls = {r["k"]: r["first_url"] for r in read_psv(os.path.join(parity_dir, "entry_urls_sample.psv"))}
    expected = {r["visit_key"]: r for r in read_psv(os.path.join(parity_dir, "browser_clock_expected_sample.psv"))}
    by_visit = {}
    for r in raw:
        by_visit.setdefault(r["k"], []).append(r)
    visits = []
    for k, rows in sorted(by_visit.items()):
        rows.sort(key=lambda r: (int(r["ts"]), r["ev"]))       # the order of the clock sample
        assert len(rows) == len(clock[k]), k
        exp = expected[k]
        url = urls[k]
        host = url.split("/")[2]
        events, seq_in_ms, last_ms = [], 0, None
        for i, (r, d) in enumerate(zip(rows, clock[k])):
            ms = int(r["ts"]) + d
            seq_in_ms = seq_in_ms + 1 if ms == last_ms else 0
            last_ms = ms
            props = {"$host": host, "$current_url": url, "$device_type": exp["device"], "$os": exp["os"],
                     "$browser": exp["browser"], "$viewport_width": int(exp["viewport_width"]),
                     "field": r["fld"] or None, "$event_type": r["et"] or None, "empty_press": r["ep"] or None,
                     "fields": r["fls"] or None, "trigger": r["tr"] or None}
            chain = ("form.qf " if r["fq"] == "1" else "") + ("bbc-widget" if r["wg"] == "1" else "")
            events.append({"uuid": fake_uuid7(ms, seq_in_ms, i), "event": r["ev"], "props": props, "chain": chain})
        visits.append({"visit_key": k, "events": events, "expected": exp})
    return visits
