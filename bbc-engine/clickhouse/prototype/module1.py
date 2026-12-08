"""Module 1 of the ClickHouse course, run on data shaped like ours (bbc-engine, events v1).

What it does, in one embedded ClickHouse (chDB), from scratch each run:
  1. Builds 90 days of events with our real mix (PostHog, 30 days to 8 Dec 2026: ~735k events a month;
     the 50 custom events in their real proportions, plus page views, clicks, field changes and tech events).
  2. Lesson 1.1: reads a narrow and a wide SELECT on the same rows and counts the bytes each reads.
  3. Lesson 1.2: the same data under four sort keys, and our five usual questions on each: granules,
     rows and bytes read, time.
  4. Lesson 1.3: 500 one-row INSERTs against one INSERT of 500 rows: parts made and time taken.
  5. Lesson 1.4: the questions the engine will ask, answered in the format it will read (JSONEachRow).
  6. Storage: compressed size per table and per column, and what a month costs on disk.

Run:  pip install chdb  &&  python -I module1.py [--rows 2200000] [--out results.json]
Nothing here touches a real database; it only writes a temporary directory.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import statistics
import tempfile
import time
from pathlib import Path

from chdb import session as chs

# The v1 table exactly as part 1 measured it. The live design is ../schema/001_events.sql (v2 since part 2).
DDL = Path(__file__).resolve().parent / "events_v1.sql"

# The event mix: PostHog, the 7 days to 8 Dec 2026 (custom events, real counts), plus the families the
# engine will also carry, sized from the same 30 days (page views 67k, autocapture 319k, the rest tech).
CUSTOM = {
    "quote_field_focus": 13760, "proactive_eligible": 9962, "proactive_shown": 9450, "quote_form_opened": 4618,
    "trip_prefilled": 4156, "proactive_quiet": 3021, "quote_window_opened": 2697, "offer_popup_shown": 2382,
    "proactive_dismissed": 2378, "quote_window_closed": 2225, "quote_form_invalid": 2141,
    "proactive_pill_shown": 1756, "quote_trip_price_shown": 1382, "chat_message_sent": 1374,
    "quote_form_submitting": 1258, "quote_form_submitted": 1249, "quote_price_seen": 1249,
    "proactive_card_aside": 1074, "proactive_row_step": 975, "proactive_card_back": 776,
    "home_section_viewed": 691, "chat_closed": 603, "search_submitted": 490, "link_destination_matched": 435,
    "proactive_engaged": 354, "offer_popup_closed": 335, "quote_unfinished_sent": 331, "home_city_matched": 319,
    "contact_clicked": 290, "chat_channel_given": 274, "proactive_popup_held": 247,
    "proactive_quote_unrecognized": 221, "chat_channel_opened": 202, "chat_channel_typed": 199,
    "chat_quick_reply_selected": 122, "chat_tunnel_selected": 108, "chat_channel_left": 53,
    "proactive_note_unanswered": 52, "offer_popup_finish_clicked": 44, "proactive_pill_closed": 31,
    "chat_before_you_go": 26, "quote_form_failed": 11, "widget_large_view": 8, "chat_channel_refused": 7,
    "chat_message_send_failed": 4, "proactive_pill_opened": 4, "live_hello_shown": 4, "call_initiated": 3,
    "live_hello_dismissed": 2, "live_hello_replied": 1,
}
WEEKLY_EXTRA = {"page_viewed": 15600, "element_clicked": 46000, "field_changed": 28000, "rd_web_vitals": 25000,
                "rd_request_failed": 9000, "rd_error": 9500}
MONEY = {"quote_form_submitted", "quote_form_submitting", "quote_form_failed", "chat_channel_given",
         "contact_clicked", "call_initiated", "quote_unfinished_sent"}
TECH = {"proactive_quiet", "proactive_quote_unrecognized", "chat_message_send_failed"}

PAGES = ["/", "/search", "/compare/kayak", "/flight", "/business-class-flights", "/contact", "/about",
         "/thank-you", "/reviews", "/deals"] + [f"/business-class-flights/{c}" for c in (
         "london", "paris", "rome", "frankfurt", "amsterdam", "tokyo", "dubai", "barcelona", "athens", "milan",
         "new-york-to-london", "chicago-to-florence", "houston-to-hyderabad", "miami-to-madrid", "boston-to-dublin",
         "los-angeles-to-sydney", "dallas-to-lisbon", "atlanta-to-zurich", "seattle-to-seoul", "denver-to-vienna")]
UAS = ["Mozilla/5.0 (iPhone; CPU iPhone OS 26_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.1 Mobile/15E148 Safari/604.1",
       "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/154.0.0.0 Safari/537.36",
       "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.1 Safari/605.1.15",
       "Mozilla/5.0 (Linux; Android 16; SM-S938U) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/154.0.0.0 Mobile Safari/537.36",
       "Mozilla/5.0 (iPad; CPU OS 26_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.1 Mobile/15E148 Safari/604.1",
       "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/154.0.0.0 Safari/537.36 Edg/154.0.0.0"]

ORDERS = {
    "A_event_first": "(site, event, toDate(ts), visitor_id, ts)",
    "B_date_first": "(site, toDate(ts), event, visitor_id)",
    "C_visitor_first": "(site, visitor_id, ts)",
}


def q(s: chs.Session, sql: str, fmt: str = "TSV"):
    return s.query(sql, fmt)


def stats(res) -> dict:
    def call(name):
        f = getattr(res, name, None)
        return f() if callable(f) else f
    # chDB: rows_read()/bytes_read() count the result; storage_*() count what was read from the table.
    return {"rows_read": int(call("storage_rows_read") or 0), "bytes_read": int(call("storage_bytes_read") or 0),
            "seconds": float(call("elapsed") or 0.0)}


def text(res) -> str:
    return res.data() if hasattr(res, "data") else str(res)


def table_ddl(name: str, order_by: str, projection: bool) -> str:
    """The v1 DDL from schema/001_events.sql, renamed, with another sort key and with or without the projection."""
    sql = DDL.read_text()
    sql = re.sub(r"^--.*$", "", sql, flags=re.M)
    sql = sql.replace("CREATE TABLE IF NOT EXISTS events", f"CREATE TABLE {name}")
    sql = re.sub(r"ORDER BY \(site, event, toDate\(ts\), visitor_id, ts\)", f"ORDER BY {order_by}", sql)
    if not projection:
        sql = re.sub(r",\s*PROJECTION by_visitor\s*\(.*?ORDER BY visitor_id, ts\s*\)\s*\)", "\n)", sql, flags=re.S)
    return sql.strip().rstrip(";")


def build_source(s: chs.Session, rows: int) -> float:
    """90 days of events, our mix, into src (Memory-free: a MergeTree we copy from)."""
    weights = {**{k: v / 7 for k, v in CUSTOM.items()}, **{k: v / 7 for k, v in WEEKLY_EXTRA.items()}}
    total = sum(weights.values())
    names, cum, acc = [], [], 0.0
    for name, w in sorted(weights.items(), key=lambda kv: -kv[1]):
        acc += w / total
        names.append(name)
        cum.append(round(acc, 9))
    cum[-1] = 1.0
    cat = {n: ("money" if n in MONEY else "tech" if (n in TECH or n.startswith("rd_")) else "product") for n in names}
    span = 90 * 86400

    def arr(xs):
        return "[" + ",".join("'" + x.replace("'", "\\'") + "'" for x in xs) + "]"

    t0 = time.time()
    q(s, "CREATE TABLE src " + table_ddl("x", ORDERS["A_event_first"], False)[len("CREATE TABLE x"):].split("ENGINE")[0]
      + "ENGINE = MergeTree ORDER BY tuple()")
    q(s, f"""
INSERT INTO src
WITH
  {arr(names)} AS names, [{",".join(map(str, cum))}] AS cum,
  {arr([cat[n] for n in names])} AS cats,
  {arr(PAGES)} AS pages, {arr(UAS)} AS uas,
  ['kayak','kayak','kayak','kayak','bing','bing','facebook','google','newsletter','','',''] AS sources,
  ['cpc','cpc','cpc','cpc','cpc','cpc','paid_social','cpc','email','','',''] AS mediums,
  ['US','US','US','US','US','US','US','US','US','US','US','US','US','US','US','US','US','CA','AU','GB'] AS countries,
  intDiv(number, 11) AS sess,
  cityHash64(sess, 7) % {max(rows // 12, 1000)} AS vis,
  (cityHash64(number, 1) % 1000000) / 1000000. AS r,
  arrayFirstIndex(c -> c >= r, cum) AS ix,
  names[ix] AS ev,
  hex(MD5(concat('e', toString(number)))) AS he,
  hex(MD5(concat('v', toString(vis)))) AS hv,
  hex(MD5(concat('s', toString(sess)))) AS hs,
  pages[1 + cityHash64(sess, 3) % length(pages)] AS pg,
  1 + cityHash64(sess, 4) % length(sources) AS si
SELECT
  toUUID(lower(concat(substr(he,1,8),'-',substr(he,9,4),'-4',substr(he,14,3),'-8',substr(he,18,3),'-',substr(he,21,12)))),
  toDateTime64('2026-09-09 00:00:00', 3, 'UTC') + toIntervalMillisecond(intDiv(number * {span} * 1000, {rows})),
  toDateTime64('2026-09-09 00:00:00', 3, 'UTC') + toIntervalMillisecond(intDiv(number * {span} * 1000, {rows}) + 350),
  if(cityHash64(sess, 5) % 100 < 88, 'bbc', 'bct'),
  ev,
  cats[ix],
  toUUID(lower(concat(substr(hv,1,8),'-',substr(hv,9,4),'-4',substr(hv,14,3),'-8',substr(hv,18,3),'-',substr(hv,21,12)))),
  toUUID(lower(concat(substr(hs,1,8),'-',substr(hs,9,4),'-4',substr(hs,14,3),'-8',substr(hs,18,3),'-',substr(hs,21,12)))),
  pg,
  concat(splitByChar('/', pg)[2] = '' ? 'home' : splitByChar('/', pg)[2], '.', ['hero','form','card','list','footer'][1 + cityHash64(number, 6) % 5], '.', ['button','field','link','window','row'][1 + cityHash64(number, 8) % 5]),
  sources[si],
  mediums[si],
  if(sources[si] = 'kayak', ['cfmob','cfdesk','inlm','bundle'][1 + cityHash64(sess, 9) % 4], if(sources[si] = '', '', concat('Campaign-', toString(cityHash64(sess, 10) % 30)))),
  [1,1,1,1,1,1,2,2,2,3][1 + cityHash64(sess, 11) % 10],
  countries[1 + cityHash64(vis, 12) % length(countries)],
  if(cityHash64(sess, 13) % 100 < 97, 1, if(cityHash64(sess, 13) % 2 = 0, 2, 0)),
  arrayFilter(x -> x != '', [if(cityHash64(vis, 14) % 2 = 0, 'card_v2', 'card_v1'), if(cityHash64(vis, 15) % 3 = 0, 'offer_b', '')]),
  ['w-2026.12.05', 'w-2026.12.07', 's-aaaebde'][1 + cityHash64(sess, 16) % 3],
  concat('{{"url":"https://buybusinessclass.com', pg, '?utm_source=', sources[si], '&gclid=', substr(he, 1, 24),
         '","referrer":"https://www.', ['kayak.com','bing.com','google.com','facebook.com',''][1 + cityHash64(sess, 17) % 5],
         '/","ua":"', uas[1 + cityHash64(sess, 18) % length(uas)],
         '","screen":"', ['390x844','1440x900','1920x1080','412x915'][1 + cityHash64(sess, 19) % 4],
         '","lang":"en-US","tz":"America/', ['New_York','Chicago','Los_Angeles','Denver'][1 + cityHash64(vis, 20) % 4],
         '","seq":', toString(number % 11), ',"value":"', substr(hex(MD5(toString(number))), 1, 6 + cityHash64(number, 21) % 26),
         '","trip":{{"from":"', ['JFK','ORD','LAX','IAH','MIA','BOS','ATL','SEA'][1 + cityHash64(sess, 22) % 8],
         '","to":"', ['LHR','CDG','FCO','FRA','AMS','HND','DXB','BCN'][1 + cityHash64(sess, 23) % 8],
         '","cabin":"business","adults":', toString(1 + cityHash64(sess, 24) % 3), '}}}}')
FROM numbers({rows})
SETTINGS max_insert_block_size = 1048576
""")
    return time.time() - t0


QUERIES = {
    "Q1_funnel_7_days": """SELECT countIf(event = 'quote_form_opened') AS opened, countIf(event = 'quote_form_submitted') AS submitted,
        countIf(event = 'chat_channel_given') AS contact FROM {t}
        WHERE site = 'bbc' AND event IN ('quote_form_opened', 'quote_form_submitted', 'chat_channel_given')
          AND ts >= toDateTime64('2026-11-30 00:00:00', 3, 'UTC')""",
    "Q2_one_event_90_days": """SELECT toDate(ts) AS d, count() FROM {t}
        WHERE site = 'bbc' AND event = 'quote_form_submitted' GROUP BY d ORDER BY d""",
    "Q3_visitor_timeline": """SELECT ts, event, page, pos FROM {t} WHERE visitor_id = '{vis}' ORDER BY ts""",
    "Q4_all_events_30_days": """SELECT toDate(ts) AS d, count() FROM {t}
        WHERE site = 'bbc' AND ts >= toDateTime64('2026-11-07 00:00:00', 3, 'UTC') GROUP BY d ORDER BY d""",
    "Q5_ab_read_30_days": """SELECT arrayJoin(ab) AS variant,
        countIf(event = 'quote_form_submitted') / greatest(countIf(event = 'quote_form_opened'), 1) AS rate FROM {t}
        WHERE site = 'bbc' AND event IN ('quote_form_opened', 'quote_form_submitted')
          AND ts >= toDateTime64('2026-11-07 00:00:00', 3, 'UTC') GROUP BY variant ORDER BY variant""",
}


def granules(s: chs.Session, sql: str) -> str:
    plan = text(q(s, "EXPLAIN indexes = 1 " + sql, "TSV"))
    hits = re.findall(r"Granules: (\d+)/(\d+)", plan)
    proj = "by_visitor" in plan
    if not hits:
        return "?" + (" (projection)" if proj else "")
    sel, tot = hits[-1]
    return f"{sel}/{tot}" + (" (projection)" if proj else "")


def measure(s: chs.Session, table: str, name: str, sql: str) -> dict:
    # Cold reads: ClickHouse 26 remembers which granules a filter came back empty on and skips them on the next
    # run (the query condition cache, on by default). Part 1 first ran with it on, which flattered full scans.
    runs = []
    for _ in range(3):
        runs.append(stats(q(s, sql + " SETTINGS use_query_condition_cache = 0 FORMAT Null", "TSV")))
    best = min(runs, key=lambda r: r["seconds"])
    return {"table": table, "query": name, "granules": granules(s, sql), "rows_read": best["rows_read"],
            "bytes_read": best["bytes_read"], "ms_median": round(statistics.median(r["seconds"] for r in runs) * 1000, 1)}


def size_of(s: chs.Session, table: str) -> dict:
    row = text(q(s, f"""SELECT sum(rows), sum(data_compressed_bytes), sum(data_uncompressed_bytes), count()
        FROM system.parts WHERE active AND database = currentDatabase() AND table = '{table}'""", "TSV")).split()
    proj = text(q(s, f"""SELECT sum(data_compressed_bytes) FROM system.projection_parts
        WHERE active AND database = currentDatabase() AND table = '{table}'""", "TSV")).strip() or "0"
    return {"table": table, "rows": int(row[0]), "compressed": int(row[1]), "uncompressed": int(row[2]),
            "parts": int(row[3]), "projection_compressed": int(float(proj or 0))}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rows", type=int, default=2_200_000)
    ap.add_argument("--out", default="results.json")
    args = ap.parse_args()

    workdir = Path(tempfile.mkdtemp(prefix="bbc-ch-"))
    s = chs.Session(str(workdir))
    out: dict = {"rows": args.rows, "clickhouse": text(q(s, "SELECT version()", "TSV")).strip()}
    try:
        out["build_seconds"] = round(build_source(s, args.rows), 1)
        out["events_per_month"] = round(args.rows / 3)

        # Lesson 1.2: four tables, same rows. Each is merged down (OPTIMIZE FINAL), as month-old data would be.
        tables = {"A_event_first": (ORDERS["A_event_first"], True), "A0_no_projection": (ORDERS["A_event_first"], False),
                  "B_date_first": (ORDERS["B_date_first"], False), "C_visitor_first": (ORDERS["C_visitor_first"], False)}
        for t, (order, proj) in tables.items():
            q(s, table_ddl(t, order, proj))
            q(s, f"INSERT INTO {t} SELECT * FROM src")
            q(s, f"OPTIMIZE TABLE {t} FINAL")
        out["sizes"] = [size_of(s, t) for t in tables]

        vis = text(q(s, "SELECT visitor_id FROM src GROUP BY visitor_id ORDER BY count() DESC LIMIT 1", "TSV")).strip()
        out["timeline_visitor_events"] = int(text(q(s, f"SELECT count() FROM src WHERE visitor_id = '{vis}'", "TSV")))
        out["queries"] = [measure(s, t, name, sql.format(t=t, vis=vis)) for t in tables for name, sql in QUERIES.items()]

        # Lesson 1.1: a narrow and a wide SELECT on the same rows.
        narrow = stats(q(s, "SELECT count() FROM A0_no_projection WHERE site = 'bbc' AND event = 'quote_field_focus' FORMAT Null"))
        wide = stats(q(s, "SELECT * FROM A0_no_projection WHERE site = 'bbc' AND event = 'quote_field_focus' FORMAT Null"))
        out["narrow_vs_wide"] = {"narrow_bytes": narrow["bytes_read"], "wide_bytes": wide["bytes_read"],
                                 "rows_each": narrow["rows_read"]}

        # Storage per column (table A, the design).
        cols = text(q(s, """SELECT name, data_compressed_bytes, data_uncompressed_bytes FROM system.columns
            WHERE database = currentDatabase() AND table = 'A_event_first' ORDER BY data_compressed_bytes DESC""", "TSV"))
        out["columns"] = [dict(zip(("column", "compressed", "uncompressed"), (c, int(a), int(b))))
                          for c, a, b in (line.split("\t") for line in cols.strip().splitlines())]

        # Lesson 1.3: 500 one-row INSERTs against one INSERT of 500 rows.
        q(s, table_ddl("ins_rows", ORDERS["A_event_first"], False))
        q(s, table_ddl("ins_batch", ORDERS["A_event_first"], False))
        q(s, "SYSTEM STOP MERGES ins_rows")
        q(s, "SYSTEM STOP MERGES ins_batch")
        t0 = time.time()
        for i in range(500):
            q(s, f"INSERT INTO ins_rows SELECT * FROM src LIMIT 1 OFFSET {i}")
        one_by_one = time.time() - t0
        t0 = time.time()
        q(s, "INSERT INTO ins_batch SELECT * FROM src LIMIT 500")
        batch = time.time() - t0
        parts = lambda t: int(text(q(s, f"SELECT count() FROM system.parts WHERE active AND database = currentDatabase() AND table = '{t}'", "TSV")))
        out["inserts"] = {"one_row_x500_seconds": round(one_by_one, 2), "one_row_x500_parts": parts("ins_rows"),
                          "batch_500_seconds": round(batch, 3), "batch_500_parts": parts("ins_batch")}

        # The same 500 one-row inserts, but async: the server groups them itself (the engine's "money" lane).
        # Async inserts take data (FORMAT ...), not INSERT SELECT, so the rows go in as JSONEachRow.
        q(s, table_ddl("ins_async", ORDERS["A_event_first"], False))
        q(s, "SYSTEM STOP MERGES ins_async")
        lines = text(q(s, "SELECT * FROM src LIMIT 500", "JSONEachRow")).strip().splitlines()
        try:
            t0 = time.time()
            for line in lines:
                q(s, "INSERT INTO ins_async SETTINGS async_insert = 1, wait_for_async_insert = 0 FORMAT JSONEachRow " + line)
            async_seconds = time.time() - t0
            q(s, "SYSTEM FLUSH ASYNC INSERT QUEUE")
            out["inserts"].update({"async_x500_seconds": round(async_seconds, 2), "async_x500_parts": parts("ins_async"),
                                   "async_x500_rows": int(text(q(s, "SELECT count() FROM ins_async", "TSV")))})
        except Exception as exc:  # noqa: silent — embedded chDB has no async-insert queue; the results file records it
            out["inserts"]["async_error"] = str(exc)[:200]

        # Lesson 1.4: what the engine asks, in the format it reads.
        sample = text(q(s, f"SELECT ts, event, page FROM A_event_first WHERE visitor_id = '{vis}' ORDER BY ts LIMIT 3", "JSONEachRow"))
        out["jsoneachrow_sample"] = sample.strip().splitlines()[:3]
    finally:
        s.close()
        shutil.rmtree(workdir, ignore_errors=True)

    Path(args.out).write_text(json.dumps(out, indent=2, ensure_ascii=False))
    print(json.dumps({k: out[k] for k in ("rows", "clickhouse", "build_seconds", "narrow_vs_wide", "inserts")}, ensure_ascii=False))


if __name__ == "__main__":
    main()
