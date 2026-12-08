"""Module 2 of the ClickHouse course ("How MergeTree stores data"), run on data shaped like ours.

Every number in ../README.md, part 2, comes from this file. One embedded ClickHouse (chDB), from scratch:
  0. Module 1's 90 days of events, plus what module 1 had too simply: an arrival delay, UUIDv7 ids, 854 page
     paths and 120 countries (PostHog's counts, 30 days to 8 Dec 2026) and ~25k user agents over the 90 days.
  1. Lesson 2.1, parts and merges: our insert policy at today's rate, in system.parts; retried inserts.
  2. Lesson 2.2, the sort key: which of our filters the sparse index can use; the projection's columns
     and a guard against losing it silently; bloom filters (on ab, and on event_id for contrast).
  3. Lesson 2.3, partitions: pruning on time ranges; dropping a month three ways and by TTL; wrong
     clocks; erasing one visitor from a table that has a projection.
  4. Lesson 2.4, types and codecs: bytes per column for each alternative; a JSON key against a column;
     what changing a type costs once data is in.
  5. The design: events v1 against events v2 (../schema/001_events.sql), same rows, same questions.

Run:  pip install chdb  &&  python -I module2.py [--rows 2200000] [--out results-module2.json]
Nothing here touches a real database; it only writes a temporary directory.
"""

from __future__ import annotations

import argparse
import datetime as dt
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

V1_DDL = Path(__file__).resolve().parent / "events_v1.sql"
V2_DDL = Path(__file__).resolve().parents[1] / "schema" / "001_events.sql"

# PostHog, project 348558, the 30 days to 8 Dec 2026: the counts the test data copies.
REAL = {"paths": 854, "campaigns": 54, "countries": 120, "user_agents": 9898, "sessions": 52996,
        "events": 735325, "pageviews": 67039}

MAIN_PAGES = ["/", "/search", "/compare/kayak", "/flight", "/business-class-flights", "/contact", "/about",
              "/thank-you", "/reviews", "/deals"]
DESTINATIONS = ["london", "paris", "rome", "frankfurt", "amsterdam", "tokyo", "dubai", "barcelona", "athens", "milan",
                "dublin", "lisbon", "madrid", "zurich", "vienna", "munich", "istanbul", "doha", "singapore", "seoul",
                "sydney", "hong-kong", "bangkok", "delhi", "mumbai", "hyderabad", "tel-aviv", "cairo", "johannesburg",
                "nairobi", "lagos", "sao-paulo", "buenos-aires", "lima", "bogota", "mexico-city", "florence",
                "venice", "nice", "prague", "budapest", "copenhagen", "stockholm", "oslo"]
ORIGINS = ["new-york", "chicago", "los-angeles", "houston", "miami", "boston", "atlanta", "seattle", "dallas",
           "denver", "san-francisco", "washington", "philadelphia", "phoenix", "detroit", "minneapolis",
           "orlando", "las-vegas", "charlotte", "newark"]
PAGES_REAL = (MAIN_PAGES + [f"/business-class-flights/{d}" for d in DESTINATIONS]
              + [f"/business-class-flights/{o}-to-{d}" for o in ORIGINS for d in DESTINATIONS])[:REAL["paths"]]
OTHER_COUNTRIES = ("CA GB AU DE FR IT ES NL IE CH AT BE SE NO DK FI PL PT GR CZ RO MD UA TR IL AE SA QA IN PK BD LK "
                   "CN HK TW JP KR SG MY TH VN PH ID NZ MX BR AR CL CO PE ZA NG EG KE MA GH ET TZ DZ TN JO LB KW BH "
                   "OM IQ KZ UZ GE AM AZ RS HR SI SK HU BG LT LV EE IS LU MT CY AL BA ME MK VE EC UY PY BO CR PA "
                   "DO JM TT BS BB PR GT HN SV NI HT NP KH MN LA MM BN FJ MU SC MV RW UG ZM").split()[:REAL["countries"] - 1]
UA_TEMPLATES = [
    "Mozilla/5.0 (iPhone; CPU iPhone OS 26_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) CriOS/{V} Mobile/15E148 Safari/604.1",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{V} Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{V} Safari/537.36",
    "Mozilla/5.0 (Linux; Android 16; SM-S938U) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{V} Mobile Safari/537.36",
    "Mozilla/5.0 (iPad; CPU OS 26_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) CriOS/{V} Mobile/15E148 Safari/604.1",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{V} Safari/537.36 Edg/{V}",
]
TRIP_EVENTS = ["search_submitted", "trip_prefilled", "quote_form_opened", "quote_form_submitting", "quote_form_submitted",
               "quote_form_failed", "quote_trip_price_shown", "quote_price_seen", "quote_unfinished_sent",
               "link_destination_matched", "home_city_matched"]

# The arrival delay (engine time minus event time) is an assumption until the engine runs:
# 60% sent at once (80-900 ms), 35% in an SDK batch (1-15 s), 4% at page hide or on a retry (15 s-5 min),
# 1% from the offline queue (5 min-48 h).
LAG_SQL = """multiIf(h_lag < 600000, 80 + cityHash64(event_id, 42) % 820,
                     h_lag < 950000, 1000 + cityHash64(event_id, 42) % 14000,
                     h_lag < 990000, 15000 + cityHash64(event_id, 42) % 285000,
                     300000 + cityHash64(event_id, 42) % 172500000)"""


def uuid7(ms_expr: str, rand_hex: str) -> str:
    """SQL for an RFC 9562 UUIDv7: 48 bits of Unix ms, version 7, variant 10, the rest from rand_hex."""
    v = (f"concat(leftPad(hex(toUnixTimestamp64Milli({ms_expr})), 12, '0'), '7', substring({rand_hex}, 1, 3), "
         f"'8', substring({rand_hex}, 4, 15))")
    return (f"toUUID(lower(concat(substring({v}, 1, 8), '-', substring({v}, 9, 4), '-', substring({v}, 13, 4), '-', "
            f"substring({v}, 17, 4), '-', substring({v}, 21, 12))))")


SRC2_DDL = """CREATE TABLE src2 (
  event_id UUID, event_id_v7 UUID, ts DateTime64(3, 'UTC'), lag_ms Int32, received_at DateTime64(3, 'UTC'),
  site LowCardinality(String), event LowCardinality(String), category Enum8('product' = 1, 'money' = 2, 'tech' = 3),
  visitor_id UUID, session_id UUID, session_id_v7 UUID, rn UInt32,
  page String, pos String, source LowCardinality(String), medium LowCardinality(String), campaign String,
  device Enum8('other' = 0, 'mobile' = 1, 'desktop' = 2, 'tablet' = 3), country String,
  consent Enum8('unknown' = 0, 'granted' = 1, 'denied' = 2, 'essential' = 3), ab Array(LowCardinality(String)),
  build LowCardinality(String), ua String, route_from String, route_to String, cabin String, passengers UInt8,
  props_v1 String, props_no_session String, props_v2 String
) ENGINE = MergeTree ORDER BY tuple()"""

SRC2_INSERT = """INSERT INTO src2
WITH
  @PAGES@ AS pages, @COUNTRIES@ AS countries, @UAS@ AS uat, @TRIP@ AS trip_events,
  ['kayak.com', 'bing.com', 'google.com', 'facebook.com', ''] AS refs,
  ['390x844', '1440x900', '1920x1080', '412x915', '1536x864', '1366x768'] AS screens,
  ['New_York', 'Chicago', 'Los_Angeles', 'Denver', 'Phoenix'] AS tzs,
  ['hero', 'form', 'card', 'list', 'footer'] AS sections, ['button', 'field', 'link', 'window', 'row'] AS comps,
  cityHash64(event_id, 41) % 1000000 AS h_lag,
  toInt32(@LAG@) AS lag,
  hex(MD5(toString(event_id))) AS r_event,
  hex(MD5(toString(session_id))) AS r_session,
  pages[toUInt32(floor(exp((cityHash64(session_id, intDiv(rn - 1, 3), 31) % 1000000) / 1000000. * log(length(pages) + 1))))] AS pg,
  cityHash64(visitor_id, 63) % 1000 AS h_country,
  replaceAll(uat[1 + cityHash64(visitor_id, 51) % length(uat)], '{V}',
             concat(toString(138 + cityHash64(visitor_id, 52) % 18), '.0.', toString(7000 + cityHash64(visitor_id, 53) % 230), '.0')) AS ua_s,
  has(trip_events, toString(event)) AS is_trip,
  JSONExtractString(props, 'trip', 'from') AS t_from,
  JSONExtractString(props, 'trip', 'to') AS t_to,
  toUInt8(JSONExtractUInt(props, 'trip', 'adults')) AS t_adults,
  JSONExtractString(props, 'value') AS val,
  substr(hex(MD5(concat('g', toString(session_id)))), 1, 24) AS gclid,
  refs[1 + cityHash64(session_id, 17) % length(refs)] AS ref,
  screens[1 + cityHash64(visitor_id, 19) % length(screens)] AS scr,
  tzs[1 + cityHash64(visitor_id, 20) % length(tzs)] AS tz,
  concat('"url":"https://buybusinessclass.com', pg, '?utm_source=', source, '&gclid=', gclid,
         '","referrer":"https://www.', ref, '/","ua":"', ua_s, '","screen":"', scr,
         '","lang":"en-US","tz":"America/', tz, '",') AS session_context,
  concat('"seq":', toString(rn), ',"value":"', val, '"') AS event_keys,
  concat(',"trip":{"from":"', t_from, '","to":"', t_to, '","cabin":"business","adults":', toString(t_adults), '}') AS trip_keys
SELECT
  event_id, @UUID7_EVENT@, ts, lag, ts + toIntervalMillisecond(lag),
  site, event, category, visitor_id, session_id, @UUID7_SESSION@, rn,
  pg,
  concat(if(splitByChar('/', pg)[2] = '', 'home', splitByChar('/', pg)[2]), '.',
         sections[1 + cityHash64(event_id, 61) % 5], '.', comps[1 + cityHash64(event_id, 62) % 5]),
  source, medium, campaign, device,
  multiIf(h_country < 10, '', h_country < 860, 'US', countries[1 + cityHash64(visitor_id, 64) % length(countries)]),
  consent, ab, build, ua_s,
  if(is_trip, t_from, ''), if(is_trip, t_to, ''), if(is_trip, 'business', ''), if(is_trip, t_adults, 0),
  concat('{', session_context, event_keys, trip_keys, '}'),
  concat('{', event_keys, trip_keys, '}'),
  if(rn = 1, concat('{', session_context, event_keys, '}'), concat('{', event_keys, '}'))
FROM (
  SELECT *, toUInt32(row_number() OVER (PARTITION BY session_id ORDER BY ts)) AS rn,
         min(ts) OVER (PARTITION BY session_id) AS s0
  FROM src
)
SETTINGS max_insert_block_size = 1048576"""

# v1 and v2 columns, filled from src2. A column without a source here stops the run (no silent defaults).
MAP_V1 = {"event_id": "event_id", "ts": "ts", "received_at": "received_at", "site": "site", "event": "event",
          "category": "category", "visitor_id": "visitor_id", "session_id": "session_id", "page": "page", "pos": "pos",
          "source": "source", "medium": "medium", "campaign": "campaign", "device": "device", "country": "country",
          "consent": "consent", "ab": "ab", "build": "build", "props": "props_v1"}
MAP_V2 = {**MAP_V1, "event_id": "event_id_v7", "session_id": "session_id_v7", "lag_ms": "lag_ms",
          "route_from": "route_from", "route_to": "route_to", "cabin": "cabin", "passengers": "passengers",
          "props": "props_v2"}

LAB_DDL = """CREATE TABLE lab
(
    site LowCardinality(String), event LowCardinality(String), visitor_id UUID, ts DateTime64(3, 'UTC'),
    ts_lz4 DateTime64(3, 'UTC') CODEC(LZ4),
    ts_zstd1 DateTime64(3, 'UTC') CODEC(ZSTD(1)),
    ts_delta_zstd1 DateTime64(3, 'UTC') CODEC(Delta, ZSTD(1)),
    ts_doubledelta_zstd1 DateTime64(3, 'UTC') CODEC(DoubleDelta, ZSTD(1)),
    ts_doubledelta DateTime64(3, 'UTC') CODEC(DoubleDelta),
    ts_t64_zstd1 DateTime64(3, 'UTC') CODEC(T64, ZSTD(1)),
    received_lz4 DateTime64(3, 'UTC') CODEC(LZ4),
    received_zstd1 DateTime64(3, 'UTC') CODEC(ZSTD(1)),
    received_delta_zstd1 DateTime64(3, 'UTC') CODEC(Delta, ZSTD(1)),
    received_doubledelta_zstd1 DateTime64(3, 'UTC') CODEC(DoubleDelta, ZSTD(1)),
    lag_lz4 Int32 CODEC(LZ4),
    lag_zstd1 Int32 CODEC(ZSTD(1)),
    lag_t64_zstd1 Int32 CODEC(T64, ZSTD(1)),
    event_id_v4_lz4 UUID CODEC(LZ4), event_id_v4_zstd1 UUID CODEC(ZSTD(1)),
    event_id_v7_lz4 UUID CODEC(LZ4), event_id_v7_zstd1 UUID CODEC(ZSTD(1)),
    session_id_v4_lz4 UUID CODEC(LZ4), session_id_v4_zstd1 UUID CODEC(ZSTD(1)),
    session_id_v7_lz4 UUID CODEC(LZ4), session_id_v7_zstd1 UUID CODEC(ZSTD(1)),
    visitor_id_zstd1 UUID CODEC(ZSTD(1)), visitor_id_string String,
    country_lowcard LowCardinality(String), country_fixed FixedString(2), country_lowcard_fixed LowCardinality(FixedString(2)),
    page_string String, page_lowcard LowCardinality(String),
    campaign_string String, campaign_lowcard LowCardinality(String),
    props_v1_lz4 String CODEC(LZ4), props_v1_zstd1 String CODEC(ZSTD(1)), props_v1_zstd3 String CODEC(ZSTD(3)),
    props_v1_zstd6 String CODEC(ZSTD(6)), props_no_session_zstd3 String CODEC(ZSTD(3)),
    props_v2_zstd1 String CODEC(ZSTD(1)), props_v2_zstd3 String CODEC(ZSTD(3)), props_v2_zstd6 String CODEC(ZSTD(6)),
    route_from LowCardinality(String), route_to LowCardinality(String), cabin LowCardinality(String), passengers UInt8
)
ENGINE = MergeTree
PARTITION BY toYYYYMM(ts)
ORDER BY (site, event, toDate(ts), visitor_id, ts)
SETTINGS min_bytes_for_wide_part = 0"""

LAB_INSERT ="""INSERT INTO lab SELECT
    site, event, visitor_id, ts, ts, ts, ts, ts, ts, ts,
    received_at, received_at, received_at, received_at, lag_ms, lag_ms, lag_ms,
    event_id, event_id, event_id_v7, event_id_v7, session_id, session_id, session_id_v7, session_id_v7,
    visitor_id, toString(visitor_id),
    country, country, country, page, page, campaign, campaign,
    props_v1, props_v1, props_v1, props_v1, props_no_session, props_v2, props_v2, props_v2,
    route_from, route_to, cabin, passengers
FROM src2"""

# The colleague's assumption: time columns that grow steadily. Here they do: rows stored in arrival order,
# with irregular (Poisson) gaps at our average rate, so DoubleDelta gets its best real case.
LAB_TIME_DDL = """CREATE TABLE lab_time
(
    n UInt64, ts DateTime64(3, 'UTC'),
    ts_lz4 DateTime64(3, 'UTC') CODEC(LZ4), ts_zstd1 DateTime64(3, 'UTC') CODEC(ZSTD(1)),
    ts_delta_zstd1 DateTime64(3, 'UTC') CODEC(Delta, ZSTD(1)),
    ts_doubledelta_zstd1 DateTime64(3, 'UTC') CODEC(DoubleDelta, ZSTD(1)),
    ts_doubledelta DateTime64(3, 'UTC') CODEC(DoubleDelta), ts_t64_zstd1 DateTime64(3, 'UTC') CODEC(T64, ZSTD(1))
)
ENGINE = MergeTree ORDER BY n
SETTINGS min_bytes_for_wide_part = 0"""

LAB_TIME_INSERT = """INSERT INTO lab_time
SELECT n, t, t, t, t, t, t, t FROM (
  SELECT n, toDateTime64('2026-09-09 00:00:00', 3, 'UTC')
            + toIntervalMillisecond(toInt64(sum(gap) OVER (ORDER BY n ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW))) AS t
  FROM (SELECT number AS n, -log((cityHash64(number, 72) % 1000000 + 1) / 1000001.) * @MEAN_GAP_MS@ AS gap
        FROM numbers(@ROWS@))
)"""

QUERIES_V2 = {
    **m1.QUERIES,
    "Q3b_timeline_with_ab_device_source": """SELECT ts, event, page, pos, ab, device, source FROM {t}
        WHERE visitor_id = '{vis}' ORDER BY ts""",
    "Q6_top_routes_30_days": """SELECT {route_from} AS f, {route_to} AS t, count() AS n FROM {t}
        WHERE site = 'bbc' AND event IN ('search_submitted', 'quote_form_submitted')
          AND ts >= toDateTime64('2026-11-07 00:00:00', 3, 'UTC') GROUP BY f, t ORDER BY n DESC LIMIT 10""",
}
ROUTE_COLUMNS = {"v1": ("JSONExtractString(props, 'trip', 'from')", "JSONExtractString(props, 'trip', 'to')"),
                 "v2": ("route_from", "route_to")}

PROJECTION_V1 = "visitor_id, ts, session_id, event, category, page, pos"


# ---------------------------------------------------------------- helpers

def q(s: chs.Session, sql: str, fmt: str = "TSV"):
    return s.query(sql, fmt)


def text(res) -> str:
    return m1.text(res)


def one(s: chs.Session, sql: str) -> str:
    return text(q(s, sql)).strip()


def arr(xs) -> str:
    return "[" + ",".join("'" + x.replace("\\", "\\\\").replace("'", "\\'") + "'" for x in xs) + "]"


def ddl_from(path: Path, name: str, *, projection: str | None = None, drop_projection: bool = False,
             extra_settings: str = "") -> str:
    """A CREATE TABLE from one of our DDL files, renamed; optionally another projection list or none."""
    sql = re.sub(r"^--.*$", "", path.read_text(), flags=re.M)
    sql = sql.replace("CREATE TABLE IF NOT EXISTS events", f"CREATE TABLE {name}")
    if drop_projection:
        sql = re.sub(r",\s*PROJECTION by_visitor\s*\(.*?ORDER BY visitor_id, ts\s*\)", "", sql, flags=re.S)
    elif projection is not None:
        sql = re.sub(r"(PROJECTION by_visitor\s*\(\s*SELECT ).*?(\s+ORDER BY visitor_id, ts)", rf"\g<1>{projection}\g<2>",
                     sql, flags=re.S)
    sql = sql.strip().rstrip(";")
    if extra_settings:
        sql += (", " if "SETTINGS" in sql else " SETTINGS ") + extra_settings
    return sql


def insertable(s: chs.Session, table: str) -> list[str]:
    return one(s, f"""SELECT name FROM system.columns WHERE database = currentDatabase() AND table = '{table}'
        AND default_kind NOT IN ('ALIAS', 'MATERIALIZED') ORDER BY position""").split()


def select_list(cols: list[str], mapping: dict[str, str]) -> str:
    missing = [c for c in cols if c not in mapping]
    if missing:
        raise KeyError(f"no source column for {missing}: add it to the map")
    return ", ".join(f"{mapping[c]} AS {c}" for c in cols)


def fill(s: chs.Session, table: str, mapping: dict[str, str], tail: str = "", source: str = "src2") -> None:
    cols = insertable(s, table)
    q(s, f"INSERT INTO {table} ({', '.join(cols)}) SELECT {select_list(cols, mapping)} FROM {source} {tail}")


def parts(s: chs.Session, table: str) -> dict:
    row = one(s, f"""SELECT count(), sum(rows), sum(bytes_on_disk), sum(data_compressed_bytes),
        countIf(part_type = 'Compact'), countIf(part_type = 'Wide'), max(level), groupArray(name)
        FROM system.parts WHERE active AND database = currentDatabase() AND table = '{table}'""").split("\t")
    return {"parts": int(row[0]), "rows": int(row[1]), "bytes_on_disk": int(row[2]), "compressed": int(row[3]),
            "compact_parts": int(row[4]), "wide_parts": int(row[5]), "max_level": int(row[6]),
            "names": json.loads(row[7].replace("'", '"'))[:12]}


def size(s: chs.Session, table: str) -> dict:
    p = parts(s, table)
    proj = one(s, f"""SELECT sum(data_compressed_bytes) FROM system.projection_parts
        WHERE active AND database = currentDatabase() AND table = '{table}'""") or "0"
    return {"rows": p["rows"], "parts": p["parts"], "compressed": p["compressed"], "bytes_on_disk": p["bytes_on_disk"],
            "projection_compressed": int(float(proj))}


def columns(s: chs.Session, table: str) -> dict:
    rows = one(s, f"""SELECT name, data_compressed_bytes, data_uncompressed_bytes FROM system.columns
        WHERE database = currentDatabase() AND table = '{table}' AND default_kind != 'ALIAS'""")
    return {c: {"compressed": int(a), "uncompressed": int(b)} for c, a, b in (line.split("\t") for line in rows.splitlines())}


def projection_columns(s: chs.Session, table: str) -> dict:
    rows = one(s, f"""SELECT column, sum(column_data_compressed_bytes), sum(column_data_uncompressed_bytes)
        FROM system.projection_parts_columns WHERE active AND database = currentDatabase() AND table = '{table}'
        GROUP BY column""")
    return {c: {"compressed": int(a), "uncompressed": int(b)} for c, a, b in (line.split("\t") for line in rows.splitlines())}


SECTION_NAMES = ("Min-Max", "MinMax", "Partition", "PrimaryKey", "Skip")
WIDE = "min_bytes_for_wide_part = 0"  # measurement tables only: Compact parts keep no per-column sizes


def explain(s: chs.Session, sql: str) -> dict:
    """EXPLAIN indexes = 1: what each index step kept, what was finally read, and whether the projection read it."""
    plan = text(q(s, "EXPLAIN indexes = 1 " + sql))
    found: dict = {"read": {"parts": 0, "granules": 0}}
    current = None
    for raw in plan.splitlines():
        line = raw.strip(" │└─├")
        read = re.match(r"Parts: (\d+) \| Granules: (\d+)", line)
        if read:
            found["read"]["parts"] += int(read.group(1))
            found["read"]["granules"] += int(read.group(2))
        elif line in SECTION_NAMES:
            current = "MinMax" if line == "Min-Max" else line
            found[current] = {}
        elif current and line.startswith(("Parts:", "Granules:", "Name:")):
            key, val = line.split(":", 1)
            found[current][key.lower()] = val.strip()
    found["projection"] = "by_visitor" in plan
    return found


def cold(sql: str) -> str:
    """ClickHouse 26 remembers which granules a filter came back empty on and skips them next time (the query
    condition cache, on by default). A visitor's timeline is a new filter every time, so we measure cold."""
    return sql + (", " if re.search(r"\bSETTINGS\b", sql) else " SETTINGS ") + "use_query_condition_cache = 0"


def granules_total(s: chs.Session, table: str) -> int:
    return int(one(s, f"""SELECT sum(marks) - count() FROM system.parts
        WHERE active AND database = currentDatabase() AND table = '{table}'"""))


def measure(s: chs.Session, sql: str, runs: int = 3) -> dict:
    stats = [m1.stats(q(s, cold(sql) + " FORMAT Null")) for _ in range(runs)]
    best = min(stats, key=lambda r: r["seconds"])
    return {"rows_read": best["rows_read"], "bytes_read": best["bytes_read"],
            "ms_median": round(statistics.median(r["seconds"] for r in stats) * 1000, 1), "index": explain(s, sql)}


def timed(s: chs.Session, sql: str) -> float:
    t0 = time.time()
    q(s, sql)
    return round(time.time() - t0, 3)


def error_of(s: chs.Session, sql: str) -> str:
    """Runs a statement that is expected to fail and returns ClickHouse's message ('' if it did not fail)."""
    try:
        q(s, sql)
    except Exception as exc:  # noqa: silent — the error is the result being measured; it goes into the results file
        return str(exc).strip().splitlines()[0][:400]
    return ""


def months_back(day: dt.date, n: int) -> dt.date:
    y, m = divmod(day.year * 12 + day.month - 1 - n, 12)
    return dt.date(y, m + 1, 1)


# ---------------------------------------------------------------- 0. data

def build_src2(s: chs.Session, rows: int) -> dict:
    t0 = time.time()
    m1.build_source(s, rows)
    q(s, SRC2_DDL)
    sql = (SRC2_INSERT.replace("@PAGES@", arr(PAGES_REAL)).replace("@COUNTRIES@", arr(OTHER_COUNTRIES))
           .replace("@UAS@", arr(UA_TEMPLATES)).replace("@TRIP@", arr(TRIP_EVENTS)).replace("@LAG@", LAG_SQL)
           .replace("@UUID7_EVENT@", uuid7("ts", "r_event")).replace("@UUID7_SESSION@", uuid7("s0", "r_session")))
    q(s, sql)
    shape = one(s, """SELECT count(), uniqExact(page), uniqExact(country), uniqExact(ua), uniqExact(campaign),
        uniqExact(session_id), uniqExact(visitor_id), quantiles(0.5, 0.95, 0.99)(lag_ms),
        countIf(toUInt8(substring(toString(event_id_v7), 15, 1)) = 7) = count()
        FROM src2""").split("\t")
    return {"seconds": round(time.time() - t0, 1), "rows": int(shape[0]), "pages": int(shape[1]),
            "countries": int(shape[2]), "user_agents": int(shape[3]), "campaigns": int(shape[4]),
            "sessions": int(shape[5]), "visitors": int(shape[6]), "lag_ms_p50_p95_p99": json.loads(shape[7]),
            "uuid7_version_ok": shape[8] == "1"}


# ---------------------------------------------------------------- 1. lesson 2.1: parts and merges

def lesson_parts(s: chs.Session, rows: int) -> dict:
    out: dict = {"policies": []}
    lo, hi = "2026-12-01 14:00:00", "2026-12-01 15:00:00"
    q(s, f"""CREATE TABLE hour ENGINE = MergeTree ORDER BY tuple() AS SELECT * FROM src2
        WHERE received_at >= toDateTime64('{lo}', 3, 'UTC') AND received_at < toDateTime64('{hi}', 3, 'UTC')""")
    out["hour_rows"] = int(one(s, "SELECT count() FROM hour"))
    out["events_per_second"] = round(rows / (90 * 86400), 3)
    out["money_events_per_day"] = round(int(one(s, "SELECT count() FROM src2 WHERE category = 'money'")) / 90, 1)
    for every in (5, 30, 60):
        t = f"policy_{every}s"
        q(s, ddl_from(V2_DDL, t))
        q(s, f"SYSTEM STOP MERGES {t}")
        cols = insertable(s, t)
        sel = select_list(cols, MAP_V2)
        windows = one(s, f"SELECT DISTINCT intDiv(toUnixTimestamp(received_at), {every}) AS w FROM hour ORDER BY w").split()
        t0 = time.time()
        for w in windows:
            q(s, f"INSERT INTO {t} ({', '.join(cols)}) SELECT {sel} FROM hour WHERE intDiv(toUnixTimestamp(received_at), {every}) = {w}")
        seconds = time.time() - t0
        before = parts(s, t)
        q(s, f"SYSTEM START MERGES {t}")
        q(s, f"OPTIMIZE TABLE {t} FINAL")
        after = parts(s, t)
        out["policies"].append({
            "flush_every_seconds": every, "inserts_per_hour": len(windows), "inserts_per_day": len(windows) * 24,
            "rows_per_insert": round(out["hour_rows"] / len(windows), 2), "ms_per_insert": round(seconds / len(windows) * 1000, 2),
            "unmerged": {k: before[k] for k in ("parts", "rows", "bytes_on_disk", "compressed", "compact_parts", "wide_parts")},
            "merged": {k: after[k] for k in ("parts", "rows", "bytes_on_disk", "compressed", "compact_parts", "wide_parts")},
            "disk_overhead_unmerged": round(before["bytes_on_disk"] / max(after["bytes_on_disk"], 1), 1)})

    # The same hour at 5 s with background merges left on: how many parts are active when it ends.
    q(s, ddl_from(V2_DDL, "policy_5s_live"))
    cols = insertable(s, "policy_5s_live")
    sel = select_list(cols, MAP_V2)
    windows = one(s, "SELECT DISTINCT intDiv(toUnixTimestamp(received_at), 5) AS w FROM hour ORDER BY w").split()
    for w in windows:
        q(s, f"INSERT INTO policy_5s_live ({', '.join(cols)}) SELECT {sel} FROM hour WHERE intDiv(toUnixTimestamp(received_at), 5) = {w}")
    right_after = parts(s, "policy_5s_live")
    time.sleep(3)
    later = parts(s, "policy_5s_live")
    out["merges_on_5s"] = {"inserts": len(windows), "active_parts_right_after": right_after["parts"],
                           "max_level_right_after": right_after["max_level"], "active_parts_3s_later": later["parts"],
                           "max_level_3s_later": later["max_level"]}

    # A batch that straddles midnight at a month's end becomes one part per month.
    q(s, ddl_from(V2_DDL, "boundary"))
    fill(s, "boundary", MAP_V2, source=("(SELECT * FROM src2 WHERE ts >= toDateTime64('2026-11-30 23:59:00', 3, 'UTC') "
                                        "AND ts < toDateTime64('2026-12-01 00:01:00', 3, 'UTC'))"))
    b = parts(s, "boundary")
    out["month_boundary_batch"] = {"rows": b["rows"], "parts": b["parts"], "names": b["names"]}

    # Retried inserts: is a resent batch stored twice?
    out["dedup"] = {}
    sample = q(s, f"SELECT {select_list(insertable(s, 'policy_5s'), MAP_V2)} FROM src2 LIMIT 100", "JSONEachRow")
    other = q(s, f"SELECT {select_list(insertable(s, 'policy_5s'), MAP_V2)} FROM src2 LIMIT 7 OFFSET 5000", "JSONEachRow")
    batch, small = text(sample).strip(), text(other).strip()
    for name, window in (("window_0_default", 0), ("window_1000_v2", 1000)):
        t = f"dedup_{window}"
        q(s, ddl_from(V2_DDL, t))
        q(s, f"ALTER TABLE {t} MODIFY SETTING non_replicated_deduplication_window = {window}")
        cols = ", ".join(insertable(s, t))
        steps = []
        for label, setting, data in (("batch with token", "insert_deduplication_token = 'b-42'", batch),
                                     ("same batch resent, same token", "insert_deduplication_token = 'b-42'", batch),
                                     ("other rows, no token", "", small),
                                     ("those rows resent, no token", "", small),
                                     ("other rows under the old token", "insert_deduplication_token = 'b-42'", small)):
            settings = f" SETTINGS {setting}" if setting else ""
            q(s, f"INSERT INTO {t} ({cols}){settings} FORMAT JSONEachRow\n{data}")
            steps.append({"step": label, "rows_in_table": int(one(s, f"SELECT count() FROM {t}"))})
        out["dedup"][name] = steps
    return out


# ---------------------------------------------------------------- 2. lesson 2.2: the sort key

def lesson_sort_key(s: chs.Session, vis: str, sid: str) -> dict:
    out: dict = {}
    filters = {
        "site_event_7_days": "SELECT uniq(visitor_id) FROM events_v2 WHERE site = 'bbc' AND event = 'quote_form_submitted' AND ts >= toDateTime64('2026-12-01 00:00:00', 3, 'UTC')",
        "event_without_site_90_days": "SELECT uniq(visitor_id) FROM events_v2 WHERE event = 'quote_form_submitted'",
        "event_and_site_90_days": "SELECT uniq(visitor_id) FROM events_v2 WHERE site = 'bbc' AND event = 'quote_form_submitted'",
        "all_events_7_days": "SELECT uniq(visitor_id) FROM events_v2 WHERE ts >= toDateTime64('2026-12-01 00:00:00', 3, 'UTC')",
        "heatmap_pos_30_days": "SELECT pos, count() FROM events_v2 WHERE site = 'bbc' AND event = 'element_clicked' AND ts >= toDateTime64('2026-11-07 00:00:00', 3, 'UTC') GROUP BY pos",
        "source_only_90_days": "SELECT uniq(visitor_id) FROM events_v2 WHERE source = 'bing'",
        "session_only": f"SELECT ts, event FROM events_v2 WHERE session_id = '{sid}'",
        "visitor_and_session": f"SELECT ts, event FROM events_v2 WHERE visitor_id = '{vis}' AND session_id = '{sid}'",
        "one_visitor_quote_props": f"SELECT ts, props FROM events_v2 WHERE site = 'bbc' AND event = 'quote_form_submitted' AND visitor_id = '{vis}'",
    }
    out["filters"] = {name: measure(s, sql) for name, sql in filters.items()}

    # The projection's columns (the colleague's point 3): v1's 7 columns, v2's list, and v2's list plus props.
    variants = {"projection_v1_7_columns": PROJECTION_V1, "projection_v2": None,
                "projection_v2_plus_props": None}
    v2_list = re.search(r"PROJECTION by_visitor\s*\(\s*SELECT (.*?)\s+ORDER BY", V2_DDL.read_text(), flags=re.S).group(1)
    v2_list = " ".join(v2_list.split())
    variants["projection_v2"] = v2_list
    variants["projection_v2_plus_props"] = v2_list + ", props"
    out["projection_columns"] = {}
    timeline_sql = {
        "Q3_ts_event_page_pos": "SELECT ts, event, page, pos FROM {t} WHERE visitor_id = '{vis}' ORDER BY ts",
        "Q3b_plus_ab_device_source": "SELECT ts, event, page, pos, ab, device, source FROM {t} WHERE visitor_id = '{vis}' ORDER BY ts",
        "Q3c_plus_props": "SELECT ts, event, props FROM {t} WHERE visitor_id = '{vis}' ORDER BY ts",
    }
    for name, plist in variants.items():
        t = "events_v2" if name == "projection_v2" else f"pv_{name}"
        if t != "events_v2":
            q(s, ddl_from(V2_DDL, t, projection=plist, extra_settings=WIDE))
            q(s, f"INSERT INTO {t} SELECT * FROM events_v2")
            q(s, f"OPTIMIZE TABLE {t} FINAL")
        out["projection_columns"][name] = {
            "columns": plist, "size": size(s, t),
            "queries": {qn: measure(s, sql.format(t=t, vis=vis)) for qn, sql in timeline_sql.items()},
            "guard_error_Q3b": error_of(s, timeline_sql["Q3b_plus_ab_device_source"].format(t=t, vis=vis)
                                        + " SETTINGS force_optimize_projection_name = 'by_visitor'")}

    # Bloom filters (the colleague's point 4): on ab, where every variant is in every granule, and on
    # event_id, a needle, for contrast.
    q(s, """CREATE TABLE bloom (site LowCardinality(String), event LowCardinality(String), ts DateTime64(3, 'UTC'),
            visitor_id UUID, event_id UUID, ab Array(LowCardinality(String)),
            INDEX idx_ab ab TYPE bloom_filter(0.01) GRANULARITY 1,
            INDEX idx_event_id event_id TYPE bloom_filter(0.01) GRANULARITY 1)
        ENGINE = MergeTree PARTITION BY toYYYYMM(ts) ORDER BY (site, event, toDate(ts), visitor_id, ts)""")
    q(s, """INSERT INTO bloom SELECT site, event, ts, visitor_id, event_id_v7,
            arrayConcat(ab, if(cityHash64(visitor_id, 81) % 200 = 0, ['holdout_0.5pct'], []),
                            if(cityHash64(visitor_id, 82) % 10000 = 0, ['rare_0.01pct'], []))
        FROM src2""")
    q(s, "OPTIMIZE TABLE bloom FINAL")
    share = {v: float(one(s, f"SELECT round(countIf(has(ab, '{v}')) / count(), 5) FROM bloom"))
             for v in ("card_v2", "offer_b", "holdout_0.5pct", "rare_0.01pct")}
    needle = one(s, "SELECT event_id FROM bloom ORDER BY cityHash64(event_id) LIMIT 1")
    out["bloom"] = {"row_share": share, "index_sizes": {}, "queries": {}}
    for name, a, b in (r.split("\t") for r in one(s, """SELECT name, data_compressed_bytes, data_uncompressed_bytes
            FROM system.data_skipping_indices WHERE database = currentDatabase() AND table = 'bloom'""").splitlines()):
        out["bloom"]["index_sizes"][name] = {"compressed": int(a), "uncompressed": int(b)}
    lookups = {f"has_ab_{v}": f"SELECT count() FROM bloom WHERE has(ab, '{v}')" for v in share}
    lookups["ab_read_30_days_holdout"] = ("SELECT count() FROM bloom WHERE site = 'bbc' AND event IN ('quote_form_opened', 'quote_form_submitted') "
                                          "AND ts >= toDateTime64('2026-11-07 00:00:00', 3, 'UTC') AND has(ab, 'holdout_0.5pct')")
    lookups["event_id_lookup"] = f"SELECT ts, event FROM bloom WHERE event_id = '{needle}'"
    for name, sql in lookups.items():
        out["bloom"]["queries"][name] = {"with_index": measure(s, sql),
                                         "without_index": measure(s, sql + " SETTINGS use_skip_indexes = 0")}
    return out


# ---------------------------------------------------------------- 3. lesson 2.3: partitions

def lesson_partitions(s: chs.Session, vis: str, vis2: str) -> dict:
    out: dict = {}
    ranges = {
        "last_7_days": "ts >= toDateTime64('2026-12-01 00:00:00', 3, 'UTC')",
        "last_30_days": "ts >= toDateTime64('2026-11-07 00:00:00', 3, 'UTC')",
        "one_month_by_partition_key": "toYYYYMM(ts) = 202611",
        "one_month_by_date": "toDate(ts) >= '2026-11-01' AND toDate(ts) < '2026-12-01'",
        "one_month_as_text": "formatDateTime(ts, '%Y-%m') = '2026-11'",
    }
    out["pruning"] = {name: measure(s, f"SELECT uniq(visitor_id), count() FROM events_v2 WHERE {cond}")
                      for name, cond in ranges.items()}

    # Dropping the oldest month: DROP PARTITION, lightweight DELETE, heavy ALTER DELETE.
    out["drop_month"] = {}
    for how, stmt in (("drop_partition", "ALTER TABLE {t} DROP PARTITION 202609"),
                      ("lightweight_delete", "DELETE FROM {t} WHERE ts < toDateTime64('2026-10-01 00:00:00', 3, 'UTC')"),
                      ("alter_delete", "ALTER TABLE {t} DELETE WHERE ts < toDateTime64('2026-10-01 00:00:00', 3, 'UTC') SETTINGS mutations_sync = 2")):
        t = f"drop_{how}"
        q(s, ddl_from(V2_DDL, t))
        q(s, f"INSERT INTO {t} SELECT * FROM events_v2")
        q(s, f"OPTIMIZE TABLE {t} FINAL")
        before = parts(s, t)
        seconds = timed(s, stmt.format(t=t))
        after = parts(s, t)
        out["drop_month"][how] = {"seconds": seconds, "visible_rows_after": int(one(s, f"SELECT count() FROM {t}")),
                                  "rows_on_disk_before": before["rows"], "rows_on_disk_after": after["rows"],
                                  "parts_before": before["names"], "parts_after": after["names"]}

    # TTL (the colleague's point 5): the same two months, one fully past 13 months and one partly,
    # with ttl_only_drop_parts 0 and 1. The months move with today's date so a later run still shows both cases.
    today = dt.datetime.now(dt.timezone.utc).date()
    partly = months_back(today, 13)                 # the month that is crossing the 13-month line now
    fully = months_back(today, 14)                  # the month before it, all past the line
    shift = (2026 * 12 + 10) - (fully.year * 12 + fully.month)   # src2's October 2026 lands on `fully`
    out["ttl"] = {"today": today.isoformat(), "fully_expired_month": fully.isoformat()[:7],
                  "partly_expired_month": partly.isoformat()[:7], "modes": {}}
    for mode in (0, 1):
        t = f"ttl_mode_{mode}"
        q(s, ddl_from(V2_DDL, t))
        q(s, f"ALTER TABLE {t} MODIFY SETTING ttl_only_drop_parts = {mode}")
        q(s, f"SYSTEM STOP MERGES {t}")
        # The filter sits in a subquery: in ClickHouse a SELECT alias named ts would also change what WHERE ts means.
        fill(s, t, {**MAP_V2, "ts": f"ts - toIntervalMonth({shift})"}, source=(
            "(SELECT * FROM src2 WHERE ts >= toDateTime64('2026-10-01 00:00:00', 3, 'UTC') "
            "AND ts < toDateTime64('2026-12-01 00:00:00', 3, 'UTC'))"))
        before = parts(s, t)
        q(s, f"SYSTEM START MERGES {t}")
        seconds = timed(s, f"ALTER TABLE {t} MATERIALIZE TTL SETTINGS mutations_sync = 2")
        after = parts(s, t)
        oldest = one(s, f"SELECT min(ts) FROM {t}")
        out["ttl"]["modes"][f"ttl_only_drop_parts_{mode}"] = {
            "seconds": seconds, "parts_before": before["names"], "rows_before": before["rows"],
            "parts_after": after["names"], "rows_after": after["rows"], "oldest_row_after": oldest,
            "per_part_after": one(s, f"""SELECT groupArray((name, rows, level)) FROM system.parts
                WHERE active AND database = currentDatabase() AND table = '{t}'""")}

    # Wrong clocks: an event from 1970 and one from 2099, and a batch spread over 101 months.
    q(s, ddl_from(V2_DDL, "clocks"))
    fill(s, "clocks", {**MAP_V2, "ts": "toDateTime64('1970-01-01 00:00:05', 3, 'UTC')"}, "LIMIT 1")
    fill(s, "clocks", {**MAP_V2, "ts": "toDateTime64('2099-12-31 10:00:00', 3, 'UTC')"}, "LIMIT 1 OFFSET 1")
    fill(s, "clocks", MAP_V2, "LIMIT 1 OFFSET 2")
    created = parts(s, "clocks")["names"]
    q(s, "OPTIMIZE TABLE clocks FINAL")
    out["wrong_clocks"] = {
        "parts_created": created,
        "after_merge": one(s, """SELECT groupArray((partition, rows)) FROM system.parts
            WHERE active AND database = currentDatabase() AND table = 'clocks'"""),
        "years_left": one(s, "SELECT groupArray(toYear(ts)) FROM (SELECT ts FROM clocks ORDER BY ts)"),
        "batch_over_101_months": error_of(s, f"""INSERT INTO clocks ({', '.join(insertable(s, 'clocks'))})
            SELECT {select_list(insertable(s, 'clocks'), {**MAP_V2, 'ts': "toDateTime64('2015-01-01 00:00:00', 3, 'UTC') + toIntervalMonth(rn2)"})}
            FROM (SELECT *, toUInt32(rowNumberInAllBlocks()) AS rn2 FROM src2 LIMIT 101)""")}

    # Erasing one visitor (a deletion request) from a table that has a projection.
    out["erase_visitor"] = {"v1_lightweight_delete": error_of(s, f"DELETE FROM events_v1 WHERE visitor_id = '{vis}'")}
    q(s, ddl_from(V2_DDL, "erase"))
    q(s, "INSERT INTO erase SELECT * FROM events_v2")
    q(s, "OPTIMIZE TABLE erase FINAL")
    rows_of = lambda v: int(one(s, f"SELECT count() FROM erase WHERE visitor_id = '{v}'"))  # noqa: E731
    disk = lambda: parts(s, "erase")["rows"]  # noqa: E731
    lw_rows, disk0 = rows_of(vis), disk()
    lw_seconds = timed(s, f"DELETE FROM erase WHERE visitor_id = '{vis}'")
    out["erase_visitor"]["v2_lightweight_delete"] = {
        "seconds": lw_seconds, "visitor_rows_before": lw_rows, "visitor_rows_after": rows_of(vis),
        "rows_on_disk_before": disk0, "rows_on_disk_after": disk(),
        "timeline_after": measure(s, f"SELECT ts, event FROM erase WHERE visitor_id = '{vis}'")}
    hw_rows, disk1 = rows_of(vis2), disk()
    hw_seconds = timed(s, f"ALTER TABLE erase DELETE WHERE visitor_id = '{vis2}' SETTINGS mutations_sync = 2")
    out["erase_visitor"]["v2_alter_delete"] = {
        "seconds": hw_seconds, "visitor_rows_before": hw_rows, "visitor_rows_after": rows_of(vis2),
        "rows_on_disk_before": disk1, "rows_on_disk_after": disk()}
    return out


# ---------------------------------------------------------------- 4. lesson 2.4: types and codecs

def lesson_types(s: chs.Session, rows: int) -> dict:
    out: dict = {}
    q(s, LAB_DDL)
    q(s, LAB_INSERT)
    q(s, "OPTIMIZE TABLE lab FINAL")
    out["lab_sort_order_A"] = columns(s, "lab")
    q(s, LAB_TIME_DDL)
    q(s, LAB_TIME_INSERT.replace("@ROWS@", str(rows)).replace("@MEAN_GAP_MS@", str(round(90 * 86400 * 1000 / rows, 1))))
    q(s, "OPTIMIZE TABLE lab_time FINAL")
    out["lab_time_order"] = columns(s, "lab_time")
    out["fixedstring_empty_value_as_json"] = one(s, "SELECT toFixedString('', 2) AS country FORMAT JSONEachRow")

    # Codecs and the projection: a column's CODEC(...) and the table's default_compression_codec, measured on
    # the main part and on the projection (sorted by visitor, then time).
    out["codec_and_projection"] = {}
    for label, column_codec, table_default in (("none (LZ4)", "", ""), ("column ZSTD(1)", "ZSTD(1)", ""),
                                               ("column Delta, ZSTD(1)", "Delta, ZSTD(1)", ""),
                                               ("column DoubleDelta, ZSTD(1)", "DoubleDelta, ZSTD(1)", ""),
                                               ("column T64, ZSTD(1)", "T64, ZSTD(1)", ""),
                                               ("table default ZSTD(1)", "", "ZSTD(1)")):
        t = "codec_" + re.sub(r"\W+", "_", label).strip("_").lower()
        codec = f" CODEC({column_codec})" if column_codec else ""
        default = f", default_compression_codec = '{table_default}'" if table_default else ""
        q(s, f"""CREATE TABLE {t} (site LowCardinality(String), event LowCardinality(String), visitor_id UUID,
                ts DateTime64(3, 'UTC'){codec}, session_id UUID,
                PROJECTION by_visitor (SELECT visitor_id, ts, session_id ORDER BY visitor_id, ts))
            ENGINE = MergeTree PARTITION BY toYYYYMM(ts) ORDER BY (site, event, toDate(ts), visitor_id, ts)
            SETTINGS {WIDE}{default}""")
        q(s, f"INSERT INTO {t} SELECT site, event, visitor_id, ts, session_id_v7 FROM src2")
        q(s, f"OPTIMIZE TABLE {t} FINAL")
        main, proj = columns(s, t), projection_columns(s, t)
        out["codec_and_projection"][label] = {
            "main_ts": main["ts"]["compressed"], "projection_ts": proj["ts"]["compressed"],
            "main_session_id": main["session_id"]["compressed"], "projection_session_id": proj["session_id"]["compressed"],
            "main_visitor_id": main["visitor_id"]["compressed"], "projection_visitor_id": proj["visitor_id"]["compressed"]}

    # A type change once data is in: MODIFY COLUMN rewrites every part; ADD COLUMN does not.
    q(s, ddl_from(V2_DDL, "retype"))
    q(s, "INSERT INTO retype SELECT * FROM events_v2")
    q(s, "OPTIMIZE TABLE retype FINAL")
    before = parts(s, "retype")["names"]
    modify = timed(s, "ALTER TABLE retype MODIFY COLUMN build String SETTINGS mutations_sync = 2")
    after_modify = parts(s, "retype")["names"]
    add = timed(s, "ALTER TABLE retype ADD COLUMN landing_hint LowCardinality(String) DEFAULT JSONExtractString(props, 'url')")
    after_add = parts(s, "retype")["names"]
    materialize = timed(s, "ALTER TABLE retype MATERIALIZE COLUMN landing_hint SETTINGS mutations_sync = 2")
    out["type_change_later"] = {"modify_column_seconds": modify, "add_column_seconds": add,
                                "materialize_column_seconds": materialize, "parts_before": before,
                                "parts_after_modify": after_modify, "parts_after_add": after_add,
                                "parts_after_materialize": parts(s, "retype")["names"]}
    return out


# ---------------------------------------------------------------- 5. the design: v1 against v2

def design(s: chs.Session, vis: str) -> dict:
    out: dict = {"sizes": {}, "columns": {}, "projection_columns": {}, "queries": {}}
    for version, path, mapping in (("v1", V1_DDL, MAP_V1), ("v2", V2_DDL, MAP_V2)):
        t = f"events_{version}"
        q(s, ddl_from(path, t, extra_settings=WIDE))
        fill(s, t, mapping)
        q(s, f"OPTIMIZE TABLE {t} FINAL")
        out.setdefault("granules_total", {})[version] = granules_total(s, t)
        out["sizes"][version] = size(s, t)
        out["columns"][version] = columns(s, t)
        out["projection_columns"][version] = projection_columns(s, t)
        rf, rt = ROUTE_COLUMNS[version]
        out["queries"][version] = {name: measure(s, sql.format(t=t, vis=vis, route_from=rf, route_to=rt))
                                   for name, sql in QUERIES_V2.items()}
    top = q(s, """SELECT f, t, n FROM (SELECT route_from AS f, route_to AS t, count() AS n FROM events_v2
        WHERE site = 'bbc' AND event IN ('search_submitted', 'quote_form_submitted')
          AND ts >= toDateTime64('2026-11-07 00:00:00', 3, 'UTC') GROUP BY f, t ORDER BY n DESC, f, t LIMIT 3)""", "JSONEachRow")
    v1top = q(s, """SELECT f, t, n FROM (SELECT JSONExtractString(props, 'trip', 'from') AS f, JSONExtractString(props, 'trip', 'to') AS t,
        count() AS n FROM events_v1 WHERE site = 'bbc' AND event IN ('search_submitted', 'quote_form_submitted')
          AND ts >= toDateTime64('2026-11-07 00:00:00', 3, 'UTC') GROUP BY f, t ORDER BY n DESC, f, t LIMIT 3)""", "JSONEachRow")
    out["routes_same_answer"] = text(top).strip() == text(v1top).strip()
    out["received_at_alias_ok"] = one(s, """SELECT countIf(e2.received_at = s.received_at) = count() FROM events_v2 AS e2
        INNER JOIN src2 AS s ON e2.event_id = s.event_id_v7""") == "1"
    return out


def settings_seen(s: chs.Session) -> dict:
    names = ("non_replicated_deduplication_window", "ttl_only_drop_parts", "lightweight_mutation_projection_mode",
             "min_bytes_for_wide_part", "parts_to_delay_insert", "parts_to_throw_insert", "merge_with_ttl_timeout")
    rows = one(s, "SELECT name, value FROM system.merge_tree_settings WHERE name IN (" + ",".join(f"'{n}'" for n in names) + ")")
    return dict(line.split("\t") for line in rows.splitlines())


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rows", type=int, default=2_200_000)
    ap.add_argument("--out", default="results-module2.json")
    args = ap.parse_args()

    workdir = Path(tempfile.mkdtemp(prefix="bbc-ch2-"))
    s = chs.Session(str(workdir))
    out: dict = {"rows": args.rows, "clickhouse": one(s, "SELECT version()"), "real_counts_posthog_30_days": REAL}
    t_start = time.time()
    try:
        out["merge_tree_defaults_in_this_build"] = settings_seen(s)
        out["data"] = build_src2(s, args.rows)
        vis = one(s, "SELECT visitor_id FROM src2 GROUP BY visitor_id ORDER BY count() DESC, visitor_id LIMIT 1")
        vis2 = one(s, f"SELECT visitor_id FROM src2 WHERE visitor_id != '{vis}' GROUP BY visitor_id ORDER BY count() DESC, visitor_id LIMIT 1")
        sid4, sid7 = one(s, f"SELECT session_id, session_id_v7 FROM src2 WHERE visitor_id = '{vis}' ORDER BY ts LIMIT 1").split("\t")
        out["visitor"] = {"events": int(one(s, f"SELECT count() FROM src2 WHERE visitor_id = '{vis}'")), "session_id_v7": sid7,
                          "session_id_v4": sid4}
        out["design"] = design(s, vis)
        out["lesson_2_1_parts"] = lesson_parts(s, args.rows)
        out["lesson_2_2_sort_key"] = lesson_sort_key(s, vis, sid7)
        out["lesson_2_3_partitions"] = lesson_partitions(s, vis, vis2)
        out["lesson_2_4_types"] = lesson_types(s, args.rows)
    finally:
        s.close()
        shutil.rmtree(workdir, ignore_errors=True)
    out["total_seconds"] = round(time.time() - t_start, 1)

    Path(args.out).write_text(json.dumps(out, indent=2, ensure_ascii=False))
    print(json.dumps({"rows": out["rows"], "clickhouse": out["clickhouse"], "data": out["data"],
                      "sizes": out["design"]["sizes"], "total_seconds": out["total_seconds"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
