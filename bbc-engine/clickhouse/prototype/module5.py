"""Module 5 of the ClickHouse course ("Data in and out"), run on module 3's data with a known answer.

Every number in ../README.md, part 5, comes from this file. One embedded ClickHouse (chDB), from scratch:
  0. Module 3's 160k sessions and 2.4M events in events v2, with real-size props (module 4).
  1. Lesson 5.1, the engine's INSERT: a 30-second batch and a 5,000-row batch in each format: bytes on the wire,
     gzipped, and the time to read them in.
  2. Lesson 5.2, what the table does with an imperfect row (26 cases, one at a time, into a copy without the TTL,
     so the stored value can be read), what the TTL then does to the rows whose time came out wrong (a copy with
     the live TTL, a good row of yesterday beside them), and what one bad row does to a whole batch, with and
     without input_format_allow_errors_num.
  3. Lesson 5.3, schema inference: the types ClickHouse guesses from our own rows, against the table's.
  4. Lesson 5.4, out to models: one row per session (../queries/export_sessions.sql) in five formats: size, time
     to write, time to load into pandas, the types pandas gets, what a file cut short does, and the labels checked
     against the truth.
chDB reads input with the server's defaults: it changes none of the input settings used here (checked below).
The server's own answers to the engine-facing cases are checked again in CI, on the server's image
(../tests/check_server.py, check_input).

Run:  pip install chdb pyarrow pandas  &&  python -I module5.py [--sessions 160000] [--out results-module5.json]
Nothing here touches a real database; it only writes a temporary directory. Exits 1 if a check fails.
"""

from __future__ import annotations

import argparse
import copy
import gzip
import json
import re
import shutil
import statistics
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from chdb import session as chs

sys.path.insert(0, str(Path(__file__).resolve().parent))  # python -I leaves the script's folder off sys.path
import module3 as m3  # noqa: E402
import module4 as m4  # noqa: E402

EXPORT = Path(__file__).resolve().parents[1] / "queries" / "export_sessions.sql"
CHECKS = m3.CHECKS
check, q, one, rows, measure, literal = m3.check, m3.q, m3.one, m3.rows, m3.measure, m3.literal

WIRE_FORMATS = ["JSONEachRow", "TabSeparated", "CSV", "RowBinary", "Native", "Parquet"]
EXPORT_FORMATS = {"Parquet": "parquet", "Arrow": "arrow", "CSVWithNames": "csv", "JSONEachRow": "jsonl", "Native": "native"}
INPUT_SETTINGS = ["date_time_input_format", "input_format_skip_unknown_fields", "input_format_null_as_default",
                  "input_format_defaults_for_omitted_fields", "input_format_json_read_objects_as_strings",
                  "input_format_json_read_numbers_as_strings", "input_format_allow_errors_num",
                  "input_format_allow_errors_ratio"]

# A row the engine would send, valid. Each case below changes one thing in it.
BASE = {"event_id": "0190a5d2-7c4e-7000-8000-000000000000", "ts": "2026-12-08 10:00:00.123", "lag_ms": 120,
        "site": "bbc", "event": "quote_form_submitted", "category": "money",
        "visitor_id": "0190a5d2-7c4e-7000-8000-0000000000aa", "session_id": "0190a5d2-7c4e-7000-8000-0000000000bb",
        "page": "/business-class-flights/london", "pos": "business-class-flights.form.button", "source": "kayak",
        "medium": "cpc", "campaign": "cfmob", "device": "desktop", "country": "US", "consent": "granted",
        "ab": ["card_v1"], "build": "w-2026.12.07", "route_from": "JFK", "route_to": "LHR", "cabin": "business",
        "passengers": 2, "props": "{\"seq\":3}"}
EPOCH_MS = 1796724000123  # 2026-12-08 10:00:00.123 UTC
DROP = object()

# (what changes, the change, the column read back). The same cases, as the engine meets them, are in check_server.py.
CASES = [
    ("a field the table does not have", {"utm_term": "x"}, "site"),
    ("a field left out (country)", {"country": DROP}, "country"),
    ("ts in ISO 8601 with Z", {"ts": "2026-12-08T10:00:00.123Z"}, "ts"),
    ("ts with an offset (+02:00)", {"ts": "2026-12-08T12:00:00.123+02:00"}, "ts"),
    ("ts without milliseconds", {"ts": "2026-12-08 10:00:00"}, "ts"),
    ("ts as epoch milliseconds, a number", {"ts": EPOCH_MS}, "ts"),
    ("ts as epoch milliseconds, a string", {"ts": str(EPOCH_MS)}, "ts"),
    ("ts that is not a time", {"ts": "yesterday"}, "ts"),
    ("ts null", {"ts": None}, "ts"),
    ("ts left out", {"ts": DROP}, "ts"),
    ("event_id that is not a UUID", {"event_id": "abc"}, "event_id"),
    ("visitor_id empty", {"visitor_id": ""}, "visitor_id"),
    ("category in capitals", {"category": "Money"}, "category"),
    ("category as its number", {"category": 2}, "category"),
    ("cabin in capitals", {"cabin": "Business"}, "cabin"),
    ("device not in the list", {"device": "smartphone"}, "device"),
    ("passengers 300 (UInt8)", {"passengers": 300}, "passengers"),
    ("passengers -1", {"passengers": -1}, "passengers"),
    ("passengers 2.7", {"passengers": 2.7}, "passengers"),
    ("lag_ms as a string", {"lag_ms": "120"}, "lag_ms"),
    ("ab as a string, not an array", {"ab": "card_v1"}, "ab"),
    ("ab null", {"ab": None}, "ab"),
    ("site null", {"site": None}, "site"),
    ("site in capitals", {"site": "BBC"}, "site"),
    ("props as an object, not a string", {"props": {"seq": 3}}, "props"),
    ("page with its query string", {"page": "/flights?gclid=abc"}, "page"),
]


def one_row(case_index: int, change: dict) -> dict:
    row = copy.deepcopy(BASE)
    row["event_id"] = f"0190a5d2-7c4e-7000-8000-{case_index + 1:012d}"
    for k, v in change.items():
        if v is DROP:
            row.pop(k, None)
        else:
            row[k] = v
    return row


def shown(change: dict) -> dict:
    """The change as the results file shows it: a field left out is written as such."""
    return {k: "(left out)" if v is DROP else v for k, v in change.items()}


def error_text(exc: Exception) -> str:
    """ClickHouse's error code and name ('41 CANNOT_PARSE_DATETIME'), taken from the whole message."""
    text = str(exc).strip()
    code = re.search(r"Code: (\d+)", text)
    names = re.findall(r"\(([A-Z][A-Z0-9_]{2,})\)", text)
    return f"{code.group(1)} {names[-1]}" if code and names else text.splitlines()[0][:160]


# ---------------------------------------------------------------- 1. lesson 5.1: the engine's INSERT

def structure(s: chs.Session) -> str:
    cols = rows(s, """SELECT name, type FROM system.columns WHERE database = 'bbc' AND table = 'events'
        AND default_kind != 'ALIAS' ORDER BY position""")
    return ", ".join(f"{c['name']} {c['type']}" for c in cols)


def lesson_wire(s: chs.Session, tmp: Path) -> dict:
    # The paths and the structure go into SQL as literals: a temporary folder may hold a quote (CodeRabbit #321).
    struct = literal(structure(s))
    q(s, "CREATE TABLE bbc.sink AS bbc.events")
    out: dict = {}
    batches = {"30_seconds": "ts >= toDateTime64('2026-12-01 14:00:00', 3, 'UTC') AND ts < toDateTime64('2026-12-01 14:00:30', 3, 'UTC')",
               "5000_rows": "ts >= toDateTime64('2026-12-01 00:00:00', 3, 'UTC') ORDER BY ts LIMIT 5000"}
    for label, cond in batches.items():
        n = int(one(s, f"SELECT count() FROM (SELECT * FROM bbc.events WHERE {cond})"))
        out[label] = {"rows": n, "formats": {}}
        for fmt in WIRE_FORMATS:
            path = tmp / f"{label}.{fmt}"
            q(s, f"SELECT * FROM bbc.events WHERE {cond} INTO OUTFILE {literal(str(path))} FORMAT {fmt}")
            raw = path.read_bytes()
            times = []
            for _ in range(5):
                q(s, "TRUNCATE TABLE bbc.sink")
                t0 = time.time()
                q(s, f"INSERT INTO bbc.sink SELECT * FROM file({literal(str(path))}, '{fmt}', {struct})")
                times.append(time.time() - t0)
            stored = int(one(s, "SELECT count() FROM bbc.sink"))
            check(f"5.1 {label} in {fmt}: every row read back", stored == n, [stored, n])
            out[label]["formats"][fmt] = {"bytes": len(raw), "bytes_gzip": len(gzip.compress(raw, 6)),
                                          "ms_median_to_insert": round(statistics.median(times) * 1000, 2)}
    return out


# ---------------------------------------------------------------- 2. lesson 5.2: imperfect rows

def lesson_bad_rows(s: chs.Session) -> dict:
    settings = rows(s, "SELECT name, value, default, changed FROM system.settings WHERE name IN ("
                    + ", ".join(f"'{n}'" for n in INPUT_SETTINGS) + ") ORDER BY name")
    check("5.2 chDB reads input with the server's defaults (it changes none of these settings)",
          len(settings) == len(INPUT_SETTINGS) and not any(int(x["changed"]) for x in settings), settings)
    out: dict = {"settings": settings, "cases": []}

    # Without the TTL (bbc.events carries none, module3.LIVE_TTL), a row whose time came out wrong stays and can be
    # read; the TTL is measured after, on a copy that has it.
    q(s, "CREATE TABLE bbc.probe AS bbc.events")
    for i, (name, change, column) in enumerate(CASES):
        row = one_row(i, change)
        result: dict = {"accepted": False, "error": "", "stored": None}
        try:
            q(s, "INSERT INTO bbc.probe FORMAT JSONEachRow " + json.dumps(row))
            result["accepted"] = True
        except Exception as exc:  # noqa: silent — a refusal is the result being measured; it goes into the results file
            result["error"] = error_text(exc)
        if result["accepted"] and column != "event_id":
            ms = ", toUnixTimestamp64Milli(ts) AS ms" if column == "ts" else ""
            got = rows(s, f"SELECT toString({column}) AS v{ms} FROM bbc.probe WHERE event_id = '{row['event_id']}'")
            result["stored"] = got[0]["v"] if got else None
            if column == "ts" and got:
                result["stored_ms"] = int(got[0]["ms"])
        out["cases"].append({"case": name, "column": column, "sent": shown(change), **result})

    # The TTL (toDateTime(ts) + 13 months) on the rows that were accepted with a wrong time, next to a good row.
    # OPTIMIZE ... FINAL does at once what the background merges do on their own a little later. The good row is
    # of yesterday, whatever day this runs: one of a fixed date would leave the 13 months one day and be deleted
    # rightly (CodeRabbit #321). The wrong ones stay as they are.
    yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S.123")
    ttl_cases = {"good row": {"ts": yesterday}, "ts as epoch milliseconds, a number": {"ts": EPOCH_MS},
                 "ts null": {"ts": None}, "ts left out": {"ts": DROP}}
    ttl_rows = {label: one_row(3000 + i, change) for i, (label, change) in enumerate(ttl_cases.items())}
    q(s, "CREATE TABLE bbc.probe_ttl AS bbc.events")
    m3.with_live_ttl(s, "bbc.probe_ttl")
    q(s, "INSERT INTO bbc.probe_ttl FORMAT JSONEachRow " + "\n".join(json.dumps(r) for r in ttl_rows.values()))
    q(s, "OPTIMIZE TABLE bbc.probe_ttl FINAL")
    kept = {r["id"] for r in rows(s, "SELECT toString(event_id) AS id FROM bbc.probe_ttl")}
    out["ttl_after_merge"] = {label: r["event_id"] in kept for label, r in ttl_rows.items()}
    check("5.2 after a merge the TTL has deleted, without an error, every row whose time came out wrong",
          out["ttl_after_merge"] == {"good row": True, "ts as epoch milliseconds, a number": False, "ts null": False,
                                     "ts left out": False}, out["ttl_after_merge"])

    # One bad row in a batch of 100: the INSERT is all or nothing, unless errors are allowed, which drops it silently.
    batch = [one_row(1000 + i, {"cabin": "Business"} if i == 37 else {}) for i in range(100)]
    body = "\n".join(json.dumps(r) for r in batch)
    q(s, "TRUNCATE TABLE bbc.probe")
    plain: dict = {"error": "", "rows_stored": 0}
    try:
        q(s, "INSERT INTO bbc.probe FORMAT JSONEachRow " + body)
    except Exception as exc:  # noqa: silent — the refusal of the whole batch is the result being measured
        plain["error"] = error_text(exc)
    plain["rows_stored"] = int(one(s, "SELECT count() FROM bbc.probe"))
    q(s, "INSERT INTO bbc.probe SETTINGS input_format_allow_errors_num = 5 FORMAT JSONEachRow " + body)
    allowed = {"error": "", "rows_stored": int(one(s, "SELECT count() FROM bbc.probe"))}
    out["one_bad_row_in_100"] = {"plain": plain, "allow_errors_num_5": allowed}
    check("5.2 one bad row refuses the whole batch", plain["rows_stored"] == 0 and plain["error"] != "", plain)
    check("5.2 with input_format_allow_errors_num the bad row is dropped without an error", allowed["rows_stored"] == 99,
          allowed)
    return out


# ---------------------------------------------------------------- 3. lesson 5.3: schema inference

def lesson_inference(s: chs.Session) -> dict:
    sample = "\n".join(json.dumps(one_row(2000 + i, {"props": {"seq": i, "el": "button"}})) for i in range(20))
    table = {r["name"]: r["type"] for r in rows(s, """SELECT name, type FROM system.columns
        WHERE database = 'bbc' AND table = 'events' AND default_kind != 'ALIAS'""")}
    out = {}
    for label, settings in (("default", ""), ("not_nullable", " SETTINGS schema_inference_make_columns_nullable = 0")):
        guessed = rows(s, f"DESCRIBE format(JSONEachRow, $${sample}$$){settings}")
        out[label] = [{"column": g["name"], "guessed": g["type"], "table": table.get(g["name"])} for g in guessed]
    return out


# ---------------------------------------------------------------- 4. lesson 5.4: out to models

def lesson_export(s: chs.Session, tmp: Path) -> dict:
    import pandas as pd  # the model side reads with pandas; imported here so the rest runs without it

    readers = {"Parquet": pd.read_parquet, "Arrow": pd.read_feather, "CSVWithNames": pd.read_csv,
               "JSONEachRow": lambda p: pd.read_json(p, lines=True)}
    params = {"site": "bbc", "from": m3.FIRST_DAY, "to": m3.LAST_DAY, "tz": "UTC"}
    for k, v in params.items():
        q(s, f"SET param_{k} = '{v}'")
    sql = EXPORT.read_text().rstrip().rstrip(";")
    out: dict = {"query": measure(s, sql), "formats": {}}
    sessions = int(one(s, f"SELECT count() FROM ({sql})"))
    out["sessions"] = sessions
    for fmt, ext in EXPORT_FORMATS.items():
        path = tmp / f"sessions.{ext}"
        t0 = time.time()
        q(s, f"{sql} INTO OUTFILE {literal(str(path))} FORMAT {fmt}")
        write_s = time.time() - t0
        load = None
        if fmt in readers:
            t0 = time.time()
            frame = readers[fmt](path)
            load = round(time.time() - t0, 3)
            check(f"5.4 {fmt}: pandas reads every session", len(frame) == sessions, [len(frame), sessions])
        out["formats"][fmt] = {"bytes": path.stat().st_size, "seconds_to_write": round(write_s, 3),
                               "seconds_to_load_in_pandas": load}

    frame = pd.read_parquet(tmp / "sessions.parquet")
    out["parquet_types"] = {c: {"dtype": str(frame[c].dtype), "python": type(frame[c].iloc[0]).__name__}
                            for c in frame.columns}
    csv_types = pd.read_csv(tmp / "sessions.csv").dtypes
    out["csv_types"] = {c: str(t) for c, t in csv_types.items()}

    # A file cut short, as a dropped connection leaves it: the last 1,000 bytes missing, and for the text formats
    # also the same cut moved back to the end of a row.
    out["cut_short"] = {}
    for fmt in ("Parquet", "CSVWithNames", "JSONEachRow"):
        data = (tmp / f"sessions.{EXPORT_FORMATS[fmt]}").read_bytes()
        cuts = {"inside_a_row": data[:-1000]}
        if fmt != "Parquet":
            cuts["at_a_row_end"] = data[:data.rfind(b"\n", 0, len(data) - 1000) + 1]
        out["cut_short"][fmt] = {}
        for label, content in cuts.items():
            cut = tmp / f"cut.{EXPORT_FORMATS[fmt]}"
            cut.write_bytes(content)
            result: dict = {"opens": False, "rows": None, "error": ""}
            try:
                result["rows"] = len(readers[fmt](cut))
                result["opens"] = True
            except Exception as exc:  # noqa: silent — whether a cut file opens is the result being measured
                result["error"] = type(exc).__name__
            out["cut_short"][fmt][label] = result
    check("5.4 a Parquet file cut short does not open", not out["cut_short"]["Parquet"]["inside_a_row"]["opens"],
          out["cut_short"]["Parquet"])
    csv_row_end = out["cut_short"]["CSVWithNames"]["at_a_row_end"]
    check("5.4 a CSV cut at the end of a row opens, with fewer rows and no error",
          csv_row_end["opens"] and csv_row_end["rows"] < sessions, csv_row_end)

    truth = rows(s, """SELECT countIf(given) AS gave_contact, countIf(engaged) AS card_engaged,
        countIf(submitting AND NOT late AND submitted) AS quote_level_3 FROM truth WHERE site = 'bbc'""")[0]
    mine = {"gave_contact": int(frame["gave_contact"].astype(bool).sum()),
            "card_engaged": int(frame["card_engaged"].astype(bool).sum()),
            "quote_level_3": int((frame["quote_level"] == 3).sum())}
    out["labels"] = {"export": mine, "truth": {k: int(v) for k, v in truth.items()}}
    check("5.4 the exported labels = truth, in all", mine == {k: int(v) for k, v in truth.items()}, out["labels"])
    # Session by session: two sessions' labels swapped keep every sum, and a model would learn from both wrong
    # (CodeRabbit #321). A session missing on either side, or exported twice, fails too.
    out["labels_by_session"] = labels_by_session(s, frame, pd)
    check("5.4 the exported labels = truth, session by session, each session once",
          not any(out["labels_by_session"].values()), out["labels_by_session"])
    return out


def labels_by_session(s: chs.Session, frame, pd) -> dict:
    """The sessions whose exported labels are not the truth's, matched by session_id: exported twice, missing from
    the export, exported but not in the truth, and with a label other than the truth's."""
    labels = ["gave_contact", "card_engaged", "quote_level_3"]
    truth = pd.DataFrame(rows(s, """SELECT toString(session_id) AS session_id, toUInt8(given) AS gave_contact,
        toUInt8(engaged) AS card_engaged, toUInt8(submitting AND NOT late AND submitted) AS quote_level_3
        FROM truth WHERE site = 'bbc'"""))
    exported = pd.DataFrame({"session_id": frame["session_id"].map(str),
                             "gave_contact": frame["gave_contact"].astype(bool).astype(int),
                             "card_engaged": frame["card_engaged"].astype(bool).astype(int),
                             "quote_level_3": (frame["quote_level"] == 3).astype(int)})
    both = truth.merge(exported.drop_duplicates("session_id"), on="session_id", how="outer", indicator=True,
                       suffixes=("_truth", "_export"))
    matched = both[both["_merge"] == "both"]
    wrong = sum(int((matched[f"{k}_truth"].astype(int) != matched[f"{k}_export"].astype(int)).sum()) for k in labels)
    return {"exported_twice": int(exported["session_id"].duplicated().sum()),
            "missing_from_export": int((both["_merge"] == "left_only").sum()),
            "not_in_truth": int((both["_merge"] == "right_only").sum()),
            "labels_wrong": wrong}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sessions", type=int, default=160_000)
    ap.add_argument("--out", default="results-module5.json")
    args = ap.parse_args()
    if args.sessions < m3.MIN_SESSIONS:
        ap.error(f"--sessions must be at least {m3.MIN_SESSIONS}: with fewer, a site or an A/B arm can be empty")

    assert m3.EVENTS_SQL.count(m4.PROPS_M3) == 1
    m3.EVENTS_SQL = m3.EVENTS_SQL.replace(m4.PROPS_M3, m4.PROPS_REAL)
    workdir = Path(tempfile.mkdtemp(prefix="bbc-ch5-"))
    files = workdir / "files"
    files.mkdir()
    s = chs.Session(str(workdir / "db"))
    q(s, "SET output_format_json_quote_64bit_integers = 0")
    out: dict = {"sessions": args.sessions, "clickhouse": one(s, "SELECT version()")}
    t_start = time.time()
    try:
        out["data"] = m3.build(s, args.sessions)
        out["lesson_5_1_wire"] = lesson_wire(s, files)
        out["lesson_5_2_bad_rows"] = lesson_bad_rows(s)
        out["lesson_5_3_inference"] = lesson_inference(s)
        out["lesson_5_4_export"] = lesson_export(s, files)
    finally:
        s.close()
        shutil.rmtree(workdir, ignore_errors=True)
    out["total_seconds"] = round(time.time() - t_start, 1)
    out["checks"] = CHECKS

    Path(args.out).write_text(json.dumps(out, indent=2, ensure_ascii=False, default=str))
    failed = [c for c in CHECKS if not c["ok"]]
    print(json.dumps({"sessions": args.sessions, "checks": len(CHECKS), "failed": failed,
                      "total_seconds": out["total_seconds"]}, ensure_ascii=False, default=str))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
