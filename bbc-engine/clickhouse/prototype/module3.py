"""Module 3 of the ClickHouse course ("Analytical queries"), run on data shaped like ours, with a known answer.

Every number in ../README.md, part 3, comes from this file. One embedded ClickHouse (chDB), from scratch:
  0. 160k sessions over 90 days, generated with known outcomes and kept in a truth table: the quote form
     (opened, submitting, submitted; late and double submits), the proactive chat (shown, engaged, message,
     contact), a card A/B test with a planted effect (4% against 5% per shown session) and module 2's arrival
     delay. The events go into events v2 (../schema/001_events.sql) as bbc.events, the server's name.
  1. Lesson 3.1, counting distinct: uniq, uniqCombined, uniqHLL12 against uniqExact: error, time, state size.
  2. Lesson 3.2, many numbers in one pass: -If combinators, and which filter belongs in WHERE.
  3. Lesson 3.3, funnels: event counts, distinct sessions and windowFunnel against the truth.
  4. Lesson 3.4, arrays and A/B: ARRAY JOIN on ab, the Wilson interval, counting across experiments.
  5. Lesson 3.5, quantiles of the arrival delay: quantile, quantileTDigest, quantileTiming against the exact one.
  6. Lesson 3.6, order inside a group: groupArray after ORDER BY against arraySort and groupArraySorted.
  7. The query files (../queries/*.sql), run as they are, checked against the truth.

Run:  pip install chdb  &&  python -I module3.py [--sessions 160000] [--out results-module3.json]
(--sessions takes at least 10000: with fewer, a site or an A/B arm can be empty and a lesson stops.)
Nothing here touches a real database; it only writes a temporary directory. Exits 1 if a check fails.
"""

from __future__ import annotations

import argparse
import json
import math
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

HERE = Path(__file__).resolve().parent
SCHEMA = HERE.parents[0] / "schema" / "001_events.sql"
QUERIES = HERE.parents[0] / "queries"

BASE = "2026-09-09 00:00:00"
DAYS = 90
FIRST_DAY, LAST_DAY = "2026-09-09", "2026-12-08"
MIN_SESSIONS = 10_000  # with fewer, a site or an A/B arm can be empty and a lesson stops before the report
MONEY = sorted(m1.MONEY)
QUOTE_STEPS = ["quote_form_opened", "quote_form_submitting", "quote_form_submitted"]
CHAT_STEPS = ["proactive_shown", "proactive_engaged", "chat_message_sent", "chat_channel_given"]
COUNTED = QUOTE_STEPS + CHAT_STEPS + ["page_viewed"]

CHECKS: list[dict] = []

# The live table's TTL (../schema/001_events.sql). The course's corpus is a fixed stretch of 2026: under this TTL a
# merge would drop its months once they are 13 months old, before the lessons read them (CodeRabbit #321). So the
# corpus goes without it, and the copies that study retention put it on themselves (with_live_ttl).
LIVE_TTL = re.search(r"^TTL (.+)$", SCHEMA.read_text(), re.M).group(1).strip()


def without_ttl(ddl: str) -> str:
    """The table's DDL without its TTL line: a corpus of fixed dates stays whole whatever day the course runs."""
    return re.sub(r"^TTL .*\n", "", ddl, flags=re.M)


def with_live_ttl(s: chs.Session, table: str) -> None:
    """The live TTL put on a copy made for a retention lesson: the copies of bbc.events carry none."""
    q(s, f"ALTER TABLE {table} MODIFY TTL {LIVE_TTL}")


def literal(text: str) -> str:
    """`text` as a ClickHouse string literal: a path under a folder named O'Brien is still one string."""
    return "'" + text.replace("\\", "\\\\").replace("'", "\\'") + "'"


def check(name: str, ok: bool, detail: object = "") -> bool:
    CHECKS.append({"check": name, "ok": bool(ok), "detail": detail})
    return bool(ok)


def q(s: chs.Session, sql: str, fmt: str = "TSV"):
    return s.query(sql, fmt)


def one(s: chs.Session, sql: str) -> str:
    return m1.text(q(s, sql)).strip()


def rows(s: chs.Session, sql: str) -> list[dict]:
    out = m1.text(q(s, sql, "JSONEachRow")).strip()
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def uuid_of(hex_expr: str) -> str:
    return (f"toUUID(lower(concat(substr({hex_expr},1,8),'-',substr({hex_expr},9,4),'-4',substr({hex_expr},14,3),"
            f"'-8',substr({hex_expr},18,3),'-',substr({hex_expr},21,12))))")


def measure(s: chs.Session, sql: str, runs: int = 3) -> dict:
    """Rows and bytes read from the table, and the median time, measured cold (module 2, part 1.2)."""
    stats = [m1.stats(q(s, m2.cold(sql) + " FORMAT Null")) for _ in range(runs)]
    return {"rows_read": stats[0]["rows_read"], "bytes_read": stats[0]["bytes_read"],
            "ms_median": round(statistics.median(r["seconds"] for r in stats) * 1000, 1)}


def pct(a: float, b: float) -> float:
    return round((a - b) / b * 100, 3) if b else 0.0


# ---------------------------------------------------------------- 0. data with a known answer

TRUTH_SQL = """
CREATE TABLE truth ENGINE = MergeTree ORDER BY n AS
SELECT
    toUInt32(number) AS n,
    cityHash64(number, 1) % @VISITORS@ AS vis,
    if(cityHash64(vis, 2) % 100 < 88, 'bbc', 'bct') AS site,
    @SESSION_ID@ AS session_id,
    @VISITOR_ID@ AS visitor_id,
    toDateTime64('@BASE@', 3, 'UTC') + toIntervalMillisecond(cityHash64(number, 3) % @SPAN_MS@) AS start,
    if(cityHash64(vis, 4) % 2 = 0, 'card_v1', 'card_v2') AS card,
    multiIf(cityHash64(vis, 5) % 3 != 0, '', cityHash64(vis, 6) % 2 = 0, 'offer_a', 'offer_b') AS offer,
    1 + cityHash64(number, 7) % 12 AS si,
    ['kayak','kayak','kayak','kayak','bing','bing','facebook','google','newsletter','','',''][si] AS source,
    ['cpc','cpc','cpc','cpc','cpc','cpc','paid_social','cpc','email','','',''][si] AS medium,
    if(source = 'kayak', ['cfmob','cfdesk','inlm','bundle'][1 + cityHash64(number, 8) % 4],
       if(source = '', '', concat('Campaign-', toString(cityHash64(number, 9) % 54)))) AS campaign,
    [1,1,1,1,1,1,2,2,2,3][1 + cityHash64(number, 10) % 10] AS device,
    if(cityHash64(vis, 11) % 100 < 82, 'US', @COUNTRIES@[1 + cityHash64(vis, 12) % @N_COUNTRIES@]) AS country,
    if(cityHash64(number, 13) % 100 < 97, 1, if(cityHash64(number, 13) % 2 = 0, 2, 0)) AS consent,
    @PAGES@[toUInt32(floor(exp((cityHash64(number, 14) % 1000000) / 1000000. * log(@N_PAGES@ + 1))))] AS page,
    ['w-2026.12.05', 'w-2026.12.07', 's-aaaebde'][1 + cityHash64(number, 15) % 3] AS build,
    ['JFK','ORD','LAX','IAH','MIA','BOS','ATL','SEA'][1 + cityHash64(number, 16) % 8] AS trip_from,
    ['LHR','CDG','FCO','FRA','AMS','HND','DXB','BCN'][1 + cityHash64(number, 17) % 8] AS trip_to,
    toUInt8(1 + cityHash64(number, 18) % 3) AS trip_passengers,
    -- the proactive chat: shown in 60% of sessions; engaged 4% of shown with card_v1, 5% with card_v2 (the planted
    -- effect); a message from 70% of those; a contact from 45% of those. All inside 14 minutes of the card.
    (cityHash64(number, 20) % 1000000) < 600000 AS shown,
    toUInt32(8000 + cityHash64(number, 21) % 30000) AS t_shown,
    shown AND (cityHash64(number, 22) % 1000000) < if(card = 'card_v2', 50000, 40000) AS engaged,
    toUInt32(t_shown + 2000 + cityHash64(number, 23) % 60000) AS t_engaged,
    engaged AND (cityHash64(number, 24) % 1000000) < 700000 AS msg,
    toUInt32(t_engaged + 3000 + cityHash64(number, 25) % 120000) AS t_msg,
    msg AND (cityHash64(number, 26) % 1000000) < 450000 AS given,
    toUInt32(t_msg + 20000 + cityHash64(number, 27) % 600000) AS t_given,
    -- the quote form: opened in 25% of sessions (45% of those open it again a minute later); submitting from 38% of
    -- openers, 5% of them 40-120 minutes later (outside a 30-minute window); submitted 0.3-4 s after submitting
    -- in 99%; 3% of those send submitted twice.
    (cityHash64(number, 30) % 1000000) < 250000 AS opened,
    toUInt32(5000 + cityHash64(number, 31) % 600000) AS t_open,
    opened AND (cityHash64(number, 32) % 1000000) < 450000 AS reopen,
    opened AND (cityHash64(number, 33) % 1000000) < 380000 AS submitting,
    submitting AND (cityHash64(number, 34) % 1000000) < 50000 AS late,
    toUInt32(t_open + if(late, 2400000 + cityHash64(number, 35) % 4800000, 20000 + cityHash64(number, 35) % 880000)) AS t_submitting,
    submitting AND (cityHash64(number, 36) % 1000000) < 990000 AS submitted,
    toUInt32(t_submitting + 300 + cityHash64(number, 37) % 3700) AS t_submitted,
    submitted AND (cityHash64(number, 38) % 1000000) < 30000 AS double_submit,
    -- the rest of a session: 1-5 page views, 0-15 clicks, field changes when the form is open, 1-3 web vitals,
    -- an error report in 4% of sessions.
    toUInt8(1 + cityHash64(number, 40) % 5) AS n_views,
    toUInt8(cityHash64(number, 41) % 16) AS n_clicks,
    toUInt8(if(opened, 2 + cityHash64(number, 42) % 7, 0)) AS n_fields,
    toUInt8(1 + cityHash64(number, 43) % 3) AS n_vitals,
    (cityHash64(number, 44) % 100) < 4 AS has_error
FROM numbers(@SESSIONS@)
"""

EVENTS_SQL = """
INSERT INTO bbc.events (event_id, ts, lag_ms, site, event, category, visitor_id, session_id, page, pos, source, medium,
                        campaign, device, country, consent, ab, build, route_from, route_to, cabin, passengers, props)
SELECT
    @EVENT_ID@ AS event_id,
    start + toIntervalMillisecond(e.2) AS ts,
    toInt32(@LAG@) AS lag_ms,
    site,
    e.1 AS ev,
    multiIf(ev IN @MONEY@, 'money', startsWith(ev, 'rd_'), 'tech', 'product') AS category,
    visitor_id,
    session_id,
    if(ev = 'page_viewed' AND idx > 1, @PAGES@[1 + cityHash64(n, idx, 50) % 60], page) AS pg,
    concat(if(pg = '/', 'home', splitByChar('/', pg)[2]), '.',
           if(startsWith(ev, 'quote_'), 'form', ['hero', 'card', 'list', 'footer'][1 + cityHash64(n, idx, 51) % 4]), '.',
           ['button', 'field', 'link', 'window', 'row'][1 + cityHash64(n, idx, 52) % 5]) AS pos,
    source, medium, campaign, device, country, consent,
    arrayFilter(x -> x != '', [card, offer]) AS ab,
    build,
    if(startsWith(ev, 'quote_'), trip_from, '') AS route_from,
    if(startsWith(ev, 'quote_'), trip_to, '') AS route_to,
    if(startsWith(ev, 'quote_'), 'business', '') AS cabin,
    if(startsWith(ev, 'quote_'), trip_passengers, 0) AS passengers,
    concat('{"seq":', toString(idx), '}') AS props
FROM
(
    SELECT *,
        arrayConcat(
            arrayMap(i -> ('page_viewed', toUInt32(i * 30000)), range(n_views)),
            arrayMap(i -> ('element_clicked', toUInt32(1000 + cityHash64(n, i, 60) % 900000)), range(n_clicks)),
            arrayMap(i -> ('rd_web_vitals', toUInt32(2500 + i * 10000)), range(n_vitals)),
            if(has_error, [('rd_error', toUInt32(1500 + cityHash64(n, 61) % 600000))], []),
            if(shown, [('proactive_shown', t_shown)], []),
            if(engaged, [('proactive_engaged', t_engaged)], []),
            if(msg, [('chat_message_sent', t_msg)], []),
            if(given, [('chat_channel_given', t_given)], []),
            if(opened, [('quote_form_opened', t_open)], []),
            if(reopen, [('quote_form_opened', toUInt32(t_open + 60000))], []),
            arrayMap(i -> ('field_changed', toUInt32(t_open + 2000 + i * 4000)), range(n_fields)),
            if(submitting, [('quote_form_submitting', t_submitting)], []),
            if(submitted, [('quote_form_submitted', t_submitted)], []),
            if(double_submit, [('quote_form_submitted', toUInt32(t_submitted + 1500))], [])
        ) AS evs
    FROM truth
)
ARRAY JOIN evs AS e, arrayEnumerate(evs) AS idx
SETTINGS max_insert_block_size = 1048576
"""


def build(s: chs.Session, sessions: int) -> dict:
    t0 = time.time()
    visitors = int(sessions * 0.7)
    sql = (TRUTH_SQL.replace("@VISITORS@", str(visitors)).replace("@SESSIONS@", str(sessions))
           .replace("@BASE@", BASE).replace("@SPAN_MS@", str(DAYS * 86400 * 1000))
           .replace("@SESSION_ID@", uuid_of("hex(MD5(concat('s', toString(number))))"))
           .replace("@VISITOR_ID@", uuid_of("hex(MD5(concat('v', toString(vis))))"))
           .replace("@COUNTRIES@", m2.arr(m2.OTHER_COUNTRIES)).replace("@N_COUNTRIES@", str(len(m2.OTHER_COUNTRIES)))
           .replace("@PAGES@", m2.arr(m2.PAGES_REAL)).replace("@N_PAGES@", str(len(m2.PAGES_REAL))))
    q(s, sql)

    ddl = without_ttl(re.sub(r"^--.*$", "", SCHEMA.read_text(), flags=re.M)).replace(
        "CREATE TABLE IF NOT EXISTS events", "CREATE TABLE bbc.events")
    q(s, "CREATE DATABASE bbc")
    q(s, ddl)
    sql = (EVENTS_SQL.replace("@EVENT_ID@", uuid_of("hex(MD5(concat(toString(n), '-', toString(idx))))"))
           .replace("@LAG@", m2.LAG_SQL.replace("h_lag", "(cityHash64(event_id, 41) % 1000000)")).replace("@MONEY@", "(" + ",".join(f"'{e}'" for e in MONEY) + ")")
           .replace("@PAGES@", m2.arr(m2.PAGES_REAL)))
    q(s, sql)
    q(s, "OPTIMIZE TABLE bbc.events FINAL")
    shape = rows(s, """SELECT count() AS events, uniqExact(session_id) AS sessions, uniqExact(visitor_id) AS visitors,
        countIf(site = 'bbc') AS bbc_events, min(ts) AS first_ts, max(ts) AS last_ts,
        countIf(event = 'quote_form_opened') AS opened_events, countIf(event = 'proactive_shown') AS shown_events
        FROM bbc.events""")[0]
    truth = rows(s, """SELECT count() AS sessions, countIf(site = 'bbc') AS bbc_sessions, uniqExact(vis) AS visitors,
        sum(shown) AS shown_sessions, sum(engaged) AS engaged_sessions, sum(opened) AS opened_sessions,
        sum(submitting) AS submitting_sessions, sum(late) AS late_sessions, sum(submitted) AS submitted_sessions,
        sum(double_submit) AS double_submit_sessions FROM truth""")[0]
    parts = one(s, "SELECT count() FROM system.parts WHERE active AND database = 'bbc' AND table = 'events'")
    return {"seconds": round(time.time() - t0, 1), "events_table": shape, "truth_table": truth,
            "events_per_session": round(shape["events"] / truth["sessions"], 2), "active_parts": int(parts)}


# ---------------------------------------------------------------- 1. lesson 3.1: counting distinct

UNIQ = ["uniq", "uniqCombined", "uniqCombined64", "uniqHLL12", "uniqExact"]


def lesson_uniq(s: chs.Session) -> dict:
    out: dict = {"period_90_days": {}, "daily": {}}
    where = "FROM bbc.events WHERE site = 'bbc'"
    exact = int(one(s, f"SELECT uniqExact(visitor_id) {where}"))
    for f in UNIQ:
        value = int(one(s, f"SELECT {f}(visitor_id) {where}"))
        state = int(one(s, f"SELECT length(toString({f}State(visitor_id))) {where}"))
        out["period_90_days"][f] = {"value": value, "error_pct": pct(value, exact), "state_bytes": state,
                                    **measure(s, f"SELECT {f}(visitor_id) {where}")}
    out["period_90_days"]["exact"] = exact

    funcs = ", ".join(f"{f}(visitor_id) AS {f}" for f in UNIQ)
    daily = rows(s, f"SELECT toDate(ts) AS day, {funcs} {where} GROUP BY day ORDER BY day")
    for f in UNIQ[:-1]:
        errs = [abs(pct(int(r[f]), int(r["uniqExact"]))) for r in daily]
        out["daily"][f] = {"max_abs_error_pct": max(errs), "median_abs_error_pct": round(statistics.median(errs), 3),
                           "days_over_1_pct": sum(e > 1 for e in errs), "days": len(errs)}
    out["daily"]["visitors_per_day_median"] = statistics.median(int(r["uniqExact"]) for r in daily)

    summed = sum(int(r["uniqExact"]) for r in daily)
    merged = rows(s, f"""SELECT uniqExactMerge(e) AS exact_merged, uniqMerge(u) AS uniq_merged FROM (
        SELECT toDate(ts) AS day, uniqExactState(visitor_id) AS e, uniqState(visitor_id) AS u {where} GROUP BY day)""")[0]
    out["rollup"] = {"sum_of_daily_exact": summed, "period_exact": exact, "sum_over_period": round(summed / exact, 3),
                     "uniqExactMerge_of_daily_states": int(merged["exact_merged"]),
                     "uniqMerge_of_daily_states": int(merged["uniq_merged"]),
                     "uniq_over_period": out["period_90_days"]["uniq"]["value"]}
    check("3.1 uniqExactMerge of daily states = uniqExact over the period", int(merged["exact_merged"]) == exact,
          [int(merged["exact_merged"]), exact])
    return out


# ---------------------------------------------------------------- 2. lesson 3.2: one pass

def lesson_one_pass(s: chs.Session) -> dict:
    ifs = ", ".join(f"countIf(event = '{e}') AS {e}" for e in COUNTED)
    in_list = "(" + ", ".join(f"'{e}'" for e in COUNTED) + ")"
    separate = [measure(s, f"SELECT count() FROM bbc.events WHERE site = 'bbc' AND event = '{e}'") for e in COUNTED]
    values_sep = {e: int(one(s, f"SELECT count() FROM bbc.events WHERE site = 'bbc' AND event = '{e}'")) for e in COUNTED}
    with_where = f"SELECT {ifs} FROM bbc.events WHERE site = 'bbc' AND event IN {in_list}"
    no_where = f"SELECT {ifs} FROM bbc.events WHERE site = 'bbc'"
    values_where = {k: int(v) for k, v in rows(s, with_where)[0].items()}
    values_all = {k: int(v) for k, v in rows(s, no_where)[0].items()}
    check("3.2 the three ways give the same counts", values_sep == values_where == values_all, values_where)
    total = int(one(s, "SELECT count() FROM bbc.events WHERE site = 'bbc'"))
    return {
        "metrics": len(COUNTED), "rows_site_bbc": total, "values": values_where,
        "separate_queries": {"rows_read": sum(r["rows_read"] for r in separate),
                             "bytes_read": sum(r["bytes_read"] for r in separate),
                             "ms_total": round(sum(r["ms_median"] for r in separate), 1)},
        "one_query_where_event_in": measure(s, with_where),
        "one_query_countIf_only": measure(s, no_where),
    }


# ---------------------------------------------------------------- 3. lesson 3.3: funnels

def funnel_counts(s: chs.Session, ts_expr: str, window: int, mode: str = "") -> list[int]:
    mode_sql = f", '{mode}'" if mode else ""
    conds = ", ".join(f"event = '{e}'" for e in QUOTE_STEPS)
    in_list = "(" + ", ".join(f"'{e}'" for e in QUOTE_STEPS) + ")"
    r = rows(s, f"""SELECT countIf(l >= 1) AS l1, countIf(l >= 2) AS l2, countIf(l >= 3) AS l3 FROM (
        SELECT session_id, windowFunnel({window}{mode_sql})({ts_expr}, {conds}) AS l
        FROM bbc.events WHERE site = 'bbc' AND event IN {in_list} GROUP BY session_id)""")[0]
    return [int(r["l1"]), int(r["l2"]), int(r["l3"])]


def lesson_funnels(s: chs.Session) -> dict:
    truth = rows(s, """SELECT countIf(l >= 1) AS l1, countIf(l >= 2) AS l2, countIf(l >= 3) AS l3,
        countIf(submitting AND late) AS late_submits, countIf(double_submit) AS double_submits,
        countIf(reopen) AS reopened,
        countIf(submitted AND intDiv(toUnixTimestamp64Milli(start) + t_submitting, 1000)
                            = intDiv(toUnixTimestamp64Milli(start) + t_submitted, 1000)) AS submit_pair_same_second
        FROM (SELECT *, if(NOT opened, 0, if(submitting AND NOT late, if(submitted, 3, 2), 1)) AS l
              FROM truth WHERE site = 'bbc')""")[0]
    truth_levels = [int(truth["l1"]), int(truth["l2"]), int(truth["l3"])]
    in_list = "('" + "', '".join(QUOTE_STEPS) + "')"
    counts = ", ".join(f"countIf(event = '{e}') AS s{i}" for i, e in enumerate(QUOTE_STEPS))
    uniqs = ", ".join(f"uniqExactIf(session_id, event = '{e}') AS s{i}" for i, e in enumerate(QUOTE_STEPS))
    events = rows(s, f"SELECT {counts} FROM bbc.events WHERE site = 'bbc' AND event IN {in_list}")[0]
    distinct = rows(s, f"SELECT {uniqs} FROM bbc.events WHERE site = 'bbc' AND event IN {in_list}")[0]
    ms = "toUInt64(toUnixTimestamp64Milli(ts))"
    out = {
        "truth": {"levels_at_least": truth_levels,
                  **{k: int(v) for k, v in truth.items() if k not in ("l1", "l2", "l3")}},
        "event_counts": [int(events[f"s{i}"]) for i in range(3)],
        "distinct_sessions_per_step": [int(distinct[f"s{i}"]) for i in range(3)],
        "windowFunnel_ms": funnel_counts(s, ms, 1800000),
        "windowFunnel_ms_strict_increase": funnel_counts(s, ms, 1800000, "strict_increase"),
        "windowFunnel_seconds": funnel_counts(s, "toDateTime(ts)", 1800),
        "windowFunnel_seconds_strict_increase": funnel_counts(s, "toDateTime(ts)", 1800, "strict_increase"),
        "windowFunnel_on_DateTime64": m2.error_of(s, f"""SELECT windowFunnel(1800000)(ts, event = 'quote_form_opened')
            FROM bbc.events WHERE site = 'bbc' AND event = 'quote_form_opened' GROUP BY session_id"""),
        "cost_windowFunnel_ms": measure(s, f"""SELECT count() FROM (SELECT session_id, windowFunnel(1800000)({ms},
            event = 'quote_form_opened', event = 'quote_form_submitting', event = 'quote_form_submitted') AS l
            FROM bbc.events WHERE site = 'bbc' AND event IN {in_list} GROUP BY session_id)"""),
    }
    check("3.3 windowFunnel on milliseconds = truth", out["windowFunnel_ms"] == truth_levels,
          [out["windowFunnel_ms"], truth_levels])
    out["errors_vs_truth_pct"] = {
        k: [pct(a, b) for a, b in zip(out[k], truth_levels)]
        for k in ("event_counts", "distinct_sessions_per_step", "windowFunnel_ms", "windowFunnel_ms_strict_increase",
                  "windowFunnel_seconds", "windowFunnel_seconds_strict_increase")}
    # The same-second pairs: a toy case shows what each mode does with two steps in one second, in both orders.
    # The first step of each order happens at .300 and the second at .700, so "c then b" is reversed in time too.
    toy = {}
    stamps = ("2026-01-01 00:10:00.300", "2026-01-01 00:10:00.700")
    for order in (("b", "c"), ("c", "b")):
        vals = ", ".join(["('2026-01-01 00:00:00.000', 'a')"] + [f"('{t}', '{x}')" for t, x in zip(stamps, order)])
        for mode in ("", "strict_increase"):
            m = f", '{mode}'" if mode else ""
            toy[f"{order[0]}_then_{order[1]}_{mode or 'default'}"] = {
                "seconds": int(one(s, f"SELECT windowFunnel(1800{m})(toDateTime(t), e = 'a', e = 'b', e = 'c') FROM values('t DateTime64(3), e String', {vals})")),
                "ms": int(one(s, f"SELECT windowFunnel(1800000{m})(toUInt64(toUnixTimestamp64Milli(t)), e = 'a', e = 'b', e = 'c') FROM values('t DateTime64(3), e String', {vals})"))}
    out["same_second_toy"] = toy
    return out


# ---------------------------------------------------------------- 4. lesson 3.4: arrays and A/B

def wilson(k: int, n: int, z: float = 1.959964) -> tuple[float, float]:
    p = k / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return round(centre - half, 5), round(centre + half, 5)


def lesson_ab(s: chs.Session) -> dict:
    truth = {r["arm"]: r for r in rows(s, """SELECT arm, count() AS exposed, countIf(conv) AS converted FROM (
        SELECT visitor_id, any(card) AS arm, max(shown) AS exp, max(engaged) AS conv FROM truth
        WHERE site = 'bbc' GROUP BY visitor_id) WHERE exp GROUP BY arm ORDER BY arm""")}
    per_session = {r["card"]: r for r in rows(s, """SELECT card, sum(shown) AS n_shown, sum(engaged) AS n_engaged,
        round(n_engaged / n_shown, 5) AS rate FROM truth WHERE site = 'bbc' GROUP BY card ORDER BY card""")}
    assigned = {r["arm"]: int(r["visitors"]) for r in rows(s, """SELECT arm, uniqExact(visitor_id) AS visitors
        FROM bbc.events ARRAY JOIN ab AS arm WHERE site = 'bbc' AND startsWith(arm, 'card_') GROUP BY arm ORDER BY arm""")}
    n1, n2 = assigned["card_v1"], assigned["card_v2"]
    chi2 = (n1 - n2) ** 2 / (n1 + n2)
    t1, t2 = truth["card_v1"], truth["card_v2"]
    p1, p2 = int(t1["converted"]) / int(t1["exposed"]), int(t2["converted"]) / int(t2["exposed"])
    se = math.sqrt(p1 * (1 - p1) / int(t1["exposed"]) + p2 * (1 - p2) / int(t2["exposed"]))
    across = int(one(s, """SELECT count() FROM (SELECT arm, visitor_id FROM bbc.events ARRAY JOIN ab AS arm
        WHERE site = 'bbc' AND event = 'proactive_shown' GROUP BY arm, visitor_id)"""))
    once = int(one(s, "SELECT uniqExact(visitor_id) FROM bbc.events WHERE site = 'bbc' AND event = 'proactive_shown'"))
    return {
        "planted_per_session": per_session,
        "truth_per_visitor": {arm: {"exposed": int(r["exposed"]), "converted": int(r["converted"]),
                                    "rate": round(int(r["converted"]) / int(r["exposed"]), 5),
                                    "wilson_95": wilson(int(r["converted"]), int(r["exposed"]))}
                              for arm, r in truth.items()},
        "difference": {"v2_minus_v1": round(p2 - p1, 5), "ci_95": [round(p2 - p1 - 1.959964 * se, 5),
                                                                  round(p2 - p1 + 1.959964 * se, 5)],
                       "relative_lift_pct": round((p2 / p1 - 1) * 100, 1)},
        "sample_ratio": {"card_v1": n1, "card_v2": n2, "chi2": round(chi2, 3),
                         "p_value": round(math.erfc(math.sqrt(chi2 / 2)), 4)},
        "counting_across_experiments": {"visitor_arm_pairs_all_experiments": across, "visitors_shown": once,
                                        "overcount": round(across / once, 3)},
    }


# ---------------------------------------------------------------- 5. lesson 3.5: quantiles

def lesson_quantiles(s: chs.Session) -> dict:
    where = "FROM bbc.events WHERE site = 'bbc'"
    levels = "0.5, 0.95, 0.99"
    exact = json.loads(one(s, f"SELECT quantilesExact({levels})(lag_ms) {where}"))
    out: dict = {"exact": exact, "share_over_30_s_pct": round(float(one(s, f"SELECT countIf(lag_ms > 30000) / count() * 100 {where}")), 3),
                 "max_ms": int(one(s, f"SELECT max(lag_ms) {where}")), "functions": {}}
    runs = [json.loads(one(s, f"SELECT quantiles({levels})(lag_ms) {where}")) for _ in range(5)]
    out["functions"]["quantile_5_runs"] = {"results": runs, "distinct_results": len({json.dumps(r) for r in runs})}
    for f in ("quantilesExact", "quantiles", "quantilesTDigest", "quantilesTiming", "quantilesBFloat16"):
        sql = f"SELECT {f}({levels})(lag_ms) {where}"
        try:
            got = json.loads(one(s, sql))
        except Exception as exc:  # noqa: silent — a function this build lacks is a result; it goes into the file
            out["functions"][f] = {"error": str(exc).splitlines()[0][:200]}
            continue
        out["functions"][f] = {"values": got, "error_pct": [pct(float(a), float(b)) for a, b in zip(got, exact)],
                               **measure(s, sql)}
    return out


# ---------------------------------------------------------------- 6. lesson 3.6: order inside a group

def lesson_order(s: chs.Session) -> dict:
    base = """FROM bbc.events WHERE site = 'bbc' AND category != 'tech' AND event NOT IN ('element_clicked', 'field_changed')"""
    a = f"""SELECT session_id, arraySlice(groupArray(event), 1, 4) AS p FROM (SELECT session_id, ts, event {base}
            ORDER BY session_id, ts) GROUP BY session_id"""
    b = f"""SELECT session_id, arrayMap(x -> x.2, arraySlice(arraySort(groupArray((ts, event))), 1, 4)) AS p {base}
            GROUP BY session_id"""
    c = f"SELECT session_id, arrayMap(x -> x.2, groupArraySorted(4)((ts, event))) AS p {base} GROUP BY session_id"

    def differ(x: str, y: str, settings: str = "") -> int:
        return int(one(s, f"SELECT countIf(x.p != y.p) FROM ({x}) AS x INNER JOIN ({y}) AS y USING session_id {settings}"))

    sessions = int(one(s, f"SELECT uniqExact(session_id) {base}"))
    out = {
        "sessions": sessions,
        "groupArray_after_order_by_wrong_sessions": {
            f"max_threads_{t}": differ(a, b, f"SETTINGS max_threads = {t}") for t in (1, 2, 8, 16)},
        "groupArraySorted_vs_arraySort_differ": differ(c, b),
        "cost": {"groupArray_after_order_by": measure(s, a), "arraySort_of_groupArray": measure(s, b),
                 "groupArraySorted": measure(s, c)},
        "top_paths": rows(s, f"SELECT p AS path, count() AS sessions FROM ({b}) GROUP BY p ORDER BY sessions DESC, p LIMIT 5"),
    }
    check("3.6 groupArraySorted = arraySort", out["groupArraySorted_vs_arraySort_differ"] == 0,
          out["groupArraySorted_vs_arraySort_differ"])

    gap = rows(s, """SELECT quantileExact(0.5)(d) AS median_ms, count() AS sessions FROM (
        SELECT session_id, dateDiff('millisecond', minIf(ts, event = 'quote_form_opened'),
                                    minIf(ts, event = 'quote_form_submitting')) AS d
        FROM bbc.events WHERE site = 'bbc' AND event IN ('quote_form_opened', 'quote_form_submitting')
        GROUP BY session_id HAVING countIf(event = 'quote_form_submitting') > 0)""")[0]
    gap_truth = rows(s, """SELECT quantileExact(0.5)(toInt64(t_submitting) - t_open) AS median_ms, count() AS sessions
        FROM truth WHERE site = 'bbc' AND submitting""")[0]
    out["open_to_submit"] = {"query": gap, "truth": gap_truth}
    check("3.6 time from opening to submitting = truth", gap == gap_truth, [gap, gap_truth])
    return out


# ---------------------------------------------------------------- 7. the query files

def params_of(path: Path) -> dict[str, str]:
    return dict(re.findall(r"^--\s*param\s+(\w+)\s*=[ \t]*(.*?)\s*$", path.read_text(), flags=re.M))


def run_file(s: chs.Session, path: Path, **override: object) -> tuple[list[dict], dict]:
    params = {**params_of(path), **{k: str(v) for k, v in override.items()}}
    for k, v in params.items():
        q(s, f"SET param_{k} = '" + v.replace("\\", "\\\\").replace("'", "\\'") + "'")
    sql = path.read_text().rstrip().rstrip(";")
    return rows(s, sql), measure(s, sql)


def query_files(s: chs.Session, order: dict) -> dict:
    out: dict = {}
    full = {"from": FIRST_DAY, "to": LAST_DAY}
    # The sessions start within DAYS days of BASE and the last ones end on the day after, so the queries ask for
    # every calendar day from FIRST_DAY to LAST_DAY inclusive: one more than DAYS. "cohort" below means that window.
    out["query_window"] = {"from": FIRST_DAY, "to": LAST_DAY, "sessions_start_within_days": DAYS}
    for path in sorted(QUERIES.glob("*.sql")):
        result, cost = run_file(s, path)
        out[path.name] = {"params": params_of(path), "rows_with_header_params": len(result), "cost_header_params": cost}

    got, cost = run_file(s, QUERIES / "funnel.sql", **full)
    truth_q = [int(v) for v in one(s, """SELECT countIf(l >= 1), countIf(l >= 2), countIf(l >= 3) FROM (
        SELECT if(NOT opened, 0, if(submitting AND NOT late, if(submitted, 3, 2), 1)) AS l FROM truth WHERE site = 'bbc')""").split("\t")]
    at_least = [int(next((r["sessions_at_least"] for r in got if int(r["level"]) == k), 0)) for k in (1, 2, 3)]
    out["funnel.sql"]["quote_cohort"] = {"sessions_at_least": at_least, "truth": truth_q, "cost": cost}
    check("7 funnel.sql, quote form = truth", at_least == truth_q, [at_least, truth_q])

    got, cost = run_file(s, QUERIES / "funnel.sql", **full, step1=CHAT_STEPS[0], step2=CHAT_STEPS[1],
                         step3=CHAT_STEPS[2], step4=CHAT_STEPS[3])
    truth_c = [int(v) for v in one(s, """SELECT countIf(shown), countIf(engaged), countIf(msg), countIf(given)
        FROM truth WHERE site = 'bbc'""").split("\t")]
    at_least = [int(next((r["sessions_at_least"] for r in got if int(r["level"]) == k), 0)) for k in (1, 2, 3, 4)]
    out["funnel.sql"]["chat_cohort"] = {"sessions_at_least": at_least, "truth": truth_c, "cost": cost}
    check("7 funnel.sql, proactive chat = truth", at_least == truth_c, [at_least, truth_c])

    # A period with no sessions at all still gives a row per step, all zero.
    empty = {"from": "2020-01-01", "to": "2020-01-07"}
    got3, _ = run_file(s, QUERIES / "funnel.sql", **empty)
    got4, _ = run_file(s, QUERIES / "funnel.sql", **empty, step1=CHAT_STEPS[0], step2=CHAT_STEPS[1],
                       step3=CHAT_STEPS[2], step4=CHAT_STEPS[3])
    as_tuples = [[(int(r["level"]), int(r["sessions_stopped_here"]), int(r["sessions_at_least"])) for r in g]
                 for g in (got3, got4)]
    out["funnel.sql"]["no_sessions"] = {"three_steps": as_tuples[0], "four_steps": as_tuples[1]}
    check("7 funnel.sql on a period without sessions: a row per step, all zero",
          as_tuples == [[(k, 0, 0) for k in range(1, 4)], [(k, 0, 0) for k in range(1, 5)]], as_tuples)

    got, cost = run_file(s, QUERIES / "ab_readout.sql", **full)
    truth_ab = {r["arm"]: [int(r["exposed"]), int(r["converted"])] for r in rows(s, """SELECT arm,
        count() AS exposed, countIf(conv) AS converted FROM (SELECT visitor_id, any(card) AS arm, max(shown) AS exp,
        max(engaged) AS conv FROM truth WHERE site = 'bbc' GROUP BY visitor_id) WHERE exp GROUP BY arm""")}
    mine = {r["arm"]: [int(r["exposed"]), int(r["converted"])] for r in got}
    out["ab_readout.sql"]["card_cohort"] = {"rows": got, "truth": truth_ab, "cost": cost}
    check("7 ab_readout.sql = truth", mine == truth_ab, [mine, truth_ab])
    intervals_ok = all(abs(float(r["rate_low"]) - wilson(int(r["converted"]), int(r["exposed"]))[0]) < 1e-4
                       and abs(float(r["rate_high"]) - wilson(int(r["converted"]), int(r["exposed"]))[1]) < 1e-4 for r in got)
    check("7 ab_readout.sql Wilson interval = the formula in Python", intervals_ok)

    got, cost = run_file(s, QUERIES / "daily_summary.sql", **full)
    total = int(one(s, f"""SELECT count() FROM bbc.events WHERE site = 'bbc'
        AND ts >= toDateTime('{FIRST_DAY}', 'UTC') AND ts < toDateTime('{LAST_DAY}', 'UTC') + INTERVAL 1 DAY"""))
    out["daily_summary.sql"]["cohort"] = {"calendar_days": len(got), "events": sum(int(r["events"]) for r in got),
                                           "events_direct": total, "cost": cost,
                                           "visitors_per_day_median": statistics.median(int(r["visitors"]) for r in got)}
    check("7 daily_summary.sql events add up", sum(int(r["events"]) for r in got) == total)

    got, cost = run_file(s, QUERIES / "arrival_lag.sql", **full)
    out["arrival_lag.sql"]["cohort"] = {"calendar_days": len(got), "cost": cost, "first_day": got[0] if got else None}

    got, cost = run_file(s, QUERIES / "session_paths.sql", **full, top=5)
    out["session_paths.sql"]["cohort"] = {"rows": got, "cost": cost}
    lesson = [(tuple(r["path"]), int(r["sessions"])) for r in order["top_paths"]]
    check("7 session_paths.sql = lesson 3.6", [(tuple(r["path"]), int(r["sessions"])) for r in got] == lesson)

    vis = one(s, "SELECT visitor_id FROM bbc.events WHERE site = 'bbc' GROUP BY visitor_id ORDER BY count() DESC, visitor_id LIMIT 1")
    got, cost = run_file(s, QUERIES / "visitor_timeline.sql", visitor=vis)
    expected = int(one(s, f"SELECT count() FROM bbc.events WHERE visitor_id = '{vis}' SETTINGS optimize_use_projections = 0"))
    ordered = all(got[i]["ts"] <= got[i + 1]["ts"] for i in range(len(got) - 1))
    out["visitor_timeline.sql"]["busiest_visitor"] = {"events": len(got), "expected": expected, "ordered": ordered,
                                                      "cost": cost}
    check("7 visitor_timeline.sql returns every event, in order", len(got) == expected and ordered, [len(got), expected])
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sessions", type=int, default=160_000)
    ap.add_argument("--out", default="results-module3.json")
    args = ap.parse_args()
    if args.sessions < MIN_SESSIONS:
        ap.error(f"--sessions must be at least {MIN_SESSIONS}: with fewer, a site or an A/B arm can be empty")

    workdir = Path(tempfile.mkdtemp(prefix="bbc-ch3-"))
    s = chs.Session(str(workdir))
    q(s, "SET output_format_json_quote_64bit_integers = 0")
    out: dict = {"sessions": args.sessions, "clickhouse": one(s, "SELECT version()"),
                 "max_threads": int(one(s, "SELECT getSetting('max_threads')"))}
    t_start = time.time()
    try:
        out["data"] = build(s, args.sessions)
        out["lesson_3_1_uniq"] = lesson_uniq(s)
        out["lesson_3_2_one_pass"] = lesson_one_pass(s)
        out["lesson_3_3_funnels"] = lesson_funnels(s)
        out["lesson_3_4_ab"] = lesson_ab(s)
        out["lesson_3_5_quantiles"] = lesson_quantiles(s)
        out["lesson_3_6_order"] = lesson_order(s)
        out["query_files"] = query_files(s, out["lesson_3_6_order"])
    finally:
        s.close()
        shutil.rmtree(workdir, ignore_errors=True)
    out["total_seconds"] = round(time.time() - t_start, 1)
    out["checks"] = CHECKS

    Path(args.out).write_text(json.dumps(out, indent=2, ensure_ascii=False, default=str))
    failed = [c for c in CHECKS if not c["ok"]]
    print(json.dumps({"sessions": args.sessions, "data": out["data"], "checks": len(CHECKS), "failed": failed,
                      "total_seconds": out["total_seconds"]}, ensure_ascii=False, default=str))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
