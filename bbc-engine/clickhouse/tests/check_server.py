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
    row per step even for a period without sessions;
  * imperfect rows (README, part 5.2): what bbc_engine's INSERT does with each case the engine can meet, the value
    stored or the error, as the README says; a batch with one bad row is refused whole; and the TTL deletes a row
    whose time came out wrong. The rows go to copies of bbc.events, dropped at the end;
  * the engine's rows (tests/fixtures/engine_rows.jsonl, built by bbc-core's checks): sent as the engine sends
    them, stored with every value as built, and stored once when the batch is sent again with its token;
  * mutations run: under Railway's limits (CI starts the container with the same 3 GB and 2 CPUs) the server
    shrinks its merge pool by itself, and the DELETE that removes the test rows must still finish.
Standard library only. Exits non-zero at the first failed check, naming it.
"""

from __future__ import annotations

import json
import os
import re
import sys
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
        ch("bbc_engine", f"INSERT INTO bbc.ci_engine ({ENGINE_COLUMNS}) FORMAT JSONEachRow", body,
           insert_deduplication_token="ci-engine-rows", input_format_skip_unknown_fields=0)
    got = [json.loads(line) for line in ch(
        "bbc_engine", f"SELECT {ENGINE_COLUMNS} FROM bbc.ci_engine ORDER BY event_id FORMAT JSONEachRow",
        output_format_json_quote_64bit_integers=0).splitlines() if line.strip()]
    if len(got) != len(want):
        fail(f"engine rows: {len(got)} stored for {len(want)} sent twice with one token")
    for stored, sent in zip(got, sorted(want, key=lambda r: r["event_id"])):
        changed = {c: (sent[c], stored[c]) for c in sent if stored.get(c) != sent[c]}
        if changed:
            fail(f"engine rows, {sent['event']}: stored otherwise than built: {changed}")
    ch("bbc_admin", "DROP TABLE bbc.ci_engine")
    ok(f"engine rows: the {len(want)} rows of bbc-core's checks are stored as built, the batch sent twice once")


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
    check_input()
    check_engine_rows()
    check_mutations()
    print("all checks passed")


if __name__ == "__main__":
    main()
