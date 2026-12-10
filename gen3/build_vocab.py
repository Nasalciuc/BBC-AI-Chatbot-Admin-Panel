"""Freeze the lists the features depend on, from the training export.

Usage: python -I build_vocab.py <export .csv.gz> frozen_vocab.json [expected row count] [--until <UTC date>]

dyn_codes     the 40 most frequent codes in the export, outcome codes left out (as in the v1 analysis)
landing_top   the 40 most frequent landing paths of visits from 25 Nov 01:00 UTC, not flagged
campaign_top  the 25 most frequent utm_campaign values of the same visits
--until       count only visits that start before this time, e.g. 2026-12-09: give it the start of the test period,
              so that no test visit shapes the lists the models are fitted with. The vocabulary of the models of
              10 Dec was counted without it, on the whole export, test days included.
site_sources  not written here: after training, the UTM sources the five site models know (the union of their `src`
              categories in onnx/models.json); gen3_tracker.js scoringStatic() sends only these. tests/test_js_vs_python.js
              checks that the two agree.
A landing path or campaign that looks like personal data (an email address or a phone number a link carried,
gen3_features.looks_personal) is never listed, however frequent: the lists ship with the models, and the page sends a
listed value as it is (CodeRabbit #321). Nor is one as long as the export's cut (gen3_features.CAMPAIGN_CUT, PATH_CUT):
the export holds only its first characters, and the rest could have been personal data (the end of an email address),
which the page, checking the whole value before its cut, keeps out (CodeRabbit #321).
Ties are broken by value in all three lists, so that the order of the export's rows never changes them (the dyn_codes
of 10 Dec left ties in the order the codes were first seen).
These lists are part of the model: change them only together with a retrain.
"""
import collections
import csv
import gzip
import json
import sys
from datetime import datetime, timezone

sys.path.insert(0, __import__("os").path.dirname(__import__("os").path.abspath(__file__)))
from gen3_features import CAMPAIGN_CUT, OUTCOME_CODES, PATH_CUT, looks_personal, parse_sequence  # noqa: E402

ARGS = sys.argv[1:]
UNTIL = None
if "--until" in ARGS:
    i = ARGS.index("--until")
    UNTIL = datetime.fromisoformat(ARGS[i + 1]).replace(tzinfo=timezone.utc).timestamp()
    del ARGS[i:i + 2]
SRC, DST = ARGS[0], ARGS[1]
EXPECT = int(ARGS[2]) if len(ARGS) > 2 else None
WINDOW_START = datetime(2026, 11, 25, 1, 0, tzinfo=timezone.utc).timestamp()

csv.field_size_limit(10**8)
with gzip.open(SRC, "rt", encoding="utf-8", newline="") as fh:
    rows = list(csv.DictReader(fh))
assert EXPECT is None or len(rows) == EXPECT, (len(rows), EXPECT)
if UNTIL is not None:
    rows = [r for r in rows if int(r["start_unix"]) < UNTIL]


def top(counter, n):
    # most_common keeps first-seen order on ties; sort ties by value so the list never depends on row order
    return [k for k, _ in sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))[:n]]


codes = collections.Counter(c for r in rows for c, _ in parse_sequence(r["sequence_from_start"])
                            if c not in OUTCOME_CODES)
dyn = top(codes, 40)
win = [r for r in rows if r["bot_rule"] == "" and int(r["start_unix"]) >= WINDOW_START]
landing = collections.Counter(r["landing_path"] for r in win
                              if not looks_personal(r["landing_path"]) and len(r["landing_path"]) < PATH_CUT)
campaign = collections.Counter(r["utm_campaign"] for r in win
                               if not looks_personal(r["utm_campaign"]) and len(r["utm_campaign"]) < CAMPAIGN_CUT)

vocab = {
    "source": __import__("os").path.basename(SRC),
    "window_start_utc": "2026-11-25T01:00:00Z",
    **({"until_utc": datetime.fromtimestamp(UNTIL, tz=timezone.utc).isoformat()} if UNTIL is not None else {}),
    "dyn_codes": dyn,
    "landing_top": top(landing, 40),
    "campaign_top": top(campaign, 25),
}
assert len(vocab["dyn_codes"]) == 40 and len(vocab["landing_top"]) == 40 and len(vocab["campaign_top"]) == 25
json.dump(vocab, open(DST, "w", encoding="utf-8"), indent=1, ensure_ascii=False)
print(f"{len(rows)} visits, {len(win)} in the window; wrote {DST}")
