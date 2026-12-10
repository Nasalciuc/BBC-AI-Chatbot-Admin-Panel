"""Module 4 of the ClickHouse course ("When a query is slow"), run on module 3's data with a known answer.

Every number in ../README.md, part 4, comes from this file. One embedded ClickHouse (chDB), from scratch:
  0. Module 3's 160k sessions and 2.4M events in events v2, with props the size of real ones.
  1. Lesson 4.1, PREWHERE: a filter on a small column, then a big column read only where it matched.
  2. Lesson 4.2, questions the sort key does not serve (one page): nothing, a bloom filter, a set index,
     a projection.
  3. Lesson 4.3, the panel's daily numbers from an hourly rollup kept by a materialized view
     (rollup_hourly.sql): the same answer as the raw table, the read and write costs, and the three traps
     (history, partial rows, erasing a visitor).
  4. Lesson 4.4, the other MergeTree engines: SummingMergeTree and ReplacingMergeTree before and after a merge,
     and what FINAL costs.

Run:  pip install chdb  &&  python -I module4.py [--sessions 160000] [--out results-module4.json]
Nothing here touches a real database; it only writes a temporary directory. Exits 1 if a check fails.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path

from chdb import session as chs

sys.path.insert(0, str(Path(__file__).resolve().parent))  # python -I leaves the script's folder off sys.path
import module1 as m1  # noqa: E402
import module2 as m2  # noqa: E402
import module3 as m3  # noqa: E402

HERE = Path(__file__).resolve().parent
ROLLUP = HERE / "rollup_hourly.sql"
DAILY = HERE.parents[0] / "queries" / "daily_summary.sql"

# Module 3 writes a tiny props; real ones (after the session context left them, part 2) carry the element, its
# text, a value and form details: about 100-200 bytes.
PROPS_M3 = """concat('{"seq":', toString(idx), '}') AS props"""
PROPS_REAL = """concat('{"seq":', toString(idx), ',"el":"', ['button', 'field', 'link', 'window', 'row'][1 + cityHash64(n, idx, 70) % 5],
           '","text":"', ['Get my quote', 'Compare prices', 'Call us now', 'Chat with an agent', 'Show me fares', 'Continue'][1 + cityHash64(n, idx, 71) % 6],
           '","value":"', substr(hex(MD5(concat(toString(n), '/', toString(idx)))), 1, 6 + cityHash64(n, idx, 72) % 26),
           '","form":{"step":', toString(cityHash64(n, idx, 73) % 4), ',"field":"', ['from', 'to', 'depart', 'return', 'adults', 'cabin', 'name', 'phone', 'email'][1 + cityHash64(n, idx, 74) % 9],
           '"},"w":', toString(320 + cityHash64(n, idx, 75) % 1600), ',"h":', toString(560 + cityHash64(n, idx, 76) % 900), '}') AS props"""

CHECKS = m3.CHECKS
check, q, one, rows, measure = m3.check, m3.q, m3.one, m3.rows, m3.measure


def explain_granules(s: chs.Session, sql: str) -> dict:
    """Parts and granules after each index, from EXPLAIN indexes = 1 (the last 'Granules: a/b' per index)."""
    text = m1.text(q(s, "EXPLAIN indexes = 1 " + sql))
    found = re.findall(r"(PrimaryKey|Skip|MinMax|Min-Max|Partition)\b.*?Granules: (\d+)/(\d+)", text, flags=re.S)
    return {"steps": [{"index": n, "granules": int(a), "of": int(b)} for n, a, b in found],
            "projection": (re.search(r"ReadFromMergeTree \(([^)]*)\)", text) or [None, None])[1]}


def size_of(s: chs.Session, table: str, database: str = "bbc") -> dict:
    r = rows(s, f"""SELECT sum(rows) AS rows, sum(data_compressed_bytes) AS compressed, count() AS parts
        FROM system.parts WHERE active AND database = '{database}' AND table = '{table}'""")[0]
    return {k: int(v) for k, v in r.items()}


# ---------------------------------------------------------------- 1. lesson 4.1: PREWHERE

def lesson_prewhere(s: chs.Session) -> dict:
    out: dict = {"props_bytes_avg": round(float(one(s, "SELECT avg(length(props)) FROM bbc.events")), 1)}
    cases = {"rare_country_MD": "country = 'MD'", "tablets": "device = 'tablet'", "form_rows": "pos LIKE '%.form.%'"}
    for name, cond in cases.items():
        where = f"SELECT props FROM bbc.events WHERE site = 'bbc' AND {cond}"
        manual = f"SELECT props FROM bbc.events PREWHERE {cond} WHERE site = 'bbc'"
        matched = int(one(s, f"SELECT count() FROM bbc.events WHERE site = 'bbc' AND {cond}"))
        out[name] = {
            "condition": cond, "rows_matched": matched,
            "auto_prewhere": measure(s, where),
            "no_prewhere": measure(s, where + " SETTINGS optimize_move_to_prewhere = 0"),
            "manual_prewhere": measure(s, manual),
            "granules_with_a_match": int(one(s, f"""SELECT uniqExact(_part, intDiv(_part_offset, 8192))
                FROM bbc.events WHERE site = 'bbc' AND {cond}""")),
        }
        same = (one(s, f"SELECT sum(cityHash64(props)) FROM ({where})")
                == one(s, f"SELECT sum(cityHash64(props)) FROM ({where} SETTINGS optimize_move_to_prewhere = 0)"))
        check(f"4.1 {name}: the same rows with and without PREWHERE", same)
    out["granules_of_site_bbc"] = int(one(s, """SELECT uniqExact(_part, intDiv(_part_offset, 8192))
        FROM bbc.events WHERE site = 'bbc'"""))
    return out


# ---------------------------------------------------------------- 2. lesson 4.2: a question the key does not serve

def lesson_page(s: chs.Session) -> dict:
    ranked = rows(s, """SELECT page, count() AS events FROM bbc.events WHERE site = 'bbc' GROUP BY page
        ORDER BY events DESC, page""")
    pick = {"top": ranked[0], "middle": ranked[len(ranked) // 10], "rare": ranked[-1]}
    sql = "SELECT event, count() AS c FROM bbc.events WHERE site = 'bbc' AND page = '{p}' GROUP BY event"
    truth = {k: one(s, f"SELECT sum(cityHash64(event, c)) FROM ({sql.format(p=v['page'])})") for k, v in pick.items()}
    out: dict = {"pages": len(ranked), "picked": {k: {"page": v["page"], "events": int(v["events"])} for k, v in pick.items()},
                 "variants": {}}

    def run(label: str, settings: str = "") -> None:
        res = {}
        for k, v in pick.items():
            query = sql.format(p=v["page"]) + settings
            res[k] = {**measure(s, query), **explain_granules(s, query)}
            got = one(s, f"SELECT sum(cityHash64(event, c)) FROM ({query})")
            check(f"4.2 {label}, {k} page: same answer", got == truth[k])
        out["variants"][label] = res

    run("nothing")
    q(s, "ALTER TABLE bbc.events ADD INDEX page_bloom page TYPE bloom_filter(0.01) GRANULARITY 1")
    q(s, "ALTER TABLE bbc.events MATERIALIZE INDEX page_bloom SETTINGS mutations_sync = 2")
    run("bloom_filter")
    index_bytes = {}

    def keep_index_size() -> None:
        for r in rows(s, """SELECT name, sum(data_compressed_bytes) AS bytes FROM system.data_skipping_indices
                WHERE database = 'bbc' AND table = 'events' GROUP BY name"""):
            index_bytes[r["name"]] = int(r["bytes"])

    keep_index_size()
    q(s, "ALTER TABLE bbc.events DROP INDEX page_bloom")
    q(s, "ALTER TABLE bbc.events ADD INDEX page_set page TYPE set(0) GRANULARITY 1")
    q(s, "ALTER TABLE bbc.events MATERIALIZE INDEX page_set SETTINGS mutations_sync = 2")
    run("set")
    keep_index_size()
    out["index_bytes"] = index_bytes
    q(s, "ALTER TABLE bbc.events DROP INDEX page_set")
    q(s, "ALTER TABLE bbc.events ADD PROJECTION by_page (SELECT site, page, event, ts ORDER BY site, page, ts)")
    q(s, "ALTER TABLE bbc.events MATERIALIZE PROJECTION by_page SETTINGS mutations_sync = 2")
    run("projection")
    proj = rows(s, """SELECT name, sum(data_compressed_bytes) AS bytes FROM system.projection_parts
        WHERE database = 'bbc' AND table = 'events' AND active GROUP BY name""")
    out["projection_bytes"] = {r["name"]: int(r["bytes"]) for r in proj}
    q(s, "ALTER TABLE bbc.events DROP PROJECTION by_page SETTINGS mutations_sync = 2")
    out["table_bytes"] = size_of(s, "events")["compressed"]
    return out


# ---------------------------------------------------------------- 3. lesson 4.3: the hourly rollup

def rollup_ddl() -> list[str]:
    # Without its TTL, as the corpus it is compared with (module3.without_ttl): with it, a merge would drop the fixed
    # months of 2026 from the rollup once they are 13 months old, and the raw table would still hold them (CodeRabbit
    # #321).
    sql = m3.without_ttl(re.sub(r"^--.*$", "", ROLLUP.read_text(), flags=re.M))
    sql = sql.replace("CREATE TABLE IF NOT EXISTS events_hourly", "CREATE TABLE bbc.events_hourly")
    sql = sql.replace("CREATE MATERIALIZED VIEW IF NOT EXISTS events_hourly_mv TO events_hourly",
                      "CREATE MATERIALIZED VIEW bbc.events_hourly_mv TO bbc.events_hourly")
    sql = sql.replace("FROM events\n", "FROM bbc.events\n")
    return [part.strip() for part in sql.split(";") if part.strip()]


def mv_select() -> str:
    """The view's SELECT, to backfill history with the same expressions."""
    return rollup_ddl()[1].split(" AS\n", 1)[1]


READ_HOURLY = """SELECT toDate(hour, {tz:String}) AS day, uniqExactMerge(visitors) AS visitors,
    uniqExactMerge(sessions) AS sessions, sum(events) AS events, sum(money_events) AS money_events,
    uniqExactMerge(sessions_with_quote) AS sessions_with_quote, uniqExactMerge(sessions_with_contact) AS sessions_with_contact
FROM bbc.events_hourly
WHERE site = {site:String} AND hour >= toDateTime({from:Date}, {tz:String}) AND hour < toDateTime({to:Date} + 1, {tz:String})
GROUP BY day ORDER BY day"""


def wrong_days(raw: list[dict], hourly: list[dict]) -> list[str]:
    """The days whose counts differ, matched by date: a day one side lacks is a wrong day too (zip would drop it,
    CodeRabbit #321)."""
    by_raw, by_hourly = {r["day"]: r for r in raw}, {h["day"]: h for h in hourly}
    return sorted(d for d in by_raw.keys() | by_hourly.keys() if by_raw.get(d) != by_hourly.get(d))


def daily_both(s: chs.Session, tz: str) -> tuple[list[dict], list[dict], dict, dict]:
    params = {"site": "bbc", "from": m3.FIRST_DAY, "to": m3.LAST_DAY, "tz": tz}
    raw, raw_cost = m3.run_file(s, DAILY, **params)
    for k, v in params.items():
        q(s, f"SET param_{k} = '{v}'")
    return raw, rows(s, READ_HOURLY), raw_cost, measure(s, READ_HOURLY)


HOUR = "2026-12-01 14:00:00"


def insert_batches(s: chs.Session, table: str, batches: int = 120, seconds: int = 30) -> list[float]:
    """The engine's write (part 2.1): one INSERT per 30 s of events. Here one hour, in 120 INSERTs."""
    times = []
    for i in range(batches):
        lo = f"toDateTime64('{HOUR}', 3, 'UTC') + INTERVAL {i * seconds} SECOND"
        t0 = time.time()
        q(s, f"INSERT INTO {table} SELECT * FROM bbc.hour_rows WHERE ts >= {lo} AND ts < {lo} + INTERVAL {seconds} SECOND")
        times.append(time.time() - t0)
    return times


def lesson_rollup(s: chs.Session) -> dict:
    out: dict = {}
    table, view = rollup_ddl()
    q(s, table)
    q(s, view)
    # Trap 1: a view only sees rows inserted after it exists. History has to be copied in once.
    out["rows_in_rollup_after_create"] = int(one(s, "SELECT count() FROM bbc.events_hourly"))
    t0 = time.time()
    q(s, "INSERT INTO bbc.events_hourly " + mv_select())
    out["backfill_seconds"] = round(time.time() - t0, 2)
    q(s, "OPTIMIZE TABLE bbc.events_hourly FINAL")
    out["rollup_size"] = size_of(s, "events_hourly")
    out["events_size"] = size_of(s, "events")

    out["daily"] = {}
    for tz in ("UTC", "America/New_York"):
        raw, hourly, raw_cost, hourly_cost = daily_both(s, tz)
        out["daily"][tz] = {"days": len(raw), "raw": raw_cost, "rollup": hourly_cost,
                            "first_day_raw": raw[0], "first_day_rollup": hourly[0]}
        check(f"4.3 rollup = raw table, days in {tz}", raw == hourly, [len(raw), len(hourly)])

    # The write cost: one hour in 120 INSERTs (one per 30 s), into a copy without the view, then with it.
    # The hour's rows wait in a small table sorted by time, so each INSERT's own SELECT costs next to nothing.
    q(s, f"""CREATE TABLE bbc.hour_rows ENGINE = MergeTree ORDER BY ts AS SELECT * FROM bbc.events
        WHERE ts >= toDateTime64('{HOUR}', 3, 'UTC') AND ts < toDateTime64('{HOUR}', 3, 'UTC') + INTERVAL 1 HOUR""")
    q(s, "CREATE TABLE bbc.w_plain AS bbc.events")
    q(s, "CREATE TABLE bbc.w_view AS bbc.events")
    q(s, "CREATE TABLE bbc.w_view_hourly AS bbc.events_hourly")
    q(s, rollup_ddl()[1].replace("bbc.events_hourly_mv TO bbc.events_hourly", "bbc.w_view_mv TO bbc.w_view_hourly")
      .replace("FROM bbc.events\n", "FROM bbc.w_view\n"))
    q(s, "SYSTEM STOP MERGES bbc.w_view_hourly")
    plain = insert_batches(s, "bbc.w_plain")
    viewed = insert_batches(s, "bbc.w_view")
    out["insert_every_30_s"] = {"inserts": len(plain), "rows_per_insert": round(int(one(s, "SELECT count() FROM bbc.w_plain")) / len(plain), 1),
                                "ms_median_without_view": round(statistics.median(plain) * 1000, 2),
                                "ms_median_with_view": round(statistics.median(viewed) * 1000, 2)}

    # Trap 2: until a merge, one hour has one row per INSERT. Reads must GROUP BY and -Merge.
    out["partial_rows"] = {
        "rollup_rows_for_the_hour": int(one(s, "SELECT count() FROM bbc.w_view_hourly WHERE site = 'bbc'")),
        "events_in_the_first_row": int(one(s, "SELECT events FROM bbc.w_view_hourly WHERE site = 'bbc' LIMIT 1")),
        "events_summed": int(one(s, "SELECT sum(events) FROM bbc.w_view_hourly WHERE site = 'bbc'")),
        "events_of_the_hour": int(one(s, "SELECT count() FROM bbc.w_view WHERE site = 'bbc'")),
        "visitors_merged": int(one(s, "SELECT uniqExactMerge(visitors) FROM bbc.w_view_hourly WHERE site = 'bbc'")),
        "visitors_of_the_hour": int(one(s, "SELECT uniqExact(visitor_id) FROM bbc.w_view WHERE site = 'bbc'")),
    }
    pr = out["partial_rows"]
    check("4.3 partial rows add up when summed and merged", pr["events_summed"] == pr["events_of_the_hour"]
          and pr["visitors_merged"] == pr["visitors_of_the_hour"], pr)

    # Trap 3: erasing a visitor removes their rows, but the hourly states still count them. On the server the job
    # first waits for the engine (part 6.2), then pauses its inserts from this read of the hours until the rebuild is
    # written (README 4.3, CodeRabbit #321); here nothing else inserts.
    vis = one(s, """SELECT visitor_id FROM bbc.events WHERE site = 'bbc' GROUP BY visitor_id
        ORDER BY count() DESC, visitor_id LIMIT 1""")
    q(s, f"""CREATE TABLE bbc.erase_hours ENGINE = Memory AS SELECT DISTINCT site, toStartOfHour(toDateTime(ts)) AS hour
        FROM bbc.events WHERE visitor_id = '{vis}'""")
    t0 = time.time()
    q(s, f"ALTER TABLE bbc.events DELETE WHERE visitor_id = '{vis}' SETTINGS mutations_sync = 2")
    erase_s = round(time.time() - t0, 2)
    raw, hourly, _, _ = daily_both(s, "UTC")
    differ = wrong_days(raw, hourly)
    t0 = time.time()
    q(s, """ALTER TABLE bbc.events_hourly DELETE WHERE (site, hour) IN (SELECT site, hour FROM bbc.erase_hours)
        SETTINGS mutations_sync = 2""")
    q(s, "INSERT INTO bbc.events_hourly " + mv_select().replace(
        "GROUP BY site, hour", "WHERE (site, toStartOfHour(toDateTime(ts))) IN (SELECT site, hour FROM bbc.erase_hours) GROUP BY site, hour"))
    rebuild_s = round(time.time() - t0, 2)
    raw2, hourly2, _, _ = daily_both(s, "UTC")
    out["erase_visitor"] = {"visitor_hours": int(one(s, "SELECT count() FROM bbc.erase_hours")), "erase_seconds": erase_s,
                            "days_wrong_after_erase": len(differ), "rebuild_seconds": rebuild_s,
                            "days_wrong_after_rebuild": len(wrong_days(raw2, hourly2))}
    check("4.3 after erasing a visitor, the rollup is wrong until its hours are rebuilt", len(differ) > 0
          and out["erase_visitor"]["days_wrong_after_rebuild"] == 0, out["erase_visitor"])
    return out


# ---------------------------------------------------------------- 4. lesson 4.4: the other engines

def lesson_engines(s: chs.Session) -> dict:
    out: dict = {}
    # SummingMergeTree: counts per site, day and event, written per hour (24 INSERTs a day, like the engine).
    q(s, """CREATE TABLE bbc.daily_counts (site LowCardinality(String), day Date, event LowCardinality(String), n UInt64)
        ENGINE = SummingMergeTree ORDER BY (site, day, event)""")
    q(s, "SYSTEM STOP MERGES bbc.daily_counts")
    for h in range(24):
        q(s, f"""INSERT INTO bbc.daily_counts SELECT site, toDate(ts), event, count() FROM bbc.events
            WHERE toDate(ts) >= '2026-11-01' AND toHour(ts) = {h} GROUP BY site, toDate(ts), event""")
    key = "site = 'bbc' AND day = '2026-11-15' AND event = 'page_viewed'"
    truth = int(one(s, "SELECT count() FROM bbc.events WHERE site = 'bbc' AND toDate(ts) = '2026-11-15' AND event = 'page_viewed'"))
    out["summing"] = {
        "truth": truth,
        "rows_for_one_key_before_merge": int(one(s, f"SELECT count() FROM bbc.daily_counts WHERE {key}")),
        "n_read_as_one_row": int(one(s, f"SELECT n FROM bbc.daily_counts WHERE {key} LIMIT 1")),
        "sum_n": int(one(s, f"SELECT sum(n) FROM bbc.daily_counts WHERE {key}")),
        "with_final": int(one(s, f"SELECT n FROM bbc.daily_counts FINAL WHERE {key}")),
    }
    q(s, "SYSTEM START MERGES bbc.daily_counts")
    q(s, "OPTIMIZE TABLE bbc.daily_counts FINAL")
    out["summing"]["rows_for_one_key_after_merge"] = int(one(s, f"SELECT count() FROM bbc.daily_counts WHERE {key}"))
    check("4.4 SummingMergeTree: sum(n) = truth before the merge", out["summing"]["sum_n"] == truth)

    # ReplacingMergeTree: the latest state of each session, written again at every step (opened, submitted...).
    q(s, """CREATE TABLE bbc.session_state (session_id UUID, updated DateTime64(3, 'UTC'), step LowCardinality(String),
        site LowCardinality(String)) ENGINE = ReplacingMergeTree(updated) ORDER BY session_id""")
    q(s, "SYSTEM STOP MERGES bbc.session_state")
    steps = ["page_viewed", "quote_form_opened", "quote_form_submitting", "quote_form_submitted", "chat_channel_given"]
    for st in steps:
        q(s, f"""INSERT INTO bbc.session_state SELECT session_id, max(ts), '{st}', any(site) FROM bbc.events
            WHERE event = '{st}' GROUP BY session_id""")
    latest_truth = int(one(s, "SELECT uniqExact(session_id) FROM bbc.session_state"))
    plain = "SELECT count() FROM bbc.session_state WHERE site = 'bbc'"
    final = "SELECT count() FROM bbc.session_state FINAL WHERE site = 'bbc'"
    argmax = "SELECT count() FROM (SELECT session_id FROM bbc.session_state WHERE site = 'bbc' GROUP BY session_id)"
    out["replacing"] = {
        "rows": int(one(s, "SELECT count() FROM bbc.session_state")), "sessions": latest_truth,
        "count_without_final": int(one(s, plain)), "count_with_final": int(one(s, final)),
        "count_group_by": int(one(s, argmax)),
        "cost_without_final": measure(s, plain), "cost_final": measure(s, final), "cost_group_by": measure(s, argmax),
    }
    q(s, "SYSTEM START MERGES bbc.session_state")
    q(s, "OPTIMIZE TABLE bbc.session_state FINAL")
    out["replacing"]["count_after_merge"] = int(one(s, plain))
    check("4.4 ReplacingMergeTree: FINAL = one row per session",
          out["replacing"]["count_with_final"] == out["replacing"]["count_group_by"])
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sessions", type=int, default=160_000)
    ap.add_argument("--out", default="results-module4.json")
    args = ap.parse_args()
    if args.sessions < m3.MIN_SESSIONS:
        ap.error(f"--sessions must be at least {m3.MIN_SESSIONS}: with fewer, a site or an A/B arm can be empty")

    assert m3.EVENTS_SQL.count(PROPS_M3) == 1
    m3.EVENTS_SQL = m3.EVENTS_SQL.replace(PROPS_M3, PROPS_REAL)
    workdir = Path(tempfile.mkdtemp(prefix="bbc-ch4-"))
    s = chs.Session(str(workdir))
    q(s, "SET output_format_json_quote_64bit_integers = 0")
    out: dict = {"sessions": args.sessions, "clickhouse": one(s, "SELECT version()"),
                 "max_threads": int(one(s, "SELECT getSetting('max_threads')"))}
    t_start = time.time()
    try:
        out["data"] = m3.build(s, args.sessions)
        out["lesson_4_1_prewhere"] = lesson_prewhere(s)
        out["lesson_4_2_page"] = lesson_page(s)
        out["lesson_4_3_rollup"] = lesson_rollup(s)
        out["lesson_4_4_engines"] = lesson_engines(s)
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
