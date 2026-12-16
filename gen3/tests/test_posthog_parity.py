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
import zlib
from collections import Counter
from itertools import groupby

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from gen3_features import (MAX_TOKENS, SITE_HOST_MARK, VisitClock, encode_event, offset_seconds,  # noqa: E402
                           parse_sequence, tokens_to_string)
# a row with a field too many or too few is refused (CodeRabbit #321)
from parity_data import SampleError, read_psv, trigger_of  # noqa: E402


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


def replay(starts, rows):
    """Each sampled visit's clock from the raw rows: (clocks, events read, codes made). Every visit
    visit_starts_sample.psv names must have a raw event, coded or not: one with none would replay nothing, and an empty
    sequence in the export would compare equal to it; a raw row of a visit the starts do not name is no row of the
    sample either. Either stops the run (CodeRabbit #321). So does a visit with no raw event at its start (s0_ms), coded
    or not: the start is its first event on a businessclass host, a row of the sample, and a visit whose only rows
    came before it (an uncoded $web_vitals a millisecond before, say) replayed no event that defines it, and passed
    with an empty sequence (CodeRabbit #321). With the host column (sql/parity_sample.sql) that start is the visit's
    earliest row on a businessclass host: none earlier, and one at s0_ms; a row of another host there, an uncoded one on
    checkout.example.com say, is no start, and passed (CodeRabbit #321). Without the column (the files of 4-7 Dec) the
    check reads the rows' times alone, which the run says (host_column)."""
    clocks = {k: VisitClock(s0) for k, s0 in starts.items()}
    seen, at_start, n_events, n_tokens = set(), set(), 0, 0
    first_site = {}   # each visit's earliest row on a businessclass host, with the host column
    for r in rows:
        if r["k"] not in clocks:
            sys.exit(f"raw_events_sample.psv holds events of a visit visit_starts_sample.psv does not name ({r['k']})")
        try:
            trigger = trigger_of(r)   # a trp that is neither 0 nor 1 stops the run (CodeRabbit #321)
        except SampleError as e:
            sys.exit(str(e))
        props = {"field": r["fld"] or None, "$event_type": r["et"] or None, "empty_press": r["ep"] or None,
                 "fields": r["fls"] or None, "trigger": trigger}
        # the query returns the two substring tests of elements_chain; rebuild a chain that passes the same tests
        chain = ("form.qf " if r["fq"] == "1" else "") + ("bbc-widget" if r["wg"] == "1" else "")
        code = encode_event(r["ev"], props, chain)
        clocks[r["k"]].add(int(r["ts"]), code)
        seen.add(r["k"])
        if int(r["ts"]) == starts[r["k"]]:
            at_start.add(r["k"])
        if SITE_HOST_MARK in r.get("host", ""):
            first_site[r["k"]] = min(first_site.get(r["k"], int(r["ts"])), int(r["ts"]))
        n_events += 1
        n_tokens += bool(code)
    unseen = sorted(set(clocks) - seen)
    if unseen:
        sys.exit(f"{len(unseen)} sampled visits have no raw event, so nothing of them would be replayed ({unseen[:3]})")
    no_start = sorted(set(clocks) - at_start)
    if no_start:
        sys.exit(f"{len(no_start)} sampled visits have no raw event at their start (s0_ms), the event that starts them "
                 f"({no_start[:3]})")
    if host_column(rows):
        off_site = sorted(k for k in clocks if first_site.get(k) != starts[k])
        if off_site:
            sys.exit(f"{len(off_site)} sampled visits have no businessclass event at their start (s0_ms), or one "
                     f"before it, by the host column ({off_site[:3]})")
    return clocks, n_events, n_tokens


def host_column(rows):
    """Whether the raw rows carry their events' hosts (sql/parity_sample.sql): the files of 4-7 Dec do not."""
    return bool(rows) and "host" in rows[0]


def one_per_visit(rows, source, keep=None):
    """{visit_key: row}, the rows of the visits `keep` names (all when None). A second row of one visit stops the run: a
    dictionary would keep the last one alone, and a wrong row followed by the right one would pass every check
    (CodeRabbit #321)."""
    out = {}
    for r in rows:
        k = r["visit_key"]
        if keep is not None and k not in keep:
            continue
        if k in out:
            sys.exit(f"{source} holds visit {k} twice")
        out[k] = r
    return out


def export_rows(fh, keep):
    """One row of each sampled visit of the export (one_per_visit), from the open file `fh`, its header naming each
    column once: a column named twice would be read as its last copy, so a wrong sequence in the first copy and the
    right one in the second would pass. Such a header stops the run; the columns may come in any order (CodeRabbit
    #321). So does a sampled row with a cell more or fewer than its header names: a missing cell reads as None, which
    parse_sequence reads as no code, so a visit with only uncoded events passed with no sequence cell at all; an empty
    cell ("k1,") is one, and reads as no code (CodeRabbit #321). And so does a header without visit_key or
    sequence_from_start: an export with every sampled visit's key and no sequence column passed the checks of its rows,
    and the comparison stopped on a KeyError that named no column (CodeRabbit #321). And so does a file that is no
    whole CSV, read strictly: one cut inside a quoted cell ('k1,"' at its end) read as an empty sequence, which a visit
    of uncoded events passed with (CodeRabbit #321); "k1," stays a whole record with an empty sequence."""
    reader = csv.DictReader(fh, strict=True)
    try:
        names = reader.fieldnames or []
        twice = sorted({c for c in names if names.count(c) > 1})
        if twice:
            sys.exit(f"the export names a column twice: {', '.join(twice)}")
        missing = [c for c in ("visit_key", "sequence_from_start") if c not in names]
        if missing:
            sys.exit(f"the export has no {' and no '.join(missing)} column")
        kept = one_per_visit(reader, "the export", keep=keep)
    except csv.Error as e:   # the run stops, with what the reader met
        sys.exit(f"the export is no whole CSV file: {e}")
    for k, r in kept.items():
        if None in r:   # DictReader's key for the cells past the header's
            sys.exit(f"the export's row of visit {k} has more cells than its header names")
        if any(v is None for v in r.values()):   # its value for a cell the row lacks
            sys.exit(f"the export's row of visit {k} has fewer cells than its header names")
    return kept


def read_export(path, keep):
    """The export's rows of the sampled visits (`keep`), as export_rows() reads them, from the gzip file `path`: a
    stream cut short or damaged, which fails in the decompression once the CSV is read to its end (EOFError,
    gzip.BadGzipFile, zlib.error), and text that is no UTF-8 stop the run with the file named, as make_fixtures.py
    says it, not a traceback: an export whose CSV was whole and whose gzip trailer was cut stopped on an EOFError
    (CodeRabbit #321, round 52)."""
    csv.field_size_limit(10**8)
    try:
        with gzip.open(path, "rt", encoding="utf-8", newline="") as fh:
            return export_rows(fh, keep)
    except (EOFError, gzip.BadGzipFile, zlib.error, UnicodeDecodeError) as e:
        sys.exit(f"{path}: the export cannot be read whole ({e}); nothing compared")


if __name__ == "__main__":
    EXPORT, DIR = sys.argv[1], sys.argv[2]
    starts = {k: int(r["s0_ms"]) for k, r in one_per_visit(read_psv(os.path.join(DIR, "visit_starts_sample.psv")),
                                                            "visit_starts_sample.psv").items()}
    if not starts:   # header-only samples would compare nothing and pass
        sys.exit("no visits in visit_starts_sample.psv: nothing compared")
    raw = read_psv(os.path.join(DIR, "raw_events_sample.psv"))
    clocks, n_events, n_tokens = replay(starts, raw)
    if not host_column(raw):   # what the start check could read (replay) (CodeRabbit #321)
        print("the start check read each row's time alone: the raw sample has no host column (sql/parity_sample.sql)")

    export = read_export(EXPORT, starts)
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
