"""Checks a running bbc-engine ClickHouse: the image built from bbc-engine/clickhouse, started as CI starts it.

    docker build -t bbc-clickhouse bbc-engine/clickhouse
    docker run -d -p 8123:8123 -e CH_ADMIN_PASSWORD -e CH_ENGINE_PASSWORD -e CH_READER_PASSWORD bbc-clickhouse
    python -I bbc-engine/clickhouse/tests/check_server.py

Over the HTTP interface, logged in as each user, it checks:
  * the migrations: every schema/*.sql is recorded in bbc._migrations, and bbc.events has the settings and the
    projection of its design;
  * the users: `default` is refused from outside the container; bbc_engine inserts and reads but cannot drop;
    bbc_reader reads but cannot insert or drop;
  * duplicates: a batch sent twice with the same insert_deduplication_token is stored once;
  * the projection guard: the timeline runs with force_optimize_projection_name = 'by_visitor' and fails loudly
    when it asks for a column the projection does not hold;
  * every query in queries/*.sql runs as bbc_reader, with the parameters its header names, and funnel.sql gives a
    row per step even for a period without sessions; export_sessions.sql gives a session the cookie's visitor only
    when every event of it carries that visitor, and the session's own id otherwise;
  * imperfect rows (README, part 5.2): what bbc_engine's INSERT does with each case the engine can meet, the value
    stored or the error, as the README says; a batch with one bad row is refused whole; and the TTL deletes a row
    whose time came out wrong. The rows go to copies of bbc.events, dropped at the end;
  * the engine's rows (tests/fixtures/engine_rows.jsonl, built by bbc-core's checks): sent as the engine sends
    them, stored with every value as built, and stored once when the batch is sent again with its token; the
    engine's money lookup (crates/bbc-engine/sql/money_lookup.sql), run as bbc_engine with force_primary_key, finds
    a money event written in another month than its copy's and nothing for an id never written; its batch lookup
    (crates/bbc-engine/sql/batch_lookup.sql), filled as the engine fills it, finds a batch's rows by their own copies
    (id, ts, lag_ms), not a copy of the same event that came at another time or a millisecond off, nor an id never
    written; and an INSERT as the engine sends it answers with nothing, the only answer the engine confirms;
  * one block: the server's settings, as bbc_engine has them, cut no batch of the engine's most bytes and rows
    (crates/bbc-engine/src/config.rs) into more blocks of the INSERT, and a batch of nearly the most bytes, sent as
    the engine sends one, is one part of one block; the same rows in two INSERTs, the control, are two blocks;
  * the upkeep (README, part 6): maintenance/erase_visitors.sql, run as bbc_admin, erases a visitor's rows from two
    months, from the table and through the projection, and keeps the others; the mutation is done and none failed;
    part_log shows the parts it rewrote and query_log the ALTER; maintenance/erased_parts_left.sql fails on a table
    with no erasure (never "0 parts"), also after an UPDATE that names visitor_id, and, right after the erasure,
    lists every part it replaced, still on disk (off it only with the server's cleanup): the set system.parts gives,
    which part_log must come to as well;
    maintenance/server_health.sql gives its 7 checks and counts the engine INSERTs refused above;
  * mutations run: under Railway's limits (CI starts the container with the same 3 GB and 2 CPUs) the server
    shrinks its merge pool by itself, and the DELETE that removes the test rows must still finish.
Standard library only. Exits non-zero at the first failed check, naming it.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

URL = os.environ.get("CH_URL", "http://127.0.0.1:8123")
ROOT = Path(__file__).resolve().parents[1]
PASSWORDS = {"bbc_admin": os.environ.get("CH_ADMIN_PASSWORD", ""), "bbc_engine": os.environ.get("CH_ENGINE_PASSWORD", ""),
             "bbc_reader": os.environ.get("CH_READER_PASSWORD", ""), "default": ""}
VISITOR = "0190a5d2-7c4e-7000-8000-000000000001"
# The day of the valid test rows: yesterday, so they stay inside the table's 13-month TTL whenever the check runs.
DAY = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")

DROP = object()
REFUSED = "refused: "
# Lesson 5.2 of prototype/module5.py: the cases the engine can meet, each a change to one valid row, with what the
# README (part 5.2) says the server does: the value it stores, or REFUSED and the error's name. chDB measured them
# with the same defaults; this checks the server's own image.
INPUT_CASES = [
    ("a field the table does not have", {"utm_term": "x"}, "site", "bbc"),
    ("ts in ISO 8601 with Z", {"ts": "2026-12-08T10:00:00.123Z"}, "ts", "2026-12-08 10:00:00.123"),
    ("ts with an offset (+02:00)", {"ts": "2026-12-08T12:00:00.123+02:00"}, "ts", "2026-12-08 10:00:00.123"),
    ("ts as epoch milliseconds, a number", {"ts": 1796724000123}, "ts", "9999-12-31 23:59:59.000"),
    ("ts as epoch milliseconds, a string", {"ts": "1796724000123"}, "ts", "2026-12-08 10:00:00.123"),
    ("ts null", {"ts": None}, "ts", "1970-01-01 00:00:00.000"),
    ("ts left out", {"ts": DROP}, "ts", "1970-01-01 00:00:00.000"),
    ("ts that is not a time", {"ts": "yesterday"}, "ts", REFUSED + "CANNOT_PARSE_DATETIME"),
    ("category in capitals", {"category": "Money"}, "category", REFUSED + "UNKNOWN_ELEMENT_OF_ENUM"),
    ("passengers 300 (UInt8)", {"passengers": 300}, "passengers", "44"),
    ("site in capitals", {"site": "BBC"}, "site", "BBC"),
    ("page with its query string", {"page": "/flights?gclid=abc"}, "page", "/flights?gclid=abc"),
]


class Refused(Exception):
    """ClickHouse answered with an error: the HTTP status and its message; `name` is the error's name."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"HTTP {status}: {message[:300]}")
        names = re.findall(r"\(([A-Z][A-Z0-9_]{2,})\)", message)
        self.name = names[-1] if names else ""


def ch(user: str, sql: str, body: bytes | None = None, **params: object) -> str:
    """One query over HTTP. With a body, the query goes in the URL and the body is the data (INSERT ... FORMAT)."""
    query = {key: str(value) for key, value in params.items()}
    if body is None:
        data = sql.encode()
    else:
        query["query"] = sql
        data = body
    request = urllib.request.Request(f"{URL}/?{urllib.parse.urlencode(query)}", data=data, method="POST")
    request.add_header("X-ClickHouse-User", user)
    request.add_header("X-ClickHouse-Key", PASSWORDS[user])
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.read().decode()
    except urllib.error.HTTPError as error:
        raise Refused(error.code, error.read().decode().strip()) from None


def refused(user: str, sql: str, body: bytes | None = None, **params: object) -> str:
    """Runs a statement that must fail; returns ClickHouse's message, or stops the check if it succeeded."""
    try:
        ch(user, sql, body, **params)
    except Refused as error:
        return str(error)
    fail(f"{user} was allowed to run: {sql[:80]}")
    return ""


def fail(message: str) -> None:
    print(f"FAIL {message}")
    sys.exit(1)


def ok(message: str) -> None:
    print(f"ok   {message}")


def rows(count: int, start: int = 0) -> bytes:
    """Rows in the shape the engine sends (JSONEachRow; columns left out take their defaults)."""
    lines = []
    for i in range(start, start + count):
        lines.append(json.dumps({
            "event_id": f"0190a5d2-7c4e-7{i:03d}-8000-0000000000{i:02d}", "ts": f"{DAY} 10:00:{i:02d}.000",
            "lag_ms": 120 + i, "site": "bbc", "event": "quote_form_opened" if i % 2 else "page_viewed",
            "category": "product", "visitor_id": VISITOR, "session_id": "0190a5d2-7c4e-7000-8000-0000000000aa",
            "page": "/business-class-flights/london", "pos": "business-class-flights.form.button",
            "source": "google", "medium": "cpc", "device": "desktop", "country": "US", "consent": "granted",
            "ab": ["card_v1"], "build": "ci", "props": '{"seq":%d}' % i}))
    return ("\n".join(lines) + "\n").encode()


def check_migrations() -> None:
    expected = sorted(p.name for p in (ROOT / "schema").glob("*.sql"))
    applied = ch("bbc_admin", "SELECT name FROM bbc._migrations ORDER BY name FORMAT TSV").split()
    if applied != expected:
        fail(f"migrations: applied {applied}, files {expected}")
    ok(f"migrations applied: {', '.join(applied)}")

    engine = ch("bbc_admin", "SELECT engine_full FROM system.tables WHERE database = 'bbc' AND name = 'events' FORMAT TSV")
    for setting in ("default_compression_codec = \\'ZSTD(1)\\'", "ttl_only_drop_parts = 1",
                    "non_replicated_deduplication_window = 1000", "lightweight_mutation_projection_mode = \\'rebuild\\'"):
        if setting not in engine:
            fail(f"bbc.events lacks the setting {setting}: {engine.strip()}")
    create = ch("bbc_admin", "SELECT create_table_query FROM system.tables WHERE database = 'bbc' AND name = 'events' FORMAT TSV")
    if "PROJECTION by_visitor" not in create:
        fail("bbc.events has no projection by_visitor")
    ok("bbc.events has its settings and the projection by_visitor")


def check_users() -> None:
    message = refused("default", "SELECT 1")
    ok(f"default refused from outside the container ({message[:60]}...)")

    # Rows left by an earlier run that stopped half-way would be counted with this run's: remove them first.
    ch("bbc_admin", "DELETE FROM bbc.events WHERE build = 'ci'")

    # A new token per run: the server remembers tokens, so a fixed one would make a second run against the same
    # container store nothing. Within the run, both sends use it, which is the retry being tested.
    token = f"ci-{uuid.uuid4()}"
    for _ in (1, 2):
        ch("bbc_engine", "INSERT INTO bbc.events FORMAT JSONEachRow", rows(4), insert_deduplication_token=token)
    stored = int(ch("bbc_engine", "SELECT count() FROM bbc.events WHERE build = 'ci'"))
    if stored != 4:
        fail(f"the same batch sent twice with one token stored {stored} rows, not 4")
    ok("a batch resent with the same insert_deduplication_token is stored once (4 rows, not 8)")

    refused("bbc_engine", "DROP TABLE bbc.events")
    ok("bbc_engine cannot drop the table")

    if int(ch("bbc_reader", "SELECT count() FROM bbc.events WHERE build = 'ci'")) != 4:
        fail("bbc_reader does not see the 4 rows")
    refused("bbc_reader", "INSERT INTO bbc.events FORMAT JSONEachRow", rows(1, start=10))
    refused("bbc_reader", "DROP TABLE bbc.events")
    ok("bbc_reader reads, and cannot insert or drop")


def check_projection_guard() -> None:
    timeline = ("SELECT ts, event, page, pos FROM bbc.events WHERE visitor_id = {visitor:UUID} ORDER BY ts "
                "SETTINGS force_optimize_projection_name = 'by_visitor' FORMAT TSV")
    got = ch("bbc_engine", timeline, param_visitor=VISITOR).strip().splitlines()
    if len(got) != 4:
        fail(f"the timeline returned {len(got)} rows, not 4")
    message = refused("bbc_engine", timeline.replace("page, pos", "page, props"), param_visitor=VISITOR)
    if "by_visitor" not in message:
        fail(f"asking the timeline for props failed, but not with the projection guard: {message}")
    ok("the timeline reads through the projection, and asking it for props fails loudly")


def header_params(sql: str) -> dict[str, str]:
    """The "-- param name = value" lines; a value may be empty (a funnel step left out), never the next line."""
    return dict(re.findall(r"^--[ \t]*param[ \t]+(\w+)[ \t]*=[ \t]*(.*?)[ \t]*$", sql, flags=re.M))


def check_queries() -> None:
    files = sorted((ROOT / "queries").glob("*.sql"))
    for path in files:
        sql = path.read_text()
        params = header_params(sql)
        try:
            ch("bbc_reader", sql.rstrip().rstrip(";") + "\nFORMAT Null", **{f"param_{k}": v for k, v in params.items()})
        except Refused as error:
            fail(f"queries/{path.name}: {error}")
        ok(f"queries/{path.name} runs as bbc_reader ({len(params)} parameters)")
    if not files:
        ok("no query files yet")

    funnel = (ROOT / "queries" / "funnel.sql").read_text()
    params = {**header_params(funnel), "from": "2020-01-01", "to": "2020-01-07"}
    got = ch("bbc_reader", funnel.rstrip().rstrip(";") + "\nFORMAT TSV", **{f"param_{k}": v for k, v in params.items()})
    if got.split() != ["1", "0", "0", "2", "0", "0", "3", "0", "0"]:
        fail(f"queries/funnel.sql on a period without sessions gave {got!r}, not a row per step with zeros")
    ok("queries/funnel.sql on a period without sessions: a row per step, all zero")


EXPORT_SESSIONS = ROOT / "queries" / "export_sessions.sql"


def check_export_visitor() -> None:
    """queries/export_sessions.sql, as bbc_reader, on a copy of bbc.events: a session gets the cookie's visitor only
    when every event of it carries that visitor; one where consent was withdrawn or given midway, or never given,
    goes as the session's own id. One visitor per session whatever order the rows are read in (CodeRabbit #321)."""
    ch("bbc_admin", "DROP TABLE IF EXISTS bbc.ci_export")
    ch("bbc_admin", "CREATE TABLE bbc.ci_export AS bbc.events")
    visitor = "0190a5d2-7c4e-7000-8000-0000000000a1"
    sessions = {name: f"0190a5d2-7c4e-7000-8000-0000000001{n:02d}" for n, name in
                enumerate(("all with the visitor", "withdrawn midway", "never given", "given midway"), start=1)}
    # (session, the visitor of each of its events, in their order)
    plan = [("all with the visitor", [visitor] * 3),
            ("withdrawn midway", [visitor, visitor, None]),
            ("never given", [None, None]),
            ("given midway", [None, visitor])]
    lines = []
    for s_n, (name, visitors) in enumerate(plan):
        sid = sessions[name]
        for e_n, v in enumerate(visitors):
            lines.append(json.dumps(dict(json.loads(rows(1)), event_id=f"0190a5d2-7c4e-7000-8000-0000000007{s_n}{e_n}",
                                         ts=f"{DAY} 11:00:{e_n:02d}.000", session_id=sid, visitor_id=v or sid)))
    ch("bbc_engine", "INSERT INTO bbc.ci_export FORMAT JSONEachRow", ("\n".join(lines) + "\n").encode())
    sql = EXPORT_SESSIONS.read_text().rstrip().rstrip(";").replace("FROM bbc.events", "FROM bbc.ci_export")
    if "bbc.ci_export" not in sql:
        fail("queries/export_sessions.sql reads another table than bbc.events now")
    params = {"param_site": "bbc", "param_from": DAY, "param_to": DAY, "param_tz": "UTC"}
    answer = ch("bbc_reader", f"SELECT toString(session_id), toString(visitor_id) FROM ({sql}) FORMAT TSV", **params)
    got = dict(line.split("\t") for line in answer.split("\n") if line)
    want = {sessions["all with the visitor"]: visitor, **{sessions[n]: sessions[n] for n in
                                                          ("withdrawn midway", "never given", "given midway")}}
    ch("bbc_admin", "DROP TABLE bbc.ci_export")
    if got != want:
        fail(f"queries/export_sessions.sql gave the visitors {got}, not {want}")
    ok("queries/export_sessions.sql: the visitor only for a session whose every event carries it; the others go as "
       "their own session (withdrawn midway, given midway, never given)")


def check_input() -> None:
    ch("bbc_admin", "DROP TABLE IF EXISTS bbc.ci_input")
    ch("bbc_admin", "DROP TABLE IF EXISTS bbc.ci_ttl")
    ch("bbc_admin", "CREATE TABLE bbc.ci_input AS bbc.events")
    ch("bbc_admin", "ALTER TABLE bbc.ci_input REMOVE TTL")  # a row with a wrong time stays, to be read back
    ch("bbc_admin", "CREATE TABLE bbc.ci_ttl AS bbc.events")
    base = json.loads(rows(1))

    for n, (case, change, column, expected) in enumerate(INPUT_CASES):
        row = dict(base, event_id=f"0190a5d2-7c4e-7000-8000-{500 + n:012d}")
        for key, value in change.items():
            if value is DROP:
                row.pop(key)
            else:
                row[key] = value
        try:
            ch("bbc_engine", "INSERT INTO bbc.ci_input FORMAT JSONEachRow", (json.dumps(row) + "\n").encode())
            got = ch("bbc_engine", f"SELECT toString({column}) FROM bbc.ci_input WHERE event_id = {{id:UUID}} FORMAT TSVRaw",
                     param_id=row["event_id"]).strip()
        except Refused as error:  # noqa: silent — the refusal is the value checked against the README just below
            got = REFUSED + error.name
        if got != expected:
            fail(f"input, {case}: the server gave {got!r}, the README (part 5.2) says {expected!r}")
        ok(f"input, {case}: {got}")

    batch = [json.loads(line) for line in rows(10, start=20).splitlines()]
    batch[6]["cabin"] = "Business"
    before = int(ch("bbc_engine", "SELECT count() FROM bbc.ci_input"))
    name = ""
    try:
        ch("bbc_engine", "INSERT INTO bbc.ci_input FORMAT JSONEachRow", ("\n".join(map(json.dumps, batch)) + "\n").encode())
        fail("input: a batch with one bad row was accepted")
    except Refused as error:  # noqa: silent — the refusal of the whole batch is what this check expects
        name = error.name
    after = int(ch("bbc_engine", "SELECT count() FROM bbc.ci_input"))
    if after != before:
        fail(f"input: the refused batch still stored {after - before} rows")
    ok(f"input, a batch of 10 with one bad row: refused whole ({name}), nothing stored")

    good = dict(base, event_id="0190a5d2-7c4e-7000-8000-000000000600")
    wrong = [dict(base, event_id="0190a5d2-7c4e-7000-8000-000000000601", ts=1796724000123),
             dict(base, event_id="0190a5d2-7c4e-7000-8000-000000000602", ts=None)]
    ch("bbc_engine", "INSERT INTO bbc.ci_ttl FORMAT JSONEachRow", ("\n".join(map(json.dumps, [good, *wrong])) + "\n").encode())
    ch("bbc_admin", "OPTIMIZE TABLE bbc.ci_ttl FINAL")
    kept = ch("bbc_admin", "SELECT toString(event_id) FROM bbc.ci_ttl FORMAT TSVRaw").split()
    if kept != [good["event_id"]]:
        fail(f"input: after OPTIMIZE ... FINAL the TTL table holds {kept}, not only the good row")
    ok("input, the TTL: after a merge only the good row is left; the rows with ts as a number and ts null are gone")

    ch("bbc_admin", "DROP TABLE bbc.ci_input")
    ch("bbc_admin", "DROP TABLE bbc.ci_ttl")


# The rows bbc-engine's checks build (crates/bbc-core/tests/golden.rs writes this file and fails when they change),
# and the INSERT the engine sends with them (crates/bbc-engine/src/sink.rs).
ENGINE_ROWS = ROOT / "tests" / "fixtures" / "engine_rows.jsonl"
MONEY_LOOKUP = ROOT.parent / "crates" / "bbc-engine" / "sql" / "money_lookup.sql"
BATCH_LOOKUP = ROOT.parent / "crates" / "bbc-engine" / "sql" / "batch_lookup.sql"
ENGINE_CONFIG = ROOT.parent / "crates" / "bbc-engine" / "src" / "config.rs"
ENGINE_COLUMNS = ("event_id, ts, lag_ms, site, event, category, visitor_id, session_id, page, pos, source, medium, "
                  "campaign, device, country, consent, ab, build, route_from, route_to, cabin, passengers, props")


def check_engine_rows() -> None:
    """The engine's rows, sent as the engine sends them (bbc_engine, JSONEachRow, its token, no unknown field
    skipped), are stored with every value as built, and the same batch sent again is stored once."""
    want = [json.loads(line) for line in ENGINE_ROWS.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not want:
        fail(f"{ENGINE_ROWS.name} holds no rows")
    ch("bbc_admin", "DROP TABLE IF EXISTS bbc.ci_engine")
    ch("bbc_admin", "CREATE TABLE bbc.ci_engine AS bbc.events")
    body = ENGINE_ROWS.read_bytes()
    for _ in range(2):
        answer = ch("bbc_engine", f"INSERT INTO bbc.ci_engine ({ENGINE_COLUMNS}) FORMAT JSONEachRow", body,
                    insert_deduplication_token="ci-engine-rows", input_format_skip_unknown_fields=0)
        # The engine takes an INSERT as confirmed only by a 2xx with no text, blank space aside (src/sink.rs,
        # CodeRabbit #321).
        if answer.strip():
            fail(f"engine rows: the INSERT answered {answer[:200]!r}, and the engine confirms only an answer with no text")
    got = [json.loads(line) for line in ch(
        "bbc_engine", f"SELECT {ENGINE_COLUMNS} FROM bbc.ci_engine ORDER BY event_id FORMAT JSONEachRow",
        output_format_json_quote_64bit_integers=0).splitlines() if line.strip()]
    if len(got) != len(want):
        fail(f"engine rows: {len(got)} stored for {len(want)} sent twice with one token")
    for stored, sent in zip(got, sorted(want, key=lambda r: r["event_id"])):
        changed = {c: (sent[c], stored[c]) for c in sent if stored.get(c) != sent[c]}
        if changed:
            fail(f"engine rows, {sent['event']}: stored otherwise than built: {changed}")
    check_money_lookup(want)
    check_batch_lookup(want)
    ch("bbc_admin", "DROP TABLE bbc.ci_engine")
    ok(f"engine rows: the {len(want)} rows of bbc-core's checks are stored as built, the batch sent twice once")


def check_money_lookup(rows: list[dict]) -> None:
    """The engine's money lookup (Sink::exists), the file it sends, on bbc.ci_engine as the engine puts ENGINE_TABLE
    in it: a copy sent days later can get another time than the first write (its arrival's, past 7 days), so it must
    find a money event written in another month, by the sort key alone (CodeRabbit #321)."""
    money = next((r for r in rows if r["category"] == "money"), None)
    if money is None:
        fail(f"{ENGINE_ROWS.name} holds no money row for the lookup")
    old = {**money, "event_id": str(uuid.uuid4()), "ts": f"{OLD_DAY} 12:00:00.000"}
    ch("bbc_engine", f"INSERT INTO bbc.ci_engine ({ENGINE_COLUMNS}) FORMAT JSONEachRow", json.dumps(old).encode(),
       insert_deduplication_token=old["event_id"], input_format_skip_unknown_fields=0)
    lookup = statement(MONEY_LOOKUP).replace("bbc.events", "bbc.ci_engine")
    for what, row, want in (("written in another month", old, "1"), ("written today", money, "1"),
                            ("never written", {**money, "event_id": str(uuid.uuid4())}, "0")):
        try:
            got = ch("bbc_engine", lookup, force_primary_key=1, param_site=row["site"], param_event=row["event"],
                     param_id=row["event_id"]).strip()
        except Refused as error:
            fail(f"money lookup, a money event {what}: {error}")
        if got != want:
            fail(f"money lookup, a money event {what}: {got!r}, not {want!r}")
    ok("money lookup: the engine's query finds a money event written in another month, by the sort key, "
       "and nothing for an id never written")


def batch_lookup(rows: list[dict], table: str) -> tuple[str, dict]:
    """The engine's batch lookup (Sink::existing) for these rows, filled as src/sink.rs fills it (batch_lookup): one
    ('<event_id>', '<ts>', <lag_ms>) a row, between commas, and the rows' oldest and newest ts as its bounds."""
    copies = ", ".join(f"('{r['event_id']}', '{r['ts']}', {int(r['lag_ms'])})" for r in rows)
    sql = statement(BATCH_LOOKUP).replace("bbc.events", table).replace("COPIES", copies)
    return sql, {"param_oldest": min(r["ts"] for r in rows), "param_newest": max(r["ts"] for r in rows)}


def moved(ts: str, ms: int) -> str:
    """A ts as the engine writes it, "YYYY-MM-DD hh:mm:ss.fff", moved by `ms`."""
    at = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S.%f") + timedelta(milliseconds=ms)
    return at.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def check_batch_lookup(rows: list[dict]) -> None:
    """The engine's batch lookup on bbc.ci_engine, which holds these rows, run as bbc_engine: each row is found by its
    own copy (its id with its ts and lag_ms, so its arrival). The same events brought again a day later, the page's
    copies after the engine had forgotten their ids, are not: the table's copies of them came at another time, and
    must not stand for a batch that never landed (CodeRabbit #321). Nor is a copy that differs by its ts alone, asked
    for a millisecond before and after the stored one so that the bounds hold it and only the copy can refuse it, nor
    an id never written."""
    later = [{**r, "lag_ms": r["lag_ms"] + 86_400_000} for r in rows]
    other_ts = [{**rows[0], "ts": moved(rows[0]["ts"], -1)}, {**rows[0], "ts": moved(rows[0]["ts"], 1)}]
    for what, asked, want in (("their own copies", rows, {r["event_id"] for r in rows}),
                              ("the same events brought a day later", later, set()),
                              ("one own copy among copies a day later", [rows[0], *later[1:]], {rows[0]["event_id"]}),
                              ("the same id and lag_ms at another ts", other_ts, set()),
                              ("an id never written", [{**rows[0], "event_id": str(uuid.uuid4())}], set())):
        sql, params = batch_lookup(asked, "bbc.ci_engine")
        try:
            got = set(ch("bbc_engine", sql, **params).split())
        except Refused as error:
            fail(f"batch lookup, {what}: {error}")
        if got != want:
            fail(f"batch lookup, {what}: found {sorted(got)}, not {sorted(want)}")
    ok(f"batch lookup: the engine's query finds the {len(rows)} rows by their own copies (id, ts, lag_ms), not the "
       "same events brought a day later, nor a copy a millisecond off, and nothing for an id never written")


def engine_number(name: str) -> int:
    """A number the engine is built with, as crates/bbc-engine/src/config.rs gives it: `pub const N: T = 8 << 20;`."""
    found = re.search(rf"^pub const {name}: \w+ = ([0-9_]+)(?: << ([0-9]+))?;$", ENGINE_CONFIG.read_text(), re.M)
    if found is None:
        fail(f"config.rs no longer gives {name} as `pub const {name}: <type> = <number>[ << <bits>];`")
    number = int(found[1].replace("_", ""))
    return number << int(found[2]) if found[2] else number


BLOCK_SETTINGS = ("input_format_parallel_parsing", "min_chunk_bytes_for_parallel_parsing", "max_insert_block_size",
                  "max_insert_block_size_bytes")


def block_cuts(batch_bytes: int, batch_rows: int, settings: dict[str, int]) -> list[str]:
    """What, by these settings, cuts a batch of these bytes (its JSONEachRow) and rows into more blocks of the INSERT.
    ClickHouse's docs ("Transactional (ACID) support") promise one block under max_insert_block_size rows and, while
    parallel parsing is on, under min_chunk_bytes_for_parallel_parsing bytes; max_insert_block_size_bytes, when set,
    cuts by the block's size in memory, which the engine does not count."""
    cuts = []
    if batch_rows >= settings["max_insert_block_size"]:
        cuts.append(f"{batch_rows} rows, max_insert_block_size {settings['max_insert_block_size']}")
    if settings["input_format_parallel_parsing"] and batch_bytes >= settings["min_chunk_bytes_for_parallel_parsing"]:
        cuts.append(f"{batch_bytes} bytes, min_chunk_bytes_for_parallel_parsing "
                    f"{settings['min_chunk_bytes_for_parallel_parsing']}")
    if settings["max_insert_block_size_bytes"]:
        cuts.append(f"max_insert_block_size_bytes {settings['max_insert_block_size_bytes']}, not 0")
    return cuts


def blocks(table: str) -> tuple[int, int, int]:
    """(active parts, rows, blocks) of a table of its own: an INSERT's block is a part with one block number, and a
    merge keeps the numbers of the parts it took."""
    got = ch("bbc_admin", "SELECT count(), sum(rows), max(max_block_number) - min(min_block_number) + 1 "
             "FROM system.parts WHERE database = 'bbc' AND table = {table:String} AND active FORMAT TSV",
             param_table=table)
    parts, rows, numbers = map(int, got.split())
    return parts, rows, numbers


def check_one_block() -> None:
    """A batch of the engine's most bytes and rows stays one block of the INSERT, so one part, written whole or not at
    all, which the retry's lookup leans on (lanes.rs, CodeRabbit #321): the server's settings, as bbc_engine has them,
    cut no such batch, and a batch of nearly the most bytes, one month's rows sent as the engine sends one, is one part
    of one block. Controls: a batch of a whole parsing chunk is said to be cut, and the same rows in two INSERTs are
    two blocks, so neither measure passes everything."""
    batch_bytes, batch_rows = engine_number("BATCH_BYTES"), engine_number("MAX_BATCH_ROWS")
    got = ch("bbc_engine", "SELECT " + ", ".join(f"toUInt64(getSetting('{name}'))" for name in BLOCK_SETTINGS)
             + " FORMAT TSV")
    settings = dict(zip(BLOCK_SETTINGS, map(int, got.split())))
    cuts = block_cuts(batch_bytes, batch_rows, settings)
    if cuts:
        fail(f"one block: the server, as bbc_engine has it, cuts a batch of the engine's most: {cuts}")
    chunk = settings["min_chunk_bytes_for_parallel_parsing"]
    if not block_cuts(chunk, batch_rows, {**settings, "input_format_parallel_parsing": 1}):
        fail("one block, control: a batch of a whole parsing chunk is not said to be cut: the reading proves nothing")
    # The engine's own rows (bbc-core's, from the fixture) with ids of their own, all on DAY, as many as fit.
    shapes = [json.loads(line) for line in ENGINE_ROWS.read_text(encoding="utf-8").splitlines() if line.strip()]
    lines, size = [], 0
    while True:
        n = len(lines)
        row = {**shapes[n % len(shapes)], "event_id": str(uuid.uuid4()),
               "ts": f"{DAY} 10:{n // 60_000 % 60:02d}:{n // 1000 % 60:02d}.{n % 1000:03d}"}
        line = (json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
        if size + len(line) > batch_bytes or n == batch_rows:
            break
        lines.append(line)
        size += len(line)
    half = len(lines) // 2
    for table, inserts in (("ci_block", [b"".join(lines)]),
                           ("ci_block_two", [b"".join(lines[:half]), b"".join(lines[half:])])):
        ch("bbc_admin", f"DROP TABLE IF EXISTS bbc.{table}")
        ch("bbc_admin", f"CREATE TABLE bbc.{table} AS bbc.events")
        for body in inserts:
            ch("bbc_engine", f"INSERT INTO bbc.{table} ({ENGINE_COLUMNS}) FORMAT JSONEachRow", body,
               insert_deduplication_token=f"ci-block-{uuid.uuid4()}", input_format_skip_unknown_fields=0)
    one, two = blocks("ci_block"), blocks("ci_block_two")
    if one != (1, len(lines), 1):
        fail(f"one block: a batch of {size} bytes and {len(lines)} rows, sent as the engine sends one, came to "
             f"{one[0]} parts and {one[1]} rows from {one[2]} blocks, not one part of one block")
    if two[1:] != (len(lines), 2):
        fail(f"one block, control: the same rows in two INSERTs came to {two[1]} rows from {two[2]} blocks, not 2: "
             "the count of blocks proves nothing")
    for table in ("ci_block", "ci_block_two"):
        ch("bbc_admin", f"DROP TABLE bbc.{table}")
    ok(f"one block: as bbc_engine has them, the server's settings ({settings}) cut no batch of the engine's most "
       f"({batch_bytes} bytes, {batch_rows} rows), and a batch of {size} bytes and {len(lines)} rows of one month, "
       "sent as the engine sends one, is one part of one block; the same rows in two INSERTs, two blocks")


ERASED = "0190a5d2-7c4e-7000-8000-0000000000e1"
# What erased_parts_left.sql takes for an erasure in system.mutations: erase_visitors.sql's DELETE, nothing else.
ERASURE = "match(command, '^[(]?DELETE WHERE visitor_id[^a-zA-Z0-9_]')"
KEPT = "0190a5d2-7c4e-7000-8000-0000000000e2"
SESSION_OF = {ERASED: "0190a5d2-7c4e-7000-8000-0000000005e1", KEPT: "0190a5d2-7c4e-7000-8000-0000000005e2"}
# Another month than DAY, inside the 13-month TTL: the erasure must reach every partition that holds the visitor.
OLD_DAY = (datetime.now(timezone.utc) - timedelta(days=40)).strftime("%Y-%m-%d")
SERVER_HEALTH = ("parts_in_a_partition", "mutations_running_over_1h", "mutations_failing", "disk_free_share",
                 "engine_inserts_failed", "queries_over_10s", "oldest_row_months")


def statement(path: Path) -> str:
    """The first statement of a maintenance file, without its comments."""
    text = "\n".join(line for line in path.read_text().splitlines() if not line.lstrip().startswith("--"))
    return text.split(";")[0].strip()


def server_health_run() -> tuple[str, dict]:
    """maintenance/server_health.sql as it is run here, and its parameters."""
    sql = (ROOT / "maintenance" / "server_health.sql").read_text()
    return sql.rstrip().rstrip(";") + "\nFORMAT JSONEachRow", {f"param_{k}": v for k, v in header_params(sql).items()}


def engine_inserts_failed() -> float:
    """server_health.sql's count of the engine's refused INSERTs, as it stands now."""
    run, params = server_health_run()
    lines = [json.loads(line) for line in ch("bbc_admin", run, **params).splitlines() if line.strip()]
    return next(r["value"] for r in lines if r["name"] == "engine_inserts_failed")


def eventually(what: str, sql: str, done, seconds: int = 40, **params: object) -> str:
    """query_log and part_log reach their tables every 7.5 s, and bbc_admin may not flush them: wait for the rows."""
    deadline = time.monotonic() + seconds
    while True:
        got = ch("bbc_admin", sql, **params).strip()
        if done(got):
            return got
        if time.monotonic() > deadline:
            fail(f"{what}: still {got!r} after {seconds} s")
        time.sleep(1)


# bbc_admin may not run SYSTEM FLUSH LOGS. A log reaches its table in order, its whole queue at a time: once a mark of
# this run's own is in the table, so is everything the log took before it (CodeRabbit #321). Waiting an interval
# proves less: a flush can come late.
def query_log_flushed() -> None:
    """Every query that ended before this call is in system.query_log: a query of this run's, by its id, is."""
    mark = f"ci-mark-{uuid.uuid4()}"
    ch("bbc_admin", "SELECT 1 FORMAT TSV", query_id=mark)
    eventually("query_log: this run's mark", "SELECT count() FROM system.query_log WHERE event_date >= yesterday() "
               "AND query_id = {mark:String} FORMAT TSV", lambda got: int(got or 0) >= 1, param_mark=mark)


def part_log_flushed() -> None:
    """Every part written before this call is in system.part_log: a part of this run's, in a table of its own, is."""
    table = f"ci_mark_{uuid.uuid4().hex}"
    ch("bbc_admin", f"CREATE TABLE bbc.{table} (n UInt8) ENGINE = MergeTree ORDER BY n")
    ch("bbc_admin", f"INSERT INTO bbc.{table} FORMAT TSV", b"1\n")
    eventually("part_log: this run's mark", "SELECT count() FROM system.part_log WHERE event_date >= yesterday() "
               "AND database = 'bbc' AND table = {table:String} AND event_type = 'NewPart' FORMAT TSV",
               lambda got: int(got or 0) >= 1, param_table=table)
    ch("bbc_admin", f"DROP TABLE bbc.{table}")


def check_maintenance(failed_before: float) -> None:
    since = ch("bbc_admin", "SELECT now() - 1 FORMAT TSV").strip()
    parts_left = statement(ROOT / "maintenance" / "erased_parts_left.sql")
    if parts_left.count(ERASURE) != 1 or parts_left.count("table = 'events'") != 2:
        fail("erased_parts_left.sql no longer reads system.parts and system.mutations of bbc.events as this check "
             f"expects, with {ERASURE}")
    # No erasure: the file must fail and say why, never answer "0 parts left" (CodeRabbit #321). On a table of its
    # own, a copy of bbc.events: system.mutations keeps this check's erasure of bbc.events from an earlier run on the
    # same server, and a copy made now has no history. First with no mutation at all, then with mutations that are
    # no erasure: an UPDATE that names visitor_id in its WHERE and a DELETE by another column (bbc_admin may send
    # both). Neither may stand in for the erasure.
    ch("bbc_admin", "DROP TABLE IF EXISTS bbc.ci_no_erasure")
    ch("bbc_admin", "CREATE TABLE bbc.ci_no_erasure AS bbc.events")
    on_copy = parts_left.replace("table = 'events'", "table = 'ci_no_erasure'")
    for what, mutation in (
            ("with no mutation", None),
            ("after an UPDATE that names visitor_id", f"UPDATE build = 'ci' WHERE visitor_id IN ['{ERASED}']"),
            ("after a DELETE by another column", "DELETE WHERE page = 'visitor_id'")):
        if mutation:
            ch("bbc_admin", f"ALTER TABLE bbc.ci_no_erasure {mutation} SETTINGS mutations_sync = 2")
        message = refused("bbc_admin", on_copy)
        if "no erasure left" not in message:
            fail(f"erased_parts_left.sql {what} failed for another reason: {message}")
    kept = ch("bbc_admin", "SELECT count() FROM system.mutations WHERE database = 'bbc' AND table = 'ci_no_erasure' "
                           "AND position(command, 'visitor_id') > 0 FORMAT TSV").strip()
    if kept != "2":
        fail(f"system.mutations holds {kept} of the copy's 2 mutations that name visitor_id: the refusals above "
             "prove nothing")
    ch("bbc_admin", "DROP TABLE bbc.ci_no_erasure")
    ok("erased_parts_left.sql as bbc_admin, on a table with no erasure: it fails and says why, never 0 parts; "
       "an UPDATE that names visitor_id and a DELETE by another column are no erasure")
    base = json.loads(rows(1))
    sent = [dict(base, event_id=f"0190a5d2-7c4e-7000-8000-{700 + n:012d}", visitor_id=visitor,
                 session_id=SESSION_OF[visitor], ts=f"{day} 11:00:{n:02d}.000")
            for n, (visitor, day) in enumerate([(ERASED, DAY), (ERASED, DAY), (ERASED, OLD_DAY), (ERASED, OLD_DAY),
                                                (KEPT, DAY), (KEPT, OLD_DAY)])]
    ch("bbc_engine", "INSERT INTO bbc.events FORMAT JSONEachRow", ("\n".join(map(json.dumps, sent)) + "\n").encode(),
       insert_deduplication_token=f"ci-erase-{uuid.uuid4()}")
    months = sorted({DAY[:7].replace("-", ""), OLD_DAY[:7].replace("-", "")})

    # The projection's own data, as erase_visitors.sql's proof reads it: force_optimize_projection_name fails when the
    # optimizer keeps the table, which it does once a small table no longer holds the visitor. Read before the
    # erasure too: a 0 after it proves something only if the projection held the rows.
    in_projection = ("SELECT count() FROM mergeTreeProjection(bbc, events, by_visitor) WHERE visitor_id = {v:UUID}")
    held = int(ch("bbc_admin", in_projection, param_v=ERASED))
    if held != 4:
        fail(f"before the erasure the projection holds {held} of the visitor's 4 rows: its read proves nothing")
    ch("bbc_admin", statement(ROOT / "maintenance" / "erase_visitors.sql"), param_visitors=f"['{ERASED}']")
    count = "SELECT count() FROM bbc.events WHERE visitor_id = {v:UUID}"
    left = int(ch("bbc_reader", count, param_v=ERASED))
    through = int(ch("bbc_admin", in_projection, param_v=ERASED))
    kept = int(ch("bbc_reader", count, param_v=KEPT))
    if (left, through, kept) != (0, 0, 2):
        fail(f"erase_visitors.sql left {left} rows of the visitor, {through} through the projection, and kept {kept} "
             "of the other's 2")
    ok(f"erase_visitors.sql as bbc_admin: the visitor's 4 rows in {len(months)} months gone, from the table and "
       "from the projection's own data (4 there before); the other visitor's 2 kept")
    # Gone from the queries is not gone from the disk: the parts the mutation replaced are all still there, inactive,
    # until the server deletes them (old_parts_lifetime, 480 s). erased_parts_left.sql lists them (CodeRabbit #321);
    # once part_log has the erasure's rewrites, below, every part it replaced must be on that list.
    on_disk = json.loads(ch("bbc_admin", parts_left + "\nFORMAT JSONEachRow"))
    if int(on_disk["parts_left"]) == 0:
        fail(f"erased_parts_left.sql right after the erasure gave {on_disk}: the replaced parts should still be on disk")

    mutation = ch("bbc_admin", f"""SELECT is_done, latest_fail_reason = '' FROM system.mutations
        WHERE database = 'bbc' AND table = 'events' AND {ERASURE}
        ORDER BY create_time DESC LIMIT 1 FORMAT TSV""").split()
    if mutation != ["1", "1"]:
        fail(f"the erasure's mutation is not done, or failed: {mutation}")
    version = ch("bbc_admin", f"""SELECT max(block_numbers.number[1]) FROM system.mutations
        WHERE database = 'bbc' AND table = 'events' AND {ERASURE} FORMAT TSV""").strip()
    # The parts it replaced, from system.parts alone, where they stay until the cleanup: a part the mutation wrote keeps
    # the name of the one it came from (partition, blocks, level) with the erasure's version, and that one is the
    # newest part of that name below the version (older ones were replaced by earlier mutations; a merge after the
    # erasure writes a name of its own). part_log reaches its table every 7.5 s (config.d) or later, and a set read
    # from it alone could lack a part still in its queue, which the comparison with on_disk would never see
    # (CodeRabbit #321): part_log must come to this same set, and on_disk must hold all of it.
    reference = json.loads(ch("bbc_admin", """SELECT arraySort(groupArray(name)) AS parts FROM (
        SELECT argMax(name, data_version) AS name FROM system.parts
        WHERE database = 'bbc' AND table = 'events' AND data_version < {v:UInt64}
            AND (partition_id, min_block_number, max_block_number, level) IN (
                SELECT partition_id, min_block_number, max_block_number, level FROM system.parts
                WHERE database = 'bbc' AND table = 'events' AND data_version = {v:UInt64})
        GROUP BY partition_id, min_block_number, max_block_number, level) FORMAT JSONEachRow""",
        param_v=version))["parts"]
    if not all(any(p.startswith(m + "_") for p in reference) for m in months):
        fail(f"system.parts gives {reference} as the parts the erasure replaced: none of a month it erased, {months}")
    part_log_flushed()
    rewritten = eventually("part_log: the parts the erasure rewrote", f"""SELECT arraySort(groupUniqArray(partition_id))
        FROM system.part_log WHERE database = 'bbc' AND table = 'events' AND event_type = 'MutatePart'
        AND event_time >= '{since}' FORMAT TSV""", lambda got: all(m in got for m in months))
    # The erasure's own DELETE: the copy's UPDATE above names visitor_id too, and is no ALTER of the erasure.
    logged = eventually("query_log: the erasure's ALTER", f"""SELECT count() FROM system.query_log
        WHERE event_time >= '{since}' AND type = 'QueryFinish' AND user = 'bbc_admin' AND query_kind = 'Alter'
        AND position(query, 'DELETE WHERE visitor_id IN') > 0 FORMAT TSV""", lambda got: int(got or 0) >= 1)
    ok(f"the mutation is done and none failed; part_log has the parts it rewrote ({rewritten}), query_log the ALTER "
       f"({logged})")
    eventually(f"part_log: the parts the erasure replaced, as system.parts gives them ({reference})", f"""SELECT
        arraySort(groupUniqArrayArray(merged_from)) AS parts FROM system.part_log WHERE database = 'bbc'
        AND table = 'events' AND event_type = 'MutatePart' AND event_time >= '{since}'
        AND endsWith(part_name, '_{version}') FORMAT JSONEachRow""",
        lambda got: bool(got) and json.loads(got)["parts"] == reference)
    missing = sorted(set(reference) - set(on_disk["parts"]))
    if missing:
        fail(f"erased_parts_left.sql right after the erasure listed {on_disk['parts']}, not the replaced {missing}")
    ok(f"erased_parts_left.sql as bbc_admin, right after: all {len(reference)} parts the erasure replaced "
       f"(system.parts, and part_log the same) still on disk, {on_disk['parts_left']} parts and "
       f"{on_disk['rows_in_them']} rows in all; off it only with the server's cleanup, as the README says")

    run, params = server_health_run()
    # The refused INSERTs of check_input (two cases and the batch) were bbc_engine's: the health counts them, three
    # more than before this run's input checks. An earlier run on the same server counted its own, and they stay in
    # query_log: three in all would pass before this run's reach it (CodeRabbit #321).
    got = eventually("server_health.sql: this run's refused INSERTs of the engine", run, lambda out: any(
        json.loads(line)["name"] == "engine_inserts_failed" and json.loads(line)["value"] >= failed_before + 3
        for line in out.splitlines() if line.strip()), **params)
    health = {r["name"]: r for r in map(json.loads, filter(str.strip, got.splitlines()))}
    if sorted(health) != sorted(SERVER_HEALTH):
        fail(f"server_health.sql gave the checks {sorted(health)}, not {sorted(SERVER_HEALTH)}")
    must = {"engine_inserts_failed": "look", "mutations_failing": "ok", "mutations_running_over_1h": "ok",
            "parts_in_a_partition": "ok", "oldest_row_months": "ok", "queries_over_10s": "ok"}
    wrong = {k: health[k] for k, v in must.items() if health[k]["verdict"] != v}
    if wrong:
        fail(f"server_health.sql: {wrong}")
    ok("server_health.sql as bbc_admin: " + ", ".join(f"{k} {health[k]['value']:g} {health[k]['verdict']}"
                                                     for k in SERVER_HEALTH))


def check_mutations() -> None:
    pool = ch("bbc_admin", "SELECT value FROM system.metrics WHERE metric = 'BackgroundMergesAndMutationsPoolSize'").strip()
    if not pool:
        fail("system.metrics has no BackgroundMergesAndMutationsPoolSize")
    ch("bbc_admin", "DELETE FROM bbc.events WHERE build = 'ci'")
    left = int(ch("bbc_reader", "SELECT count() FROM bbc.events WHERE build = 'ci'"))
    pending = int(ch("bbc_admin", "SELECT count() FROM system.mutations WHERE database = 'bbc' AND table = 'events' AND NOT is_done"))
    if left or pending:
        fail(f"the DELETE left {left} rows and {pending} unfinished mutations (merge pool of {pool} tasks)")
    ok(f"the DELETE of the test rows ran as a mutation, with the server's merge pool of {pool} tasks")


def main() -> None:
    host = urllib.parse.urlparse(URL).hostname
    if host not in ("127.0.0.1", "localhost", "::1"):
        fail(f"this check writes test rows; run it only against a throwaway server on localhost, not {host}")
    for user, password in PASSWORDS.items():
        if user != "default" and len(password) < 24:
            fail(f"set the password variables first: {user} has none of 24+ characters")
    check_migrations()
    check_users()
    check_projection_guard()
    check_queries()
    check_export_visitor()
    # The engine's refused INSERTs before this run's own, which check_input makes: none of this run's, whose INSERTs so
    # far all land, and an earlier run's on the same server. Those are read once query_log holds all of them: one
    # still in its queue would reach the table after this count and pass for one of this run's (CodeRabbit #321).
    query_log_flushed()
    failed_before = engine_inserts_failed()
    check_input()
    check_engine_rows()
    check_one_block()
    check_maintenance(failed_before)
    check_mutations()
    print("all checks passed")


if __name__ == "__main__":
    main()
