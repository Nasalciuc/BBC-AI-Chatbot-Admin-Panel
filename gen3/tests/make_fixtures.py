"""Write the fixtures that tests/test_js_vs_python.js checks the browser code against.

Usage: python -I tests/make_fixtures.py <full_visits.csv.gz> <parity dir> <out dir>
       python -I tests/make_fixtures.py - <parity dir> <out dir>    (no export, as CI runs it: the first two files only)

parity_browser_clock.json  the parity visits as browser events (tests/parity_data.py), the browser-clock export's values,
                      and what gen3_features.Visit makes of them
features_synthetic.json  made-up visits at the edges the features turn on, with the Python feature vector
personal_values.json  made-up values with gen3_features.looks_personal's verdict, for gen3_tracker.js looksPersonal()
features_sample.json  3,000 visits from 25 Nov 01:00 UTC (all of them when the export has fewer) at 0, 15, 30, 60
                      and 120 s: inputs and the Python feature vector (NaN written as null). A features_sample.json
                      from an earlier run is removed first, so the JS test never reads cases of another export.
Each file is written whole or not at all (parity_data.write_whole): a write that fails, the disk full as the file was
closed, stops the run with its error, and leaves no file cut short for the JS test; json.dump() into an open() never
closed let that error pass, and the run ended with 0 (CodeRabbit #321).
"""
import csv
import gzip
import json
import math
import os
import random
import sys
import zlib
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from dataclasses import asdict  # noqa: E402

from gen3_features import (FEATURE_COLUMNS, VOCAB, Visit, VisitorHistory, VisitStatic, export_problem,  # noqa: E402
                           export_width, features_at, looks_personal, no_contact_by, parse_sequence, screened_entry,
                           tokens_to_string, visitor_histories)
from parity_data import load_v2_visits, write_whole  # noqa: E402

EXPORT, PARITY, OUT = sys.argv[1], sys.argv[2], sys.argv[3]
os.makedirs(OUT, exist_ok=True)
CASES = os.path.join(OUT, "features_sample.json")
if os.path.exists(CASES):
    os.remove(CASES)


visits = load_v2_visits(PARITY)
# files that hold their headers alone give no visit: no fixture is written from them, as the browser-clock check
# compares nothing on them and stops (tests/test_browser_clock_parity.py) (CodeRabbit #321)
if not visits:
    sys.exit("no visits in the parity sample: nothing written")
for v in visits:
    visit = Visit()
    for e in v["events"]:
        visit.add(e["uuid"], e["event"], e["props"], e["chain"])
    st = visit.static()   # None for a visit with no start (CodeRabbit #321)
    v["python"] = {"sequence": tokens_to_string(visit.tokens()), "start_ms": visit.start_ms(),
                   "static": asdict(st) if st is not None else None}
write_whole(os.path.join(OUT, "parity_browser_clock.json"), json.dumps(visits, indent=0))


def utc(*when):
    return int(datetime(*when, tzinfo=timezone.utc).timestamp())


def vector(t, sequence, static, history):
    f = features_at(parse_sequence(sequence), t, VisitStatic(**static), VisitorHistory(**(history or {})))
    return {k: (None if isinstance(v, float) and math.isnan(v) else v) for k, v in f.items()}


# Made-up visits at the edges the features turn on, written with or without the export: the JS test compares them key
# by key with these Python vectors, so a change on either side shows in CI, which has no export (CodeRabbit #321). A
# code exactly 10 s before t is left out of n_last10 and one 0.1 s later is in; a code at t is seen and one 0.1 s after
# it is not; the US Eastern hour and weekday at midnight and on both sides of the two daylight-saving changes; values
# in the vocabulary's lists and outside them; a source with spaces and capitals; no viewport, history or gap.
BASE = {"start_unix": 1796585132, "utm_source": "google", "utm_campaign": "", "landing_path": "/", "site": "main",
        "device": "Desktop", "os": "Windows", "browser": "Chrome", "viewport_width": 1920, "country": "US",
        "channel_type": "Paid Search", "has_gclid": 1, "has_msclkid": 0}
SYNTHETIC = [
    (15, "V:0 q:4.9 q:5 K:5.1 Fe:9.8 Pk:12 Fx:15 q:15.1", BASE, {"visit_no": 1, "prior_contact": 0, "prev_gap_h": None}),
    (30, "V:0 Y:3 q:31", dict(BASE, start_unix=utc(2026, 11, 1, 5, 59, 59), utm_source=" Google ",
                              utm_campaign=VOCAB["campaign_top"][0], landing_path=VOCAB["landing_top"][0],
                              site="tickets", viewport_width=None, country="CA", has_gclid=0, has_msclkid=1),
     {"visit_no": 3, "prior_contact": 1, "prev_gap_h": 26.5}),
    (0, "V:0", dict(BASE, start_unix=utc(2026, 11, 1, 6), utm_source="", utm_campaign="no-such-campaign",
                    landing_path="/no/such/path", device="", os="", browser=""), None),
    (60, "V:0 Cf:20 Fp:49.9 Fn:50 B:50.1", dict(BASE, start_unix=utc(2027, 3, 14, 6, 59, 59),
                                                landing_path="/business-class-flights/no-such-city"),
     {"visit_no": 2, "prior_contact": 0, "prev_gap_h": 0}),
    (120, "V:0 Pa:119.9 q:120", dict(BASE, start_unix=utc(2027, 3, 14, 7), landing_path="/lp/no-such-region"),
     {"visit_no": 1, "prior_contact": 0}),
    (15, "V:0 Q:2", dict(BASE, start_unix=utc(2026, 12, 10, 5), utm_source="UNLISTED-source"), None),
    # a link that carries personal data: the source is missing, the campaign and path are "other" (looks_personal)
    (30, "V:0 q:4.1", dict(BASE, utm_source="traveler%40example.org", utm_campaign="jane.doe%40mail.com",
                           landing_path="/lp/%2B12025550123"), None),
]
synthetic = [{"t": t, "sequence": seq, "static": st, "history": h, "expected": vector(t, seq, st, h)}
             for t, seq, st, h in SYNTHETIC]
write_whole(os.path.join(OUT, "features_synthetic.json"), json.dumps(synthetic, indent=0))
# Python's verdict on values a link can carry, for the same rule in gen3_tracker.js (CodeRabbit #321)
PERSONAL = ["traveler%40example.org", "john@mail.com", "x%40y.co", "a@b", "%2B12025550123", "+1 202 555 0123",
            "call+%2B1-202-555-0123", "12025550123", "tel:2025550123", "202-555-0123", "555-0123",
            "120253513391830723", "2026-12-10", "20261210", "spring_sale_20261128", "/lp/europe",
            "/about/john%40mail.com", "/flight/city/madrid/10", "google", "USA-Europe%20(Cities)",
            "Campaign-USA+to+Europe+%28cities%29", "%2540mail.com", "", "%E2%9C%88",
            # encoded more than once: decoded until no escape is left (CodeRabbit #321)
            "traveler%2540example.org", "jane.doe%252540mail.com", "%252B12025550123", "spring%2520sale", "100%25",
            "%25",
            # the area code in brackets: two of " ().-" between two digits (CodeRabbit #321)
            "(202) 555-0123", "%28202%29%20555-0123", "+1 (202) 555-0123", "call (202)555-0123",
            "Campaign+%28202%29+555-0123", "spring (2026) sale", "(202) 555", "Campaign 2026 (12)",
            # an email address with a '+' before its '@', found before each '+' is read as a space (CodeRabbit #321)
            "ops%2B%40example.org", "ops+@example.org", "ops%2Btravel%40example.org", "(202)+555-0123",
            "spring+sale+2026",
            # an address whose domain is not in ASCII, its last label escaped as UTF-8 or not, once or twice; no "@",
            # no address (CodeRabbit #321)
            "traveler%40example.%D1%80%D1%84", "traveler@example.рф", "traveler%2540example.%25D1%2580%25D1%2584",
            "x%40y.%E0%A4", "%D1%80%D1%84 sale", "summer.%D1%80%D1%84", "traveler%40xn--e1afmkfd.xn--p1ai",
            "ops@m%C3%BCller.d%C3%A9", "a@b.%F0%9F%9B%AB%F0%9F%9B%AB", "a@b.%F0%9F%9B%AB",
            # a run of escapes past ASCII that is no UTF-8: the value is not read, and is taken as personal data; one
            # that is UTF-8 is read (CodeRabbit #321)
            "traveler%40example.%D1%80%D1%84%FF", "spring%FFsale", "caf%E9", "%C3", "%ED%A0%80", "%F4%90%80%80",
            "%C0%80", "caf%C3%A9", "spring%C2%A0sale",
            # a phone number whose digits a no-break, figure, thin or narrow no-break space splits, escaped or not; a
            # long campaign id with one is none (CodeRabbit #321)
            "202%C2%A0555-0123", "202\u00a0555-0123", "+1%E2%80%AF202%E2%80%AF555%E2%80%AF0123", "202\u2007555\u20090123",
            "120253513391830723%C2%A0", "2026%C2%A012%C2%A010",
            # ... or a hyphen with a space either side; a date written so is none (CodeRabbit #321, round 48)
            "202 - 555 - 0123", "202%20-%20555%20-%200123", "+1 - 202 - 555 - 0123", "2026 - 12 - 10",
            # an address whose own part ends in "?", "/", "=", "&" or "#", characters of an address, escaped or
            # not; no domain after the "@", no address (CodeRabbit #321)
            "ops%3F%40example.org", "ops?@example.org", "ops%2F%40example.org", "x%3D%40example.org",
            "a%26%40example.org", "a%23%40example.org", "spring-sale", "/lp/%40home", "?@x",
            # a phone number with an extension after it, in any case, escaped or not; a run of digits a word goes on
            # from, or a word with "x" and digits, is none (CodeRabbit #321)
            "202-555-0123x42", "202-555-0123 ext. 42", "(202) 555-0123 EXTENSION 42", "%28202%29+555-0123+x+42",
            "202-555-0123%20Ext%3A42", "202-555-0123ext.42", "202-555-0123EXTENSION42", "202-555-0123Ext%3A42",
            "202-555-0123extra", "202-555-0123extension", "202-555-0123x", "2025550123xyz", "spring-sale-x42",
            "120253513391830723x5",
            # an address whose domain is an IP address in brackets, escaped once or twice, or as it is; brackets that
            # hold no IP address, or no "@" before them, are none (CodeRabbit #321)
            "traveler@[192.0.2.1]", "traveler%40%5B192.0.2.1%5D", "traveler%2540%255B192.0.2.1%255D",
            "ops@[IPv6:2001:db8::1]", "x@[sale]", "a@[1.2.3]", "summer[1.2.3.4]"]
write_whole(os.path.join(OUT, "personal_values.json"), json.dumps([[v, looks_personal(v)] for v in PERSONAL]))
if EXPORT == "-":
    sys.exit(0)

csv.field_size_limit(10**8)
# strict: a file cut inside a quoted cell is refused, never read with that cell's text so far as its whole value, a
# sequence "V:0" for one cut short (CodeRabbit #321)
try:
    with gzip.open(EXPORT, "rt", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh, strict=True)
        rows = list(reader)
# ... nor a gzip stream cut short or damaged, which fails in the decompression before the CSV reader sees it (EOFError,
# gzip.BadGzipFile, zlib.error), nor text that is no UTF-8: each said as an export that cannot be read, not a traceback
# (CodeRabbit #321, round 44)
except (csv.Error, EOFError, gzip.BadGzipFile, zlib.error, UnicodeDecodeError) as e:
    sys.exit(f"{EXPORT}: no whole CSV file ({e}); no feature cases written")
# the export's columns and cells, and the bot filter, as training reads them (gen3_features.export_problem)
# (CodeRabbit #321)
problem = export_problem(reader.fieldnames, rows, FEATURE_COLUMNS)
if problem:
    sys.exit(f"{EXPORT}: {problem}; no feature cases written")

# visitor history as train.py builds it (gen3_features.visitor_histories)
human = sorted((r for r in rows if r["bot_rule"] == ""), key=lambda r: int(r["start_unix"]))
hist = visitor_histories(human)

window_start = int(datetime(2026, 11, 25, 1, tzinfo=timezone.utc).timestamp())
win = [r for r in human if int(r["start_unix"]) >= window_start]
if not win:
    sys.exit("no visit from 25 Nov 01:00 UTC in the export: no feature cases written")
MOMENTS = (0, 15, 30, 60, 120)
# the visits sampled are those with a moment to score, no contact by it: sampled among all, 3,000 of 3,001 could leave
# out the only one, and no case was written where the export gives one (CodeRabbit #321, round 46). Each moment is
# still checked below, a visit with a contact at 20 s giving the cases at 0 and 15 s alone. With none, every visit's
# contact by 0 s, no file is written, as for an export with no visit in the window: the JS test refuses an empty one
# (CodeRabbit #321)
scorable = [r for r in win if any(no_contact_by(parse_sequence(r["sequence_from_start"]), t, r["t_first_contact_s"])
                                  for t in MOMENTS)]
if not scorable:
    sys.exit(f"{len(win)} visits from 25 Nov 01:00 UTC, but none has a moment (0, 15, 30, 60, 120 s) with no "
             "contact by then: no feature cases written")
random.seed(11)
sample = random.sample(scorable, min(3000, len(scorable)))
cases = []
for r in sample:
    # a missing width as an export file can write it, "\N" or NULL besides an empty field, and a width that is no
    # finite number, as training reads them (gen3_features.export_width) (CodeRabbit #321)
    width = export_width(r["viewport_width"])
    # an entry field that looks like personal data (an email in the campaign) in the page's stand-in for it, which the
    # features read alike: the case checks the same features, and the fixture holds no personal value of the export
    # (gen3_features.screened_entry); the synthetic cases above keep testing the values themselves (CodeRabbit #321)
    static = screened_entry({"start_unix": int(r["start_unix"]), "utm_source": r["utm_source"],
                             "utm_campaign": r["utm_campaign"], "landing_path": r["landing_path"], "site": r["site"],
                             "device": r["device"], "os": r["os"], "browser": r["browser"], "viewport_width": width,
                             "country": r["country"], "channel_type": r["channel_type"],
                             "has_gclid": int(r["has_gclid"]), "has_msclkid": int(r["has_msclkid"])})
    toks = parse_sequence(r["sequence_from_start"])
    for t in MOMENTS:
        # no contact by t, also one the export lost after its 200th code (t_first_contact_s), as training reads it
        if not no_contact_by(toks, t, r["t_first_contact_s"]):
            continue
        f = features_at(toks, t, VisitStatic(**static), VisitorHistory(**hist[r["visit_key"]]))
        f = {k: (None if isinstance(v, float) and math.isnan(v) else v) for k, v in f.items()}
        cases.append({"visit_key": r["visit_key"], "t": t, "static": static, "sequence": r["sequence_from_start"],
                      "history": hist[r["visit_key"]], "expected": f})
write_whole(CASES, json.dumps(cases))
print(f"parity visits {len(visits)}, feature cases {len(cases)}")
