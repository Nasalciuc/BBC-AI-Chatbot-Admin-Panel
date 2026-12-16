"""The browser-clock export on real PostHog events: gen3_features.Visit against sql/full_visits_browser_clock.sql.

Usage: python -I tests/test_browser_clock_parity.py <parity dir>
"""
import contextlib
import errno
import io
import os
import re
import stat
import sys
import tempfile
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from gen3_features import (FLOAT32_MAX, Visit, encode_event, export_width, offset_seconds, parse_sequence,  # noqa: E402
                           tokens_to_string, uuid_ms)
from parity_data import (EXPORT_SQL, SampleError, export_cutoff_ms, load_v2_visits, params_seen,  # noqa: E402
                         read_psv, trigger_of, url_host_of, write_clock, cutoff_match, without_comments,
                         _UUID_CUTOFF_RE)

FIELDS = ("site", "start_unix", "device", "os", "browser", "viewport_width", "utm_source", "utm_campaign",
          "has_gclid", "has_msclkid", "landing_path")
# The first-event fields the loader copies from the export into every event when the raw sample has none of its own
# (parity_data.FIRST_FIELDS; the files of 4-7 Dec): read back from the events they are the export's own, so they are
# reported as copied, not compared; the others come from the events and the entry URL (CodeRabbit #321).
COPIED = ("device", "os", "browser", "viewport_width")


def pixels(x):
    """A viewport width as the comparison reads it, the replay's and the export's alike: whole pixels, as the features
    take it (Visit.static), and "" for none, a missing one kept apart from 0, as for one a float32 cannot hold, which
    the export writes as NULL (CodeRabbit #321)."""
    return "" if x is None or not abs(x) <= FLOAT32_MAX else str(int(x))


def shown(st):
    """The first-event fields as the export file writes them; a missing viewport as "" (parity_data.py) (CodeRabbit
    #321), a width in whole pixels (pixels)."""
    return {f: pixels(st.viewport_width) if f == "viewport_width" else str(getattr(st, f)) for f in FIELDS}


def exported(exp, f):
    """The export's field `f` as the comparison reads it: a width as training reads it (export_width, whole pixels) and
    as the replay's (pixels), so a width of 390.5 that the export keeps is 390, as the replay cuts it; the others as
    written (CodeRabbit #321)."""
    return pixels(export_width(exp[f])) if f == "viewport_width" else exp[f]


def exit_of(events, start_ms):
    """The visit's length as the export writes it (t_exit_s, round(max(off) / 1000, 1)): its last event from its start,
    by uuid time, whatever its code, one with no code too, gen3_* and ids of no UUIDv7 left out as the export leaves
    them out; None for no start. Read apart from the sequence: an export that took it from the coded events alone passed
    the sequence's check, and a visit's last frames went from training (CodeRabbit #321, round 47)."""
    times = [uuid_ms(e["uuid"]) for e in events if not e["event"].startswith("gen3_")]
    times = [ms for ms in times if ms is not None]
    return offset_seconds(max(times) - start_ms) if times and start_ms is not None else None


def compared(visits):
    """(visits whose sequence, start and first-event fields are the export's, visits whose four COPIED fields came from
    the export, visits whose length is the export's), each difference printed with the visit's key, the replay's value
    and the export's: a start that differs shows both starts, not the count alone (CodeRabbit #321)."""
    seq_same = start_same = static_same = copied = exit_same = 0
    for v in visits:
        visit = Visit()
        for e in v["events"]:
            visit.add(e["uuid"], e["event"], e["props"], e["chain"])
        exp = v["expected"]
        # in the export's order: the loader refuses a sample in which two different codes share a millisecond, the one
        # case whose order the sample cannot rebuild, so codes that round to the same tenth of a second still compare in
        # order
        if visit.tokens() == parse_sequence(exp["sequence_from_start"]):
            seq_same += 1
        else:
            print("sequence differs", v["visit_key"], "\n  python:", tokens_to_string(visit.tokens()), "\n  export:",
                  exp["sequence_from_start"])
        if visit.start_ms() == int(exp["s0_ms"]):
            start_same += 1
        else:
            print("visit start differs", v["visit_key"], "python:", visit.start_ms(), "export:", exp["s0_ms"])
        if exit_of(v["events"], visit.start_ms()) == float(exp["t_exit_s"]):
            exit_same += 1
        else:
            print("visit length differs", v["visit_key"], "python:", exit_of(v["events"], visit.start_ms()), "export:",
                  exp["t_exit_s"])
        st = visit.static()
        if st is None:   # no event on a businessclass host: no start and no entry fields, where the export has both
            print("no start", v["visit_key"])
            continue
        mine = shown(st)
        fields = [f for f in FIELDS if not (v["copied"] and f in COPIED)]
        copied += v["copied"]
        if all(mine[f] == exported(exp, f) for f in fields):
            static_same += 1
        else:
            print("entry fields differ", v["visit_key"],
                  {f: (mine[f], exp[f]) for f in fields if mine[f] != exported(exp, f)})
    return seq_same, start_same, static_same, copied, exit_same


visits = load_v2_visits(sys.argv[1])
if not visits:   # header-only samples would compare nothing and pass
    sys.exit("no visits in the parity sample: nothing compared")
seq_same, start_same, static_same, copied, exit_same = compared(visits)
n = len(visits)
# ... and how many visits end on an event with no code, whose length the sequence alone does not give
uncoded_last = sum(1 for v in visits if (lambda ev: ev and not encode_event(ev[-1]["event"], ev[-1]["props"],
                                                                         ev[-1]["chain"]))(
    sorted((e for e in v["events"] if uuid_ms(e["uuid"]) is not None and not e["event"].startswith("gen3_")),
           key=lambda e: e["uuid"].lower())))
# ... and the length read from the coded events alone, which differs from the export's in a visit that ends on one with
# no code: said, as a sample whose visits all end on a coded event has none; the two are told apart on a made-up visit
# below (exit_kept_ok) (CodeRabbit #321, round 48)
coded_only = sum(1 for v in visits
                 if exit_of([e for e in v["events"] if encode_event(e["event"], e["props"], e["chain"])],
                            int(v["expected"]["s0_ms"])) != float(v["expected"]["t_exit_s"]))
print(f"browser clock, {n} visits: sequence identical {seq_same}, visit start identical {start_same}, length identical "
      f"{exit_same} ({uncoded_last} ending on an event with no code; read from the coded events alone, {coded_only} "
      f"differ), first-event fields "
      f"identical {static_same}; of these, {', '.join(COPIED)} came from the events in {n - copied} visits and were "
      f"copied from the export in {copied}, where they are not compared")


def rebuilt(parity_dir):
    out = {}
    for v in load_v2_visits(parity_dir):
        x = Visit()
        for e in v["events"]:
            x.add(e["uuid"], e["event"], e["props"], e["chain"])
        out[v["visit_key"]] = (x.start, x.tokens(), x.static())
    return out


# A raw sample with the host column (sql/parity_sample.sql) gives each event its own host (CodeRabbit #321). The loader's
# handling of it is checked on a made-up sample of two visits written here, so the checks need nothing of the sample
# given: not two entry URLs with a host, nor any, nor rows that tie (CodeRabbit #321).
# - Without the column every event takes its entry URL's host, as in the files of 4-7 Dec; with the column, every event
#   on that same host, the same visits load.
# - With visit a's first event on another host, that event does not start the visit, and visit b stays as it was.
# - A row added beside b's first row, with the same timestamp, event and fields, is refused on another host, since the
#   clock file gives offsets by order, and loads on b's host.
# - With b's entry URL empty, the sample is refused without the column, as no event's host is known, and loads with it,
#   b's start and sequence as before (its entry fields come from the URL).
# The made-up visits begin two days before the export's cutoff by uuid time (export_cutoff_ms), so every row of them,
# the one 25 h after a's events too (far_clock, below), is before it, whatever cutoff a refresh sets both forms of the
# export's window end to; before, they began on 7 Dec, and a cutoff moved to 7 Dec 09:00 UTC dropped that row
# (CodeRabbit #321)
T0 = export_cutoff_ms() - 2 * 86400000
MADE_UP = {   # visit -> entry URL, rows (ms after T0, event, field)
    "a0000000000a": ("https://www.buybusinessclass.com/lp/europe?utm_source=google",
                     [(0, "$pageview", ""), (1500, "quote_field_focus", "origin"), (4000, "quote_field_focus", "email")]),
    "b0000000000b": ("https://www.buybusinessclass.com/",
                     [(60000, "$pageview", ""), (62000, "$pageview", ""), (63000, "quote_field_focus", "destination")]),
}
RAW_COLS = ["k", "ts", "ev", "fld", "et", "ep", "fls", "tr", "fq", "wg"]
EXP_COLS = ["visit_key", "s0_ms", "site", "start_unix", "device", "os", "browser", "viewport_width", "utm_source",
            "utm_campaign", "has_gclid", "has_msclkid", "landing_path", "seq_tokens_n", "sequence_from_start", "t_exit_s"]


def write_psv(path, cols, rows):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("|".join(cols) + "\n" + "".join("|".join(str(r[c]) for c in cols) + "\n" for r in rows))


def loads(parity_dir):
    try:
        load_v2_visits(parity_dir)
        return "loaded"
    except SampleError as e:
        return str(e)


with tempfile.TemporaryDirectory() as tmp:
    raw = [{"k": k, "ts": T0 + ms, "ev": ev, "fld": fld, "et": "", "ep": "", "fls": "", "tr": "", "fq": "0", "wg": "0",
            "host": url_host_of(url)} for k, (url, rows) in MADE_UP.items() for ms, ev, fld in rows]
    urls = {k: url for k, (url, _) in MADE_UP.items()}
    clock = {k: ["-5"] * len(rows) for k, (_, rows) in MADE_UP.items()}
    write_psv(os.path.join(tmp, "browser_clock_expected_sample.psv"), EXP_COLS, [
        {"visit_key": k, "s0_ms": T0 + rows[0][0] - 5, "site": "main", "start_unix": (T0 + rows[0][0]) // 1000,
         "device": "Desktop", "os": "Windows", "browser": "Chrome", "viewport_width": 1920, "utm_source": "",
         "utm_campaign": "", "has_gclid": 0, "has_msclkid": 0, "landing_path": "", "seq_tokens_n": 0,
         "sequence_from_start": "", "t_exit_s": 0} for k, (_, rows) in MADE_UP.items()])
    write_psv(os.path.join(tmp, "visit_starts_sample.psv"), ["visit_key", "s0_ms"],
              [{"visit_key": k, "s0_ms": T0 + rows[0][0] - 5} for k, (_, rows) in MADE_UP.items()])

    def write(rows, host_column, entry_urls=urls, offsets=clock, extra=()):
        """The made-up sample with these raw rows, entry URLs and clock offsets, the raw rows with the columns `extra`
        too: its directory."""
        write_psv(os.path.join(tmp, "raw_events_sample.psv"), RAW_COLS + (["host"] if host_column else []) + list(extra),
                  rows)
        write_psv(os.path.join(tmp, "entry_urls_sample.psv"), ["k", "first_url"],
                  [{"k": k, "first_url": u} for k, u in entry_urls.items()])
        write_psv(os.path.join(tmp, "raw_events_clock_sample.psv"), ["k", "uuid_minus_timestamp_ms"],
                  [{"k": k, "uuid_minus_timestamp_ms": " ".join(v)} for k, v in offsets.items()])
        return tmp

    a, b = sorted(MADE_UP)
    # The rows, offsets and expected export as made. A check that changes rows changes a copy of its own, and the checks
    # of widths, UUID versions, the cutoff and personal data each start from fresh copies, the expected file written
    # again: no earlier check's change decides what they test (CodeRabbit #321)
    BASE_RAW = [dict(r) for r in raw]
    BASE_CLOCK = {k: list(v) for k, v in clock.items()}
    with open(os.path.join(tmp, "browser_clock_expected_sample.psv"), encoding="utf-8") as fh:
        BASE_EXPECTED = fh.read()

    def fresh():
        """Fresh copies of the made-up rows and offsets, with the expected export written again as made."""
        with open(os.path.join(tmp, "browser_clock_expected_sample.psv"), "w", encoding="utf-8") as fh:
            fh.write(BASE_EXPECTED)
        return [dict(r) for r in BASE_RAW], {k: list(v) for k, v in BASE_CLOCK.items()}

    legacy = rebuilt(write(raw, False))
    same_hosts = rebuilt(write(raw, True)) == legacy

    # A visit whose start differs from the export's is shown by its key with both starts, the replay's and the
    # export's; a start that agrees is not shown (CodeRabbit #321)
    def start_lines(shift):
        vs = load_v2_visits(write(raw, True))
        for v in vs:
            if v["visit_key"] == a:
                v["expected"]["s0_ms"] = str(int(v["expected"]["s0_ms"]) + shift)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            counts = compared(vs)
        return counts[1], [line for line in out.getvalue().splitlines() if line.startswith("visit start differs")]

    start_shown_ok = (start_lines(0) == (2, [])
                      and start_lines(1) == (1, [f"visit start differs {a} python: {T0 - 5} export: {T0 - 4}"]))
    moved_rows = [dict(r) for r in raw]
    moved_rows[0]["host"] = "checkout.example.com"   # visit a's first event, in a copy: the rows stay as made
    moved = rebuilt(write(moved_rows, True))
    first_b = next(i for i, r in enumerate(raw) if r["k"] == b)
    twin_clock = dict(clock, **{b: clock[b][:1] + clock[b]})
    # ... the twin with an offset of its own: the clock file pairs rows by order, so the two could take each other's
    # (CodeRabbit #321)
    skew_clock = dict(clock, **{b: clock[b][:1] + ["395"] + clock[b][1:]})
    with_twin = lambda host: raw[:first_b + 1] + [dict(raw[first_b], host=host)] + raw[first_b + 1:]
    twin_refused = loads(write(with_twin("checkout.example.com"), True, offsets=skew_clock))
    twin_loaded = loads(write(with_twin(raw[first_b]["host"]), True, offsets=twin_clock))
    # ... and on another host with the same offset as its row: swapping them changes no time, and the sample loads
    # (CodeRabbit #321)
    twin_same_offset = loads(write(with_twin("checkout.example.com"), True, offsets=twin_clock))
    no_url = loads(write(raw, False, entry_urls=dict(urls, **{b: ""})))
    no_url_column = rebuilt(write(raw, True, entry_urls=dict(urls, **{b: ""})))
    # b's two pageviews, two seconds apart in timestamp, in one uuid millisecond, the visit's first: on two businessclass
    # hosts either could start the visit and give its site, so the sample is refused; on one host, or with the other
    # event off the site, it loads (CodeRabbit #321)
    tie_clock = dict(clock, **{b: ["-5", "-2005", "-5"]})

    def two_starts(host):
        rows = [dict(r) for r in raw]
        rows[first_b + 1]["host"] = host
        return loads(write(rows, True, offsets=tie_clock))

    start_tie = {h: two_starts(h) for h in ("tickets.buybusinessclass.com", raw[first_b]["host"], "checkout.example.com")}

    # ... and the same tie after a gen3_* row on a businessclass host a second before it: Visit.add leaves gen3_*
    # out, as the export does, so it starts nothing, and the tie in the first millisecond that can start the visit is
    # refused all the same; with both pageviews on one host the sample loads (CodeRabbit #321)
    def scored_first(host):
        rows = [dict(r) for r in raw]
        rows[first_b + 1]["host"] = host
        score = dict(rows[first_b], ts=rows[first_b]["ts"] - 1000, ev="gen3_scored", fld="")
        return loads(write(rows[:first_b] + [score] + rows[first_b:], True,
                           offsets=dict(tie_clock, **{b: ["-5"] + tie_clock[b]})))

    score_tie = {h: scored_first(h) for h in ("tickets.buybusinessclass.com", raw[first_b]["host"])}

    # Two different codes in one millisecond before a visit's start, off the site (a contact_clicked and a $pageview on
    # checkout.example.com a second before a's first pageview): the export counts no code before its start (off >= 0),
    # so their order there matters to nothing, and the sample loads; it was refused (CodeRabbit #321). Control: the
    # same pair in a millisecond of the visit is refused, as its order could be the other one
    def pair_at(ms):
        rows, offsets = fresh()
        first_a = next(i for i, r in enumerate(rows) if r["k"] == a)
        pair = [dict(rows[first_a], ts=T0 + ms, ev=ev, fld="", host="checkout.example.com")
                for ev in ("contact_clicked", "$pageview")]
        offsets[a] = offsets[a] + ["-5", "-5"]   # every offset of a is -5: which row takes which changes nothing
        return loads(write(rows[:first_a] + pair + rows[first_a:], True, offsets=offsets))

    early_pair, inside_pair = pair_at(-1000), pair_at(2000)
    early_pair_ok = early_pair == "loaded" and "different codes share a millisecond" in inside_pair

    # ... and two rows there that encode differently and take different offsets (an email and a phone focus on
    # checkout.example.com, offsets -5 and 395): neither can start the visit, and with both their times before its start
    # the export counts neither, whichever takes which offset, so the sample loads (CodeRabbit #321, round 39: on
    # 79e910e it was refused). Control: with one of their times after the start it is refused
    def focus_pair_at(ms):
        rows, offsets = fresh()
        first_a = next(i for i, r in enumerate(rows) if r["k"] == a)
        pair = [dict(rows[first_a], ts=T0 + ms, ev="quote_field_focus", fld=f, host="checkout.example.com")
                for f in ("email", "phone")]
        offsets[a] = ["-5", "395"] + offsets[a]
        return loads(write(rows[:first_a] + pair + rows[first_a:], True, offsets=offsets))

    early_pair_ok = (early_pair_ok and focus_pair_at(-2000) == "loaded"
                     and "encode differently" in focus_pair_at(-200))
    # b's first event without a viewport, as the export writes it ("" or \N): the sample loads, the event has none (not
    # 0) and the fields compare equal; a's, with one, as before (CodeRabbit #321)
    no_viewport = {}
    for missing in ("", "\\N"):
        write_psv(os.path.join(tmp, "browser_clock_expected_sample.psv"), EXP_COLS, [
            {"visit_key": k, "s0_ms": T0 + rows[0][0] - 5, "site": "main", "start_unix": (T0 + rows[0][0]) // 1000,
             "device": "Desktop", "os": "Windows", "browser": "Chrome", "viewport_width": missing if k == b else 1920,
             "utm_source": "", "utm_campaign": "", "has_gclid": 0, "has_msclkid": 0, "landing_path": "",
             "seq_tokens_n": 0, "sequence_from_start": "", "t_exit_s": 0} for k, (_, rows) in MADE_UP.items()])
        loaded = {v["visit_key"]: v for v in load_v2_visits(write(raw, True))}
        statics = {k: x[2] for k, x in rebuilt(tmp).items()}
        no_viewport[missing] = (statics[b].viewport_width is None and loaded[b]["expected"]["viewport_width"] == ""
                                and shown(statics[b])["viewport_width"] == "" and statics[a].viewport_width == 1920
                                and shown(statics[a])["viewport_width"] == loaded[a]["expected"]["viewport_width"] == "1920")
    # ... and one with a fraction, as an export file can write it, read as the export's widths are (export_width), the
    # events given 390, the whole pixels training reads, and the visit the same, as the features take it (Visit): int()
    # stopped the loader before it returned a visit (CodeRabbit #321), and the events were given 390.5, which no
    # scoring reads (CodeRabbit #321)
    write_psv(os.path.join(tmp, "browser_clock_expected_sample.psv"), EXP_COLS, [
        {"visit_key": k, "s0_ms": T0 + rows[0][0] - 5, "site": "main", "start_unix": (T0 + rows[0][0]) // 1000,
         "device": "Desktop", "os": "Windows", "browser": "Chrome", "viewport_width": "390.5" if k == b else 1920,
         "utm_source": "", "utm_campaign": "", "has_gclid": 0, "has_msclkid": 0, "landing_path": "",
         "seq_tokens_n": 0, "sequence_from_start": "", "t_exit_s": 0} for k, (_, rows) in MADE_UP.items()])
    loaded = {v["visit_key"]: v for v in load_v2_visits(write(raw, True))}
    statics = {k: x[2] for k, x in rebuilt(tmp).items()}
    no_viewport["390.5"] = (loaded[b]["expected"]["viewport_width"] == "390.5"
                            and {e["props"]["$viewport_width"] for e in loaded[b]["events"]} == {390.0}
                            and statics[b].viewport_width == 390 and statics[a].viewport_width == 1920)
    # a "|" in a value splits it, and the row would be read with its later values in the wrong columns: it is refused,
    # in any of the files; the same rows without it load (CodeRabbit #321)
    piped = [dict(r) for r in raw]
    piped[0]["fls"] = "price|seen"
    pipe_refused = loads(write(piped, True))
    pipe_url_refused = loads(write(raw, True, entry_urls=dict(urls, **{a: urls[a] + "?q=a|b"})))
    pipe_loaded = loads(write(raw, True))
    # A second row of one visit in a file of one row per visit is refused, in any of the four: a dict would keep the
    # last, and the comparison read one row of two. A visit's many rows in the raw sample load (CodeRabbit #321).
    twice = {}
    for name in ("raw_events_clock_sample.psv", "entry_urls_sample.psv", "browser_clock_expected_sample.psv",
                 "visit_starts_sample.psv"):
        path = os.path.join(tmp, name)
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        head, first_row = text.split("\n")[:2]
        with open(path, "w", encoding="utf-8") as fh:   # the first visit's row, then every row again
            fh.write(head + "\n" + first_row + "\n" + text.split("\n", 1)[1])
        twice[name] = loads(tmp)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
    twice_ok = all(f"{name}: visit " in x and "has two rows" in x for name, x in twice.items()) and loads(tmp) == "loaded"
    # With the first-event fields in the raw sample (parity_data.FIRST_FIELDS), each event has its own and the visit's
    # are its start event's, not the export's: a width of 390 there against 1920 in the export shows. Without them, the
    # export's are copied, and the visit says so (CodeRabbit #321).
    write_psv(os.path.join(tmp, "raw_events_sample.psv"), RAW_COLS + ["host", "dev", "os", "br", "vw"],
              [dict(r, dev="Mobile", os="iOS", br="Safari", vw="390") for r in raw])
    own_first = {v["visit_key"]: v for v in load_v2_visits(tmp)}
    own_static = rebuilt(tmp)[a][2]
    first_ok = (not own_first[a]["copied"] and (own_static.viewport_width, own_static.device, own_static.os,
                                                 own_static.browser) == (390, "Mobile", "iOS", "Safari")
                and own_first[a]["expected"]["viewport_width"] == "1920"
                and all(v["copied"] for v in load_v2_visits(write(raw, True))))
    # ... all four or none: a sample with three of them, the width left out, is refused, as its raw device, OS and
    # browser would be set aside for the export's and the comparison skip all four (CodeRabbit #321)
    partial = loads(write([dict(r, dev="Mobile", os="iOS", br="Safari") for r in raw], True, extra=("dev", "os", "br")))
    first_ok = (first_ok and "it has dev, os, br of the first-event fields" in partial
                and loads(write([dict(r, dev="Mobile", os="iOS", br="Safari", vw="390") for r in raw], True,
                                extra=("dev", "os", "br", "vw"))) == "loaded")

    # ... and the comparison reads them: with the export's device, OS and browser in the raw sample, visit a's width 390
    # against the export's 1920 makes a's first-event fields differ, the width alone, while b's agree; with 390 in the
    # export too, both agree. A comparison that set the four aside for every visit would count both alike either way
    # (CodeRabbit #321).
    raw, clock = fresh()

    def width_verdict(export_a_width, raw_a_width="390"):
        rows = [dict(r, dev="Desktop", os="Windows", br="Chrome", vw=raw_a_width if r["k"] == a else "1920")
                for r in raw]
        own = {k: shown(x[2]) for k, x in rebuilt(write(rows, True, extra=("dev", "os", "br", "vw"))).items()}
        # the export's fields: the replay's own, but a's width
        write_psv(os.path.join(tmp, "browser_clock_expected_sample.psv"), EXP_COLS, [
            dict(own[k], visit_key=k, s0_ms=T0 + rows_[0][0] - 5, viewport_width=export_a_width if k == a else 1920,
                 seq_tokens_n=0, sequence_from_start="", t_exit_s=0) for k, (_, rows_) in MADE_UP.items()])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            counts = compared(load_v2_visits(tmp))
        return counts[2:4], [line for line in out.getvalue().splitlines() if line.startswith("entry fields differ")]

    expected_path = os.path.join(tmp, "browser_clock_expected_sample.psv")
    with open(expected_path, encoding="utf-8") as fh:
        expected_before = fh.read()
    differs, agrees = width_verdict(1920), width_verdict(390)
    # ... and a width with a fraction, as an export can write it and a raw sample can hold it: 390.5 in both is the same
    # width, the replay's whole pixels against the export's 390.5, where the export's text was compared as written and
    # differed; a missing width stays apart from 390 and from 0, and 0 in both agrees (CodeRabbit #321)
    fraction, fraction_missing = width_verdict("390.5", "390.5"), width_verdict("", "390.5")
    zero, zero_missing = width_verdict("0", "0"), width_verdict("", "0")
    with open(expected_path, "w", encoding="utf-8") as fh:   # the export's fields as the checks below had them
        fh.write(expected_before)
    verdict_ok = (differs[0] == (1, 0) and len(differs[1]) == 1 and differs[1][0].startswith(f"entry fields differ {a} ")
                  and "viewport_width" in differs[1][0] and "device" not in differs[1][0]
                  and agrees == ((2, 0), []) and fraction == ((2, 0), []) and zero == ((2, 0), [])
                  and all(x[0] == (1, 0) and len(x[1]) == 1 and x[1][0].startswith(f"entry fields differ {a} ")
                          and "viewport_width" in x[1][0] for x in (fraction_missing, zero_missing)))
    first_ok = first_ok and verdict_ok

    # ... and an event's own width the replay cannot read as a number, "abc", is none, as Visit.static reads it, where
    # the strict parser of the export's column stopped the replay: a later pageview's leaves the start's 390, and the
    # start's own leaves the width missing (CodeRabbit #321, round 47). Control: 390 on both
    def odd_widths(first_vw, later_vw):
        rows = [dict(r, dev="Desktop", os="Windows", br="Chrome", vw="1920") for r in raw]
        for j, i in enumerate(i for i, r in enumerate(rows) if r["k"] == a):
            rows[i]["vw"] = first_vw if j == 0 else later_vw
        try:
            return rebuilt(write(rows, True, extra=("dev", "os", "br", "vw")))[a][2].viewport_width
        except Exception as e:  # noqa: silent — the error is the answer the check reads as a failure
            return repr(e)

    # ... and one past what a float32 holds is none, as the export writes it NULL; the largest float32 is kept
    odd_width_ok = (odd_widths("390", "abc") == 390 and odd_widths("abc", "390") is None
                    and odd_widths("390", "390") == 390 and odd_widths("1" + "0" * 39, "390") is None
                    and odd_widths(repr(FLOAT32_MAX), "390") == FLOAT32_MAX)
    print(f"an event's own width that is no number is none, the start's width kept: {odd_width_ok}")
    first_ok = first_ok and odd_width_ok
    # b's two pageviews in the uuid millisecond the visit starts in, on one host, with first-event fields of their own:
    # different widths leave the visit's unknown (the export took the event with the least uuid, which the rebuilt
    # uuids do not keep), so the sample is refused; the same fields load (CodeRabbit #321)
    def start_fields(second_vw):
        rows = [dict(r, dev="Desktop", os="Windows", br="Chrome", vw="1920") for r in raw]
        rows[first_b + 1]["host"] = rows[first_b]["host"]
        rows[first_b + 1]["vw"] = second_vw
        return loads(write(rows, True, offsets=tie_clock, extra=("dev", "os", "br", "vw")))

    start_fields_ok = ("different first-event fields" in start_fields("390") and start_fields("1920") == "loaded")
    # A row the sample names as no UUIDv7 (uv), tied to a UUIDv7 row on another host, is left out, not a reason to
    # refuse the visit; the same row named a UUIDv7 is refused as before. A UUIDv7 row a day or more from its timestamp
    # is read, as the export reads it, when the sample has the uv column; without it the load stops (CodeRabbit #321)
    raw, clock = fresh()
    twin_uv = lambda uv: [dict(r, uv="7") for r in raw[:first_b + 1]] + [dict(raw[first_b], host="checkout.example.com",
                                                                            uv=uv)] + [dict(r, uv="7") for r in raw[first_b + 1:]]
    far_clock = dict(clock, **{a: clock[a][:-1] + ["90000000"]})
    uv_ok = (loads(write(twin_uv("4"), True, offsets=twin_clock, extra=("uv",))) == "loaded"
             and "different hosts" in loads(write(twin_uv("7"), True, offsets=skew_clock, extra=("uv",)))
             and loads(write([dict(r, uv="7") for r in raw], True, offsets=far_clock, extra=("uv",))) == "loaded"
             and "no uv column" in loads(write(raw, True, offsets=far_clock)))
    # ... and the rows the replay gets: the UUIDv4 twin is none of b's events, and the far UUIDv7 row is a's last, at its
    # uuid time, a day and more from its timestamp (CodeRabbit #321)
    v4 = {v["visit_key"]: v for v in load_v2_visits(write(twin_uv("4"), True, offsets=twin_clock, extra=("uv",)))}
    far = {v["visit_key"]: v for v in load_v2_visits(write([dict(r, uv="7") for r in raw], True, offsets=far_clock,
                                                           extra=("uv",)))}
    uv_ok = (uv_ok and len(v4[b]["events"]) == sum(1 for r in raw if r["k"] == b)
             and all(e["props"]["$host"] != "checkout.example.com" for e in v4[b]["events"])
             and uuid_ms(far[a]["events"][-1]["uuid"]) == int([r for r in raw if r["k"] == a][-1]["ts"]) + 90000000)
    # ... and a UUIDv4 row tied to a UUIDv7 row, its timestamp and event the same, with another clock offset, is
    # refused, in either order: the files keep no uuid order between them, so the UUIDv7 row could take the UUIDv4
    # row's offset, far from its own time, and be left out at the cutoff. With the same offset, as above, either
    # pairing gives the same replay and the visit loads; two UUIDv7 rows alike load with any offsets (CodeRabbit #321)
    as_v7 = lambda rows: [dict(r, uv="7") for r in rows]
    twin_v4 = as_v7(raw[:first_b + 1]) + [dict(raw[first_b], uv="4")] + as_v7(raw[first_b + 1:])
    v4_first = as_v7(raw[:first_b]) + [dict(raw[first_b], uv="4"), dict(raw[first_b], uv="7")] + as_v7(raw[first_b + 1:])
    uv_ok = (uv_ok and "different UUID versions" in loads(write(twin_v4, True, offsets=skew_clock, extra=("uv",)))
             and "different UUID versions" in loads(write(v4_first, True, offsets=skew_clock, extra=("uv",)))
             and loads(write(twin_v4, True, offsets=twin_clock, extra=("uv",))) == "loaded"
             and loads(write(as_v7(twin_v4), True, offsets=skew_clock, extra=("uv",))) == "loaded")
    # ... and rows that are no UUIDv7 take no part in the check of tied rows, whatever their offsets: two UUIDv4 rows of
    # b tied with each other on different hosts, with different offsets and no UUIDv7 row beside them, load; the UUIDv4
    # twin on another host with another offset is refused for the UUID versions, not for the hosts (CodeRabbit #321)
    last_b = max(i for i, r in enumerate(raw) if r["k"] == b)
    v4_pair = [dict(raw[last_b], ts=str(int(raw[last_b]["ts"]) + 1), uv="4", host=h)
               for h in ("buybusinessclass.com", "checkout.example.com")]
    v4_pair_rows = as_v7(raw[:last_b + 1]) + v4_pair + as_v7(raw[last_b + 1:])
    v4_pair_clock = dict(clock, **{b: clock[b] + ["-5", "395"]})
    uv_ok = (uv_ok and loads(write(v4_pair_rows, True, offsets=v4_pair_clock, extra=("uv",))) == "loaded"
             and "different UUID versions" in loads(write(twin_uv("4"), True, offsets=skew_clock, extra=("uv",))))

    # ... and two UUIDv7 rows of b after its start, off the site on two other hosts, alike but for their hosts, with
    # different offsets: neither can start the visit, and swapping their offsets leaves the same codes at the same
    # times, so the sample loads; on 6db7112 their hosts alone refused it (CodeRabbit #321). Controls: the same pair
    # with one of them on the site, which could start the visit, and an off-site pair whose fields differ, are refused
    def off_pair(hosts, **second):
        pair = [dict(raw[last_b], ts=str(int(raw[last_b]["ts"]) + 1), uv="7", host=h, **(second if i else {}))
                for i, h in enumerate(hosts)]
        return loads(write(as_v7(raw[:last_b + 1]) + pair + as_v7(raw[last_b + 1:]), True, offsets=v4_pair_clock,
                           extra=("uv",)))

    TIE_REFUSED = "rows that share a timestamp and an event encode differently"
    uv_ok = (uv_ok and off_pair(("checkout.example.com", "pay.example.net")) == "loaded"
             and TIE_REFUSED in off_pair(("checkout.example.com", "pay.example.net"), fld="phone"))

    # ... and the same pair with one of them on the site, both after b's start whichever offset each takes: the site's
    # row cannot start the visit, and the codes are the same at the same times, so the sample loads; on c3217d6 the
    # hosts alone refused it (CodeRabbit #321, round 43). Control: an offset that puts the site's row before b's start,
    # where it could start the visit, is refused
    def site_pair_before_start():
        pair_ts = int(raw[last_b]["ts"]) + 1
        b_start = int(raw[first_b]["ts"]) + int(clock[b][0])
        pair = [dict(raw[last_b], ts=str(pair_ts), uv="7", host=h)
                for h in ("buybusinessclass.com", "checkout.example.com")]
        return loads(write(as_v7(raw[:last_b + 1]) + pair + as_v7(raw[last_b + 1:]), True,
                           offsets=dict(clock, **{b: clock[b] + [str(b_start - 1000 - pair_ts), "395"]}),
                           extra=("uv",)))

    uv_ok = (uv_ok and off_pair(("buybusinessclass.com", "checkout.example.com")) == "loaded"
             and TIE_REFUSED in site_pair_before_start())

    # ... and an off-site pair whose fields differ, one of its offsets putting a row before b's start and the other at
    # or after the cutoff: neither row gives a code whichever offset each takes, so the sample loads; on cc5db3f the
    # time past the cutoff was taken for one in the visit, and it was refused (CodeRabbit #321, round 42). Control:
    # the second offset in the visit, which the pair above has, is refused
    def off_pair_outside(in_visit):
        pair_ts = int(raw[last_b]["ts"]) + 1
        b_start = int(raw[first_b]["ts"]) + int(clock[b][0])
        late = (b_start + 2000 if in_visit else export_cutoff_ms() + 1000) - pair_ts
        pair = [dict(raw[last_b], ts=str(pair_ts), uv="7", host=h, **({"fld": "phone"} if i else {}))
                for i, h in enumerate(("checkout.example.com", "pay.example.net"))]
        return loads(write(as_v7(raw[:last_b + 1]) + pair + as_v7(raw[last_b + 1:]), True,
                           offsets=dict(clock, **{b: clock[b] + [str(b_start - 1000 - pair_ts), str(late)]}),
                           extra=("uv",)))

    uv_ok = uv_ok and off_pair_outside(False) == "loaded" and TIE_REFUSED in off_pair_outside(True)

    # ... and an off-site pair after b's start whose fields the encoder has no letter for, "passengers" and
    # "constructor": both encode as Fx, and swapping their offsets leaves the same codes at the same times, so the
    # sample loads; on 53719ef their raw fields refused it (CodeRabbit #321, round 44). Control: "passengers" and
    # "email", an Fx and an Fe, are refused
    def fx_pair(first_field, second_field):
        pair = [dict(raw[last_b], ts=str(int(raw[last_b]["ts"]) + 1), uv="7", host=h, fld=f)
                for h, f in (("checkout.example.com", first_field), ("pay.example.net", second_field))]
        return loads(write(as_v7(raw[:last_b + 1]) + pair + as_v7(raw[last_b + 1:]), True, offsets=v4_pair_clock,
                           extra=("uv",)))

    uv_ok = (uv_ok and fx_pair("passengers", "constructor") == "loaded"
             and TIE_REFUSED in fx_pair("passengers", "email"))
    # ... and so an on-site pair that can start b, one of its offsets before b's start: "passengers" and "constructor",
    # their host and first-event fields alike, start b with Fx whichever takes the earlier offset, and give the same
    # codes at the same times, so the sample loads; on 510d736 their raw fields refused it (CodeRabbit #321, round 48).
    # Controls: an Fx and an Fe, another host on the site, and another width are refused, as a swap moves the start's
    # code, host or width
    def start_pair(second_field, second=None, widths=False):
        pair_ts = int(raw[last_b]["ts"]) + 1
        b_start = int(raw[first_b]["ts"]) + int(clock[b][0])
        wide = {"dev": "Mobile", "os": "iOS", "br": "Safari", "vw": "390"} if widths else {}
        on_site = dict(raw[last_b], ts=str(pair_ts), uv="7", host="buybusinessclass.com", **wide)
        pair = [dict(on_site, fld="passengers"), dict(on_site, fld=second_field, **(second or {}))]
        made = write([dict(r, **wide) for r in as_v7(raw[:last_b + 1])] + pair
                     + [dict(r, **wide) for r in as_v7(raw[last_b + 1:])], True,
                     offsets=dict(clock, **{b: clock[b] + [str(b_start - 1000 - pair_ts), "395"]}),
                     extra=("uv",) + tuple(wide))
        result = loads(made)
        if result != "loaded":
            return result
        # loaded: the pair starts b, its earliest event by uuid time
        b_events = {v["visit_key"]: v for v in load_v2_visits(made)}[b]["events"]
        return ("loaded", min(b_events, key=lambda e: uuid_ms(e["uuid"]))["props"].get("field"))

    start_seen = (start_pair("constructor"), start_pair("constructor", widths=True), start_pair("email"),
                  start_pair("constructor", {"host": "www.buybusinessclass.com"}),
                  start_pair("constructor", {"vw": "1920"}, widths=True))
    uv_ok = (uv_ok and start_seen[:2] == (("loaded", "passengers"),) * 2
             and all(TIE_REFUSED in x for x in start_seen[2:]))
    # ... and so a tie of rows of two versions none of which is 7, a UUIDv1 row and a UUIDv4 row of b with different
    # offsets, one before the cutoff: the replay leaves out both whatever offset each takes, and the visit loads with
    # its UUIDv7 rows alone (CodeRabbit #321). The UUIDv7 and UUIDv4 pair above stays refused.
    v1_v4 = [dict(raw[last_b], ts=str(int(raw[last_b]["ts"]) + 1), uv=uv) for uv in ("1", "4")]
    v1_v4_rows = as_v7(raw[:last_b + 1]) + v1_v4 + as_v7(raw[last_b + 1:])
    v1_v4_loaded = loads(write(v1_v4_rows, True, offsets=v4_pair_clock, extra=("uv",)))
    v1_v4_b = ({v["visit_key"]: v for v in load_v2_visits(write(v1_v4_rows, True, offsets=v4_pair_clock,
                                                                 extra=("uv",)))}[b]
               if v1_v4_loaded == "loaded" else None)
    uv_ok = (uv_ok and v1_v4_loaded == "loaded"
             and len(v1_v4_b["events"]) == sum(1 for r in raw if r["k"] == b))
    # Two rows of b that share their timestamp and event, with first-event fields of their own that differ (widths 1920
    # and 390), are refused when they can start the visit, b's first row and its twin: the clock file pairs rows by
    # order, and their offsets swapped would give the start the other's width; with the same fields they load
    # (CodeRabbit #321)
    def first_tie(second_vw, offsets=("-5", "395", "-5", "-5"), at=0, first_host=None):
        """`at`: which row of b gets a twin with the width `second_vw`, 0 its first, 1 a later pageview; `first_host`:
        b's first row's host, when another."""
        rows = [dict(r, dev="Desktop", os="Windows", br="Chrome", vw="1920") for r in raw]
        if first_host is not None:
            rows[first_b]["host"] = first_host
        rows = rows[:first_b + at + 1] + [dict(rows[first_b + at], vw=second_vw)] + rows[first_b + at + 1:]
        return loads(write(rows, True, offsets=dict(clock, **{b: list(offsets)}), extra=("dev", "os", "br", "vw")))

    def two_ties(start_twin_vw):
        """b's first pageview with a twin of the width `start_twin_vw`, and its second pageview with a twin of width 390,
        each pair with the offsets -5 and 395."""
        rows = [dict(r, dev="Desktop", os="Windows", br="Chrome", vw="1920") for r in raw]
        rows = (rows[:first_b + 1] + [dict(rows[first_b], vw=start_twin_vw)] + rows[first_b + 1:first_b + 2]
                + [dict(rows[first_b + 1], vw="390")] + rows[first_b + 2:])
        return loads(write(rows, True, offsets=dict(clock, **{b: ["-5", "395", "-5", "395", "-5"]}),
                           extra=("dev", "os", "br", "vw")))

    def v4_before():
        """b's first pageview with a twin of width 390 (offsets -5 and 395), after a UUIDv4 copy of it a second
        earlier."""
        rows = [dict(r, dev="Desktop", os="Windows", br="Chrome", vw="1920", uv="7") for r in raw]
        early = dict(rows[first_b], ts=str(int(rows[first_b]["ts"]) - 1000), uv="4")
        rows = rows[:first_b] + [early, rows[first_b], dict(rows[first_b], vw="390")] + rows[first_b + 1:]
        return loads(write(rows, True, offsets=dict(clock, **{b: ["-5", "-5", "395", "-5", "-5"]}),
                           extra=("dev", "os", "br", "vw", "uv")))

    # ... and with the same offset for both, swapping them changes nothing: twins after the start load, and the start's
    # own twins are refused by the check of the start's millisecond (CodeRabbit #321). Twins after a start whose time is
    # certain, b's first row, start nothing: swapping their offsets leaves the same codes at the same times, and the
    # sample loads, with the start's own width (CodeRabbit #321)
    def later_width():
        rows = [dict(r, dev="Desktop", os="Windows", br="Chrome", vw="1920") for r in raw]
        rows = rows[:first_b + 2] + [dict(rows[first_b + 1], vw="390")] + rows[first_b + 2:]
        return {v["visit_key"]: v for v in load_v2_visits(write(
            rows, True, offsets=dict(clock, **{b: ["-5", "-5", "395", "-5"]}), extra=("dev", "os", "br", "vw")))}[b]

    first_tie_ok = ("different first-event fields" in first_tie("390") and first_tie("1920") == "loaded"
                    # ... the widths compared as the replay reads them, in whole pixels: 1920 and 1920.9 start the
                    # visit with 1920 either way, and load; 1920 and 1921.2 still differ (CodeRabbit #321, round 46)
                    and first_tie("1920.9") == "loaded" and "different first-event fields" in first_tie("1921.2")
                    and "share the millisecond the visit starts in" in first_tie("390", ("-5", "-5", "-5", "-5"))
                    and first_tie("390", ("-5", "-5", "-5", "-5"), at=1) == "loaded"
                    and first_tie("390", ("-5", "-5", "395", "-5"), at=1) == "loaded"
                    and later_width()["events"][0]["props"]["$viewport_width"] == 1920
                    # ... but twins one of which can take the certain start's own millisecond (b's second pageview at
                    # b's first's time, its twin later, either of them there once their offsets are swapped) are
                    # refused; and a first row on another host, which can start nothing, makes no start certain: the
                    # twins after it can start the visit, and are refused (CodeRabbit #321)
                    and "where one can start the visit" in first_tie("390", ("-5", "-2005", "395", "-5"), at=1)
                    and "where one can start the visit" in first_tie("390", ("-5", "-5", "395", "-5"), at=1,
                                                                    first_host="checkout.example.com")
                    # ... while twins alike at the start, whichever takes the earlier offset, make it certain: the
                    # twins after it load. Control: twins at the start that differ are refused, the start theirs
                    # (CodeRabbit #321)
                    and two_ties("1920") == "loaded" and "where one can start the visit" in two_ties("390")
                    # ... and a row that is no UUIDv7, which the replay leaves out, starts nothing: differing twins at
                    # the UUIDv7 start after it are refused (CodeRabbit #321)
                    and "where one can start the visit" in v4_before()
                    # ... while twins on another host, which can start nothing, alike but for their widths, give the
                    # visit no start whatever offsets they take, and the same codes at the same times: they load
                    # (CodeRabbit #321, round 38: on 770e43f they were refused). Control: the same twins on the site,
                    # b's first row, are refused (above)
                    and first_tie("390", first_host="checkout.example.com") == "loaded"
                    and first_tie("390", ("-5", "-2005", "395", "-5"), first_host="checkout.example.com") == "loaded")
    # 4,097 alike events of b in one millisecond: the replay gets each a UUIDv7 of its own, in order, the 4,096th and the
    # 4,097th too, which "7{seq:03x}" made no UUID (CodeRabbit #321)
    burst = {v["visit_key"]: v for v in load_v2_visits(write(
        [dict(r, uv="7") for r in raw if r["k"] == a] + [dict(raw[first_b], uv="7") for _ in range(4097)], True,
        offsets={a: clock[a], b: ["-5"] * 4097}, extra=("uv",)))}
    ids = [e["uuid"] for e in burst[b]["events"]]
    replayed = Visit()
    burst_ok = (len(ids) == len(set(ids)) == 4097 and ids == sorted(ids)
                and all(uuid_ms(u) == int(raw[first_b]["ts"]) - 5 for u in ids)
                and all(replayed.add(e["uuid"], e["event"], e["props"], e["chain"]) for e in burst[b]["events"]))
    # Two pageviews of a whose server time is before the export's cutoff, captured, by their uuid time, one millisecond
    # before it and at it: the replay keeps the first and leaves out the second, as the export does (eu), and the raw
    # and clock files keep both (CodeRabbit #321)
    raw, clock = fresh()
    CUT = export_cutoff_ms()
    late = [dict(raw[0], ts=CUT - 10)] * 2
    at_cut = {v["visit_key"]: v for v in load_v2_visits(write(raw[:first_b] + late + raw[first_b:], True,
                                                             offsets=dict(clock, **{a: clock[a] + ["9", "10"]})))}
    late_ms = [uuid_ms(e["uuid"]) for e in at_cut[a]["events"]]
    # the cutoff the loader reads is the export's window end (s) in ms, the moment tests/test_encode_event.py checks
    # the export's uuid cutoff against: no date is written here, so a refresh that moves both passes (CodeRabbit #321)
    with open(EXPORT_SQL, encoding="utf-8") as fh:
        export_sql = fh.read()
    ends = re.findall(r"AND timestamp < toDateTime\('(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)', 'UTC'\)",
                      export_sql[export_sql.index("WITH s AS ("):export_sql.index("\neu AS (")])
    window_end_ms = (int(datetime.strptime(ends[0], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp() * 1000)
                     if len(ends) == 1 else None)
    cut_ok = (CUT == window_end_ms and CUT - 1 in late_ms and CUT not in late_ms
              and len(late_ms) == sum(1 for r in raw if r["k"] == a) + 1 and late_ms == sorted(late_ms))
    # ... read from the query with any white space in its expression, a space after the figure and line breaks inside
    # it too, in its eu part alone: none, two, or one in another part are refused (CodeRabbit #321, round 39: one space
    # after the figure stopped every replay)
    def cut_of(sql):
        """export_cutoff_ms() of this query text, or its error."""
        try:
            return export_cutoff_ms(sql)
        except SampleError as e:
            return str(e)

    def cut_read(sql):
        """Whether export_cutoff_ms() reads the cutoff of `sql`, comments left out, through these changes of it, and
        refuses the others. The changes are made on the cutoff the shared matcher finds (_UUID_CUTOFF_RE), its line
        from its start: a pattern of this test's own wanted a line break right after the figure, and stopped on a
        query with a space there before any of its checks ran (CodeRabbit #321). False for no such cutoff, or two. The
        comments are those the loader leaves out (without_comments), "/* ... */" too: with "--" alone left out, a
        copy of the cutoff in a block comment of eu, which the loader leaves out, was a second cutoff here (CodeRabbit
        #321, round 45)."""
        plain = without_comments(sql)
        found = list(_UUID_CUTOFF_RE.finditer(plain))
        if len(found) != 1:
            return False
        cut_line = plain[plain.rfind("\n", 0, found[0].start()) + 1:found[0].end()]
        want = int(found[0].group(1))
        # the white space put where the tokens are, whatever the line has there: a second space before its "<" left
        # the text this test looked for missing, and the variant unwrapped (CodeRabbit #321, round 42)
        wrapped = re.sub(r"\s*<\s*(?=\d+$)", "\n        <  ", re.sub(r",\s*'-'\s*,\s*''", ",\n          '-' ,  ''",
                                                                 cut_line, count=1), count=1)
        # ... its "AND" followed by any white space: one space more after it is the same cutoff (CodeRabbit #321, round
        # 44: on 53719ef the line had to start "AND reinterpretAsUInt64(" exactly)
        return (re.match(r"AND\s+reinterpretAsUInt64\(", cut_line.lstrip()) is not None
                # ... both rewrites made, whatever breaks the line had already: a count of its lines, two more,
                # failed a line with a break after its "<" (CodeRabbit #321, round 46)
                and wrapped.count("\n        <  ") == 1 and wrapped.count(",\n          '-' ,  ''") == 1
                and cut_of(plain) == want and cut_of(plain.replace(cut_line, cut_line + " ")) == want
                and cut_of(plain.replace(cut_line, wrapped)) == want
                and cut_of(plain.replace(cut_line, "-- " + cut_line + "\n" + cut_line)) == want
                # ... a copy in a block comment, over one line or two, is no cutoff either, nor one in a "--" comment
                # inside it; a quoted "--" is no comment (CodeRabbit #321, round 43: on c3217d6 the copy in a block
                # comment was a second cutoff)
                and cut_of(plain.replace(cut_line, "/* " + cut_line + " */\n" + cut_line)) == want
                and cut_of(plain.replace(cut_line, "/*\n-- " + cut_line + "\n*/\n" + cut_line)) == want
                and cutoff_match(plain.replace(cut_line, "/* " + cut_line + " */\n" + cut_line)) is not None
                and "2 cutoffs" in str(cut_of(plain.replace(cut_line, "/* x */ " + cut_line + "\n" + cut_line)))
                and "2 cutoffs" in str(cut_of(plain.replace(cut_line, "SELECT '--', '/*'\n" + cut_line + "\n"
                                                            + cut_line)))
                and "0 cutoffs" in str(cut_of(plain.replace(cut_line, "")))
                and "2 cutoffs" in str(cut_of(plain.replace(cut_line, cut_line + "\n" + cut_line)))
                and "in s, not eu" in str(cut_of(plain.replace(cut_line, "").replace("WITH s AS (", "WITH s AS (\n"
                                                                                     + cut_line))))

    # ... the query as it is, and with a space after its figure: on 6db7112 the second stopped this test on an
    # AttributeError (CodeRabbit #321). The space is put where the shared matcher finds the figure (cutoff_match), so
    # it is put there whatever follows the figure already, and so is a second (CodeRabbit #321, round 41)
    def after_figure(sql, text):
        """`sql` with `text` right after the figure of its cutoff by uuid time; `sql` as it is with no such cutoff."""
        m = cutoff_match(sql)
        return sql if m is None else sql[:m.end(1)] + text + sql[m.end(1):]

    spaced = after_figure(export_sql, " ")
    spaced_more = after_figure(spaced, "  ")
    # ... and with a second space before its "<", which the matcher reads alike (CodeRabbit #321, round 42). The white
    # space around the "<" the matcher found is replaced, whatever it is: the text before the figure trimmed of "<" and
    # spaces stopped at a line break after the "<", and the query made had two (CodeRabbit #321, round 46). So is a
    # line break after it, and a query that has one already
    m = cutoff_match(export_sql)

    def around_lt(sql, before, after):
        """`sql` with the white space around the "<" of its cutoff by uuid time `before` and `after` it; `sql` as it
        is with no such cutoff."""
        found_here = cutoff_match(sql)
        if found_here is None:
            return sql
        lt = sql.rindex("<", found_here.start(), found_here.start(1))
        return sql[:lt].rstrip() + before + "<" + after + sql[found_here.start(1):]

    before_lt = around_lt(export_sql, "  ", " ")
    broken_lt = around_lt(export_sql, " ", "\n      ")
    broken_spaced = around_lt(broken_lt, "  ", "\n  ")
    # ... and with a space more after its "AND" (CodeRabbit #321, round 44), put where the matcher finds the cutoff, so
    # it is put there whatever the query has after "AND" already, and so is a second (CodeRabbit #321, round 45: one
    # space after "AND" was required, and a query with two failed this check)
    def before_cut(sql):
        found_here = cutoff_match(sql)
        return sql if found_here is None else sql[:found_here.start()] + " " + sql[found_here.start():]

    after_and = before_cut(export_sql)
    after_and_more = before_cut(after_and)
    # ... and a copy of the cutoff in a block comment of eu, which the loader leaves out, is no second cutoff here
    # either (CodeRabbit #321, round 45)
    line_at = export_sql.rfind("\n", 0, m.start()) + 1 if m else 0
    commented = (export_sql[:line_at] + "/* " + export_sql[line_at:m.end()].strip() + " */\n" + export_sql[line_at:]
                 if m else export_sql)
    cut_ok = (cut_ok and cut_read(export_sql) and spaced != export_sql and cut_read(spaced) and spaced_more != spaced
              and cut_read(spaced_more) and before_lt != export_sql and cut_read(before_lt) and not cut_read("")
              and "<\n      1" in broken_lt and cut_read(broken_lt)
              and broken_spaced.count("<") == export_sql.count("<")
              and "  <\n  1" in broken_spaced and cut_read(broken_spaced)
              and after_and != export_sql and cut_read(after_and) and after_and_more != after_and
              and cut_read(after_and_more) and commented != export_sql and cut_read(commented))
    # ... and a cutoff after eu's closing parenthesis, in the outer SELECT with eu the last part, is no cutoff of eu:
    # refused, where eu's opening alone read it as eu's (CodeRabbit #321, round 44). Control: inside eu's parentheses,
    # a quoted ")" before it among them, it is read
    found_cut = cutoff_match(export_sql)
    cut_text = re.sub(r"\s+", " ", export_sql[found_cut.start():found_cut.end()]) if found_cut else ""
    last_eu = ("WITH s AS (SELECT 1 AS sid),\neu AS (\n    SELECT uuid FROM events\n    WHERE event != ')'\n)\n"
               "SELECT uuid FROM eu\nWHERE 1\n    AND {inside}\n")
    in_eu = last_eu.replace("WHERE event != ')'\n)", "WHERE event != ')'\n    AND {inside}\n)").replace(
        "WHERE 1\n    AND {inside}\n", "WHERE 1\n")
    cut_ok = (cut_ok and bool(cut_text)
              and "is in the query after eu, not eu" in str(cut_of(last_eu.format(inside=cut_text)))
              and cut_of(in_eu.format(inside=cut_text)) == int(found_cut.group(1)))
    # Two rows of a that share a timestamp and an event but encode differently (an email and a phone focus): the clock
    # file pairs rows by order, so with an offset that puts one of them before the cutoff either could be the one kept,
    # and the sample is refused; captured both at or after it, neither is in the export, and it loads (CodeRabbit #321)
    pair = [dict(raw[0], ts=CUT - 10, ev="quote_field_focus", fld=f) for f in ("email", "phone")]

    def with_pair(offsets):
        return loads(write(raw[:first_b] + pair + raw[first_b:], True, offsets=dict(clock, **{a: clock[a] + offsets})))

    cut_ok = (cut_ok and with_pair(["10", "11"]) == "loaded" and "encode differently" in with_pair(["9", "10"])
              and "encode differently" in with_pair(["8", "9"]))
    # ... and with the numbers a regenerated sample gives its rows (rn, sql/parity_sample.sql), the clock file's order,
    # the rows pair with their offsets by them, ties too: the same two rows with an offset that puts one before the
    # cutoff load, the email focus kept with its offset and the phone focus, at the cutoff, left out; numbers that are
    # not 1 to n in (timestamp, event) order are refused (CodeRabbit #321)
    def numbered(rows, reorder=None):
        out, n = [], {}
        for r in sorted(rows, key=lambda r: (int(r["ts"]), r["ev"])):   # stable: the file's order within a tie
            n[r["k"]] = n.get(r["k"], 0) + 1
            out.append(dict(r, rn=str(n[r["k"]])))
        return reorder(out) if reorder else out

    def numbered_pair(offsets, reorder=None):
        rows = numbered(raw[:first_b] + pair + raw[first_b:], reorder)
        return write(rows, True, offsets=dict(clock, **{a: clock[a] + offsets}), extra=("rn",))

    def swap_a(rows):   # a's first two rows given each other's number: its numbers then run against the time
        at = [i for i, r in enumerate(rows) if r["k"] == a][:2]
        rows[at[0]]["rn"], rows[at[1]]["rn"] = rows[at[1]]["rn"], rows[at[0]]["rn"]
        return rows

    numbered_loaded = loads(numbered_pair(["9", "10"]))
    numbered_a = ({v["visit_key"]: v for v in load_v2_visits(numbered_pair(["9", "10"]))}[a]
                  if numbered_loaded == "loaded" else {"events": []})
    focus = [e["props"].get("field") for e in numbered_a["events"]
             if e["event"] == "quote_field_focus" and uuid_ms(e["uuid"]) >= CUT - 10]
    cut_ok = (cut_ok and numbered_loaded == "loaded" and focus == ["email"]
              and "rn does not number its rows" in loads(numbered_pair(["9", "10"], swap_a))
              and "rn does not number its rows" in loads(numbered_pair(
                  ["9", "10"], lambda rows: [dict(r, rn="1") if r["k"] == a else r for r in rows]))
              # ... and a number that is no ASCII digit is refused as such: "²" is a digit to str.isdigit(), and int()
              # of it raised ValueError past the SampleError (CodeRabbit #321, round 50)
              and "rn does not number its rows" in loads(numbered_pair(
                  ["9", "10"], lambda rows: [dict(r, rn="\u00b2") if r["k"] == a and r["rn"] == "1" else r
                                             for r in rows])))
    # ... and with each row's offset in the raw file (d, sql/parity_sample.sql), read with the row: the clock file is
    # written from that column (write_clock), and the sample loads; a clock file of another read, one offset of a's not
    # its row's, is refused, as a copy of an event arrived between two reads could make it; a raw file without d writes
    # no clock file (CodeRabbit #321). Each row has an offset of its own, rising with its number, and the raw file holds
    # the rows in reverse: the clock file takes each visit's offsets in their rows' rn order, not the file's, and a raw
    # file whose rn does not number a visit's rows 1 to n writes none (CodeRabbit #321)
    d_raw, d_clock = fresh()
    d_rows = [dict(r, d=str(i - 50)) for i, r in enumerate(numbered(d_raw))]
    by_rn = {}
    for r in d_rows:   # numbered() gives the rows in (timestamp, event) order, each visit's in its rn order
        by_rn.setdefault(r["k"], []).append(r["d"])
    write(d_rows[::-1], True, offsets={k: ["0"] * len(v) for k, v in d_clock.items()}, extra=("rn", "d"))
    write_clock(tmp)   # the clock file written above, all 0, written again from d
    with open(os.path.join(tmp, "raw_events_clock_sample.psv"), encoding="utf-8") as fh:
        clock_written = fh.read()
    d_loaded = loads(tmp)
    other_read = loads(write(d_rows, True, offsets=dict(by_rn, **{a: [str(int(by_rn[a][0]) - 1)] + by_rn[a][1:]}),
                             extra=("rn", "d")))
    try:
        write_clock(write(d_raw, True))
        no_d = "written"
    except SampleError as e:
        no_d = str(e)
    try:
        write_clock(write([dict(r, rn="1") if r["k"] == a else r for r in d_rows], True, extra=("rn", "d")))
        rn_twice = "written"
    except SampleError as e:
        rn_twice = str(e)
    try:
        write_clock(write([dict(r, rn="\u00b2") if r["k"] == a and r["rn"] == "1" else r for r in d_rows], True,
                          extra=("rn", "d")))
        rn_super = "written"
    except SampleError as e:
        rn_super = str(e)
    # ... and the clock file is left as it was where the raw file cannot give it: numbers 1 to n that run against the
    # time (a's first two rows given each other's number), for rows the loader then refused, and a raw file of its
    # header alone without d and rn, which wrote a clock file of no visit (CodeRabbit #321, round 38), and one with d
    # and rn but no row, which wrote one too, beside sample files that hold visits (CodeRabbit #321, round 39).
    # Control: numbered rows write it (above)
    kept_clock = f"k|uuid_minus_timestamp_ms\n{a}|1\n"

    def clock_after(rows=None, header=None):
        """write_clock() on the sample with these numbered raw rows, or with a raw file of the header alone: its error,
        or "written", and the clock file after, kept_clock before."""
        if rows is not None:
            write(rows, True, extra=("rn", "d"))
        if header is not None:
            with open(os.path.join(tmp, "raw_events_sample.psv"), "w", encoding="utf-8") as fh:
                fh.write("|".join(header) + "\n")
        with open(os.path.join(tmp, "raw_events_clock_sample.psv"), "w", encoding="utf-8") as fh:
            fh.write(kept_clock)
        try:
            write_clock(tmp)
            said = "written"
        except SampleError as e:
            said = str(e)
        with open(os.path.join(tmp, "raw_events_clock_sample.psv"), encoding="utf-8") as fh:
            return said, fh.read()

    against_time = clock_after(swap_a([dict(r) for r in d_rows]))
    header_alone = clock_after(header=RAW_COLS + ["host"])
    empty_sample = clock_after(header=RAW_COLS + ["host", "rn", "d"])
    clock_kept_ok = (f"{a}: rn does not number its rows 1 to" in against_time[0]
                     and "in (timestamp, event) order" in against_time[0] and against_time[1] == kept_clock
                     and "no d and rn columns" in header_alone[0] and header_alone[1] == kept_clock
                     and empty_sample == ("raw_events_sample.psv: no row to write the clock file from", kept_clock))
    # ... and the raw file's header and rows are read in one open: a sample refreshed right after the first open, the
    # numbered file put in place by an older one without rn and d (os.replace, a file of its own), is read whole as it
    # was opened, and its clock file written; on d184f62 the header came from one file and the rows from the other,
    # and write_clock() stopped on a KeyError (CodeRabbit #321, round 45). The refresh is stood in for, not made: the
    # first open reads the file as it is, and any open after it the older file. Renamed over the file the first open
    # held, it failed on Windows, whose open() lets no rename replace an open file, and the case failed with it
    # (CodeRabbit #321, round 49)
    import parity_data
    raw_file = os.path.join(tmp, "raw_events_sample.psv")
    write(d_raw, True)
    with open(raw_file, encoding="utf-8") as fh:
        older = fh.read()
    write(d_rows[::-1], True, offsets={k: ["0"] * len(v) for k, v in d_clock.items()}, extra=("rn", "d"))
    swapped = []

    def refreshed_after(path, *args, **kwargs):
        if isinstance(path, str) and os.path.abspath(path) == raw_file:
            swapped.append(path)
            if len(swapped) > 1:   # an open after the first reads the sample refreshed since
                return io.StringIO(older)
        return open(path, *args, **kwargs)

    parity_data.open = refreshed_after
    try:
        write_clock(tmp)
        one_read = "written"
    except Exception as e:   # noqa: silent — the check's failure, said below as the error's name
        one_read = type(e).__name__
    finally:
        del parity_data.open
    with open(os.path.join(tmp, "raw_events_clock_sample.psv"), encoding="utf-8") as fh:
        clock_kept_ok = clock_kept_ok and (one_read, len(swapped), fh.read()) == ("written", 1, clock_written)

    # A file written whole or not at all (write_whole, which make_fixtures.py and write_clock() write with): a flush
    # that fails as the file is closed, the disk full, raises, the file there stays as it was, and no file of the write
    # is left; json.dump() into an open() never closed let the error pass (CodeRabbit #321, round 38). Control: a write
    # that succeeds replaces it
    import parity_data

    class FullOnClose:
        """A file whose close fails as a full disk's does."""
        def __init__(self, fh):
            self.fh = fh

        def write(self, text):
            return self.fh.write(text)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.fh.close()
            raise OSError(errno.ENOSPC, "No space left on device")

    class Made:
        """The part files and the folders of their own write_whole makes (parity_data.tempfile), recorded as they are
        made: where they are on any system, so a check of what is left looks there. A look for names beside the target
        saw none of a write on Windows, made in a folder of its own, and missed that folder left (CodeRabbit #321,
        round 48)."""
        def __init__(self):
            self.parts, self.holders, self.real = [], [], None

        def __enter__(self):
            self.real = (parity_data.tempfile.mkstemp, parity_data.tempfile.mkdtemp)

            def mkstemp(*args, **kw):
                fd, path = self.real[0](*args, **kw)
                self.parts.append(path)
                return fd, path

            def mkdtemp(*args, **kw):
                self.holders.append(self.real[1](*args, **kw))
                return self.holders[-1]

            parity_data.tempfile.mkstemp, parity_data.tempfile.mkdtemp = mkstemp, mkdtemp
            return self

        def __exit__(self, *exc):
            parity_data.tempfile.mkstemp, parity_data.tempfile.mkdtemp = self.real

        def left(self):
            return [p for p in self.parts + self.holders if os.path.exists(p)]

    target = os.path.join(tmp, "whole.json")
    with open(target, "w", encoding="utf-8") as fh:
        fh.write("[1]")
    parity_data.open = lambda path, *args, **kw: FullOnClose(open(path, *args, **kw))
    try:
        with Made() as full_made:
            try:
                parity_data.write_whole(target, "[2, 3]")
                full = "written"
            except OSError as e:
                full = str(e)
    finally:
        del parity_data.open
    with open(target, encoding="utf-8") as fh:
        after_full = fh.read()
    parity_data.write_whole(target, "[4]")
    with open(target, encoding="utf-8") as fh:
        whole_ok = ("No space left" in full and after_full == "[1]" and len(full_made.parts) == 1
                    and full_made.left() == [] and fh.read() == "[4]")
    # ... and its file its owner's alone (0600) under any umask, the file there before of whatever mode, a new one too,
    # and a part file left there before by this process's id; a fixture of 0600 came back 0644 under a umask of 022,
    # its visit keys readable by others (CodeRabbit #321, round 42)
    if os.name == "posix":
        os.chmod(target, 0o600)
        fresh_target = os.path.join(tmp, "fresh.json")
        with open(f"{fresh_target}.{os.getpid()}.part", "w", encoding="utf-8") as fh:
            fh.write("stale")
        os.chmod(f"{fresh_target}.{os.getpid()}.part", 0o644)
        process_umask = os.umask(0o022)
        try:
            parity_data.write_whole(target, "[5]")
            parity_data.write_whole(fresh_target, "[6]")
        finally:
            os.umask(process_umask)
        with open(fresh_target, encoding="utf-8") as fh:
            whole_ok = (whole_ok and stat.S_IMODE(os.stat(target).st_mode) == 0o600
                        and stat.S_IMODE(os.stat(fresh_target).st_mode) == 0o600 and fh.read() == "[6]")
    # ... and two writes of one path in one process, the second made while the first writes, each whole: the first,
    # which renames last, is the one there, and no file of either is left. They shared one file named by the process's
    # id, and the first published what the second left of it, or failed (CodeRabbit #321, round 43)
    nested_target = os.path.join(tmp, "nested.json")
    nested_parts, nested_made = [], Made()

    class WritesAnother:
        """The first write's file: as it is written, a second write of the same path runs to its end."""
        def __init__(self, fh):
            self.fh = fh

        def write(self, text):
            if not nested_parts:
                nested_parts.append([p for p in nested_made.parts if os.path.exists(p)])   # the first write's own
                del parity_data.open
                try:
                    parity_data.write_whole(nested_target, "[8]")
                finally:
                    parity_data.open = lambda path, *args, **kw: WritesAnother(open(path, *args, **kw))
            return self.fh.write(text)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.fh.close()

    parity_data.open = lambda path, *args, **kw: WritesAnother(open(path, *args, **kw))
    try:
        with nested_made:
            try:
                parity_data.write_whole(nested_target, "[7]")
                nested = "written"
            except OSError as e:
                nested = str(e)
    finally:
        if hasattr(parity_data, "open"):
            del parity_data.open
    # the two writes' files two, each its own, the first's there as the second wrote, and none of either left
    with open(nested_target, encoding="utf-8") as fh:
        whole_ok = (whole_ok and nested == "written" and fh.read() == "[7]" and len(nested_parts) == 1
                    and nested_parts[0] == nested_made.parts[:1] and len(set(nested_made.parts)) == 2
                    and nested_made.left() == [])
    # ... and where files take their folder's access list (Windows, played here by the flag and run_output's check of
    # the Python), the file is made in a folder of its own, its owner's alone, then renamed into place, that folder
    # removed; a Python whose os.mkdir() makes no such folder writes nothing, the file there as it was (CodeRabbit #321,
    # round 47). Controls: written through the folder, it holds the text, the target's folder nothing else
    import run_output
    held_dir = tempfile.mkdtemp(dir=tmp)
    held_target = os.path.join(held_dir, "held.json")
    with open(held_target, "w", encoding="utf-8") as fh:
        fh.write("[0]")
    made_in, real_mkstemp = [], parity_data.tempfile.mkstemp

    def mkstemp_seen(*args, **kw):
        made_in.append((kw.get("dir"), stat.S_IMODE(os.stat(kw.get("dir")).st_mode)))
        return real_mkstemp(*args, **kw)

    real_holder, real_private = parity_data._PRIVATE_HOLDER, run_output._private_mkdir
    parity_data._PRIVATE_HOLDER = True
    parity_data.tempfile.mkstemp = mkstemp_seen
    try:
        parity_data.write_whole(held_target, "[1]")
        with open(held_target, encoding="utf-8") as fh:
            through = fh.read() == "[1]"
        run_output._private_mkdir = lambda version=None: False
        try:
            parity_data.write_whole(held_target, "[2]")
            refused = None
        except OSError as e:
            refused = str(e)
    finally:
        parity_data._PRIVATE_HOLDER, run_output._private_mkdir = real_holder, real_private
        parity_data.tempfile.mkstemp = real_mkstemp
    with open(held_target, encoding="utf-8") as fh:
        whole_ok = (whole_ok and through and fh.read() == "[1]" and os.listdir(held_dir) == ["held.json"]
                    and len(made_in) == 1 and made_in[0][0] != held_dir
                    and os.path.dirname(made_in[0][0]) == held_dir
                    # its mode on POSIX alone: Windows gives a folder's st_mode from its attributes, not its access
                    # list, so a private folder there reads as 0o777 (CodeRabbit #321, round 48)
                    and (os.name != "posix" or made_in[0][1] == 0o700)
                    and refused is not None and "makes no folder its owner's alone" in refused)
    # ... and that folder, not removed once the file is renamed into place, raises HolderLeft, the file written, which
    # the clock command says as written; raised as any other error, it read as a file not written, its new content
    # there all the same (CodeRabbit #321, round 48). Control: a write that fails before the rename, its folder not
    # removed either, raises no HolderLeft, the file there as it was, and the error raised is the write's own, the full
    # disk, its errno too, the folder's said with it: the folder's EBUSY alone hid the cause (CodeRabbit #321, round 49)
    real_rmdir = os.rmdir

    def rmdir_fails(path, *args, **kw):
        """A folder of a write's own that cannot be removed, EBUSY; any other removed."""
        if os.fspath(path).endswith(".private"):
            raise OSError(errno.EBUSY, "Device or resource busy", path)
        return real_rmdir(path, *args, **kw)

    parity_data._PRIVATE_HOLDER, os.rmdir = True, rmdir_fails
    try:
        with Made() as held_made:
            try:
                parity_data.write_whole(held_target, "[3]")
                held_left = None
            except parity_data.HolderLeft as e:
                held_left = str(e)
            with open(held_target, encoding="utf-8") as fh:
                after_left = fh.read()
            parity_data.open = lambda path, *args, **kw: FullOnClose(open(path, *args, **kw))
            try:
                parity_data.write_whole(held_target, "[4]")
                held_failed = None
            except OSError as e:
                held_failed = (isinstance(e, parity_data.HolderLeft), e.errno, "No space left" in str(e),
                               "could not be removed either" in str(e) and "busy" in str(e))
            finally:
                del parity_data.open
    finally:
        parity_data._PRIVATE_HOLDER, os.rmdir = real_holder, real_rmdir
    for folder in held_made.holders:   # the two folders left, empty, removed here
        if os.path.isdir(folder):
            os.rmdir(folder)
    with open(held_target, encoding="utf-8") as fh:
        with open(parity_data.__file__, encoding="utf-8") as src:
            command = src.read().split('if __name__ == "__main__":')[1]
        whole_ok = (whole_ok and held_left is not None and "is written, but the folder it was made in" in held_left
                    and after_left == "[3]" and held_failed == (False, errno.ENOSPC, True, True) and fh.read() == "[3]"
                    and len(held_made.holders) == 2 and os.listdir(held_dir) == ["held.json"]
                    and command.index("except HolderLeft as e:") < command.index("except (SampleError, OSError) as e:")
                    and "the clock file is written, but" in command)
    # ... and a part file whose removal fails too, after the write failed: the write's own error goes on, its errno too,
    # the part file named with it; the removal's EACCES took its place, the full disk unsaid (CodeRabbit #321, round
    # 50). Control: a part file removed raises the write's error alone
    part_dir = tempfile.mkdtemp(dir=tmp)
    part_target = os.path.join(part_dir, "part.json")
    real_remove = os.remove

    def remove_fails(path, *args, **kw):
        """A part file that cannot be removed, EACCES; anything else removed."""
        if os.fspath(path).endswith(".part"):
            raise OSError(errno.EACCES, "Permission denied", path)
        return real_remove(path, *args, **kw)

    def part_failed(removal):
        """(errno, whether the part file and its removal's error are named) of a write whose close fails, the disk
        full, the part file then removed by `removal`."""
        parity_data.open = lambda path, *args, **kw: FullOnClose(open(path, *args, **kw))
        parity_data._PRIVATE_HOLDER, os.remove = False, removal
        try:
            parity_data.write_whole(part_target, "[5]")
            return None
        except OSError as e:
            return e.errno, "its part file" in str(e) and "Permission denied" in str(e)
        finally:
            del parity_data.open
            parity_data._PRIVATE_HOLDER, os.remove = real_holder, real_remove

    part_kept = part_failed(remove_fails)
    for name in os.listdir(part_dir):   # the part file left by the failed removal, removed here
        real_remove(os.path.join(part_dir, name))
    part_gone = part_failed(real_remove)
    whole_ok = (whole_ok and part_kept == (errno.ENOSPC, True) and part_gone == (errno.ENOSPC, False)
                and os.listdir(part_dir) == [])
    # ... and a part file that an entry of macOS's access lists lets another user into is refused before a byte is
    # written, the file there as it was and no part file left: chmod()'s 0600 left the entry the folder passed on, and
    # the fixture was published readable by that user (CodeRabbit #321, round 52). So is one whose list cannot be read.
    # Control: no such entry, the file written
    import run_output   # gen3/ is on the path (above)
    real_allows = run_output._allows_others

    def listed_write(allows):
        """(what write_whole said, the file there after it, the sizes of the part file as its list was looked at, what
        is left of the write) with run_output._allows_others answering as `allows` does."""
        sizes = []

        def looked(path):
            sizes.append(os.path.getsize(path))
            return allows(path)

        with open(target, "w", encoding="utf-8") as fh:
            fh.write("[1]")
        run_output._allows_others = looked
        try:
            with Made() as made:
                try:
                    parity_data.write_whole(target, "[9]")
                    said = "written"
                except OSError as e:
                    said = (e.errno, "access-list entries" in str(e) and "nothing was written" in str(e))
        finally:
            run_output._allows_others = real_allows
        with open(target, encoding="utf-8") as fh:
            return said, fh.read(), sizes, made.left()

    def unreadable(path):
        raise OSError(errno.ENOTSUP, "Operation not supported", path)

    listed = {"allows": listed_write(lambda path: True), "unread": listed_write(unreadable),
              "none": listed_write(lambda path: False)}
    whole_ok = (whole_ok and listed["allows"] == ((errno.EPERM, True), "[1]", [0], [])
                and listed["unread"][0][0] == errno.ENOTSUP and listed["unread"][1:] == ("[1]", [0], [])
                and listed["none"] == ("written", "[9]", [0], []))
    # ... and write_clock() writes its file so: the disk full as the file is closed, it raises, the clock file there
    # stays as it was, and no part file is left; written in place, the file held what reached the disk before the error
    # (CodeRabbit #321, round 38). Only the writes fail: its reads of the raw file are the disk's own. Control: the same
    # sample with a disk that works is written
    real_open = open
    parity_data.open = lambda path, mode="r", *args, **kw: (FullOnClose(real_open(path, mode, *args, **kw))
                                                            if "w" in mode else real_open(path, mode, *args, **kw))
    try:
        with Made() as clock_made:
            try:
                full_clock = clock_after([dict(r) for r in d_rows])[0]
            except OSError as e:
                full_clock = str(e)
    finally:
        del parity_data.open
    with open(os.path.join(tmp, "raw_events_clock_sample.psv"), encoding="utf-8") as fh:
        clock_left = fh.read()
    whole_ok = (whole_ok and "No space left" in full_clock and clock_left == kept_clock
                and len(clock_made.parts) == 1 and clock_made.left() == []
                and clock_after([dict(r) for r in d_rows])[0] == "written")
    # The visit's length read from every event, one with no code too (exit_of), apart from the coded events alone:
    # made-up visit b ending on a $web_vitals, which has no code, 5 s after its last coded event, gives the two 5 s
    # apart, and exit_of the later. The command needed the sample given to hold such a visit (coded_only > 0), and
    # failed on one whose visits all end on a coded event, everything else the export's; that count is now said
    # alone (CodeRabbit #321, round 48). Control: without that event the two are the same
    def b_lengths(extra_rows):
        rows = raw[:last_b + 1] + extra_rows + raw[last_b + 1:]
        b_events = {v["visit_key"]: v for v in load_v2_visits(write(
            rows, True, offsets=dict(clock, **{b: clock[b] + ["-5"] * len(extra_rows)})))}[b]["events"]
        visit = Visit()
        for e in b_events:
            visit.add(e["uuid"], e["event"], e["props"], e["chain"])
        coded = [e for e in b_events if encode_event(e["event"], e["props"], e["chain"])]
        return exit_of(b_events, visit.start_ms()), exit_of(coded, visit.start_ms())

    vitals = dict(raw[last_b], ts=str(int(raw[last_b]["ts"]) + 5000), ev="$web_vitals", fld="")
    with_vitals, without_vitals = b_lengths([vitals]), b_lengths([])
    exit_kept_ok = (None not in with_vitals and round(with_vitals[0] - with_vitals[1], 1) == 5.0
                    and without_vitals[0] == without_vitals[1] == with_vitals[1])
    d_ok = (d_loaded == "loaded" and other_read != "loaded" and "is not the d column" in other_read
            and "no d and rn columns" in no_d and f"{a}: rn does not number its rows 1 to" in rn_twice
            and f"{a}: rn does not number its rows 1 to" in rn_super
            and sorted(by_rn) == sorted(MADE_UP) and len(set(by_rn[a])) == len(by_rn[a]) > 1
            and clock_written == "k|uuid_minus_timestamp_ms\n" + "".join(
                f"{k}|{' '.join(by_rn[k])}\n" for k in sorted(by_rn)))
    # A header that names a column twice is refused: the row would keep the second value; one that names each once
    # loads (CodeRabbit #321)
    with open(os.path.join(tmp, "entry_urls_sample.psv"), "w", encoding="utf-8") as fh:
        fh.write("k|first_url|first_url\n" + "".join(f"{k}|https://x.example/|{u}\n" for k, u in urls.items()))
    header_twice = loads(tmp)
    header_ok = "its header names first_url twice" in header_twice and loads(write(raw, True)) == "loaded"
    # A value of a link that looks like personal data (an email address, a phone number), in a visit's entry URL or in
    # the export's entry fields, is refused, by the field's name alone; an ordinary campaign and a replaced click id load
    # (sql/parity_sample.sql) (CodeRabbit #321)
    raw, clock = fresh()
    site = "https://www.buybusinessclass.com"
    personal = [(f, loads(write(raw, True, entry_urls=dict(urls, **{a: site + u}))))
                for f, u in (("utm_campaign", "/lp/europe?utm_source=google&utm_campaign=traveler%40example.org"),
                             ("utm_source", "/?utm_source=%28202%29%20555-0123"),
                             ("landing_path", "/lp/jane.doe%40mail.com"),
                             # ... and the URL itself, whole and part by part: an address in a fragment with no '=',
                             # and in a second utm_campaign or utm_source, which extract_url_parameter does not read
                             # (CodeRabbit #321)
                             ("first_url", "/lp/europe?utm_source=google#jane.doe%40mail.com"),
                             ("first_url", "/lp/europe?utm_campaign=spring-sale&utm_campaign=traveler%40example.org"),
                             ("first_url", "/lp/europe?utm_source=google&utm_source=%28202%29%20555-0123"),
                             ("first_url", "/lp/europe?utm_source=google#ops+%40example.org"))]
    ordinary = [loads(write(raw, True, entry_urls=dict(urls, **{a: site + u})))
                for u in ("/lp/europe?utm_source=google&utm_campaign=spring-sale&gclid=redacted",
                          "/lp/europe?utm_source=google#top", "/lp/europe?utm_source=google#section-2",
                          "/lp/europe?utm_campaign=spring-sale&utm_campaign=120253513391830723#faq")]
    expected_path = os.path.join(tmp, "browser_clock_expected_sample.psv")
    with open(expected_path, encoding="utf-8") as fh:
        expected_text = fh.read()
    lines = expected_text.split("\n")
    head = lines[0].split("|")
    row = lines[1].split("|")
    row[head.index("utm_campaign")] = "ops%40example.org"
    with open(expected_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join([lines[0], "|".join(row)] + lines[2:]))
    personal_expected = loads(tmp)

    def with_medium(value):
        """The sample with a utm_medium column in its expected file, `value` in a's row and "cpc" in the others."""
        with open(expected_path, "w", encoding="utf-8") as fh:
            fh.write("\n".join([lines[0] + "|utm_medium"]
                               + [x + "|" + (value if x.split("|")[0] == a else "cpc") for x in lines[1:] if x]) + "\n")
        return loads(tmp)

    # ... and a utm_ field of the export beside those the sample reads, utm_medium, as the expected row goes whole into
    # the fixtures (CodeRabbit #321, round 39: on 79e910e an address there passed); an ordinary one loads
    medium = [with_medium(v) for v in ("jane.doe%40mail.com", "%28202%29%20555-0123", "email")]
    # ... and the original entry URL the recipe reads with the expected file (url0), kept in it by mistake, is refused,
    # its value unsaid: it went whole into the fixtures, which copy the expected row (CodeRabbit #321, round 50)
    with open(expected_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join([lines[0] + "|url0"] + [x + "|https://www.example.org/lp/europe?trip=jfk-cdg"
                                                     for x in lines[1:] if x]) + "\n")
    with_url0 = loads(tmp)
    # ... and so is any column the recipe does not save, the URL kept as first_url among them, its value unsaid: the
    # check for url0 alone let it through, into the fixtures whole (CodeRabbit #321, round 52). Control: utm_medium,
    # screened by name above, loads
    with open(expected_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join([lines[0] + "|first_url"] + [x + "|https://www.example.org/lp/europe?trip=jfk-cdg"
                                                          for x in lines[1:] if x]) + "\n")
    with_first_url = loads(tmp)
    with open(expected_path, "w", encoding="utf-8") as fh:
        fh.write(expected_text)
    personal_ok = (all(f"its {f} looks like personal data" in x and "@" not in x and "%40" not in x and "555" not in x
                       and "example" not in x and "jane" not in x for f, x in personal)
                   and "its utm_campaign looks like personal data" in personal_expected
                   and all("its utm_medium looks like personal data" in x and "@" not in x and "%40" not in x
                           and "555" not in x for x in medium[:2]) and medium[2] == "loaded"
                   and "it holds url0" in with_url0 and "jfk" not in with_url0
                   # ... told where the recipe saves it, not only that it is not saved (CodeRabbit #321, round 52)
                   and "saves apart as entry_urls_sample.psv" in with_url0
                   and "it holds first_url, which the recipe does not save" in with_first_url
                   and "jfk" not in with_first_url
                   and ordinary == ["loaded"] * 4 and loads(tmp) == "loaded")
    # ... and a URL with a click id whose value is not replaced, or a parameter the features do not read, is refused
    # by the loader itself, as make_fixtures.py copies the URL whole into a fixture: its names said, not its values
    # (parity_data.params_seen); an empty click id and "redacted" load (CodeRabbit #321)
    raw, clock = fresh()
    unreplaced = [loads(write(raw, True, entry_urls=dict(urls, **{a: site + u})))
                  for u in ("/lp/europe?utm_source=google&gclid=sample-id", "/lp/europe?utm_source=google#msclkid=m1",
                            "/lp/europe?utm_source=google&from=NYC&to=LHR")]
    replaced = [loads(write(raw, True, entry_urls=dict(urls, **{a: site + u})))
                for u in ("/lp/europe?utm_source=google&gclid=", "/lp/europe?utm_source=google&msclkid=redacted")]
    personal_ok = (personal_ok and "1 click id(s) not replaced" in unreplaced[0] and "sample-id" not in unreplaced[0]
                   and "1 click id(s) not replaced" in unreplaced[1] and "m1" not in unreplaced[1]
                   and "parameters the features do not read (from, to)" in unreplaced[2]
                   and "NYC" not in unreplaced[2] and "LHR" not in unreplaced[2] and replaced == ["loaded"] * 2)
    # A proactive_shown with an empty trigger and one with none, on the site 0.2 s after a's second event: with the trp
    # column the first is "P" and the second no code, as the export encodes them; without the column both read as none,
    # as in the files of 4-7 Dec, none of whose proactive_shown rows has an empty trigger (parity_data.trigger_of)
    # (CodeRabbit #321)
    def shown(present):
        rows = [dict(r) if present is None else dict(r, trp="0") for r in raw]
        at = next(i for i, r in enumerate(rows) if r["k"] == a) + 2
        added = dict(rows[at - 1], ts=rows[at - 1]["ts"] + 200, ev="proactive_shown", fld="", tr="")
        if present is not None:
            added["trp"] = present
        rows.insert(at, added)
        toks = rebuilt(write(rows, True, offsets=dict(clock, **{a: clock[a] + ["-5"]}),
                             extra=() if present is None else ("trp",)))[a][1]
        return [c for c, _ in toks]
    trigger_ok = "P" in shown("1") and "P" not in shown("0") and "P" not in shown(None)
    # ... and a trp that is neither 0 nor 1 is refused, by both readers: read as "0", a "2" gave no code, and the replay
    # could match an empty export (CodeRabbit #321, round 39)
    try:
        shown("2")
        odd_flag = "loaded"
    except SampleError as e:
        odd_flag = str(e)
    try:
        trigger_of({"k": "x", "tr": "", "trp": "2"})
        odd_read = "read"
    except SampleError as e:
        odd_read = str(e)
    trigger_ok = (trigger_ok and f"{a}: a raw row's trp is '2', not 0 or 1" in odd_flag
                  and "x: a raw row's trp is '2', not 0 or 1" in odd_read
                  and trigger_of({"k": "x", "tr": "", "trp": "1"}) == "" and trigger_of({"tr": "", "trp": "0"}) is None
                  and trigger_of({"tr": ""}) is None)
pipe_ok = ("raw_events_sample.psv line 2: 12 fields, its header names 11" in pipe_refused
           and "entry_urls_sample.psv line" in pipe_url_refused and pipe_loaded == "loaded")
print(f"a row with a '|' in a value is refused, the same rows without it load: {pipe_ok}")
print(f"a second row of one visit refused in each file of one row per visit: {twice_ok}; first-event fields read from "
      f"the events when the raw sample has them, marked copied when it does not: {first_ok}; different ones in the "
      f"millisecond a visit starts in refused: {start_fields_ok}; rows by their uv: {uv_ok}; tied rows with different "
      f"first-event fields refused: {first_tie_ok}; 4,097 events in one millisecond replayed: {burst_ok}; a header that "
      f"names a column twice refused: {header_ok}; a value that looks like personal data refused: {personal_ok}; an "
      f"empty trigger told from none by the trp column: {trigger_ok}; an event captured at the export's cutoff left "
      f"out, one a millisecond before it kept, tied rows past it loaded: {cut_ok}; a start that differs shown with "
      f"both starts: {start_shown_ok}; a clock file written from the raw read's d column, one of another read "
      f"refused: {d_ok}; the clock file left as it was for numbers against the time or a header without d and rn: "
      f"{clock_kept_ok}, its header and rows read in one open; a file written whole or not at all: {whole_ok}")
host_ok = (all(no_viewport.values()) and same_hosts and sorted(legacy) == [a, b] and legacy[a][0] is not None
           and moved[a][0] != legacy[a][0] and moved[a][1] != legacy[a][1] and moved[b] == legacy[b]
           and "different hosts" in twin_refused and twin_loaded == "loaded" and twin_same_offset == "loaded"
           and "no entry URL and no host column" in no_url
           and no_url_column[b][:2] == moved[b][:2] and no_url_column[a] == legacy[a]
           and "different businessclass hosts" in start_tie["tickets.buybusinessclass.com"]
           and start_tie[raw[first_b]["host"]] == "loaded" and start_tie["checkout.example.com"] == "loaded"
           and "different businessclass hosts" in score_tie["tickets.buybusinessclass.com"]
           and score_tie[raw[first_b]["host"]] == "loaded" and early_pair_ok)
print(f"made-up raw sample with a host per event: the same hosts load the same visits, an event on another host does "
      f"not start its visit, a row tied to another is refused on a different host and loaded on the same, a visit "
      f"with an empty entry URL is refused without the host column and loaded with it, two businessclass hosts in "
      f"the millisecond a visit starts in are refused, also after a gen3_* row, and a first event without a viewport, "
      f"or with a fraction of a pixel, loads, as do two codes in one millisecond before the start "
      f"({early_pair_ok}): {host_ok}")

# Visit itself: a start event without a viewport width and a next event with 390 leave the width missing (None), as the
# export reads it from the first event alone; the loader copies one width into every event, so this is checked here
# (CodeRabbit #321). Control: a start event with 390 gives 390.
PAGE = {"$host": "www.buybusinessclass.com", "$current_url": "https://www.buybusinessclass.com/"}


def start_width(first, second):
    x = Visit()
    x.add("019bfb4c-0000-7000-8000-000000000001", "$pageview", dict(PAGE, **first), "")
    x.add("019bfb4c-0400-7000-8000-000000000002", "$pageview", dict(PAGE, **second), "")
    return x.static().viewport_width


width_ok = (start_width({}, {"$viewport_width": 390}) is None
            and start_width({"$viewport_width": ""}, {"$viewport_width": 390}) is None
            and start_width({"$viewport_width": None}, {"$viewport_width": 390}) is None
            and start_width({"$viewport_width": 390}, {"$viewport_width": 1920}) == 390)
print(f"a start event without a viewport width leaves it missing whatever the next event has: {width_ok}")
# The sample's entry URLs carry only the parameters the entry fields read, utm_source and utm_campaign, and gclid and
# msclkid with their values replaced (only their presence is a feature): the search form's parameters hold the
# visitor's itinerary (CodeRabbit #321). Names only are printed. The check is the loader's (parity_data.params_seen),
# which also refuses such a URL before it returns a visit (CodeRabbit #321).

# each row's first_url, read by its column's name (read_psv), so a key after the URL is never read as part of it
# (CodeRabbit #321)
odd_params, clicks_shown = params_seen(
    [r["first_url"] for r in read_psv(os.path.join(sys.argv[1], "entry_urls_sample.psv"))])
# ... also with the columns the other way round: the URL's last parameter is a click id, replaced, with the key after it
# on its line, which read as the URL's would not be "redacted" (CodeRabbit #321)
with tempfile.TemporaryDirectory() as tmp:
    reordered = os.path.join(tmp, "entry_urls_sample.psv")
    with open(reordered, "w", encoding="utf-8") as fh:
        fh.write("first_url|k\nhttps://a.com/p?utm_source=x&gclid=redacted|a0000000000a\n")
    columns_ok = (params_seen([r["first_url"] for r in read_psv(reordered)]) == ([], 0)
                  and params_seen(["https://a.com/p?utm_source=x&gclid=redacted|a0000000000a"]) == ([], 1))
# ... and the check sees a click id or a parameter in a fragment, with or without a query, while an ordinary fragment
# and a replaced click id pass (CodeRabbit #321)
caught = [params_seen([u]) for u in ("https://a.com/p#gclid=sample-id", "https://a.com/p?utm_source=x#gclid=sample-id",
                                     "https://a.com/p?gclid=redacted#msclkid=m1", "https://a.com/p#name=traveler",
                                     "https://a.com/p?gclid=&msclkid=m1", "https://a.com/p?msclkid=#gclid=g1")]
passing = [params_seen([u]) for u in ("https://a.com/p?gclid=redacted#section", "https://a.com/p#top",
                                      "https://a.com/p?utm_source=x&gclid=redacted", "https://a.com/p",
                                      # an empty click id, as the sample keeps one (CodeRabbit #321)
                                      "https://a.com/p?gclid=&utm_source=x", "https://a.com/p?msclkid=",
                                      "https://a.com/p?utm_source=x#gclid=", "https://a.com/p?gclid=&msclkid=redacted")]
fragment_ok = (caught == [([], 1), ([], 1), ([], 1), (["name"], 0), ([], 1), ([], 1)]
               and all(p == ([], 0) for p in passing))
params_ok = not odd_params and clicks_shown == 0 and fragment_ok and columns_ok
print(f"the entry URLs hold only the parameters the features read, click ids replaced, in a query or a fragment: "
      f"{params_ok}" + (f" (other parameters: {odd_params}; click ids not replaced: {clicks_shown}; the check on "
                        f"fragments {fragment_ok}; the URL read by its column {columns_ok})" if not params_ok else ""))


# The export and the sample keep the same row of a uuid whose copies differ in a field: the export's ev orders by the
# sample's own fields after the session id, the same expressions in the same order, and both choose among the rows that
# are not gen3_* (CodeRabbit #321). The export writes a width a float32 cannot hold, or one not finite, as NULL, the
# bound FLOAT32_MAX, as the ONNX adapters read it; toInt() wrote a whole number for it (CodeRabbit #321). The queries
# cannot run here (no PostHog): their text is held to it.
def sql_code(text):
    """A query's text without its "--" comments, its spaces made one."""
    return re.sub(r"\s+", " ", re.sub(r"--[^\n]*", "", text))


def top_level(items):
    """`items` split at its commas outside brackets and quotes."""
    out, depth, quoted, part = [], 0, False, ""
    for ch in items:
        if ch == "'":
            quoted = not quoted
        elif not quoted and ch == "(":
            depth += 1
        elif not quoted and ch == ")":
            depth -= 1
        if ch == "," and depth == 0 and not quoted:
            out.append(part.strip())
            part = ""
        else:
            part += ch
    return out + [part.strip()]


def kept_row_rules(export_text, sample_text):
    """(the export's ev ordering after the session id, the sample's c ordering after it, as the expressions its aliases
    name, whether each leaves the gen3_* rows out before it chooses)."""
    export, sample = sql_code(export_text), sql_code(sample_text)
    ev = export[export.index("ev AS ("):export.index("LIMIT 1 BY us", export.index("ev AS ("))]
    c = sample[sample.index("c AS ("):sample.index("LIMIT 1 BY us", sample.index("c AS ("))]
    named = {}
    for item in top_level(c[c.index("SELECT ") + 7:c.index(" FROM events")]):
        expr, _, alias = item.rpartition(" AS ")
        named[alias.strip()] = expr.strip()
    export_order = top_level(ev[ev.index("ORDER BY ") + 9:])
    sample_order = top_level(c[c.index("ORDER BY ") + 9:])
    return (export_order[4:] if export_order[:4] == ["us", "timestamp", "e", "sid"] else None,
            [named.get(a, a) for a in sample_order[4:]] if sample_order[:4] == ["us", "t", "ev", "sid"] else None,
            "NOT startsWith(event, 'gen3_')" in ev, "NOT startsWith(event, 'gen3_')" in c)


with open(EXPORT_SQL, encoding="utf-8") as fh:
    EXPORT_TEXT = fh.read()
with open(os.path.join(os.path.dirname(EXPORT_SQL), "parity_sample.sql"), encoding="utf-8") as fh:
    SAMPLE_TEXT = fh.read()
rules = kept_row_rules(EXPORT_TEXT, SAMPLE_TEXT)
# The sample's cutoff by uuid time (v) and the export's (eu): one figure, or a visit whose only kept businessclass row
# falls between them is in one file and not the other, and the loader refuses the files (CodeRabbit #321, round 48)
_SAMPLE_CUTOFF_RE = re.compile(r"\breinterpretAsUInt64\s*\(\s*reverse\s*\(\s*unhex\s*\(\s*substring\s*\(\s*replaceAll"
                               r"\s*\(\s*us\s*,\s*'-'\s*,\s*''\s*\)\s*,\s*1\s*,\s*12\s*\)\s*\)\s*\)\s*\)\s*<\s*(\d+)\b")


def sample_cutoff_ms(sample_text):
    """The sample's cutoff by uuid time, read as the export's is (parity_data.export_cutoff_ms): one comparison, inside
    v's own parentheses, its figure the comparison's whole operand (_CUTOFF_END_RE); None otherwise. Its first figure
    alone was read, and "< 1796893200000 + 1" passed, a session whose one kept start is at the cutoff then in the raw
    sample and not in the expected file (CodeRabbit #321, round 49)."""
    sql = parity_data.without_comments(sample_text)
    found = list(_SAMPLE_CUTOFF_RE.finditer(sql))
    if len(found) != 1:
        return None
    opened = next((m for m in reversed(list(parity_data._CTE_RE.finditer(sql))) if m.start() < found[0].start()), None)
    if (opened is None or opened.group(1) != "v" or found[0].start() > parity_data._closing(sql, opened.end())
            or not parity_data._CUTOFF_END_RE.match(sql, found[0].end())):
        return None
    return int(found[0].group(1))


def cutoffs_agree(export_text, sample_text):
    """Whether the sample's one cutoff by uuid time, in v, is the export's (export_cutoff_ms)."""
    ms = sample_cutoff_ms(sample_text)
    return ms is not None and ms == export_cutoff_ms(export_text)


import parity_data   # noqa: E402   its readers of a query, for the sample's own cutoff
cutoff_figure = str(export_cutoff_ms(EXPORT_TEXT))


def with_operand(sample_text, operand):
    """`sample_text` with its cutoff's operand, from its figure to the comparison's end (the space before the closing
    parenthesis included), replaced by `operand`, where the cutoff is read (_SAMPLE_CUTOFF_RE): a search for the text
    "< <ms>)" found nothing in a sample written "< <ms> )", and the checks failed a cutoff that had not changed
    (CodeRabbit #321, round 50). The text as it is when no cutoff is read."""
    m = _SAMPLE_CUTOFF_RE.search(sample_text)
    if m is None:
        return sample_text
    end = re.compile(r"\s*").match(sample_text, m.end()).end()
    return sample_text[:m.start(1)] + operand + sample_text[end:]


def with_space_more(sample_text):
    """`sample_text` with one space more after its cutoff's figure, whatever white space it already has there: a
    sample written "< <ms> )" was given back as it was by with_operand(<ms> + " "), and the check that the change was
    made failed a cutoff that had not changed (CodeRabbit #321, round 52)."""
    m = _SAMPLE_CUTOFF_RE.search(sample_text)
    if m is None:
        return sample_text
    return with_operand(sample_text, cutoff_figure + re.compile(r"\s*").match(sample_text, m.end()).group() + " ")


def cutoff_cases_hold(sample_text):
    """Whether the sample's cutoff (in `sample_text`) agrees with the export's, and its changes are seen: the figure
    not the whole operand (CodeRabbit #321, round 49), and spaces around it the same cutoff."""
    return (cutoffs_agree(EXPORT_TEXT, sample_text)
            and not cutoffs_agree(EXPORT_TEXT, with_operand(sample_text, f"{cutoff_figure} + 1"))
            and not cutoffs_agree(EXPORT_TEXT, with_operand(sample_text, f"{cutoff_figure}.5"))
            and cutoffs_agree(EXPORT_TEXT, with_operand(sample_text, f" {cutoff_figure}  ")))


cutoffs_ok = (cutoff_cases_hold(SAMPLE_TEXT)
              # ... and on the sample written with a space before the closing parenthesis, the same cutoff
              and with_space_more(SAMPLE_TEXT) != SAMPLE_TEXT and cutoff_cases_hold(with_space_more(SAMPLE_TEXT))
              # ... once more, from a sample that has that space already
              and with_space_more(with_space_more(SAMPLE_TEXT)) != with_space_more(SAMPLE_TEXT)
              and cutoff_cases_hold(with_space_more(with_space_more(SAMPLE_TEXT)))
              # controls: the export's cutoff moved an hour, and the sample's, are seen
              and not cutoffs_agree(EXPORT_TEXT.replace(cutoff_figure, str(int(cutoff_figure) - 3600000)), SAMPLE_TEXT)
              and not cutoffs_agree(EXPORT_TEXT, SAMPLE_TEXT.replace(cutoff_figure, str(int(cutoff_figure) - 3600000)))
              # ... and a second one, or the one in another part (CodeRabbit #321, round 49)
              and not cutoffs_agree(EXPORT_TEXT, SAMPLE_TEXT.replace("\nv AS (", "\nv2 AS (")))
width_bound = re.search(r"if\(isFinite\(v\.vw\) AND abs\(v\.vw\) <= ([0-9.e+]+), v\.vw, NULL\) AS viewport_width",
                        sql_code(EXPORT_TEXT))
queries_ok = (rules[0] is not None and rules[0] == rules[1] and len(rules[0]) == 17 and rules[2] and rules[3]
              # controls: two of the export's fields the other way round, the export's ordering cut at the session
              # id, the sample's fields the other way round, and the sample's gen3_* rows let in, are seen
              and kept_row_rules(EXPORT_TEXT.replace(
                  "coalesce(toString(properties.field), ''), coalesce(toString(properties.$event_type), ''),",
                  "coalesce(toString(properties.$event_type), ''), coalesce(toString(properties.field), ''),"),
                  SAMPLE_TEXT)[0] != rules[1]
              and kept_row_rules(re.sub(r"ORDER BY us, timestamp, e, sid,.*?LIMIT 1 BY us",
                                        "ORDER BY us, timestamp, e, sid LIMIT 1 BY us", EXPORT_TEXT, flags=re.S),
                                 SAMPLE_TEXT)[0] == []
              and kept_row_rules(EXPORT_TEXT, SAMPLE_TEXT.replace("ORDER BY us, t, ev, sid, fld, et,",
                                                                  "ORDER BY us, t, ev, sid, et, fld,"))[1] != rules[0]
              and not kept_row_rules(EXPORT_TEXT, SAMPLE_TEXT.replace(
                  "      AND NOT startsWith(event, 'gen3_')\n    ORDER BY us, t, ev, sid,", "    ORDER BY us, t, ev, sid,"))[3]
              and width_bound is not None and float(width_bound.group(1)) == FLOAT32_MAX
              and "toInt(v.vw)" not in sql_code(EXPORT_TEXT) and cutoffs_ok)
print(f"the export and the sample keep the same row of a uuid, gen3_* rows left out first, and one cutoff by uuid time "
      f"({cutoffs_ok}), and the export writes a width a float32 cannot hold as NULL: {queries_ok}")
print(f"a visit's length read from every event, apart from its coded ones alone: {exit_kept_ok} {with_vitals}")
sys.exit(0 if seq_same == start_same == static_same == exit_same == n and exit_kept_ok
         and host_ok and pipe_ok and width_ok and twice_ok and first_ok
         and start_shown_ok and start_fields_ok and uv_ok and first_tie_ok and burst_ok and header_ok and personal_ok and trigger_ok
         and cut_ok and params_ok and queries_ok and d_ok and clock_kept_ok and whole_ok else 1)
