"""Rebuild sequence_from_start from raw PostHog events and compare with the export, visit by visit.

The server-time export (PostHog `timestamp`). Inputs (fetched read-only from PostHog project 348558 with sql/parity_sample.sql):
    parity/raw_events_sample.psv     every event of a sample of visits, only the fields the encoder reads
    parity/visit_starts_sample.psv   each visit's first event on a businessclass host (s0)
and the export full_visits.csv.gz.

The two sequences must hold the same codes in the same order. Only codes of one raw millisecond may come in either
order, since the export's SQL breaks such ties its own way; codes of different milliseconds that round to the same
tenth of a second must keep their order.

Usage: python -I tests/test_posthog_parity.py <full_visits.csv.gz> <dir with the two .psv files>
"""
import csv
import gzip
import os
import sys
from collections import Counter
from itertools import groupby

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from gen3_features import MAX_TOKENS, VisitClock, encode_event, offset_seconds, parse_sequence, tokens_to_string  # noqa: E402


def read_psv(path):
    with open(path, encoding="utf-8") as fh:
        head = fh.readline().rstrip("\n").split("|")
        return [dict(zip(head, line.rstrip("\n").split("|"))) for line in fh if line.strip()]


def same_order(timed, theirs):
    """theirs (parsed sequence_from_start) holds the first MAX_TOKENS codes of timed ((offset_ms, code) in time order) in
    that order, codes of one millisecond in any order. Where the cap cuts a millisecond's codes, the export may keep any
    of them."""
    n = min(len(timed), MAX_TOKENS)
    if len(theirs) != n:
        return False
    i = 0
    for off, group in groupby(timed, key=lambda r: r[0]):
        if i == n:
            break
        codes = [c for _, c in group]
        k = min(len(codes), n - i)
        part = theirs[i:i + k]
        if any(t != offset_seconds(off) for _, t in part) or Counter(c for c, _ in part) - Counter(codes):
            return False
        i += k
    return True


if __name__ == "__main__":
    EXPORT, DIR = sys.argv[1], sys.argv[2]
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
    if len(export) != len(starts):
        sys.exit(f"{len(starts) - len(export)} sampled visits are not in the export")

    same, diffs = 0, []
    for k, clock in clocks.items():
        if same_order(clock.timed(), parse_sequence(export[k]["sequence_from_start"])):
            same += 1
        else:
            diffs.append((k, tokens_to_string(clock.tokens()), export[k]["sequence_from_start"]))

    print(f"visits {len(clocks)} | events read {n_events} | tokens made {n_tokens}")
    print(f"sequence_from_start identical in order: {same} of {len(clocks)}")
    for k, a, b in diffs[:10]:
        print(f"  {k}\n    mine:   {a}\n    export: {b}")
    sys.exit(0 if same == len(clocks) else 1)
