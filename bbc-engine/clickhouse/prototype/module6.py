"""Module 6 of the ClickHouse course ("Upkeep"), run on module 3's data with a known answer.

Every number in ../README.md, part 6, comes from this file. One embedded ClickHouse (chDB), from scratch:
  0. Module 3's 160k sessions and 2.4M events in events v2, with real-size props (module 4).
  1. Lesson 6.1, the TTL: rows of 15, 14, 13 and 12 months ago and of last month, in two copies of the table: one
     as designed (a part goes whole, ttl_only_drop_parts = 1), one that rewrites parts. What is left after the
     merges, and how old it is.
  2. Lesson 6.2, erasing visitors: ALTER ... DELETE with mutations_sync = 2 for one visitor, for ten one by one and
     for ten at once, and the lightweight DELETE: what each rewrites and costs, and whether the rows are gone from the
     table, from the projection and from the disk; and an erasure sent while an earlier mutation still runs.
  3. Lesson 6.3, the system tables chDB has (parts, parts_columns, mutations, disks, merge_tree_settings): what the
     table costs per column, its parts per partition, the limits on inserts. chDB has no query_log or part_log: CI
     reads both on the server's image (../tests/check_server.py, check_maintenance).
  4. Lesson 6.4, the data's health (../queries/data_health.sql): why it counts sessions, not events; simulated whole
     29-day histories for the odds of a false alarm and of finding a fault (for `repeated`, the day's sessions and
     its history drawn alike), judged by the verdict read from the file, and `silent`'s odds worked out exactly;
     a repeat with one very heavy session, through the whole file; the real
     incident replayed (the call tag silent from 26 Nov) and four more faults planted on one day, each found; 28 clean
     days, none flagged.

Run:  pip install chdb numpy pyarrow  &&  python -I module6.py [--sessions 160000] [--out results-module6.json]
Nothing here touches a real database; it only writes a temporary directory. Exits 1 if a check fails.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import shutil
import sys
import tempfile
import time
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from chdb import session as chs

sys.path.insert(0, str(Path(__file__).resolve().parent))  # python -I leaves the script's folder off sys.path
import module1 as m1  # noqa: E402
import module3 as m3  # noqa: E402
import module4 as m4  # noqa: E402

HEALTH = Path(__file__).resolve().parents[1] / "queries" / "data_health.sql"
CHECKS = m3.CHECKS
check, q, one, rows = m3.check, m3.q, m3.one, m3.rows
# The last whole day of module 3's data (its sessions start before 2026-12-08 00:00).
LAST_FULL_DAY = date(2026, 12, 7)


def query(s: chs.Session, sql: str, **params: object):
    return s.query(sql, "TSV", params={k: str(v) for k, v in params.items()}) if params else s.query(sql, "TSV")


def timed(s: chs.Session, sql: str, **params: object) -> float:
    t0 = time.perf_counter()
    query(s, sql, **params)
    return round(time.perf_counter() - t0, 3)


def parts(s: chs.Session, table: str) -> dict[str, dict]:
    return {p["name"]: p for p in rows(s, f"""SELECT name, partition, rows, bytes_on_disk, has_lightweight_delete
        FROM system.parts WHERE active AND database = 'bbc' AND table = '{table}'""")}


def copy_of_events(s: chs.Session, table: str) -> None:
    q(s, f"CREATE TABLE bbc.{table} AS bbc.events")
    q(s, f"INSERT INTO bbc.{table} SELECT * FROM bbc.events")
    q(s, f"OPTIMIZE TABLE bbc.{table} FINAL")


# ---------------------------------------------------------------- 1. lesson 6.1: the TTL

MONTHS_BACK = [15, 14, 13, 12, 1]
# The background waits merge_with_ttl_timeout (4 hours by default) between two TTL merges of a partition: the copies
# here wait one second, and the lesson polls until the background is done, at most this long.
TTL_WAIT_S = 60
# The live TTL's time, its expression before DELETE. A row is gone once that time is at most now(): the server's own
# rule, which chDB shows (a merge in the very second a row's time comes takes it, the row of the next second stays).
EXPIRY = re.fullmatch(r"(.+?)\s+DELETE", m3.LIVE_TTL).group(1)
# The rows of the month 13 back meant to stay must outlive the lesson: the background's wait and the checks after it,
# KEEP_S from their INSERT. EDGE_S is the INSERTs' own time, from the moment the lesson plans them.
EDGE_S = 10
KEEP_S = TTL_WAIT_S + EDGE_S


def expiry(ts: str) -> str:
    """When the live TTL takes a row whose time is `ts`."""
    return re.sub(r"\bts\b", lambda _: ts, EXPIRY)


def taken(ts: str = "ts", now: str = "now()") -> str:
    """Whether the live TTL has taken that row by `now`, by its own rule."""
    return f"({expiry(ts)}) <= {now}"


def ttl_room(s: chs.Session, now: str = "now('UTC')") -> dict:
    """At `now`: seconds to the latest time the TTL takes a row of the month 13 back (that month's last second), and
    seconds left in this month."""
    return rows(s, f"""WITH toDateTime({now}, 'UTC') AS n,
            toDateTime64(toStartOfMonth(n - INTERVAL 12 MONTH), 3, 'UTC') - toIntervalMillisecond(1) AS m_last
        SELECT toString(n) AS now, toInt32(dateDiff('second', n, {expiry('m_last')})) AS room_s,
            toInt32(dateDiff('second', n, toDateTime(toStartOfMonth(n) + INTERVAL 1 MONTH, 'UTC'))) AS month_left_s""")[0]


def month_13_plan(s: chs.Session, now: str = "now('UTC')") -> dict:
    """What lesson 6.1 does with the month 13 back at `now`. In a month's last KEEP_S + EDGE_S seconds it first waits
    for the next month (`wait_s`): the rows meant to stay would go before the lesson ends, and so would month 12's
    first. Then the month is split, part gone and part kept, if the TTL keeps any of it long enough. Otherwise the TTL
    has taken it whole and no month is partly expired: on the 31st after a 30-day month (the last row of November 2025
    goes on 30 December 2026), on 29–31 March after a 28-day February, and in the last seconds of such a month's last
    day; none of that passes by waiting."""
    room = ttl_room(s, now)
    wait_s = room["month_left_s"] + 1 if room["month_left_s"] <= KEEP_S + EDGE_S else 0
    if wait_s:
        room = ttl_room(s, f"toDateTime({now}, 'UTC') + toIntervalSecond({wait_s})")
    return {**room, "wait_s": wait_s, "split": room["room_s"] >= KEEP_S + EDGE_S}


def month_ts(m: int, split: bool = True, now: str = "now('UTC')") -> str:
    """The time given to a row of the month `m` months back. Any month but the 13th: anywhere in it. The month 13 back
    is the one the TTL ends in: each of its rows first gets the time the TTL takes it, `ends`, and its time is `ends`
    - 13 months. Split, half end between this month's start and `now`, already gone, and half end KEEP_S after `now`
    at the earliest and no later than the TTL takes the month's last second: they stay until the lesson ends. So the
    month is partly expired by the TTL's own rule, on the 1st at 00:00:00 too (CodeRabbit #321: its first rows end
    exactly then, gone in that second), and on the last day of a month longer than this one, when `now() - INTERVAL
    13 MONTH` says the month still runs past its rows. Not split (month_13_plan), all its rows end before `now`."""
    n = f"toDateTime({now}, 'UTC')"
    start = f"toDateTime64(toStartOfMonth({n} - INTERVAL {m} MONTH), 3, 'UTC')"
    end = f"toDateTime64(toStartOfMonth({n} - INTERVAL {m - 1} MONTH), 3, 'UTC')"
    if m != 13:
        return f"{start} + toIntervalMillisecond(cityHash64(event_id, {m}) % dateDiff('millisecond', {start}, {end}))"
    this_month = f"toDateTime64(toStartOfMonth({n}), 3, 'UTC')"
    gone = (f"{this_month} + toIntervalMillisecond(cityHash64(event_id, 13) "
            f"% greatest(1, dateDiff('millisecond', {this_month}, {n})))")
    first = f"(toDateTime64({n}, 3, 'UTC') + toIntervalSecond({KEEP_S}))"
    last = f"toDateTime64({expiry(f'({end} - toIntervalMillisecond(1))')}, 3, 'UTC')"
    kept = (f"least({last}, {first} + toIntervalMillisecond(cityHash64(event_id, 13) "
            f"% greatest(1, dateDiff('millisecond', {first}, {last}))))")
    ends = f"if(cityHash64(event_id, 7) % 2 = 0, {gone}, {kept})" if split else gone
    return f"({ends}) - INTERVAL 13 MONTH"


def by_month(s: chs.Session, table: str) -> list[dict]:
    """Each month's rows, and how many of them the TTL has taken by now, by its own rule."""
    return rows(s, f"""SELECT toString(_partition_id) AS month, count() AS rows_now,
        countIf({taken()}) AS older_than_13_months
        FROM bbc.{table} GROUP BY month ORDER BY month""")


# The calendar's edges, as lesson 6.1 meets them, with whether the month 13 back splits there: the first second of a
# month, the last seconds of one (the lesson waits for the next), the last day of a month longer than the one 13 back
# (and the reverse), 29–31 March after a 28-day February and after a leap one.
EDGE_DAYS = [("2027-01-01 00:00:00", True), ("2027-01-01 00:00:01", True), ("2027-01-31 23:58:30", True),
             ("2027-01-31 23:59:59", True), ("2027-02-28 11:00:00", True), ("2027-03-15 12:00:00", True),
             ("2027-03-29 08:00:00", False), ("2027-03-31 23:00:00", False), ("2027-03-31 23:59:00", True),
             ("2026-12-30 23:59:30", False), ("2026-12-31 12:00:00", False), ("2028-03-29 12:00:00", False),
             ("2029-03-29 12:00:00", True), ("2029-03-30 12:00:00", False)]


def split_on_edge_days(s: chs.Session) -> list[dict]:
    """Lesson 6.1's month 13 back as it would be on each of EDGE_DAYS, 1,000 rows: in that month, the part meant to
    stay ending KEEP_S after the INSERT at the earliest, and split exactly where the TTL allows it."""
    out = []
    for at, splits in EDGE_DAYS:
        plan = month_13_plan(s, f"toDateTime('{at}', 'UTC')")
        n = f"toDateTime('{plan['now']}', 'UTC')"
        got = rows(s, f"""SELECT count() AS n, countIf(toYYYYMM(ts) = toYYYYMM({n} - INTERVAL 13 MONTH)) AS in_month,
            countIf({taken('ts', n)}) AS gone,
            countIf(NOT {taken('ts', n)} AND {expiry('ts')} < {n} + toIntervalSecond({KEEP_S})) AS kept_too_short
            FROM (SELECT {month_ts(13, plan['split'], n)} AS ts
                  FROM (SELECT generateUUIDv4(number) AS event_id FROM numbers(1000)))""")[0]
        good = (plan["split"] == splits and got["in_month"] == got["n"] and got["kept_too_short"] == 0
                and (0 < got["gone"] < got["n"] if splits else got["gone"] == got["n"]))
        out.append({"at": at, "lesson_at": plan["now"], "split": plan["split"], **got, "ok": good})
    return out


def lesson_ttl(s: chs.Session) -> dict:
    edges = split_on_edge_days(s)
    check("6.1 the month 13 back splits around the TTL wherever the calendar allows it, and is wholly gone where not "
          f"({len(edges)} edge days)", all(e["ok"] for e in edges), [e for e in edges if not e["ok"]] or edges)
    plan = month_13_plan(s)
    if plan["wait_s"]:
        time.sleep(plan["wait_s"])
        plan = month_13_plan(s)
    split = plan["split"]
    out: dict = {"now": one(s, "SELECT toString(now())"), "month_13_back": plan, "edge_days": edges, "tables": {}}
    for table, drop_whole in (("ttl_drop", 1), ("ttl_rewrite", 0)):
        # bbc.events carries no TTL (module3.LIVE_TTL): the copies put the live one on themselves.
        q(s, f"CREATE TABLE bbc.{table} AS bbc.events")
        m3.with_live_ttl(s, f"bbc.{table}")
        q(s, f"ALTER TABLE bbc.{table} MODIFY SETTING ttl_only_drop_parts = {drop_whole}, merge_with_ttl_timeout = 1")
        # The rows land as an INSERT leaves them: the TTL acts only in merges, stopped until all months are in.
        q(s, f"SYSTEM STOP MERGES bbc.{table}")
        for m in MONTHS_BACK:
            q(s, f"""INSERT INTO bbc.{table} SELECT * REPLACE ({month_ts(m, split)} AS ts)
                FROM bbc.events WHERE cityHash64(event_id, 99) % 120 = {m}""")
        out["tables"][table] = {"ttl_only_drop_parts": drop_whole, "before_merges": by_month(s, table)}
    expired = {r["month"] for r in out["tables"]["ttl_drop"]["before_merges"]
               if r["older_than_13_months"] == r["rows_now"]}
    # The background alone: what the server does by itself once its TTL merges come.
    for table in out["tables"]:
        q(s, f"SYSTEM START MERGES bbc.{table}")
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < TTL_WAIT_S:
        done = all(not expired & {r["month"] for r in by_month(s, t) if r["rows_now"]} for t in out["tables"])
        rewritten = by_month(s, "ttl_rewrite")
        if done and sum(r["older_than_13_months"] for r in rewritten) == 0:
            break
        time.sleep(1)
    out["background_seconds"] = round(time.perf_counter() - t0, 1)
    for table, v in out["tables"].items():
        v["after_background"] = by_month(s, table)
        v["rows_older_than_13_months_after_background"] = sum(r["older_than_13_months"] for r in v["after_background"])
    # A merge that rewrites the part anyway (here OPTIMIZE FINAL; in life, a merge of new parts into it).
    seconds = timed(s, "OPTIMIZE TABLE bbc.ttl_drop FINAL")
    drop = out["tables"]["ttl_drop"]
    drop["after_a_merge"] = by_month(s, "ttl_drop")
    drop["merge_seconds"] = seconds
    drop["rows_older_than_13_months_after_a_merge"] = sum(r["older_than_13_months"] for r in drop["after_a_merge"])
    drop["parts_after"] = rows(s, """SELECT partition, toString(delete_ttl_info_max) AS part_goes_at, rows
        FROM system.parts WHERE active AND database = 'bbc' AND table = 'ttl_drop' AND rows > 0 ORDER BY partition""")
    rewrite = out["tables"]["ttl_rewrite"]
    partial = [r for r in drop["before_merges"] if 0 < r["older_than_13_months"] < r["rows_now"]]
    kept = {r["month"] for r in drop["after_background"] if r["rows_now"]}
    if split:
        check("6.1 the rows spread over 5 months: 2 wholly past 13 months, 1 partly",
              len(expired) == 2 and len(partial) == 1, {"expired": sorted(expired), "partial": partial})
    else:
        check("6.1 the rows spread over 5 months: 3 wholly past 13 months, none partly: today the TTL has taken the "
              "month 13 back whole", len(expired) == 3 and not partial, {"expired": sorted(expired), "plan": plan})
    check("6.1 the background drops the wholly expired months, in both copies",
          not expired & kept and not expired & {r["month"] for r in rewrite["after_background"] if r["rows_now"]},
          {"kept": sorted(kept), "waited_s": out["background_seconds"]})
    if split:
        # The month itself, row for row: its count "older than 13 months" grows while the check runs, as now() moves.
        partial_after = [r for r in drop["after_background"] if partial and r["month"] == partial[0]["month"]]
        check("6.1 ttl_only_drop_parts = 1: the background leaves the partly expired month whole, its old rows in it",
              bool(partial_after) and partial_after[0]["rows_now"] == partial[0]["rows_now"]
              and partial_after[0]["older_than_13_months"] > 0, partial_after)
        check("6.1 ttl_only_drop_parts = 0: the background rewrites that month, its old rows gone",
              rewrite["rows_older_than_13_months_after_background"] == 0, rewrite["after_background"])
    else:
        check("6.1 with no month partly expired, neither copy keeps a row the TTL has taken",
              drop["rows_older_than_13_months_after_background"] == 0
              and rewrite["rows_older_than_13_months_after_background"] == 0,
              {t: v["after_background"] for t, v in out["tables"].items()})
    check("6.1 a merge that rewrites the part takes the expired rows out whatever the setting",
          drop["rows_older_than_13_months_after_a_merge"] == 0, drop["after_a_merge"])
    out["kept_past_13_months"] = drop["rows_older_than_13_months_after_background"]
    q(s, "DROP TABLE bbc.ttl_drop")
    q(s, "DROP TABLE bbc.ttl_rewrite")
    return out


# ---------------------------------------------------------------- 2. lesson 6.2: erasing visitors

ERASED_PARTS_LEFT = Path(__file__).resolve().parents[1] / "maintenance" / "erased_parts_left.sql"
# What that file takes for an erasure in system.mutations: erase_visitors.sql's DELETE, nothing else.
ERASURE = "match(command, '^[(]?DELETE WHERE visitor_id[^a-zA-Z0-9_]')"


def gone(s: chs.Session, table: str, visitors: list[str]) -> dict:
    """What is left of the visitors: read from the table, from the projection's own data, and the rows of the active
    parts. The projection is read directly (mergeTreeProjection), as erase_visitors.sql's proof reads it: through the
    table with force_optimize_projection_name, the read fails whenever the optimizer keeps the table, as it can once
    the rows are gone, and the module would stop before writing its results (CodeRabbit #321). Read directly, a
    projection that held nothing would also give 0: lesson_erase reads it before each erasure too. The parts a
    mutation replaced are not in it: they stay on disk, inactive, until the server deletes them (parts_left)."""
    ids = "[" + ",".join(f"'{v}'" for v in visitors) + "]"
    return {
        "rows_read": int(one(s, f"SELECT count() FROM bbc.{table} WHERE visitor_id IN {ids}")),
        "rows_in_projection": int(one(s, f"SELECT count() FROM mergeTreeProjection(bbc, {table}, by_visitor) "
                                         f"WHERE visitor_id IN {ids}")),
        "rows_in_active_parts": int(one(s, f"SELECT sum(rows) FROM system.parts WHERE active AND database = 'bbc' "
                                           f"AND table = '{table}'")),
    }


def parts_left(s: chs.Session, table: str) -> dict:
    """maintenance/erased_parts_left.sql as it is, on `table`: the parts the last erasure has not been through that are
    still on disk, their rows and their names. Raises when `table` has no erasure left in system.mutations."""
    sql = "\n".join(line for line in ERASED_PARTS_LEFT.read_text().splitlines() if not line.lstrip().startswith("--"))
    assert sql.count(ERASURE) == 1 and sql.count("table = 'events'") == 2, "the file reads the mutations another way now"
    got = rows(s, sql.replace("table = 'events'", f"table = '{table}'"))[0]
    return {"parts": int(got["parts_left"]), "rows": int(got["rows_in_them"] or 0), "names": sorted(got["parts"])}


def erase(s: chs.Session, table: str, visitors: list[str], how: str) -> dict:
    before = parts(s, table)
    sql = {"alter": "ALTER TABLE bbc.{t} DELETE WHERE visitor_id IN {{v:Array(UUID)}} SETTINGS mutations_sync = 2",
           "lightweight": "DELETE FROM bbc.{t} WHERE visitor_id IN {{v:Array(UUID)}}"}[how].format(t=table)
    seconds = timed(s, sql, v="[" + ",".join(f"'{x}'" for x in visitors) + "]")
    after = parts(s, table)
    new = [p for name, p in after.items() if name not in before]
    return {"seconds": seconds, "parts_before": len(before), "parts_rewritten": len(set(before) - set(after)),
            "replaced": sorted(set(before) - set(after)), "bytes_written": sum(p["bytes_on_disk"] for p in new),
            "table_bytes": sum(p["bytes_on_disk"] for p in before.values())}


ERASED = "0190a5d2-7c4e-7000-8000-0000000000aa"
# How long the copy of the one-visitor erasure keeps the parts it replaced (old_parts_lifetime, s): lesson_erase.
OLD_PARTS_S = 20


def erasure_behind_a_running_mutation(s: chs.Session) -> dict:
    """CodeRabbit #321: an earlier mutation still running when the erasure is sent writes its parts after the erasure
    was sent, and the erasure then replaces those too; they hold the erased rows like any other. Three parts of 120
    rows, the visitor's row in the first; the earlier mutation slowed (sleepEachRow, 2.4 s a part: the server stops a
    block sleeping over 3 s) so the erasure comes while it runs. The parts are kept 10 minutes (old_parts_lifetime) and never merged (only mutations rewrite them), so every
    inactive part is one from before the erasure, and all are still there to count."""
    q(s, """CREATE TABLE bbc.erase_late (visitor_id UUID, k UInt32, v UInt32) ENGINE = MergeTree ORDER BY k
        SETTINGS old_parts_lifetime = 600, max_bytes_to_merge_at_max_space_in_pool = 1""")
    for i in range(3):
        q(s, f"""INSERT INTO bbc.erase_late SELECT if(number = 7 AND {i} = 0, toUUID('{ERASED}'), generateUUIDv4()),
            number + {i * 1000}, number FROM numbers(120)""")
    # Every row (a UUID is never NULL), and its WHERE names visitor_id as the erasure's does: an UPDATE all the same.
    q(s, "ALTER TABLE bbc.erase_late UPDATE v = v + sleepEachRow(0.02) WHERE visitor_id IS NOT NULL "
         "SETTINGS mutations_sync = 0, allow_nondeterministic_mutations = 1")
    # A mutation that names visitor_id, but no erasure yet: the file must say it cannot tell, never "0 parts left"
    # (CodeRabbit #321: it took any mutation naming visitor_id for the erasure, this UPDATE too).
    try:
        before_any = {"answered": parts_left(s, "erase_late")}
    except Exception as exc:  # noqa: silent — the refusal is the result being checked; it goes into the results file
        before_any = {"error": str(exc)[:300]}
    time.sleep(0.6)
    q(s, f"ALTER TABLE bbc.erase_late DELETE WHERE visitor_id IN ['{ERASED}'] SETTINGS mutations_sync = 0")
    t0 = time.perf_counter()
    while int(one(s, "SELECT countIf(NOT is_done) FROM system.mutations WHERE database = 'bbc' AND table = 'erase_late'")) \
            and time.perf_counter() - t0 < 120:
        time.sleep(0.2)
    sent = one(s, f"""SELECT create_time FROM system.mutations WHERE database = 'bbc' AND table = 'erase_late'
        AND {ERASURE}""")
    inactive = rows(s, f"""SELECT name, data_version, modification_time > toDateTime('{sent}') AS written_after_it
        FROM system.parts WHERE database = 'bbc' AND table = 'erase_late' AND NOT active ORDER BY name""")
    out = {"before_any_erasure": before_any, "inactive_parts": inactive, "erasure_sent": sent,
           "written_after_it": sorted(p["name"] for p in inactive if p["written_after_it"]),
           "counted": parts_left(s, "erase_late"),
           "counted_by_time": int(one(s, f"""SELECT count() FROM system.parts WHERE database = 'bbc'
               AND table = 'erase_late' AND NOT active AND modification_time <= toDateTime('{sent}')""")),
           "rows_read": int(one(s, f"SELECT count() FROM bbc.erase_late WHERE visitor_id = '{ERASED}'")),
           "mutations": rows(s, """SELECT mutation_id, is_done, latest_fail_reason = '' AS no_fail
               FROM system.mutations WHERE database = 'bbc' AND table = 'erase_late' ORDER BY mutation_id""")}
    q(s, "DROP TABLE bbc.erase_late")
    return out


def lesson_erase(s: chs.Session) -> dict:
    picked = rows(s, """SELECT toString(visitor_id) AS v, count() AS n, uniqExact(toYYYYMM(ts)) AS months
        FROM bbc.events GROUP BY visitor_id ORDER BY months DESC, n DESC, v LIMIT 22""")
    vs = [p["v"] for p in picked]
    n_of = {p["v"]: p["n"] for p in picked}
    total = int(one(s, "SELECT count() FROM bbc.events"))
    out: dict = {"visitors": {"months_each": [p["months"] for p in picked], "events_each": [p["n"] for p in picked]},
                 "table_rows": total, "partitions": int(one(s, "SELECT uniqExact(_partition_id) FROM bbc.events"))}

    # What each copy holds of its visitors before the erasure: the projection's 0 after it proves nothing unless the
    # projection held their rows first.
    held: dict = {}
    copy_of_events(s, "erase_one")
    # Off the disk only once the replaced parts are deleted: right after, they are all still there, inactive. The
    # server waits old_parts_lifetime (480 s) and its next cleanup. chDB keeps them 0 s and cleans every 30-40 s, so
    # a cleanup that came between the ALTER and the read right after it would take them first and fail the check
    # below with nothing wrong: this copy keeps them OLD_PARTS_S, far past that read and well inside the wait for
    # the cleanup (CodeRabbit #321).
    q(s, f"ALTER TABLE bbc.erase_one MODIFY SETTING old_parts_lifetime = {OLD_PARTS_S}")
    held["alter_one_visitor"] = gone(s, "erase_one", vs[:1])
    one_alter = erase(s, "erase_one", vs[:1], "alter")
    one_alter["left"] = gone(s, "erase_one", vs[:1])
    one_alter["old_parts_lifetime_s"] = OLD_PARTS_S
    one_alter["replaced_parts_right_after"] = parts_left(s, "erase_one")
    t0 = time.perf_counter()
    while parts_left(s, "erase_one")["parts"] and time.perf_counter() - t0 < 120:
        time.sleep(1)
    waited = round(time.perf_counter() - t0, 1)
    later = parts_left(s, "erase_one")
    one_alter["replaced_parts_later"] = later
    # A duration only when they did go; parts still there after the wait are a timeout (CodeRabbit #321).
    one_alter["seconds_until_off_the_disk"] = waited if later["parts"] == 0 else None
    one_alter["timed_out_after_seconds"] = None if later["parts"] == 0 else waited
    out["alter_one_visitor"] = one_alter

    copy_of_events(s, "erase_light")
    held["lightweight_one_visitor"] = gone(s, "erase_light", vs[1:2])
    light = erase(s, "erase_light", vs[1:2], "lightweight")
    light["left_before_merge"] = gone(s, "erase_light", vs[1:2])
    light["parts_marked"] = sum(p["has_lightweight_delete"] for p in parts(s, "erase_light").values())
    light["merge_seconds"] = timed(s, "OPTIMIZE TABLE bbc.erase_light FINAL")
    light["left_after_merge"] = gone(s, "erase_light", vs[1:2])
    out["lightweight_one_visitor"] = light

    copy_of_events(s, "erase_each")
    held["alter_ten_one_by_one"] = gone(s, "erase_each", vs[2:12])
    steps = [erase(s, "erase_each", [v], "alter") for v in vs[2:12]]
    out["alter_ten_one_by_one"] = {"seconds": round(sum(x["seconds"] for x in steps), 3),
                                   "parts_rewritten": sum(x["parts_rewritten"] for x in steps),
                                   "bytes_written": sum(x["bytes_written"] for x in steps),
                                   "left": gone(s, "erase_each", vs[2:12])}

    copy_of_events(s, "erase_batch")
    held["alter_ten_at_once"] = gone(s, "erase_batch", vs[12:22])
    batch = erase(s, "erase_batch", vs[12:22], "alter")
    batch["left"] = gone(s, "erase_batch", vs[12:22])
    out["alter_ten_at_once"] = batch
    out["held_before_each_erasure"] = held
    late = erasure_behind_a_running_mutation(s)
    out["erasure_behind_a_running_mutation"] = late

    mutations = rows(s, """SELECT table, count() AS mutations, countIf(is_done) AS done,
        countIf(latest_fail_reason != '') AS failed FROM system.mutations WHERE database = 'bbc' GROUP BY table ORDER BY table""")
    out["mutations"] = mutations

    check("6.2 the visitors erased have rows in 2 or more months (more than one partition)",
          min(p["months"] for p in picked) >= 2, [p["months"] for p in picked])
    check("6.2 before each erasure, the projection holds every row of its visitors (read directly, as after it)",
          all(h["rows_in_projection"] == h["rows_read"] > 0 for h in held.values()), held)
    check("6.2 ALTER DELETE, one visitor: 0 rows read, 0 in the projection, and the active parts lost exactly theirs",
          one_alter["left"]["rows_read"] == 0 and one_alter["left"]["rows_in_projection"] == 0
          and one_alter["left"]["rows_in_active_parts"] == total - n_of[vs[0]], one_alter["left"])
    check("6.2 right after it, erased_parts_left.sql lists every part it replaced, still on disk with every old row",
          set(one_alter["replaced"]) <= set(one_alter["replaced_parts_right_after"]["names"])
          and one_alter["replaced_parts_right_after"]["rows"] >= total,
          {"replaced": one_alter["replaced"], "listed": one_alter["replaced_parts_right_after"]})
    check("6.2 with no erasure in system.mutations (only an earlier UPDATE, one that names visitor_id), "
          "erased_parts_left.sql fails and says so, never 0 parts",
          "no erasure" in late["before_any_erasure"].get("error", ""), late["before_any_erasure"])
    check("6.2 an earlier mutation still running when the erasure is sent: it writes parts after the erasure was sent, "
          "the erasure replaces them, and erased_parts_left.sql lists every part from before the erasure, those too",
          bool(late["written_after_it"]) and late["counted"]["names"] == [p["name"] for p in late["inactive_parts"]]
          and late["rows_read"] == 0 and all(m["is_done"] and m["no_fail"] for m in late["mutations"]),
          {k: late[k] for k in ("written_after_it", "counted", "counted_by_time", "rows_read")})
    check("6.2 the server's cleanup takes them off the disk: erased_parts_left.sql gives 0",
          one_alter["replaced_parts_later"]["parts"] == 0, one_alter["replaced_parts_later"])
    check("6.2 ALTER DELETE rewrites every part that held the visitor: one per month of theirs",
          one_alter["parts_rewritten"] == picked[0]["months"], one_alter["parts_rewritten"])
    check("6.2 lightweight DELETE hides the rows at once (also from the projection) but leaves them on disk",
          light["left_before_merge"]["rows_read"] == 0 and light["left_before_merge"]["rows_in_projection"] == 0
          and light["left_before_merge"]["rows_in_active_parts"] == total and light["parts_marked"] > 0,
          light["left_before_merge"])
    check("6.2 lightweight DELETE: the rows leave the active parts only with the merge",
          light["left_after_merge"]["rows_in_active_parts"] == total - n_of[vs[1]], light["left_after_merge"])
    check("6.2 ten visitors one by one: every row gone", out["alter_ten_one_by_one"]["left"]["rows_read"] == 0
          and out["alter_ten_one_by_one"]["left"]["rows_in_projection"] == 0, out["alter_ten_one_by_one"]["left"])
    check("6.2 ten visitors at once: every row gone, with the parts of one rewrite",
          batch["left"]["rows_read"] == 0 and batch["left"]["rows_in_projection"] == 0
          and batch["left"]["rows_in_active_parts"] == total - sum(n_of[v] for v in vs[12:22])
          and batch["parts_rewritten"] <= out["partitions"], batch)
    check("6.2 ten at once rewrites fewer bytes than ten one by one",
          batch["bytes_written"] < out["alter_ten_one_by_one"]["bytes_written"],
          {"at_once": batch["bytes_written"], "one_by_one": out["alter_ten_one_by_one"]["bytes_written"]})
    check("6.2 every mutation finished, none failed",
          all(m["done"] == m["mutations"] and m["failed"] == 0 for m in mutations), mutations)
    for t in ("erase_one", "erase_light", "erase_each", "erase_batch"):
        q(s, f"DROP TABLE bbc.{t}")
    return out


# ---------------------------------------------------------------- 3. lesson 6.3: the system tables

def lesson_system(s: chs.Session) -> dict:
    columns = rows(s, """SELECT column, sum(column_data_compressed_bytes) AS compressed,
        sum(column_data_uncompressed_bytes) AS uncompressed
        FROM system.parts_columns WHERE active AND database = 'bbc' AND table = 'events'
        GROUP BY column ORDER BY compressed DESC""")
    total_c = sum(c["compressed"] for c in columns)
    total_u = sum(c["uncompressed"] for c in columns)
    for c in columns:
        c["share"] = round(c["compressed"] / total_c, 3)
        c["ratio"] = round(c["uncompressed"] / max(c["compressed"], 1), 1)
    parts_now = rows(s, """SELECT partition, count() AS parts, sum(rows) AS rows, sum(bytes_on_disk) AS bytes
        FROM system.parts WHERE active AND database = 'bbc' AND table = 'events' GROUP BY partition ORDER BY partition""")
    settings = {r["name"]: r["value"] for r in rows(s, """SELECT name, value FROM system.merge_tree_settings
        WHERE name IN ('parts_to_delay_insert', 'parts_to_throw_insert', 'max_parts_in_total', 'merge_with_ttl_timeout',
                       'non_replicated_deduplication_window')""")}
    table_bytes = int(one(s, "SELECT sum(bytes_on_disk) FROM system.parts WHERE active AND database = 'bbc' AND table = 'events'"))
    out = {
        "columns_top": columns[:8], "columns_total_compressed": total_c, "columns_total_uncompressed": total_u,
        "compression_ratio": round(total_u / max(total_c, 1), 1), "table_bytes_on_disk": table_bytes,
        "bytes_per_event": round(table_bytes / int(one(s, "SELECT count() FROM bbc.events")), 1),
        "partitions": parts_now, "merge_tree_defaults": settings,
        "disks": rows(s, "SELECT name, free_space, total_space FROM system.disks"),
    }
    check("6.3 props is the largest column", columns[0]["column"] == "props", columns[0])
    check("6.3 after OPTIMIZE FINAL one part per month", all(p["parts"] == 1 for p in parts_now), parts_now)
    check("6.3 the server's limits on parts are known", {"parts_to_delay_insert", "parts_to_throw_insert"} <= set(settings),
          settings)
    return out


# ---------------------------------------------------------------- 4. lesson 6.4: the data's health

def health(s: chs.Session, day: date) -> list[dict]:
    got, _ = m3.run_file(s, HEALTH, day=day.isoformat())
    return got


def flagged(result: list[dict]) -> list[dict]:
    return [{k: r[k] for k in ("site", "event", "on_day", "usual", "events", "per_session", "usual_per_session",
                                "duplicates", "quiet_days", "quiet_by_chance", "verdict")}
            for r in result if r["verdict"] != "ok"]


def the_verdict() -> str:
    """The verdict expression of data_health.sql, as the file has it: every simulation judges with it."""
    return re.search(r"multiIf\(.*?\) AS verdict", HEALTH.read_text(), re.S).group(0)


literal = m3.literal


def judge(s: chs.Session, scratch: Path, groups: list[tuple[str, dict]], how: str, fill: dict[str, str]) -> dict:
    """Simulated days judged in ClickHouse by `how` (the file's verdict) over a Parquet file: for each group, how many
    days got each verdict. `fill` gives, as SQL, the columns the verdict reads that the days do not hold."""
    path = scratch / "judged_days.parquet"
    names = list(groups[0][1])
    cols = {k: np.concatenate([g[k] for _, g in groups]) for k in names}
    cols["g"] = np.concatenate([np.full(len(g[names[0]]), i) for i, (_, g) in enumerate(groups)])
    pq.write_table(pa.table(cols), path)
    extra = "".join(f", {expr} AS {name}" for name, expr in fill.items())
    got: dict = {key: {} for key, _ in groups}
    for r in rows(s, f"""SELECT g, verdict, count() AS n FROM (
            SELECT g, {", ".join(names)}{extra}, {how} FROM file({literal(str(path))}, Parquet)) GROUP BY g, verdict"""):
        got[groups[int(r["g"])][0]][r["verdict"]] = int(r["n"])
    path.unlink()
    return got


# Simulated days for the session-count verdicts (silent, low, high): whole 29-day histories, each day's sessions drawn
# from Poisson at a steady rate, so the day judged, its 4 same weekdays, the 28 days' total and the quiet stretch all
# come from one history, as in the query (CodeRabbit #321: a quiet stretch's odds hang on the whole history, not on one
# day). Rates under 1 a day too: that is where a quiet stretch is long. Judged by the verdict read from the file.
SIM_VOLUMES = [0.05, 0.1, 0.2, 0.4, 0.7, 1, 2, 3, 5, 10, 20, 30, 50, 100, 300, 1000]
SIM_TRIALS = 200_000  # days with a fault, per volume and fault
CLEAN_TRIALS = 1_000_000  # clean days per volume: a rate of 1 in 10,000 shows about 100 times
SILENT_BAR = "on_day = 0 AND sessions_before * log(29 / (29 - quiet_days)) > log(10000)"


def histories(rng: np.random.Generator, lam: float, trials: int, today: str) -> dict:
    """`trials` histories of 29 days at `lam` sessions a day; column 0 is the day judged, column k the day k before.
    `today` puts a fault on the day judged. A history with no session in the 29 days has no row in the query: left out.
    "silent" is the first quiet day of an event that stopped: none on the day judged, and one or more the day before
    (CodeRabbit #321: with the day before left to chance, a rare event's "first quiet day" was often the end of a
    longer stretch, which is easier to tell). The clean days keep every stretch chance gives them."""
    out: dict[str, list] = {"on_day": [], "sessions_before": [], "quiet_days": [], "usual": []}
    for chunk in range(0, trials, 250_000):
        n = min(250_000, trials - chunk)
        counts = rng.poisson(lam, (n, 29)).astype(np.int32)
        counts[:, 0] = {"clean": counts[:, 0], "silent": 0, "tripled": rng.poisson(3 * lam, n),
                        "cut_by_70": rng.poisson(0.3 * lam, n)}[today]
        if today == "silent":
            # Drawn again until it has one, from a generator of its own: the other days' draws stay as they were.
            again = np.random.default_rng([321, 1, round(lam * 100), chunk])
            none = counts[:, 1] == 0
            while none.any():
                counts[none, 1] = again.poisson(lam, int(none.sum()))
                none = counts[:, 1] == 0
        seen = counts > 0
        counts, seen = counts[seen.any(axis=1)], seen[seen.any(axis=1)]
        weekdays = np.sort(counts[:, [7, 14, 21, 28]], axis=1)
        out["on_day"].append(counts[:, 0])
        out["sessions_before"].append(counts[:, 1:].sum(axis=1, dtype=np.int64))
        out["quiet_days"].append(seen.argmax(axis=1))  # days since the last one: 0 when seen on the day judged
        out["usual"].append((weekdays[:, 1] + weekdays[:, 2]) / 2)
    return {k: np.concatenate(v) for k, v in out.items()}


def poisson_at_least(mu: float, k: int) -> float:
    if k <= 0:
        return 1.0
    if mu <= 0:
        return 0.0
    below = math.fsum(math.exp(-mu + i * math.log(mu) - math.lgamma(i + 1)) for i in range(k))
    return max(0.0, 1.0 - below)


def silent_exact(lam: float) -> float:
    """The share of a steady event's rows flagged `silent` on a clean day, at `lam` sessions a day, worked out exactly:
    the sum, over the quiet stretch's length q, of the odds of that stretch (none on the day judged nor on the q - 1
    before, one or more on the day q before) times the odds that the window's sessions clear SILENT_BAR. They are the
    sessions of the q-th day back (one or more) and of the 28 - q days before it. Per row: no session in 29 days, no row."""
    total = 0.0
    for q in range(1, 29):
        k = math.floor(math.log(10_000) / math.log(29 / (29 - q))) + 1  # the fewest sessions that clear the bar
        # P(Y + Z >= k, Y >= 1) for Y ~ Poisson(lam) on the q-th day back and Z ~ Poisson(lam (28 - q)) before it.
        enough = poisson_at_least(lam * (29 - q), k) - math.exp(-lam) * poisson_at_least(lam * (28 - q), k)
        total += math.exp(-lam * q) * enough
    return total / (1 - math.exp(-29 * lam))


def silent_given(n: int) -> tuple[int, float]:
    """With `n` sessions in the 29 days: the shortest quiet stretch SILENT_BAR flags (0 when none is), and the odds of
    a stretch that long or longer. At a steady rate each session is as likely on any of the 29 days, so the odds that
    none fell on the last q are ((29 - q) / 29) ** n whatever the rate: the rate decides only how many sessions there
    are. Every longer stretch is flagged too, so these are the odds that the row is flagged at all."""
    for stretch in range(1, 29):
        if n * math.log(29 / (29 - stretch)) > math.log(10_000):
            return stretch, ((29 - stretch) / 29) ** n
    return 0, 0.0


def simulate(s: chs.Session, scratch: Path) -> dict:
    """The session-count verdicts on simulated whole histories, judged by the file's verdict; `silent` worked out
    exactly on a grid of steady rates, for the simulation to be checked against; and, for any steady rate at all, its
    odds given the window's sessions, count by count."""
    verdict = the_verdict()
    assert verdict.count(SILENT_BAR) == 1, "the exact odds below are those of this bar"
    rng = np.random.default_rng(321)
    fill = {"duplicates": "0", "log_day": "0", "log_before": "0", "log_var_before": "0", "log_range": "0"}
    out: dict = {"trials_clean": CLEAN_TRIALS, "trials_fault": SIM_TRIALS, "rows": {}, "flagged": {}, "silent": {}}
    for lam in SIM_VOLUMES:
        kinds = {"clean": CLEAN_TRIALS, "silent": SIM_TRIALS, "tripled": SIM_TRIALS}
        if lam >= 1:
            kinds["cut_by_70"] = SIM_TRIALS
        groups = [(kind, histories(rng, lam, trials, kind)) for kind, trials in kinds.items()]
        got = judge(s, scratch, groups, verdict, fill)
        for kind, by_verdict in got.items():
            n = sum(by_verdict.values())
            out["rows"].setdefault(kind, {})[lam] = n
            out["flagged"].setdefault(kind, {})[lam] = round((n - by_verdict.get("ok", 0)) / n, 7)
            out["silent"].setdefault(kind, {})[lam] = round(by_verdict.get("silent", 0) / n, 7)
    grid = [round(0.01 * 1.03 ** i, 4) for i in range(int(math.log(2000) / math.log(1.03)) + 1)]  # 0.01 to 20 a day
    exact = {lam: silent_exact(lam) for lam in grid}
    worst = max(exact, key=exact.get)
    out["silent_exact"] = {"rates": len(grid), "from": grid[0], "to": grid[-1], "worst_rate": worst,
                           "worst": round(exact[worst], 9),
                           "at_simulated": {lam: round(silent_exact(lam), 9) for lam in SIM_VOLUMES if lam <= 20}}
    # Count by count, up to far more than a first quiet day needs: from the count that flags the first quiet day on,
    # the odds are (28 / 29) ** n, which only fall.
    given = {n: silent_given(n) for n in range(1, 100_001)}
    worst_n = max(given, key=lambda n: given[n][1])
    out["silent_by_count"] = {
        "counts": len(given), "worst_count": worst_n, "worst": round(given[worst_n][1], 9),
        "never_flagged_under": min(n for n, (stretch, _) in given.items() if stretch),
        "first_quiet_day_from": min(n for n, (stretch, _) in given.items() if stretch == 1),
        "fewest_to_flag_after_days": {q: min(n for n, (stretch, _) in given.items() if 0 < stretch <= q)
                                      for q in (1, 2, 3, 5, 7, 14, 21, 28)}}
    return out


# Events per session for `repeated`: each event's own sessions of the 28 days, and heavy tails the synthetic data lacks
# (CodeRabbit #321: 95% of sessions send 1 and 5% send 100 fooled 4 standard errors on 0.1% of clean days; 10% send
# 1,000 fooled the bound itself while the history held few sessions, until the verdict asked for 10 times the day's).
HEAVY_TAILS = {"5% send 100": (5, 100), "1% send 1000": (1, 1000), "20% send 10": (20, 10), "10% send 1000": (10, 1000)}
REPEATED_VOLUMES = [20, 30, 50, 100, 300]
# The history the query estimates the usual from: the 28 days of a steady event, and an event 10 days old, the
# shortest the verdict still judges on an average day (it asks the history for 10 times the day's sessions).
HISTORIES = {"28 days": 28, "10 days": 10}
# CodeRabbit's case: 100 sessions before, 50 on the day, 10% of them sending 1,000.
SHORT_HISTORY = {"pool": "10% send 1000", "before": 100, "on_day": 50, "trials": 1_000_000}


def simulate_repeated(s: chs.Session, clean_days: list[date], scratch: Path) -> dict:
    """`repeated` on simulated days. A day draws its sessions (Poisson) and each session's events from an event's own
    sessions of the 28 days, or from a heavy tail; its history is drawn the same way, so the history's mean, spread
    and heaviest session are estimates as noisy as the query's (CodeRabbit #321). The day's sessions are capped as the
    file caps them, and the days judged in ClickHouse by the verdict read from the file. Clean days, and days when
    every session sends 2 or 3 times as many (a handler bound twice or three times). Seeded: the same file gives the
    same numbers."""
    verdict = the_verdict()
    guard = "sessions_before >= 10 * on_day AND "
    assert verdict.count(guard) == 1, "the verdict asks the history for 10 times the day's sessions"
    # Each event's sessions by how many they sent, the pairs in order of that count: the sampler's categories then come
    # in the same order on every run, whatever order the rows arrived in (CodeRabbit #321).
    pools = {r["name"]: (r["values"], r["counts"]) for r in rows(s, f"""
        SELECT concat(site, '/', event) AS name, arraySort(groupArray((sent, n))) AS pairs,
               arrayMap(p -> p.1, pairs) AS values, arrayMap(p -> p.2, pairs) AS counts
        FROM (SELECT site, event, sent, count() AS n FROM (
                SELECT site, event, session_id, toDate(ts) AS d, uniqExact(event_id) AS sent FROM bbc.events
                WHERE d BETWEEN '{clean_days[-1]}' AND '{clean_days[0]}' GROUP BY site, event, session_id, d)
              GROUP BY site, event, sent)
        GROUP BY name HAVING length(pairs) > 1 ORDER BY name""")}
    for name, (pct, heavy) in HEAVY_TAILS.items():
        pools[name] = ([1, heavy], [100 - pct, pct])
    rng = np.random.default_rng(321)

    def days(name: str, on_day: np.ndarray, before: np.ndarray, factor: int) -> dict:
        values, counts = pools[name]
        p = np.array(counts, float) / sum(counts)
        lx = np.log(np.array(values, float))
        lxf = lx + np.log(factor)
        today, history = rng.multinomial(on_day, p), rng.multinomial(before, p)
        log_before = history @ lx / np.maximum(before, 1)
        # The cap, as the file sets it from the history alone: twice the most a session sent (none without a history).
        heaviest = np.where(history > 0, lx, -np.inf).max(axis=1)
        log_range = np.where(before > 0, np.log(2) + heaviest - log_before, np.inf)
        capped = np.minimum(lxf[None, :], (log_before + log_range)[:, None])
        return {"on_day": on_day.astype(float), "sessions_before": before.astype(float),
                "log_day": (today * capped).sum(axis=1) / np.maximum(on_day, 1), "log_before": log_before,
                "log_var_before": np.maximum(0, history @ (lx * lx) / np.maximum(before, 1) - log_before ** 2),
                "log_range": log_range}

    fill = {"usual": "on_day", "duplicates": "0", "quiet_days": "0"}

    def judged(groups: list[tuple[str, dict]], how: str = verdict) -> dict[str, float]:
        """The share of each group's days the verdict calls `repeated`."""
        return {key: got.get("repeated", 0) / sum(got.values()) for key, got in judge(s, scratch, groups, how, fill).items()}

    out: dict = {"trials_clean": SIM_TRIALS, "trials_clean_at_300": SIM_TRIALS // 4, "trials_fault": 20_000,
                 "histories": HISTORIES, "clean": {}, "doubled": {}, "tripled": {}}
    for history, h in HISTORIES.items():
        for kind, factor in (("clean", 1), ("doubled", 2), ("tripled", 3)):
            out[kind][history] = {}
            for name in pools:
                groups = []
                for lam in REPEATED_VOLUMES:
                    trials = 20_000 if factor > 1 else SIM_TRIALS if lam <= 100 else SIM_TRIALS // 4
                    groups.append((str(lam), days(name, rng.poisson(lam, trials), rng.poisson(h * lam, trials), factor)))
                out[kind][history][name] = {int(lam): round(v, 6) for lam, v in judged(groups).items()}
    case = SHORT_HISTORY
    fixed = [("case", days(case["pool"], np.full(case["trials"], case["on_day"]), np.full(case["trials"], case["before"]), 1))]
    out["short_history"] = {**case, "flagged": judged(fixed)["case"],
                            "flagged_without_the_ask": judged(fixed, verdict.replace(guard, ""))["case"]}
    return out


# CodeRabbit #321: 200 sessions on the 28 days before, one event each; on the day, 20 sessions each sending 2 (a handler
# bound twice), and the same with one of them sending 1,000, which widened the bound and hid the repeat until the cap.
# Controls: a clean day, and the heavy session alone. Judged by the whole file, on a table of these rows only.
# And what the cap does not do (CodeRabbit #321): it bounds what a heavy session adds to the mean, at a session
# sending twice the history's most, and does not take it out. A day just under the 1.75 (16 of the 20 sessions send 2,
# 1.74 times the usual) is `ok`; with one of the other four sending 1,000, counted as 2, it is `repeated`.
ONE_HEAVY = {"doubled": [2] * 20, "doubled_one_sends_1000": [2] * 19 + [1000], "clean": [1] * 20,
             "one_sends_1000_alone": [1] * 19 + [1000],
             "just_under_the_bar": [2] * 16 + [1] * 4, "just_under_one_sends_1000": [2] * 16 + [1] * 3 + [1000]}


def one_heavy_session(s: chs.Session, scratch: Path) -> dict:
    day = LAST_FULL_DAY
    q(s, "CREATE TABLE bbc.one_heavy AS bbc.events")
    for name, sent in ONE_HEAVY.items():
        q(s, f"""INSERT INTO bbc.one_heavy (event_id, ts, site, event, session_id, visitor_id)
            SELECT generateUUIDv4(number), toDateTime64(toDate('{day}') - 1 - number % 28, 3, 'UTC') + toIntervalHour(12),
                   'bbc', '{name}', reinterpretAsUUID(MD5(concat('{name}', 'before', toString(number)))) AS sid, sid
            FROM numbers(200)""")
        q(s, f"""INSERT INTO bbc.one_heavy (event_id, ts, site, event, session_id, visitor_id)
            SELECT generateUUIDv4(i * 100000 + j), toDateTime64('{day} 12:00:00', 3, 'UTC'), 'bbc', '{name}',
                   reinterpretAsUUID(MD5(concat('{name}', 'day', toString(i)))) AS sid, sid
            FROM (SELECT arrayJoin(arrayEnumerate({sent})) AS i, {sent}[i] AS n) ARRAY JOIN range(n) AS j""")
    path = scratch / "data_health_one_heavy.sql"
    path.write_text(HEALTH.read_text().replace("FROM bbc.events", "FROM bbc.one_heavy"))
    try:
        got, _ = m3.run_file(s, path, day=day.isoformat())
    finally:
        q(s, "DROP TABLE bbc.one_heavy")
        path.unlink()
    return {r["event"]: {k: r[k] for k in ("on_day", "events", "per_session", "usual_per_session", "verdict")}
            for r in got}


# The real incident: the call tag (chat_channel_given) was silent from this day on, and nobody saw it.
QUIET_FROM = date(2026, 11, 26)
# Events a session sends several times (module 3: 1-15 clicks, 2-8 field changes when the form is open).
CLUSTERED = ("element_clicked", "field_changed")


def lesson_health(s: chs.Session, scratch: Path) -> dict:
    out: dict = {}
    clean_days = [LAST_FULL_DAY - timedelta(days=i) for i in range(28)]
    t0 = time.perf_counter()
    clean = {d.isoformat(): health(s, d) for d in clean_days}
    out["clean_days"] = {"days": len(clean_days), "rows_judged": sum(len(r) for r in clean.values()),
                         "flagged": {d: flagged(r) for d, r in clean.items() if flagged(r)},
                         "seconds_per_day": round((time.perf_counter() - t0) / len(clean_days), 3)}
    # Why sessions: over the same 28 days, the variance of a day's count against its mean. Chance (Poisson) gives 1.
    spread = rows(s, f"""SELECT site, event, round(avg(ss), 1) AS sessions_per_day, round(varSamp(ss) / avg(ss), 2) AS
        sessions_variance_to_mean, round(avg(n), 1) AS events_per_day, round(varSamp(n) / avg(n), 2) AS events_variance_to_mean
        FROM (SELECT site, event, toDate(ts) AS d, uniqExact(session_id) AS ss, count() AS n FROM bbc.events
              WHERE d BETWEEN '{clean_days[-1]}' AND '{clean_days[0]}' GROUP BY site, event, d)
        GROUP BY site, event HAVING count() = {len(clean_days)} ORDER BY events_variance_to_mean DESC""")
    out["day_to_day_spread"] = spread
    sessions_ratios = sorted(r["sessions_variance_to_mean"] for r in spread)
    out["sessions_variance_to_mean_median"] = sessions_ratios[len(sessions_ratios) // 2]
    t0 = time.perf_counter()
    out["simulated_days"] = simulate(s, scratch)
    out["simulated_days"]["seconds"] = round(time.perf_counter() - t0, 1)
    t0 = time.perf_counter()
    out["simulated_repeated"] = simulate_repeated(s, clean_days, scratch)
    out["simulated_repeated"]["seconds"] = round(time.perf_counter() - t0, 1)
    out["one_heavy_session"] = one_heavy_session(s, scratch)

    day = LAST_FULL_DAY
    on_day = f"site = 'bbc' AND toDate(ts) = '{day.isoformat()}'"
    quiet = f"site = 'bbc' AND event = 'chat_channel_given' AND toDate(ts) BETWEEN '{QUIET_FROM}' AND '{day}'"
    cut = f"{on_day} AND event = 'quote_form_opened' AND cityHash64(session_id, 5) % 10 < 7"
    copy_of_events(s, "health_copy")
    planted = {
        "silent_sessions_removed": int(one(s, f"SELECT uniqExact(session_id) FROM bbc.health_copy WHERE {quiet}")),
        "silent_days": (day - QUIET_FROM).days + 1,
        "low_sessions": int(one(s, f"SELECT uniqExact(session_id) FROM bbc.health_copy WHERE {on_day} AND event = 'quote_form_opened'")),
        "low_sessions_removed": int(one(s, f"SELECT uniqExact(session_id) FROM bbc.health_copy WHERE {cut}")),
        "high_sessions": int(one(s, f"SELECT uniqExact(session_id) FROM bbc.health_copy WHERE {on_day} AND event = 'page_viewed'")),
        "repeated_events": int(one(s, f"SELECT count() FROM bbc.health_copy WHERE {on_day} AND event = 'element_clicked'")),
        "duplicates": 50,
    }
    planted["high_sessions_added"] = 2 * planted["high_sessions"]
    planted["repeated_events_added"] = 2 * planted["repeated_events"]
    # silent: the call tag gone from QUIET_FROM; low: quote_form_opened gone from 70% of the day's sessions.
    q(s, f"ALTER TABLE bbc.health_copy DELETE WHERE ({quiet}) OR ({cut}) SETTINGS mutations_sync = 2")
    # high: a wave of robots, two new sessions for each of the day's page_viewed sessions.
    q(s, f"""INSERT INTO bbc.health_copy SELECT * REPLACE (
            reinterpretAsUUID(MD5(concat(toString(event_id), 'robot', toString(number)))) AS event_id,
            reinterpretAsUUID(MD5(concat(toString(session_id), 'robot', toString(number)))) AS session_id)
        FROM bbc.events ARRAY JOIN [1, 2] AS number WHERE {on_day} AND event = 'page_viewed'""")
    # repeated: every click sent 3 times, in the same session, each with its own event_id (a handler bound 3 times).
    q(s, f"""INSERT INTO bbc.health_copy SELECT * REPLACE (
            reinterpretAsUUID(MD5(concat(toString(event_id), 'again', toString(number)))) AS event_id)
        FROM bbc.events ARRAY JOIN [1, 2] AS number WHERE {on_day} AND event = 'element_clicked'""")
    # duplicates: 50 web-vitals rows written a second time (a batch retried without its token).
    q(s, f"INSERT INTO bbc.health_copy SELECT * FROM bbc.events WHERE {on_day} AND event = 'rd_web_vitals' LIMIT 50")
    q(s, "RENAME TABLE bbc.events TO bbc.events_clean, bbc.health_copy TO bbc.events")
    try:
        stretch = {}
        d = QUIET_FROM
        while d <= day:
            stretch[d.isoformat()] = health(s, d)
            d += timedelta(days=1)
    finally:
        q(s, "RENAME TABLE bbc.events TO bbc.health_copy, bbc.events_clean TO bbc.events")
    q(s, "DROP TABLE bbc.health_copy")
    result = stretch[day.isoformat()]
    found = {(r["site"], r["event"]): r for r in result}
    call = {d: next((r for r in res if (r["site"], r["event"]) == ("bbc", "chat_channel_given")), None)
            for d, res in stretch.items()}
    silent_days = [d for d, r in call.items() if r and r["verdict"] == "silent"]
    out["planted"] = planted
    out["planted_day"] = flagged(result)
    out["quiet_stretch"] = [{"day": d, **{k: r[k] for k in ("quiet_days", "quiet_by_chance", "verdict")}}
                            for d, r in call.items() if r]
    out["silent_first_flagged"] = silent_days[0] if silent_days else None
    out["silent_flagged_after_days"] = (date.fromisoformat(silent_days[0]) - QUIET_FROM).days + 1 if silent_days else None

    want = {("bbc", "chat_channel_given"): "silent", ("bbc", "quote_form_opened"): "low",
            ("bbc", "page_viewed"): "high", ("bbc", "element_clicked"): "repeated", ("bbc", "rd_web_vitals"): "duplicates"}
    for key, verdict in want.items():
        check(f"6.4 planted {verdict}: {key[1]} on {day} is '{verdict}'",
              found.get(key, {}).get("verdict") == verdict, found.get(key))
    check("6.4 the planted day flags only what was planted",
          {(r["site"], r["event"]) for r in result if r["verdict"] != "ok"} == set(want), out["planted_day"])
    # A missing row is a failed check, recorded with the others, not a KeyError that loses them (CodeRabbit #321).
    vitals = found.get(("bbc", "rd_web_vitals"))
    check("6.4 the 50 events sent twice are counted", vitals is not None and vitals.get("duplicates") == 50, vitals)
    check("6.4 the quiet stretch: once flagged silent, the call tag stays flagged every day after",
          bool(silent_days) and silent_days == sorted(call)[sorted(call).index(silent_days[0]):], out["quiet_stretch"])
    check("6.4 the quiet stretch: before the last day nothing but the call tag is flagged",
          all({(r["site"], r["event"]) for r in res if r["verdict"] != "ok"} <= {("bbc", "chat_channel_given")}
              for d, res in stretch.items() if d != day.isoformat()),
          {d: flagged(res) for d, res in stretch.items() if d != day.isoformat() and flagged(res)})
    check("6.4 28 clean days: nothing flagged", not out["clean_days"]["flagged"], out["clean_days"]["flagged"])
    check("6.4 counted by sessions, a day varies as chance does (median variance / mean between 0.7 and 1.3)",
          0.7 <= out["sessions_variance_to_mean_median"] <= 1.3, sessions_ratios)
    sim = out["simulated_days"]
    share = sim["flagged"]
    check("6.4 simulated clean days, whole 29-day histories: under 1 in 10,000 rows flagged, at every volume from "
          "0.05 to 1,000 sessions a day", all(v < 1e-4 for v in share["clean"].values()), share["clean"])
    exact = sim["silent_exact"]
    noise = {lam: abs(sim["silent"]["clean"][lam] - e) <= 4 * math.sqrt(e / sim["rows"]["clean"][lam])
             + 3 / sim["rows"]["clean"][lam] for lam, e in exact["at_simulated"].items()}
    check(f"6.4 `silent`, worked out exactly on a grid: under 1 in 10,000 rows at each of the {exact['rates']} steady "
          f"rates tried, {exact['from']} to {exact['to']} sessions a day, 3% apart; and the file's verdict on the "
          "simulated histories gives the exact odds, within chance",
          exact["worst"] < 1e-4 and all(noise.values()),
          {"exact": exact, "simulated": sim["silent"]["clean"], "within_chance": noise})
    by_count = sim["silent_by_count"]
    check("6.4 `silent` at any steady rate, by the argument and not by the grid: given the window's sessions, each as "
          f"likely on any of its 29 days, a flagged stretch has odds under 1 in 10,000 for every count from 1 to "
          f"{by_count['counts']:,} (past the count that flags a first quiet day they only fall); under "
          f"{by_count['never_flagged_under']} sessions no stretch is flagged",
          by_count["worst"] < 1e-4 and by_count["never_flagged_under"] == 3
          and by_count["first_quiet_day_from"] == 263, by_count)
    check("6.4 simulated faults: from 20 sessions a day every first quiet day got `silent` itself, not another flag",
          all(v == 1 for lam, v in sim["silent"]["silent"].items() if lam >= 20), sim["silent"]["silent"])
    check("6.4 simulated faults: a tripling is flagged on 99% of days from 30 sessions a day, a 70% cut from 100",
          all(v >= 0.99 for lam, v in share["tripled"].items() if lam >= 30)
          and all(v >= 0.99 for lam, v in share["cut_by_70"].items() if lam >= 100),
          {k: share[k] for k in ("tripled", "cut_by_70")})
    heavy = out["one_heavy_session"]
    check("6.4 `repeated`, CodeRabbit's case through the file: 20 sessions each sending twice as many are `repeated`, "
          "and still with one of them sending 1,000; a clean day and that session alone are `ok`",
          {k: heavy[k]["verdict"] for k in ("doubled", "doubled_one_sends_1000", "clean", "one_sends_1000_alone")}
          == {"doubled": "repeated", "doubled_one_sends_1000": "repeated", "clean": "ok", "one_sends_1000_alone": "ok"},
          heavy)
    check("6.4 `repeated`, what the cap does not do: a heavy session still adds to the mean what a session at the cap "
          "does. A day just under the bar (16 of 20 sessions send 2) is `ok`, and `repeated` once one of the other "
          "four sends 1,000, counted as 2",
          (heavy["just_under_the_bar"]["verdict"], heavy["just_under_one_sends_1000"]["verdict"]) == ("ok", "repeated"),
          {k: heavy[k] for k in ("just_under_the_bar", "just_under_one_sends_1000")})
    rep = out["simulated_repeated"]
    steady = "28 days"
    own = [name for name in rep["clean"][steady] if "/" in name]
    check("6.4 simulated clean days, `repeated`: under 1 in 10,000 at every volume, for every event's own sessions "
          "and for the heavy tails, with the history drawn too (28 days of it, and 10)",
          bool(own) and all(v < 1e-4 for by_name in rep["clean"].values() for by_lam in by_name.values()
                            for v in by_lam.values()), rep["clean"])
    check("6.4 simulated `repeated`, a steady event: 3 times as many per session flagged on 99% of days from 50 "
          "sessions a day, 2 times on 90% from 100 (the events' own sessions)",
          all(rep["tripled"][steady][name][lam] >= 0.99 for name in own for lam in REPEATED_VOLUMES if lam >= 50)
          and all(rep["doubled"][steady][name][lam] >= 0.9 for name in own for lam in REPEATED_VOLUMES if lam >= 100),
          {k: {name: rep[k][steady][name] for name in own} for k in ("doubled", "tripled")})
    short = rep["short_history"]
    check("6.4 `repeated` asks the history for 10 times the day's sessions: CodeRabbit's case (100 before, 50 on the "
          "day, 10% of them sending 1,000) flags no clean day; without the ask, over 1 in 10,000",
          short["flagged"] == 0 and short["flagged_without_the_ask"] > 1e-4, short)
    clustered = [r for r in spread if r["event"] in CLUSTERED]
    check("6.4 counted by events, the events sent several times per session vary far beyond chance (over 2.5)",
          len(clustered) == 2 * len(CLUSTERED) and all(r["events_variance_to_mean"] > 2.5 for r in clustered), clustered)
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sessions", type=int, default=160_000)
    ap.add_argument("--out", default="results-module6.json")
    args = ap.parse_args()
    if args.sessions < m3.MIN_SESSIONS:
        ap.error(f"--sessions must be at least {m3.MIN_SESSIONS}: with fewer, a site or an event of a day can be empty")

    assert m3.EVENTS_SQL.count(m4.PROPS_M3) == 1
    m3.EVENTS_SQL = m3.EVENTS_SQL.replace(m4.PROPS_M3, m4.PROPS_REAL)
    workdir = Path(tempfile.mkdtemp(prefix="bbc-ch6-"))
    s = chs.Session(str(workdir / "db"))
    q(s, "SET output_format_json_quote_64bit_integers = 0")
    out: dict = {"sessions": args.sessions, "clickhouse": one(s, "SELECT version()")}
    t_start = time.time()
    try:
        out["data"] = m3.build(s, args.sessions)
        out["lesson_6_1_ttl"] = lesson_ttl(s)
        out["lesson_6_2_erase"] = lesson_erase(s)
        out["lesson_6_3_system"] = lesson_system(s)
        out["lesson_6_4_health"] = lesson_health(s, workdir)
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
