"""Unit tests for the event codes and the time rounding. Usage: python -I tests/test_encode_event.py"""
import contextlib
import csv
import ctypes
import errno
import gzip
import io
import json
import math
import os
import random
import re
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from gen3_features import (FEATURE_COLUMNS, TRAIN_COLUMNS, VOCAB_COLUMNS, CAMPAIGN_CUT, PATH_CUT, Visit,  # noqa: E402
                           VisitStatic, bot_rule_codes, country_written,
                           dynamic_features, eligible_at, encode_event, entry_from_url, export_problem,
                           export_width, extract_url_parameter,
                           format_seconds, in_training_frame, looks_personal, no_contact_by, odd_countries, odd_labels,
                           offset_seconds, static_features, tokens_from_events, tokens_to_string, url_path, uuid_ms,
                           visitor_histories, vocab_problems, kept_code)

CASES = [
    # (event, props, elements_chain, code)
    ("quote_field_focus", {"field": "email"}, "", "Fe"),
    ("quote_field_focus", {"field": "phone"}, "", "Fp"),
    ("quote_field_focus", {"field": "name"}, "", "Fn"),
    ("quote_field_focus", {"field": "origin"}, "", "Fo"),
    ("quote_field_focus", {"field": "destination"}, "", "Fd"),
    ("quote_field_focus", {"field": "dates"}, "", "Ft"),
    ("quote_field_focus", {"field": "passengers"}, "", "Fx"),
    ("quote_field_focus", {"field": "constructor"}, "", "Fx"),   # never a name of the JS object's prototype
    ("quote_field_focus", {"field": "__proto__"}, "", "Fx"),
    ("$autocapture", {"$event_type": "change"}, "input.qf-email:nth-child=\"1\";form.qf:nth-child=\"2\"", "Cf"),
    ("$autocapture", {"$event_type": "change"}, "input:nth-child=\"1\"", "Co"),
    ("$autocapture", {"$event_type": "submit"}, "form.qf", "B"),
    ("$autocapture", {"$event_type": "click"}, "button;div.bbc-widget", "W"),
    ("$autocapture", {"$event_type": "click"}, "button;form.qf", "K"),
    ("$autocapture", {"$event_type": "click"}, "a.nav", "Y"),
    ("$autocapture", {"$event_type": "click"}, "form.qf;div.bbc-widget", "W"),   # widget wins over form
    ("quote_form_invalid", {"fields": ["name"]}, "", "In"),
    ("quote_form_invalid", {"fields": ["email", "phone", "name"]}, "", "Iepn"),
    ("quote_form_invalid", {"fields": ["email", "phone", "name", "dates"], "empty_press": True}, "", "I0epnt"),
    ("quote_form_invalid", {"fields": '["origin"]'}, "", "It"),
    ("proactive_shown", {"trigger": "kayak"}, "", "Pk"),
    ("proactive_shown", {"trigger": "ads"}, "", "Pa"),
    ("proactive_shown", {"trigger": "form_left"}, "", "Pf"),
    ("proactive_shown", {"trigger": ""}, "", "P"),
    # a trigger that does not begin with a letter or digit of ASCII gives P alone, as an empty one: "P " broke the
    # sequence the service reads (CodeRabbit #321, round 46). Controls: a capital, a digit and a Boolean keep theirs
    ("proactive_shown", {"trigger": " kayak"}, "", "P"),
    ("proactive_shown", {"trigger": "   "}, "", "P"),
    ("proactive_shown", {"trigger": "\tads"}, "", "P"),
    ("proactive_shown", {"trigger": "-x"}, "", "P"),
    ("proactive_shown", {"trigger": "_x"}, "", "P"),
    ("proactive_shown", {"trigger": "\u00e9a"}, "", "P"),
    ("proactive_shown", {"trigger": "\U0001F600"}, "", "P"),
    ("proactive_shown", {"trigger": "\u0661"}, "", "P"),    # a digit to Python's isdigit, not one of ASCII
    ("proactive_shown", {"trigger": "Kayak"}, "", "PK"),
    ("proactive_shown", {"trigger": "5x"}, "", "P5"),
    ("proactive_shown", {"trigger": True}, "", "Pt"),
    ("proactive_shown", {"trigger": "k "}, "", "Pk"),
    ("proactive_shown", {}, "", ""),            # no trigger: no code, as the export's tok (if(... IS NULL, '', ...))
    ("quote_form_opened", {}, "", "q"), ("quote_window_opened", {}, "", "w"),
    ("quote_window_closed", {}, "", "G"), ("quote_form_submitting", {}, "", "S"),
    ("quote_form_submitted", {}, "", "D"), ("quote_form_failed", {}, "", "Z"),
    ("quote_unfinished_sent", {}, "", "U"), ("proactive_dismissed", {}, "", "Q"),
    ("proactive_card_aside", {}, "", "A"), ("proactive_engaged", {}, "", "E"),
    ("proactive_row_step", {}, "", "R"), ("chat_channel_opened", {}, "", "h"),
    ("chat_channel_given", {}, "", "H"), ("chat_message_sent", {}, "", "M"),
    ("$pageview", {}, "", "V"), ("$pageleave", {}, "", "L"), ("contact_clicked", {}, "", "O"),
    ("offer_popup_shown", {}, "", "J"), ("$rageclick", {}, "", "X"),
    ("quote_price_seen", {}, "", "N"), ("quote_trip_price_shown", {}, "", "N"),
    ("trip_prefilled", {}, "", "T"), ("search_submitted", {}, "", "s"),
    # events the model ignores
    ("$web_vitals", {}, "", ""), ("$identify", {}, "", ""), ("proactive_eligible", {}, "", ""),
    ("proactive_pill_shown", {}, "", ""), ("chat_channel_typed", {}, "", ""), ("offer_popup_closed", {}, "", ""),
    # The site's events of 21 Dec 2026 (contracts/events/README.md) are no tokens: the models were trained without them,
    # so a visit's sequence is the same with them as without. The props added that day change no code either.
    ("visit_hidden", {"visible_s": 12, "form_open": True}, "", ""), ("visit_returned", {"away_s": 40}, "", ""),
    ("search_failed", {"reason": "no_airport", "field": "destination"}, "", ""),
    ("proactive_shown", {"trigger": "kayak", "situation": "kayak_arrival"}, "", "Pk"),
    ("search_submitted", {"route_market": "intercontinental"}, "", "s"),
    ("quote_form_opened", {"form": "main", "route_market": "domestic_us"}, "", "q"),
]

failed = [(e, p, c, want, encode_event(e, p, c)) for e, p, c, want in CASES if encode_event(e, p, c) != want]
for f in failed:
    print("FAIL", f)
print(f"event codes: {len(CASES) - len(failed)} of {len(CASES)} pass")

# ClickHouse returned, for ms = n*100+50 with n = 0..999: n/10 when n is even, (n+1)/10 when n is odd
ties_ok = all(offset_seconds(n * 100 + 50) == (n if n % 2 == 0 else n + 1) / 10 for n in range(1000))
fmt_ok = [format_seconds(offset_seconds(ms)) for ms in (0, 8449, 100000, 1050, 21600)] == ["0", "8.4", "100", "1", "21.6"]
print(f"rounding ties as ClickHouse: {ties_ok}; formatting as ClickHouse: {fmt_ok}")

# URL functions: the answers HogQL's extractURLParameter and path gave for these inputs (tests/test_js_vs_python.js has the same)
URL_CASES = [
    ("p", "https://a.com/p?x=1&utm_source=a+b%20c&utm_source=z#f", "a+b%20c"), ("p", "https://a.com/p?xutm_source=1&utm_source=ok", "ok"),
    ("p", "https://a.com/p#utm_source=frag", "frag"), ("p", "https://a.com/p?a=1#x&utm_source=afterhash", "afterhash"),
    ("p", "https://a.com/p?utm_source=v#tail", "v"), ("p", "https://a.com/p?utm_source=", ""), ("p", "https://a.com/p?utm_source", ""),
    ("p", "https://a.com/p?a=1&&utm_source=w&b", "w"), ("p", "https://a.com/utm_source=path?q=1", ""),
    ("path", "https://a.com/lp/europe?x=1", "/lp/europe"), ("path", "https://a.com", ""), ("path", "https://a.com/", "/"),
    ("path", "https://a.com/a/b#frag", "/a/b"), ("path", "https://a.com:8080/x/y?q", "/x/y"), ("path", "https://a.com?q=1", ""),
    ("path", "https://a.com/a%20b/c", "/a%20b/c"),
]
url_ok = all((extract_url_parameter(u, "utm_source") if k == "p" else url_path(u)) == want for k, u, want in URL_CASES)
# ... and the paths ClickHouse's path() gives by its source (src/Functions/URL/path.h, ExtractPath<false>), for URLs the
# answers above do not cover: after 'scheme://' the next '/' wherever it is, in a query or a fragment too, and with no
# '//' the first '/' (CodeRabbit #321; tests/test_js_vs_python.js has the same cases)
PATHS_BY_SOURCE = [("https://a.com?next=/lp/europe", "/lp/europe"), ("https://a.com#/lp/europe?x=1", "/lp/europe"),
                   ("https://a.com?next=x", ""), ("a.com/p?q=1", "/p"), ("/p", "/p"), ("x/", "/"),
                   ("https:/a.com/p", "/a.com/p"), ("//a.com/q?x", "/q"), ("a//b/c?m", "/c"), ("", ""),
                   ("not a url", ""), ("https://a.com/lp/europe?next=/x", "/lp/europe")]
url_ok = url_ok and all(url_path(u) == want for u, want in PATHS_BY_SOURCE)
entry = entry_from_url("https://buybusinessclass.com/business-class-flights/milan?utm_source=Google+&utm_campaign=A%20B&gclid=x", "buybusinessclass.com")
entry_ok = entry == {"utm_source": "google+", "utm_campaign": "A%20B", "landing_path": "/business-class-flights/milan",
                     "has_gclid": 1, "has_msclkid": 0, "site": "main"}
# A link that carries personal data: its source is missing, and its campaign and path are "other" even when a list names
# them; a listed value that is none is itself (CodeRabbit #321; gen3_tracker.js: the same, tests/test_js_vs_python.js)
LISTS = {"landing_top": ["/lp/jane.doe%40mail.com", "/lp/europe"], "campaign_top": ["traveler%40example.org", "spring-sale"]}
mine = static_features(VisitStatic(start_unix=1796585132, utm_source="John%40mail.com", utm_campaign="traveler%40example.org",
                                   landing_path="/lp/jane.doe%40mail.com"), LISTS)
plain = static_features(VisitStatic(start_unix=1796585132, utm_source="Google", utm_campaign="spring-sale",
                                    landing_path="/lp/europe"), LISTS)
personal_ok = (math.isnan(mine["src"]) and mine["campaign_top"] == "other" and mine["landing_top"] == "other"
               and mine["landing"] == "/lp/*" and plain["src"] == "google" and plain["campaign_top"] == "spring-sale"
               and plain["landing_top"] == "/lp/europe" and looks_personal("%2B12025550123")
               and not looks_personal("120253513391830723") and not looks_personal("2026-12-10"))
# A phone number with its area code in brackets, two of " ().-" between two digits, also encoded; brackets around fewer
# digits, or a year, are none (CodeRabbit #321). A listed one is no level, and '#unlisted', what the page keeps and sends
# for a source that looks personal (gen3_tracker.js keptEntry), is a missing source, as that one is.
PAREN = {"landing_top": ["/lp/(202)%20555-0123"], "campaign_top": ["%28202%29%20555-0123"]}
paren = static_features(VisitStatic(start_unix=1796585132, utm_source="(202) 555-0123", utm_campaign="%28202%29%20555-0123",
                                    landing_path="/lp/(202)%20555-0123"), PAREN)
personal_ok = (personal_ok and looks_personal("(202) 555-0123") and looks_personal("%28202%29%20555-0123")
               and looks_personal("+1 (202) 555-0123") and looks_personal("call (202)555-0123")
               and looks_personal("Campaign+%28202%29+555-0123") and not looks_personal("spring (2026) sale")
               and not looks_personal("(202) 555") and not looks_personal("Campaign 2026 (12)")
               # a '+' before the '@' of an email address: the address is looked for before each '+' is read as the
               # space a link writes, which a phone number is still read with; a long campaign id is still none
               # (CodeRabbit #321)
               and looks_personal("ops%2B%40example.org") and looks_personal("ops+@example.org")
               and looks_personal("(202)+555-0123") and not looks_personal("spring+sale+2026")
               and not looks_personal("120253513391830723+")
               # an address whose domain is not in ASCII, its last label escaped as UTF-8 in a link, once or
               # twice, or as it is; escaped letters with no "@" before them are no address; a last label of one
               # character past ASCII is none, of two is one (gen3_tracker.js looksPersonal: the same,
               # tests/test_js_vs_python.js) (CodeRabbit #321)
               and looks_personal("traveler%40example.%D1%80%D1%84") and looks_personal("traveler@example.рф")
               and looks_personal("traveler%2540example.%25D1%2580%25D1%2584")
               and looks_personal("ops@m%C3%BCller.d%C3%A9") and looks_personal("traveler%40xn--e1afmkfd.xn--p1ai")
               and not looks_personal("%D1%80%D1%84 sale") and not looks_personal("summer.%D1%80%D1%84")
               # ... and a run of escapes past ASCII that is no UTF-8 leaves the value unread, taken as personal data:
               # a byte that is no UTF-8 beside an address's escaped domain, the domain cut short, a Latin-1 escape;
               # escapes that are UTF-8 are read, a no-break space among them (CodeRabbit #321)
               and looks_personal("traveler%40example.%D1%80%D1%84%FF") and looks_personal("x%40y.%E0%A4")
               and looks_personal("spring%FFsale") and looks_personal("caf%E9") and looks_personal("%C3")
               and not looks_personal("caf%C3%A9") and not looks_personal("spring%C2%A0sale")
               and not looks_personal("%E2%9C%88 offers")
               # ... and a phone number whose digits a no-break, figure, thin or narrow no-break space splits, escaped or
               # not; a long campaign id with one is still none (CodeRabbit #321)
               and looks_personal("202%C2%A0555-0123") and looks_personal("202\u00a0555-0123")
               and looks_personal("+1%E2%80%AF202%E2%80%AF555%E2%80%AF0123") and looks_personal("202\u2007555\u20090123")
               and not looks_personal("120253513391830723") and not looks_personal("120253513391830723%C2%A0")
               and not looks_personal("2026%C2%A012%C2%A010")
               # ... and one whose groups a hyphen with a space either side splits, escaped or not; the long campaign id
               # is still none, and so is a date written so (CodeRabbit #321, round 48)
               and looks_personal("202 - 555 - 0123") and looks_personal("202%20-%20555%20-%200123")
               and looks_personal("+1 - 202 - 555 - 0123") and not looks_personal("120253513391830723")
               and not looks_personal("2026 - 12 - 10")
               and looks_personal("a@b.%F0%9F%9B%AB%F0%9F%9B%AB") and not looks_personal("a@b.%F0%9F%9B%AB")
               # an address whose own part ends in "?", "/", "=", "&" or "#": characters of an address, not a
               # link's separators, in a value read out of its link (CodeRabbit #321)
               and looks_personal("ops%3F%40example.org") and looks_personal("ops?@example.org")
               and looks_personal("ops%2F%40example.org") and looks_personal("x%3D%40example.org")
               and looks_personal("a%26%40example.org") and looks_personal("a%23%40example.org")
               and not looks_personal("spring-sale") and not looks_personal("/lp/%40home")
               and not looks_personal("?@x")
               # a phone number with an extension after it, in any case: the letter after its digits kept it out, and
               # the page stored it; a run of digits a word goes on from, or "x" and digits in a word, is none
               # (CodeRabbit #321)
               and looks_personal("202-555-0123x42") and looks_personal("202-555-0123 ext. 42")
               and looks_personal("(202) 555-0123 EXTENSION 42") and looks_personal("%28202%29+555-0123+x+42")
               and looks_personal("202-555-0123ext.42") and looks_personal("202-555-0123EXTENSION42")
               and looks_personal("202-555-0123Ext:42") and not looks_personal("202-555-0123extra")
               and not looks_personal("202-555-0123extension")
               and not looks_personal("202-555-0123x") and not looks_personal("2025550123xyz")
               and not looks_personal("spring-sale-x42") and not looks_personal("120253513391830723x5")
               # an address whose domain is an IP address in brackets, escaped or not: no letters end its domain, and
               # the page stored it; brackets that hold no IP address, or no "@" before them, are none (CodeRabbit
               # #321, round 41)
               and looks_personal("traveler@[192.0.2.1]") and looks_personal("traveler%40%5B192.0.2.1%5D")
               and looks_personal("ops@[IPv6:2001:db8::1]") and not looks_personal("x@[sale]")
               and not looks_personal("a@[1.2.3]") and not looks_personal("summer[1.2.3.4]")
               and math.isnan(paren["src"]) and paren["campaign_top"] == "other" and paren["landing_top"] == "other"
               and math.isnan(static_features(VisitStatic(start_unix=1796585132, utm_source="#unlisted"), LISTS)["src"])
               and static_features(VisitStatic(start_unix=1796585132, utm_source="unlisted"), LISTS)["src"] == "unlisted")
# The export's cut: a campaign or path as long as it (80 and 120 characters, the substrings of
# sql/full_visits_browser_clock.sql) is no level even when a list names it, since the rest of it, which could be the end
# of an email address, is not known; one a character shorter is a level, and the lists leave the cut ones out (below).
# gen3_tracker.js checks the whole value before its cut, and keeps the stand-ins for one that is personal data
# (CodeRabbit #321; tests/test_js_vs_python.js)
SQL = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "sql",
                        "full_visits_browser_clock.sql"), encoding="utf-8").read()
CUTS = {"campaign_top": ["y" * 80, "y" * 79], "landing_top": ["/" + "p" * 119, "/" + "p" * 118]}
at_cut = static_features(VisitStatic(start_unix=1796585132, utm_campaign="y" * 80, landing_path="/" + "p" * 119), CUTS)
below_cut = static_features(VisitStatic(start_unix=1796585132, utm_campaign="y" * 79, landing_path="/" + "p" * 118), CUTS)
cut_ok = (CAMPAIGN_CUT == 80 and PATH_CUT == 120
          and f"'utm_campaign'), 1, {CAMPAIGN_CUT}) AS utm_campaign" in SQL
          and f"path(coalesce(v.url0, '')), 1, {PATH_CUT}) AS landing_path" in SQL
          and at_cut["campaign_top"] == "other" and at_cut["landing_top"] == "other"
          and below_cut["campaign_top"] == "y" * 79 and below_cut["landing_top"] == "/" + "p" * 118
          and len(entry_from_url("https://a.com/" + "p" * 200 + "?utm_campaign=" + "y" * 100, "")["utm_campaign"]) == 80
          and len(entry_from_url("https://a.com/" + "p" * 200, "")["landing_path"]) == 120
          # ... the cuts by characters, in the export too (substringUTF8): one past ASCII at the boundary is kept whole
          # or left out whole, where the export's byte cut split it (CodeRabbit #321, round 47)
          and "substringUTF8(extractURLParameter(coalesce(v.url0, ''), 'utm_campaign'), 1, 80) AS utm_campaign" in SQL
          and "substringUTF8(path(coalesce(v.url0, '')), 1, 120) AS landing_path" in SQL
          and "substring(extractURLParameter" not in SQL and "substring(path(" not in SQL
          and entry_from_url("https://a.com/?utm_campaign=" + "y" * 79 + "é€", "")["utm_campaign"] == "y" * 79 + "é"
          and entry_from_url("https://a.com/" + "p" * 118 + "é€", "")["landing_path"] == "/" + "p" * 118 + "é")
# The visit's events (eu, ev) are read up to a horizon past the cutoff (12 Dec now): an event the browser captured
# before the cutoff whose `timestamp` is after it still counts, and starts its visit, as in the browser (CodeRabbit
# #321). Each bound is an instant in UTC (utc_bounds, below) (CodeRabbit #321). The window is read from the query, not
# named here: a refresh that moves the cutoff and the horizon together passes, where one with the reads still ending
# on 12 Dec was the only one that did (CodeRabbit #321, round 50); that the horizon is past the cutoff and the start a
# day before the visits' window is checked below (horizon_holds)
_READ_WINDOW_RE = re.compile(r"WHERE (timestamp >= toDateTime\('(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)', 'UTC'\) AND "
                             r"timestamp < toDateTime\('(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)', 'UTC'\)) AND "
                             r"\$session_id IN \(SELECT sid FROM s\)")


def read_window(sql):
    """The events' read window of the export `sql`, as eu reads it: (its text, its start, its end), or None unless
    there is one."""
    found = _READ_WINDOW_RE.findall(sql)
    return found[0] if len(found) == 1 else None


READS_WINDOW, READ_FROM, READ_TO = read_window(SQL) or ("<no read window>", "", "")
WINDOW_READ = "    WHERE " + READS_WINDOW + " AND "
horizon_ok = read_window(SQL) is not None


def cte(name, text=None):
    """The body of the CTE `name` of the export, or of `text`: from its line to the next CTE's or the main SELECT's."""
    m = re.search(rf"^{name} AS \(\n(.*?)\n(?:\w+ AS \(|SELECT)", SQL if text is None else text, re.S | re.M)
    return m.group(1) if m is not None else ""


def code(body):
    """`body` without its comments."""
    return "\n".join(line.split("--")[0] for line in body.split("\n"))


# ... and those two bounds are all that bounds that read by `timestamp`: `timestamp` is compared only there and no
# other date is written, so a narrower bound added to it, which the count above would not see, is caught (CodeRabbit
# #321)
EV = code(cte("ev"))
EU = code(cte("eu"))
horizon_ok = (horizon_ok and all(len(re.findall(r"\btimestamp\s*[<>]", body)) == 2
                                 and re.findall(r"'\d{4}-\d\d-\d\d[^']*'", body)
                                 == [f"'{READ_FROM}'", f"'{READ_TO}'"]
                                 for body in (EU, EV)))
# ... and it takes only the events the browser captured before the cutoff, by their uuid time, 2026-12-10 09:00 UTC in
# ms (eu), one row of each uuid, by the rule the parity sample keeps too (below), chosen among the uuid's rows of every
# session: ev reads the uuids eu names, by no session, and the visits' sessions are kept only in v, so a copy in a
# visit's session never stands in for the row kept in another session (CodeRabbit #321). The visit's start, person and
# first-event fields (v) come from those rows alone: v reads ev and nothing else, with the host, the person and the
# fields ev carries of the row it keeps, so a row ev does not keep, one on a businessclass host too, starts no visit and
# gives it nothing, and the person is the first event's, the same in every run (CodeRabbit #321)
# The cutoff by uuid time is the window's end (s) in ms: one moment in both forms, so a refresh that moves one of them
# alone is caught (CodeRabbit #321; README, Going live, step 1)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # tests/, for parity_data
from parity_data import _CUTOFF_END_RE, SampleError, cutoff_match, export_cutoff_ms  # noqa: E402


def cutoff_ms(sql):
    """The window's end of the export `sql` (s), in ms; None unless the window names one end, once, its call in UTC the
    comparison's whole operand, as the cutoff by uuid time is read (parity_data._CUTOFF_END_RE): "toDateTime('...',
    'UTC') - INTERVAL 1 DAY" was read as the call alone, and a window a day short passed beside the cutoff of the day
    after it (CodeRabbit #321, round 49)."""
    body = code(sql[sql.index("WITH s AS ("):sql.index("\neu AS (")])
    ends = list(re.finditer(r"AND timestamp < toDateTime\('(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)', 'UTC'\)", body))
    if len(ends) != 1 or not _CUTOFF_END_RE.match(body, ends[0].end()):
        return None
    return int(datetime.strptime(ends[0].group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
               * 1000)


def uuid_cut(sql):
    """The cutoff by uuid time of `sql`, as the replay reads it (parity_data.export_cutoff_ms): one, in eu, with any
    white space around its figure; None for none, two, or one in another part. The exact line was compared, and a
    space after the figure failed a query the replay reads alike (CodeRabbit #321)."""
    try:
        return export_cutoff_ms(sql)
    except SampleError:   # noqa: silent — none, two or one outside eu: None, the answer the checks compare
        return None


def cut_once(sql):
    """Whether eu of `sql` cuts by uuid time at the window's end, once: a refresh that moves both forms of the cutoff
    together keeps it so, one that moves either alone does not (CodeRabbit #321)."""
    ms = cutoff_ms(sql)
    return ms is not None and uuid_cut(sql) == ms


def with_figure(sql, text):
    """`sql` with the figure of its cutoff by uuid time replaced by `text`, where export_cutoff_ms() reads it
    (cutoff_match)."""
    m = cutoff_match(sql)
    return sql[:m.start(1)] + text + sql[m.end(1):]


def moves_held(sql):
    """Whether the two forms of the cutoff of `sql` hold through these changes, each made where the cutoff is read
    (cutoff_match), whatever white space follows its figure: a change of the text "< <ms>" and a line break missed a
    figure with a space after it, and moved the window's end alone (CodeRabbit #321). The dates are written from the
    SQL's own window end, so the checks hold for a refresh that moves both forms of the cutoff together, three days
    earlier say, and fail for one that moves the window's end alone; before, they named 10 Dec 09:00 UTC and its ms,
    and failed such a refresh too (CodeRabbit #321). A space after the figure is the same cutoff; a second one, one
    only in s, or a moved figure alone, is not (CodeRabbit #321)."""
    end_ms = cutoff_ms(sql)
    m = cutoff_match(sql)
    if end_ms is None or m is None:
        return False
    end_text = datetime.fromtimestamp(end_ms / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    moved_ms = end_ms - 3 * 86400000
    moved_end = sql.replace(f"'{end_text}'",
                            datetime.fromtimestamp(moved_ms / 1000, timezone.utc).strftime("'%Y-%m-%d %H:%M:%S'"))
    moved_both = with_figure(moved_end, str(moved_ms))
    spaced = with_figure(sql, f"{end_ms} ")
    a, b = sql.rfind("\n", 0, m.start()) + 1, sql.index("\n", m.end()) + 1   # the cutoff's line
    return (cut_once(sql) and moved_end != sql and cut_once(moved_both) and not cut_once(moved_end)
            and cutoff_ms(moved_both) == moved_ms
            and spaced != sql and cut_once(spaced)
            and not cut_once(sql[:b] + sql[a:b] + sql[b:])
            and not cut_once((sql[:a] + sql[b:]).replace("WITH s AS (\n", "WITH s AS (\n" + sql[a:b]))
            and not cut_once(with_figure(sql, str(end_ms + 1))))


END_MS = cutoff_ms(SQL)


def utc_ms(text):
    """A time the query writes ('2026-12-12 00:00:00', UTC), in ms."""
    return int(datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp() * 1000)


def horizon_holds(sql):
    """Whether the events' read window of `sql` (eu, and ev alike) ends past the cutoff, the visits' window end
    (cutoff_ms), and starts a day or more before that window starts, which a session (24 h at most) cannot pass
    (CodeRabbit #321, round 50)."""
    read, end = read_window(sql), cutoff_ms(sql)
    start = re.search(r"WHERE timestamp >= toDateTime\('(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)', 'UTC'\)",
                      code(sql[sql.index("WITH s AS ("):sql.index("\neu AS (")]))
    return (read is not None and end is not None and start is not None and utc_ms(read[2]) > end
            and utc_ms(read[1]) <= utc_ms(start.group(1)) - 86400000 and code(cte("ev", sql)).count(read[0]) == 1)


def moved_by(sql, days):
    """`sql` refreshed `days` later: its window's end and its cutoff by uuid time together (with_figure)."""
    end_text = datetime.fromtimestamp(cutoff_ms(sql) / 1000, timezone.utc).strftime("'%Y-%m-%d %H:%M:%S'")
    moved = datetime.fromtimestamp(cutoff_ms(sql) / 1000 + days * 86400, timezone.utc).strftime("'%Y-%m-%d %H:%M:%S'")
    return with_figure(sql.replace(end_text, moved), str(cutoff_ms(sql) + days * 86400000))


# ... a refresh some days later whose reads go on as many days later too holds, and one whose reads still end where
# they did, at or before the cutoff now, does not (CodeRabbit #321, round 50). The days are those that take the cutoff
# to the reads' end or past it, whatever margin the query keeps: five days, a query whose reads end a week after its
# cutoff refreshed with its reads where they were, still held, its cutoff before their end (CodeRabbit #321, round 51)
_STAMP = "%Y-%m-%d %H:%M:%S"


def refreshes(sql):
    """`sql` refreshed by the days that take its cutoff to its reads' end or past it (moved_by): (that refresh with its
    reads where they were, and with its reads moved as many days)."""
    read = read_window(sql)
    days = max(1, -(-(utc_ms(read[2]) - cutoff_ms(sql)) // 86400000))
    later, read_to = moved_by(sql, days), datetime.strptime(read[2], _STAMP) + timedelta(days=days)
    return later, later.replace(f"'{read[2]}'", f"'{read_to:{_STAMP}}'")


# (and a query whose reads end a week after its cutoff, which five days of refresh do not reach)
_FAR = SQL.replace(f"'{READ_TO}'", f"'{(datetime.strptime(READ_TO, _STAMP) + timedelta(days=5)):{_STAMP}}'") \
    if READ_TO else SQL
horizon_ok = (horizon_ok and END_MS is not None and horizon_holds(SQL) and horizon_holds(_FAR)
              and all(horizon_holds(moved) and not horizon_holds(kept) for kept, moved in map(refreshes, (SQL, _FAR)))
              and horizon_holds(moved_by(_FAR, 5)))
# ... on the query as it is, and with white space after its figure already (CodeRabbit #321, round 41: on 9798d57 the
# changes of the second were none, or of the window's end alone)
horizon_ok = (horizon_ok and END_MS is not None and moves_held(SQL)
              and cutoff_match(SQL) is not None and moves_held(with_figure(SQL, f"{END_MS}  ")))
# ... the window's end read as the whole operand of its comparison: a day taken off it after the call is no end the
# cutoff by uuid time can match, whatever the two figures say (CodeRabbit #321, round 49). Controls: the call alone,
# and with a line break after it, are read
_END_TEXT = datetime.fromtimestamp(END_MS / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M:%S") if END_MS else ""
_END_CALL = f"AND timestamp < toDateTime('{_END_TEXT}', 'UTC')"
horizon_ok = (horizon_ok and SQL.count(_END_CALL) == 1
              and cutoff_ms(SQL.replace(_END_CALL, _END_CALL + " - INTERVAL 1 DAY")) is None
              and not cut_once(SQL.replace(_END_CALL, _END_CALL + " - INTERVAL 1 DAY"))
              and cutoff_ms(SQL.replace(_END_CALL, _END_CALL + "  -- the end\n")) == END_MS)
# ... and the figure as the comparison's whole operand: one with "+ 1" after it, or a fraction, is no cutoff the replay
# reads, where 1796893200000 was read and the replay cut a millisecond before SQL (CodeRabbit #321, round 46).
# Controls: white space, a comment and a line break after it, and a closing parenthesis or a keyword next, are read
NOT_ALONE = (" + 1", "+1", ".5", " - 1", " * 2", " / 2", " % 7", " || ''", "::UInt64", " | 1")
horizon_ok = (horizon_ok and all(uuid_cut(with_figure(SQL, f"{END_MS}{x}")) is None for x in NOT_ALONE)
              and all(uuid_cut(with_figure(SQL, f"{END_MS}{x}")) == END_MS
                      for x in ("", " ", "\n", " /* the cutoff */", " -- the cutoff\n", " AND 1 = 1",
                                "\n      and 1 = 1")))
try:
    export_cutoff_ms(with_figure(SQL, f"{END_MS} + 1"))
    plus_said = ""
except SampleError as e:
    plus_said = str(e)
horizon_ok = horizon_ok and f"is {END_MS} followed by '+ 1'" in plus_said and "no whole number alone" in plus_said


def checksum_columns(readme):
    """The columns the README's check of a rerun export sums (Going live, step 1), in their order, the width's null
    written out read as its column; None for no such check."""
    m = re.search(r"sum\(cityHash64\((.*?)\)\) FROM \(<the query>\)", " ".join(readme.split()))
    if m is None:
        return None
    return [c.strip() for c in m.group(1).replace("coalesce(toString(viewport_width), 'null')", "viewport_width")
            .split(",")]


# ... and that check sums every column the export gives, in its order, so a rerun whose width alone changed is caught;
# a sum of fewer columns left a width the t=0 model reads unseen (CodeRabbit #321, round 42). Control: a column left out
# of the README's sum fails the check
README_TEXT = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "README.md"),
                   encoding="utf-8").read()


def projection(select_sql):
    """The output names of the SELECT at the start of `select_sql`, in order: each item of its projection, split at the
    commas outside parentheses and quotes up to its own FROM, by its `AS` name, None for an item without one. The
    names were counted by their `AS` alone, so a column added with none (`v.sid`) left the count, and the checksum's
    columns, as they were (CodeRabbit #321, round 44)."""
    body = code(select_sql)
    i = body.index("SELECT ") + len("SELECT ")
    items, depth, quote, start = [], 0, None, i
    while i < len(body):
        c = body[i]
        if quote:
            if c == "\\":
                i += 1
            elif c == quote:
                quote = None
        elif c in "'\"`":
            quote = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
        elif depth == 0 and c == ",":
            items.append(body[start:i])
            start = i + 1
        elif depth == 0 and re.match(r"\sFROM\s", body[i:i + 6]):
            break
        i += 1
    items.append(body[start:i])
    return [m.group(1) if (m := re.search(r"\bAS\s+(\w+)\s*$", item.strip())) else None for item in items]


FINAL_SELECT = SQL[SQL.rindex("\nSELECT "):]
EXPORT_COLUMNS = projection(FINAL_SELECT)
horizon_ok = (horizon_ok and len(EXPORT_COLUMNS) == 27 and None not in EXPORT_COLUMNS
              and checksum_columns(README_TEXT) == EXPORT_COLUMNS
              and checksum_columns(README_TEXT.replace(" browser,", "")) not in (None, EXPORT_COLUMNS)
              # controls: a column added with no name is no output column the check can name, and one added with a
              # name is a 28th the README's sum leaves out
              and None in projection(FINAL_SELECT.replace("\nSELECT ", "\nSELECT v.sid, ", 1))
              and len(projection(FINAL_SELECT.replace("\nSELECT ", "\nSELECT v.sid AS sid, ", 1))) == 28
              and projection("\nSELECT a AS x, f(b, 'c, d') AS y, (e, f) AS z\nFROM t") == ["x", "y", "z"])
V = code(cte("v"))
EXPORT_ROW = "AND substring(toString(uuid), 15, 1) = '7' AND NOT startsWith(event, 'gen3_')"
CARRIED = ("e_host", "e_pid", "e_open", "e_dev", "e_os", "e_br", "e_vw", "e_cc", "e_tz", "e_url")
horizon_ok = (horizon_ok and uuid_cut(SQL) == END_MS
              and "$session_id IN (SELECT sid FROM s)" in EU and EXPORT_ROW in EU
              and WINDOW_READ + "uuid IN (SELECT u FROM eu)\n" in EV
              and "$session_id IN" not in EV and "NOT startsWith(event, 'gen3_')" in EV
              and re.findall(r"\bFROM\s+(\w+)", V) == ["ev", "s"]
              and re.search(r"properties\.|\buuid\b|person_id|\$session_id|\btimestamp\b|'\d{4}-", V) is None
              and "    WHERE sid IN (SELECT sid FROM s) AND e_host LIKE '%businessclass%' AND e_open\n    GROUP BY sid" in V
              and "argMin(e_pid, us) AS pid, min(us) AS u0," in V
              and "argMin(tuple(e_dev, e_os, e_br, e_vw, e_cc, e_tz, e_host, e_url), us) AS f0," in V
              and all(len(re.findall(rf" AS {c}\b", EV)) == 1 for c in CARRIED)
              and "person_id NOT IN COHORT 326714 AS e_open," in EV)


# ... and nothing else bounds or filters the two reads of the events, nor the parity sample's two (below): from its
# `FROM events` line on, each read is exactly these lines, so a bound added in another form, such as
# `AND toUnixTimestamp(timestamp) < 1796893200`, which compares no `timestamp` the count above sees and writes no date,
# and which would drop from ev an event eu names, captured at 08:59:59 UTC on 10 Dec and received at 09:00:01, is
# caught (CodeRabbit #321)
def read_of(body):
    """A CTE's read of the events: the lines of `body` (its code) from `FROM events` on, blank ones left out, trailing
    spaces cut; None unless it reads the events once."""
    lines = [line.rstrip() for line in body.split("\n") if line.strip()]
    starts = [i for i, line in enumerate(lines) if line.strip() == "FROM events"]
    return lines[starts[0]:] if len(starts) == 1 else None


EU_READ = ["    FROM events", WINDOW_READ + "$session_id IN (SELECT sid FROM s)",
           "      AND substring(toString(uuid), 15, 1) = '7' AND NOT startsWith(event, 'gen3_')",
           "      AND reinterpretAsUInt64(reverse(unhex(substring(replaceAll(toString(uuid), '-', ''), 1, 12)))) < "
           f"{END_MS}", "    GROUP BY uuid),"]
# ... ev's ordering going on past the session id with the parity sample's own fields, in its order
# (test_browser_clock_parity.py holds the two the same) (CodeRabbit #321)
EV_READ = ["    FROM events", WINDOW_READ + "uuid IN (SELECT u FROM eu)", "      AND NOT startsWith(event, 'gen3_')",
           "    ORDER BY us, timestamp, e, sid,",
           "             coalesce(toString(properties.field), ''), coalesce(toString(properties.$event_type), ''),",
           "             coalesce(toString(properties.empty_press), ''), coalesce(toString(properties.fields), ''),",
           "             coalesce(toString(properties.trigger), ''), if(properties.trigger IS NOT NULL, 1, 0),",
           "             if(position(elements_chain, 'form.qf') > 0, 1, 0), "
           "if(position(elements_chain, 'bbc-widget') > 0, 1, 0),",
           "             coalesce(toString(properties.$host), ''), coalesce(toString(properties.$device_type), ''),",
           "             coalesce(toString(properties.$os), ''), coalesce(toString(properties.$browser), ''),",
           "             coalesce(toString(properties.$viewport_width), ''),",
           "             coalesce(toString(properties.$geoip_country_code), ''), "
           "coalesce(toString(properties.$timezone), ''),",
           "             coalesce(toString(properties.$current_url), ''), toString(person_id)", "    LIMIT 1 BY us),"]


CUT_TEXT = "reinterpretAsUInt64(reverse(unhex(substring(replaceAll(toString(uuid), '-', ''), 1, 12)))) < "


def laid_out(sql):
    """`sql` with its cutoff by uuid time, where the shared matcher finds it (cutoff_match), written as EU_READ writes
    it: the same predicate laid out otherwise, a second space before its "<" say, is the same read (CodeRabbit #321)."""
    m = cutoff_match(sql)
    return sql if m is None else sql[:m.start()] + CUT_TEXT + m.group(1) + sql[m.end():]


def reads_ok(sql):
    sql = laid_out(sql)
    return read_of(code(cte("eu", sql))) == EU_READ and read_of(code(cte("ev", sql))) == EV_READ


EV_END = "      AND NOT startsWith(event, 'gen3_')\n    ORDER BY us, timestamp, e, sid"
LOOSE = SQL.replace(EV_END, EV_END.replace("\n", "\n      AND toUnixTimestamp(timestamp) < 1796893200\n", 1))
# ... the cutoff laid out otherwise is the same read (CodeRabbit #321, round 42: on cc5db3f a second space before its
# "<" failed it), while a bound added to eu beside it, on its line, is caught as one added to ev is
# (the "<" and the white space around it replaced together, found by the match's own offsets: an export with a line
# break after its "<" kept the "<" before the break, and the control read "<\n  <", no query (CodeRabbit #321, round
# 52))
CUT_AT = cutoff_match(SQL)


def spaced_cutoff(sql, at):
    """`sql` with the "<" of its cutoff (`at`, cutoff_match) and the white space around it laid out otherwise."""
    head = sql[:at.start(1)]
    return head[:head.rindex("<")].rstrip() + "  <\n          " + sql[at.start(1):]


SPACED = spaced_cutoff(SQL, CUT_AT) if CUT_AT else SQL
BROKEN = SQL[:CUT_AT.start(1)] + "\n" + SQL[CUT_AT.start(1):] if CUT_AT else SQL   # a line break after its "<"
BESIDE = SQL[:CUT_AT.end()] + " AND toUnixTimestamp(timestamp) < 1796893200" + SQL[CUT_AT.end():] if CUT_AT else SQL
horizon_ok = (horizon_ok and SQL.count(EV_END) == 1 and reads_ok(SQL) and not reads_ok(LOOSE)
              and SPACED != SQL and export_cutoff_ms(SPACED) == END_MS and reads_ok(SPACED) and not reads_ok(BESIDE)
              # ... and so from an export that breaks the line after its "<": one "<", the same read
              and BROKEN != SQL and spaced_cutoff(BROKEN, cutoff_match(BROKEN)).count("<\n") == 1
              and export_cutoff_ms(spaced_cutoff(BROKEN, cutoff_match(BROKEN))) == END_MS
              and reads_ok(spaced_cutoff(BROKEN, cutoff_match(BROKEN))))
# The parity sample picks its visits as the export does, by an event with a UUIDv7 id that is not gen3_*, in the CTE
# that selects them alone (v), from the sample's one read of the events (c): the two files written from c keep every
# event, a UUIDv4 one too, and say whether an event has a trigger, an empty one too (trp) (CodeRabbit #321)
SAMPLE = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "sql", "parity_sample.sql"),
              encoding="utf-8").read()
# ... the visit as the export's v makes one: a kept row of the session (c), of any date the reads hold, on a
# businessclass host, a UUIDv7 event that is not gen3_*, captured before the export's cutoff (its eu); a kept row of
# 4-7 Dec alone left out a session whose qualifying row there was a copy kept in another session (CodeRabbit #321)
# ... the pick read with any white space around the cutoff's figure, as the replay reads the cutoff: a sample written
# "< <ms> )" failed here though its cutoff had not changed (CodeRabbit #321, round 50)
_PICK_HEAD = ("    HAVING countIf(host LIKE '%businessclass%' AND uv = '7' AND NOT startsWith(ev, 'gen3_')\n"
              "                   AND reinterpretAsUInt64(reverse(unhex(substring(replaceAll(us, '-', ''), 1, 12)))) ")
PICK_RE = re.compile(re.escape(_PICK_HEAD) + rf"<\s*{END_MS}\s*\)" + re.escape("\n           > 0)"))


def picks_in(sample):
    """Where the sample's pick is (PICK_RE): its start, or -1 unless it is there once."""
    found = list(PICK_RE.finditer(sample))
    return found[0].start() if len(found) == 1 else -1


def pick_with(sample, after):
    """`sample` with `after` put right after the cutoff's figure in its pick (PICK_RE), found by the match's offsets:
    a sample that wrote "< <ms> )" was left as it was by a replace() of "< <ms>)", and its control of " + 1" read the
    pick unchanged (CodeRabbit #321, round 52). The sample as it is without one pick."""
    found = list(PICK_RE.finditer(sample))
    if len(found) != 1:
        return sample
    at = found[0].start() + re.search(rf"<\s*{END_MS}", found[0].group()).end()
    return sample[:at] + after + sample[at:]


SPACED_PICK = SAMPLE.replace(f"< {END_MS})", f"< {END_MS} )")   # a sample written with a space before its ")"
EXPORT_PICK = "AND substring(toString(uuid), 15, 1) = '7' AND NOT startsWith(event, 'gen3_')),"
RAW_D = ("       toInt64(reinterpretAsUInt64(reverse(unhex(substring(replaceAll(us, '-', ''), 1, 12))))) - ts AS d\n"
         "FROM c\nWHERE sid IN (SELECT sid FROM v)\nORDER BY k, ts, ev, us;")
sample_ok = (SAMPLE.index("c AS (") < picks_in(SAMPLE) < SAMPLE.index("\nSELECT k, ts, ev")
             and picks_in(pick_with(SAMPLE, " ")) == picks_in(SAMPLE) and pick_with(SAMPLE, " ") != SAMPLE
             and pick_with(SAMPLE, " + 1") != SAMPLE and picks_in(pick_with(SAMPLE, " + 1")) == -1
             # ... a sample written with a space before its ")" too, its "+ 1" read
             and SPACED_PICK != SAMPLE and picks_in(SPACED_PICK) != -1
             and picks_in(pick_with(SPACED_PICK, " + 1")) == -1
             and EXPORT_PICK in SQL[SQL.index("WITH s AS ("):SQL.index("\nev AS (")] and SAMPLE.count("= '7'") == 2
             and "if(properties.trigger IS NOT NULL, 1, 0) AS trp" in SAMPLE
             and "SELECT k, ts, ev, fld, et, ep, fls, tr, trp, fq, wg, uv, host, dev, os, br, vw" in SAMPLE
             # ... and the raw rows numbered in the clock file's order, by which the loader pairs them, ties too
             # (tests/parity_data.py) (CodeRabbit #321)
             and "row_number() OVER (PARTITION BY sid ORDER BY ts, ev, us) AS rn,\n" in SAMPLE
             # ... and each row's offset read with it (d), which the clock file is written from, not from a second read
             # of the events, which a copy of an event arrived between the two could make keep another row
             # (tests/parity_data.py, clock) (CodeRabbit #321)
             and RAW_D in SAMPLE and "groupArray(tuple(ts, ev, us, d))" not in SAMPLE and SAMPLE.count(" AS d\n") == 1)
# Both files of the parity sample, the visits too, come from its one read of each uuid's row (c), by the export's rule:
# the earliest timestamp, then the least event name, then the least session id (full_visits_browser_clock.sql, ev), so
# the two files pair row by row, and two copies of one event in two sessions leave it, and a visit, in one session
# alone (CodeRabbit #321); the timestamp whole (t), as the export compares it, not its milliseconds (ts) (CodeRabbit
# #321)
ORDERS = re.findall(r"ORDER BY (us, [^\n]+)\n\s+LIMIT 1 BY us\)", SAMPLE)
# ... its whole ordering: the export's, the country, timezone, URL and person last (CodeRabbit #321)
C_ORDER = "    ORDER BY us, t, ev, sid, fld, et, ep, fls, tr, trp, fq, wg, host, dev, os, br, vw, cc, tz, cur, pid"
# ... chosen, as the export chooses it, among the uuid's rows of every session: c reads the uuids pu names, by no
# session, and the sampled sessions are kept only in v (CodeRabbit #321)
SAMPLE_C = code(cte("c", SAMPLE))
same_row_ok = (len(ORDERS) == 1 and ORDERS[0].split(", ")[:4] == ["us", "t", "ev", "sid"]
               and "timestamp AS t\n" in SAMPLE_C
               and re.findall(r"ORDER BY (us, timestamp, e, sid),\n", SQL) == ["us, timestamp, e, sid"]
               # ... one read of the rows for both files: the clock file is written from the raw read's d column, no
               # second read of c (CodeRabbit #321)
               and SAMPLE.count("FROM events") == 3 and SAMPLE.count("WHERE sid IN (SELECT sid FROM v)") == 1
               and SAMPLE.count("FROM c\n") == 2
               and "$session_id IN (SELECT sid FROM p)" in code(cte("pu", SAMPLE))
               and WINDOW_READ + "uuid IN (SELECT u FROM pu)\n" in SAMPLE_C and "$session_id IN" not in SAMPLE_C
               and "    WHERE sid IN (SELECT sid FROM p)\n    GROUP BY sid" in code(cte("v", SAMPLE))
               and "t >=" not in code(cte("v", SAMPLE))
               and "    SELECT sid, minIf(t, host LIKE '%businessclass%') AS s0" in code(cte("v", SAMPLE))
               and read_of(code(cte("pu", SAMPLE))) == ["    FROM events", WINDOW_READ + "$session_id IN (SELECT sid FROM p)),"]
               # ... its gen3_* rows left out before one row of each uuid is chosen, as the export leaves them out
               # (ev): a gen3_scored row sharing a uuid with a later quote_field_focus row was kept, and the focus
               # code lost (CodeRabbit #321)
               and read_of(SAMPLE_C) == ["    FROM events", WINDOW_READ + "uuid IN (SELECT u FROM pu)",
                                         "      AND NOT startsWith(event, 'gen3_')",
                                         C_ORDER,
                                         "    LIMIT 1 BY us),"])
print(f"URL functions as HogQL: {url_ok}; entry fields: {entry_ok}; a link with personal data: {personal_ok}; "
      f"values as long as the export's cut: {cut_ok}; the start read over the codes' events: {horizon_ok}; the parity "
      f"sample's visits picked as the export's: {sample_ok}; the same row of each uuid in both its reads: "
      f"{same_row_ok}")
# The parity sample's sessions leave out the test cohort by session: no event of a person in it, in the reads (p), as
# the export starts a visit only at an event of a person outside it (e_open) and the files carry no cohort per event;
# the expected export is taken on those same sessions. A p that keeps a session with a cohort event beside another
# person's businessclass one is refused, as a control (CodeRabbit #321)
NO_COHORT = "       AND countIf(person_id IN COHORT 326714) = 0),"


def sample_p(sample):
    """The code of the parity sample's first CTE, p (WITH p AS), up to pu."""
    return code(sample[sample.index("WITH p AS (\n"):sample.index("\npu AS (")]) if "WITH p AS (\n" in sample else ""


# ... and the sessions are those the export's s picks, by a raw row of 4-7 Dec on a businessclass host, by a person
# outside the cohort, a UUIDv7 event that is not gen3_* (CodeRabbit #321)
EXPORT_S_ROW = ("AND properties.$host LIKE '%businessclass%' AND person_id NOT IN COHORT 326714\n"
                "                   AND substring(toString(uuid), 15, 1) = '7' AND NOT startsWith(event, 'gen3_')) > 0")


# ... read whole, from FROM events through HAVING, every line as written: a filter added to the rows before GROUP BY,
# "AND person_id NOT IN COHORT 326714" say, took a session's cohort rows out before countIf counted them, and the
# session was kept on its other rows, where the sample must leave the whole session out; the pieces checked one by one
# let it pass (CodeRabbit #321)
P_READ = (["    FROM events", WINDOW_READ + "notEmpty($session_id)",
           "      AND substring(lower(hex(cityHash64(concat('{SALT}', toString($session_id))))), 1, 2) = '01'",
           "    GROUP BY sid",
           "    HAVING countIf(timestamp >= toDateTime('2026-12-04 00:00:00', 'UTC') AND timestamp < "
           "toDateTime('2026-12-08 00:00:00', 'UTC')"]
          + ("                   " + EXPORT_S_ROW).split("\n") + [NO_COHORT])


def cohort_out(sample):
    return read_of(sample_p(sample)) == P_READ and "--   AND $session_id IN (SELECT sid FROM p),\n" in sample


COHORT_ROWS_OUT = SAMPLE.replace("    GROUP BY sid\n    HAVING countIf(",
                                 "      AND person_id NOT IN COHORT 326714\n    GROUP BY sid\n    HAVING countIf(", 1)
cohort_ok = (cohort_out(SAMPLE) and not cohort_out(SAMPLE.replace(NO_COHORT, "       ),"))
             and not cohort_out(SAMPLE.replace("\n                   AND substring(toString(uuid), 15, 1) = '7' AND NOT "
                                               "startsWith(event, 'gen3_')) > 0", ") > 0"))
             and COHORT_ROWS_OUT != SAMPLE and not cohort_out(COHORT_ROWS_OUT))
# The live monitor reads each event's row as the export does: eu names the scored visits' uuids, ev keeps one row of
# each by the export's rule, among the uuid's rows of every session, and the start (v) reads ev alone, a businessclass
# row of a person outside the test cohort, so a second row of an event, a copy on a businessclass host too, neither
# starts a visit nor counts in it. The query cannot run here (no ClickHouse): its text is held to the export's rule,
# and a monitor that keeps any row of a uuid, or starts the visit from the events table, is refused, as controls
# (CodeRabbit #321)
MONITOR = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "sql",
                            "live_parity_monitor.sql"), encoding="utf-8").read()


def monitor_s(sql):
    """The code of the monitor's first CTE, s (WITH s AS), up to eu."""
    return code(sql[sql.index("WITH s AS (\n"):sql.index("\neu AS (")]) if "WITH s AS (\n" in sql else ""


# ... and its scores (s) are one row of each score's uuid: a second row of a score counted it twice, in scored and in
# identical (CodeRabbit #321)
def ordering(body):
    """The lines of a CTE's ORDER BY to its LIMIT 1 BY us (its code, blank lines left out); [] with none."""
    lines = [line.rstrip() for line in body.split("\n") if line.strip()]
    at = [i for i, line in enumerate(lines) if line.strip().startswith("ORDER BY us, ")]
    return lines[at[0]:] if len(at) == 1 else []


def tok_of(sql):
    """The code rule (`... AS tok`) of the CTE ev of `sql`, its spaces read as one; "" with none."""
    m = re.search(r"multiIf\(event = 'quote_field_focus'.*?\) AS tok,", code(cte("ev", sql)), re.S)
    return " ".join(m.group().split()) if m else ""


# ... a score's rows ordered over its own fields after its time and session, so the same copy is kept on every run,
# the start its read found among them (CodeRabbit #321)
SCORE_ORDER = "su, timestamp, sid, t, seq_live, at, s0_live, model"


# ... and each of its reads of the events whole, from `FROM events` on, as EU_READ and EV_READ hold the export's: a
# bound or filter of the monitor's own, `AND timestamp < toDateTime('{DAY} 00:01:00', 'UTC')` before the uuid selector
# say, dropped a row the export keeps before the rows of a uuid were narrowed to one, and every other check passed it,
# the bound in UTC too (CodeRabbit #321)
MONITOR_WINDOW = ("    WHERE timestamp >= toDateTime('{DAY} 00:00:00', 'UTC') - INTERVAL 1 DAY AND timestamp < "
                  "toDateTime('{DAY} 00:00:00', 'UTC') + INTERVAL 2 DAY")
# ... the scores (s) read from the day before to the day after, one row of each kept, and that row's day the one
# counted: two rows of a score either side of midnight counted it on both days (CodeRabbit #321, round 46)
SCORE_DAY = ("    WHERE timestamp >= toDateTime('{DAY} 00:00:00', 'UTC') AND timestamp < toDateTime('{DAY} 00:00:00', "
             "'UTC') + INTERVAL 1 DAY),")
MONITOR_READS = {
    "s": ["        FROM events", "        WHERE event = 'gen3_scored' AND " + MONITOR_WINDOW.strip()[6:],
          "          AND person_id NOT IN COHORT 326714 AND notEmpty($session_id)", f"        ORDER BY {SCORE_ORDER}",
          "        LIMIT 1 BY su)", SCORE_DAY],
    "eu": ["    FROM events", MONITOR_WINDOW, "      AND $session_id IN (SELECT sid FROM s)"] + EU_READ[2:3]
    + ["    GROUP BY uuid),"],
    "ev": ["    FROM events", MONITOR_WINDOW, "      AND uuid IN (SELECT u FROM eu) AND NOT startsWith(event, 'gen3_')"]
    + EV_READ[3:]}


def monitor_reads(sql):
    """Whether the monitor `sql` reads the events in s, eu and ev with these lines alone, from `FROM events` on."""
    return (read_of(monitor_s(sql)) == MONITOR_READS["s"] and read_of(code(cte("eu", sql))) == MONITOR_READS["eu"]
            and read_of(code(cte("ev", sql))) == MONITOR_READS["ev"])


# ... the export's whole ordering, not its first four keys: two quote_field_focus copies alike up to the session id, of
# the email field and of the phone, gave the export Fe and the monitor either (CodeRabbit #321), and the export's code
# rule, word for word (CodeRabbit #321)
def monitor_canonical(sql):
    eu, ev, v, s = code(cte("eu", sql)), code(cte("ev", sql)), code(cte("v", sql)), monitor_s(sql)
    return (monitor_reads(sql) and ordering(ev) == EV_READ[3:] and tok_of(sql) == tok_of(SQL) != ""
            and "toString(uuid) AS su" in s and "event = 'gen3_scored'" in s
            and re.findall(r"ORDER BY (su, [^\n]+)\n\s+LIMIT 1 BY su\)", s) == [SCORE_ORDER]
            and "LIMIT 1 BY uuid" not in sql and "$session_id IN (SELECT sid FROM s)" in eu and EXPORT_ROW in eu
            and "      AND uuid IN (SELECT u FROM eu) AND NOT startsWith(event, 'gen3_')\n" in ev
            and "$session_id IN" not in ev and "person_id NOT IN COHORT 326714 AS e_open" in ev
            and re.findall(r"\bFROM\s+(\w+)", v) == ["ev", "s"]
            # the visit's start, its earliest kept row on a businessclass host, as the export's v reads it
            # (CodeRabbit #321)
            and "    SELECT sid, min(us) AS u0\n" in v and "min(us) AS u0" in code(cte("v"))
            and "    WHERE sid IN (SELECT sid FROM s) AND e_host LIKE '%businessclass%' AND e_open\n    GROUP BY sid" in v
            and "    FROM v JOIN ev ON ev.sid = v.sid)" in code(cte("j", sql)))


SHORT_ORDER = re.sub(r"    ORDER BY us, timestamp, e, sid,\n.*?    LIMIT 1 BY us\)",
                     "    ORDER BY us, timestamp, e, sid\n    LIMIT 1 BY us)", MONITOR, flags=re.S)
# the export's code of a proactive_shown: none for one without a trigger, as gen3_features.py and the tracker give
# (CodeRabbit #321)
# ... and P alone for a trigger that does not begin with a letter or digit of ASCII, as the two encoders give it
# (CodeRabbit #321, round 46): the rule as the export holds it, its spaces read as one (tok_of). Controls: the monitor
# that reads a missing trigger as "P", or keeps the first character whatever it is, is not the export's
P_TOKEN = ("event = 'proactive_shown', if(properties.trigger IS NULL, '', concat('P', "
           "if(match(toString(properties.trigger), '^[A-Za-z0-9]'), "
           "substring(toString(properties.trigger), 1, 1), ''))),")
NULL_P = ("if(properties.trigger IS NULL, '', concat('P',", "if(properties.trigger IS NULL, 'P', concat('P',")
ANY_FIRST = ("if(match(toString(properties.trigger), '^[A-Za-z0-9]'),", "if(1,")
monitor_ok = (monitor_canonical(MONITOR) and SHORT_ORDER != MONITOR and not monitor_canonical(SHORT_ORDER)
              and P_TOKEN in tok_of(SQL) and P_TOKEN in tok_of(MONITOR)
              and all(MONITOR.count(at) == 1 and not monitor_canonical(MONITOR.replace(at, to))
                      for at, to in (NULL_P, ANY_FIRST))
              and not monitor_canonical(re.sub(r"    ORDER BY us, timestamp, e, sid,\n.*?    LIMIT 1 BY us\)",
                                               "    LIMIT 1 BY us)", MONITOR, flags=re.S))
              and not monitor_canonical(MONITOR.replace("    FROM ev\n    WHERE sid IN (SELECT sid FROM s)",
                                                        "    FROM events\n    WHERE sid IN (SELECT sid FROM s)"))
              and not monitor_canonical(MONITOR.replace(f"        ORDER BY {SCORE_ORDER}\n        LIMIT 1 BY su)\n",
                                                        ")\n"))
              # ... and the scores' day applied before one row of each is kept, or not at all (CodeRabbit #321, round
              # 46)
              and MONITOR.count(SCORE_DAY) == 1 and not monitor_canonical(MONITOR.replace("\n" + SCORE_DAY, "),"))
              and not monitor_canonical(MONITOR.replace(
                  "'gen3_scored' AND timestamp >= toDateTime('{DAY} 00:00:00', 'UTC') - INTERVAL 1 DAY AND timestamp < "
                  "toDateTime('{DAY} 00:00:00', 'UTC') + INTERVAL 2 DAY",
                  "'gen3_scored' AND " + SCORE_DAY.strip()[6:-2]))
              # ... and the order of a score's rows cut to its time and session, and the start read as the latest row
              # (CodeRabbit #321)
              and not monitor_canonical(MONITOR.replace(f"    ORDER BY {SCORE_ORDER}\n",
                                                        "    ORDER BY su, timestamp, sid\n"))
              and not monitor_canonical(MONITOR.replace("SELECT sid, min(us) AS u0", "SELECT sid, max(us) AS u0")))
# ... and a filter of the monitor's own in any of its reads, a line of its own or a term of a line there, in UTC as the
# bounds are, is refused; on 6db7112 each passed (CodeRabbit #321). Control: the monitor as it is (above)
OWN_BOUND = "AND timestamp < toDateTime('{DAY} 00:01:00', 'UTC')"
monitor_ok = (monitor_ok and EU_READ[2] == "      " + EXPORT_ROW
              and all(MONITOR.count(at) == 1 and not monitor_canonical(MONITOR.replace(at, new)) for at, new in (
                  ("      AND uuid IN (SELECT u FROM eu)", f"      {OWN_BOUND}\n      AND uuid IN (SELECT u FROM eu)"),
                  ("AND uuid IN (SELECT u FROM eu) AND NOT", f"AND uuid IN (SELECT u FROM eu) {OWN_BOUND} AND NOT"),
                  ("      AND $session_id IN (SELECT sid FROM s)\n",
                   f"      AND $session_id IN (SELECT sid FROM s) {OWN_BOUND}\n"),
                  ("    GROUP BY uuid),", f"      {OWN_BOUND}\n    GROUP BY uuid),"),
                  ("AND notEmpty($session_id)", "AND notEmpty($session_id) AND properties.t = 15"))))


# Every bound on `timestamp` in the export, the parity sample and the live monitor is an instant in UTC,
# toDateTime('...', 'UTC'): HogQL reads a bare date in the project's timezone, so a window written so would move with
# it, apart from the cutoff by uuid time, which is UTC. Controls: a bound written bare, or without its timezone, is
# caught (CodeRabbit #321). Each bound is held to its own call, the one right after its comparison: the bounds and the
# zones were read apart, so a bound toDateTime(concat('{DAY}', ' 00:00:00')), in the project's timezone, began as a
# bound should and held no zone the search read, and the other bounds' 'UTC' passed it (CodeRabbit #321)
UTC_BOUND = re.compile(r"toDateTime\(\s*'[^']*'\s*,\s*'UTC'\s*\)")


def utc_bounds(sql):
    body = code(sql)
    bounds = list(re.finditer(r"\btimestamp\s*(?:>=|<=|<|>)\s*", body))
    zones = re.findall(r"toDateTime\('[^']*'(?:,\s*'([^']*)')?\)", body)
    return (bool(bounds) and all(UTC_BOUND.match(body, b.end()) for b in bounds)
            and all(z == "UTC" for z in zones))


utc_ok = (all(utc_bounds(x) for x in (SQL, SAMPLE, MONITOR))
          and not utc_bounds(SQL.replace("toDateTime('2026-11-13 00:00:00', 'UTC')", "'2026-11-13'"))
          and not utc_bounds(SAMPLE.replace("toDateTime('2026-12-04 00:00:00', 'UTC')",
                                            "toDateTime('2026-12-04 00:00:00')"))
          and not utc_bounds(MONITOR.replace("toDateTime('{DAY} 00:00:00', 'UTC')", "toDate('{DAY}')", 1))
          # ... and a bound built in the project's timezone, beside bounds in UTC, in each query (CodeRabbit #321)
          and MONITOR.count("toDateTime('{DAY} 00:00:00', 'UTC')") > 1
          and not utc_bounds(MONITOR.replace("toDateTime('{DAY} 00:00:00', 'UTC')",
                                             "toDateTime(concat('{DAY}', ' 00:00:00'))", 1))
          and not utc_bounds(SQL.replace("toDateTime('2026-11-13 00:00:00', 'UTC')",
                                         "toDateTime(concat('2026-11-13', ' 00:00:00'))", 1))
          and not utc_bounds(SAMPLE.replace("toDateTime('2026-12-04 00:00:00', 'UTC')",
                                            "toDateTime(concat('2026-12-04', ' 00:00:00'))", 1))
          # ... and a zone written with spaces inside the call is the same bound (CodeRabbit #321)
          and utc_bounds(MONITOR.replace("toDateTime('{DAY} 00:00:00', 'UTC')",
                                         "toDateTime( '{DAY} 00:00:00' , 'UTC' )", 1)))
print(f"the parity sample's sessions without the test cohort, by session, the expected export on the same: "
      f"{cohort_ok}; the live monitor's rows chosen as the export's, before its start and codes, and one row of each "
      f"score: {monitor_ok}; every bound on timestamp an instant in UTC: {utc_ok}")

# The lists the models carry never hold such a value, however frequent: build_vocab.py leaves "(202) 555-0123" out of
# the campaigns and paths and lists the ordinary ones (CodeRabbit #321). And tests/make_fixtures.py, given an export
# whose sampled visits all have their contact at 0 s, writes no feature case and says so; the same visits without a
# contact give one case at each of the five moments (CodeRabbit #321).
GEN3 = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WINDOW = int(datetime(2026, 11, 25, 1, tzinfo=timezone.utc).timestamp())
COLS = ["visit_key", "visitor_key", "start_unix", "bot_rule", "sequence_from_start", "t_first_contact_s", "utm_source",
        "utm_campaign", "landing_path", "site", "device", "os", "browser", "viewport_width", "country", "channel_type",
        "has_gclid", "has_msclkid"]


def made_up_export(path, rows, cols=COLS):
    with gzip.open(path, "wt", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def visit_row(i, campaign, landing, contact):
    return {"visit_key": f"v{i:04d}", "visitor_key": f"p{i:04d}", "start_unix": WINDOW + 60 * i, "bot_rule": "",
            "sequence_from_start": f"V:0 x{i % 45:02d}:1", "t_first_contact_s": contact, "utm_source": "google",
            "utm_campaign": campaign, "landing_path": landing, "site": "main", "device": "Desktop", "os": "Windows",
            "browser": "Chrome", "viewport_width": "", "country": "US", "channel_type": "Paid Search",
            "has_gclid": "0", "has_msclkid": "0"}


with tempfile.TemporaryDirectory() as tmp:
    rows = ([visit_row(i, f"c{i:02d}", f"/p{i:02d}", "") for i in range(60)]
            + [visit_row(60 + i, "%28202%29%20555-0123", "/lp/%28202%29%20555-0123", "") for i in range(12)]
            # as long as the export's cut, and a character shorter: the first never listed, the second listed
            + [visit_row(72 + i, "y" * 80, "/" + "p" * 119, "") for i in range(12)]
            + [visit_row(84 + i, "z" * 79, "/" + "q" * 118, "") for i in range(12)]
            # a visit bot_rules.py flagged (no bot_rule column, or none flagged, is refused: below)
            + [dict(visit_row(96, "c00", "/p00", ""), bot_rule="no_client")]
            # the most frequent campaign and path of all, every visit of them two days after the others: in the lists
            # counted on the whole export, and in none counted --until a day before them (CodeRabbit #321); so is a
            # code no earlier visit has, the most frequent after V (CodeRabbit #321)
            + [dict(visit_row(97 + i, "late-sale", "/late", ""), start_unix=WINDOW + 2 * 86400 + 60 * i,
                    sequence_from_start="V:0 xlate:1") for i in range(30)])
    made_up_export(os.path.join(tmp, "export.csv.gz"), rows)
    built = subprocess.run([sys.executable, "-I", os.path.join(GEN3, "build_vocab.py"), os.path.join(tmp, "export.csv.gz"),
                            os.path.join(tmp, "vocab.json")], capture_output=True, text=True)
    lists = json.load(open(os.path.join(tmp, "vocab.json"))) if built.returncode == 0 else {}
    vocab_ok = (built.returncode == 0 and "late-sale" in lists["campaign_top"] and "/late" in lists["landing_top"]
                and lists["dyn_codes"][:2] == ["V", "xlate"]
                and "%28202%29%20555-0123" not in lists["campaign_top"]
                and "/lp/%28202%29%20555-0123" not in lists["landing_top"] and "c00" in lists["campaign_top"]
                and "/p00" in lists["landing_top"] and "y" * 80 not in lists["campaign_top"]
                and "/" + "p" * 119 not in lists["landing_top"] and "z" * 79 in lists["campaign_top"]
                and "/" + "q" * 118 in lists["landing_top"])
    # ... and the window's start it reports is the one it filters by: a copy whose WINDOW_START moved five days earlier
    # reports that day, where a literal of its own reported 25 Nov whatever the filter read (CodeRabbit #321, round
    # 48). Control: as it is, 25 Nov
    window_at = "datetime(2026, 11, 25, 1, 0, tzinfo=timezone.utc)"
    MOVED_RUN = ("import sys\n"
                 "gen3, script, at = sys.argv[1:4]\n"
                 "sys.path.insert(0, gen3)\n"
                 "moved = 'datetime(2026, 11, 20, 1, 0, tzinfo=timezone.utc)'\n"
                 "src = open(script, encoding='utf-8').read().replace(at, moved)\n"
                 "sys.argv = [script] + sys.argv[4:]\n"
                 "exec(compile(src, script, 'exec'), {'__name__': '__main__', '__file__': script})\n")
    moved = subprocess.run([sys.executable, "-I", "-c", MOVED_RUN, GEN3, os.path.join(GEN3, "build_vocab.py"),
                            window_at, os.path.join(tmp, "export.csv.gz"), os.path.join(tmp, "moved.json")],
                           capture_output=True, text=True)
    with open(os.path.join(GEN3, "build_vocab.py"), encoding="utf-8") as fh:
        one_window = fh.read().count(window_at) == 1
    moved_lists = json.load(open(os.path.join(tmp, "moved.json"))) if moved.returncode == 0 else {}
    vocab_ok = (vocab_ok and one_window and lists.get("window_start_utc") == "2026-11-25T01:00:00Z"
                and moved_lists.get("window_start_utc") == "2026-11-20T01:00:00Z")

    # ... and its checks hold under python -O, which drops an assert: an export a visit short of the count given, or
    # with too few values for a list, stops the run before a file is made, the vocabulary there kept; on 6db7112 -O
    # let either replace it (CodeRabbit #321). Control: the count given right writes it under -O too
    def optimized(path, *count):
        """build_vocab.py under python -O, into a vocabulary there before: (exit status, that file now, stderr)."""
        out = os.path.join(tmp, "optimized.json")
        with open(out, "w", encoding="utf-8") as fh:
            fh.write("{}")
        r = subprocess.run([sys.executable, "-I", "-O", os.path.join(GEN3, "build_vocab.py"), path, out, *count],
                           capture_output=True, text=True)
        return r.returncode, open(out, encoding="utf-8").read(), r.stderr

    made_up_export(os.path.join(tmp, "few.csv.gz"), rows[:5] + [rows[96]])   # the flagged visit: a bot filter
    vocab_ok = vocab_ok and rows[96]["bot_rule"] == "no_client"
    one_short = optimized(os.path.join(tmp, "export.csv.gz"), str(len(rows) + 1))
    few = optimized(os.path.join(tmp, "few.csv.gz"))
    right = optimized(os.path.join(tmp, "export.csv.gz"), str(len(rows)))
    vocab_ok = (vocab_ok and one_short[:2] == (1, "{}")
                and one_short[2].endswith(f"{len(rows)} visits, not the {len(rows) + 1} expected; nothing was "
                                          "written\n")
                and few[:2] == (1, "{}") and "too few values to list (" in few[2] and "nothing was written" in few[2]
                and right[0] == 0 and json.loads(right[1])["dyn_codes"] == lists.get("dyn_codes"))

    # ... and a vocabulary there keeps a narrower mode than the umask gives when it is replaced: one its owner's alone
    # came back 0644 under a umask of 022, its campaigns open to other users (CodeRabbit #321, round 41). Controls: a
    # wider one takes the umask's narrower mode, and a new one the umask's, as open() gives it
    def replaced_mode(before, umask):
        """(exit status, mode) of the vocabulary build_vocab.py writes under `umask` over a file of mode `before`
        (None: no file there)."""
        out = os.path.join(tmp, "moded.json")
        if os.path.exists(out):
            os.unlink(out)
        if before is not None:
            with open(out, "w", encoding="utf-8") as fh:
                fh.write("{}")
            os.chmod(out, before)
        r = subprocess.run([sys.executable, "-I", os.path.join(GEN3, "build_vocab.py"),
                            os.path.join(tmp, "export.csv.gz"), out], capture_output=True, text=True, umask=umask)
        return r.returncode, stat.S_IMODE(os.stat(out).st_mode)

    if os.name == "posix":
        vocab_ok = (vocab_ok and replaced_mode(0o600, 0o022) == (0, 0o600) and replaced_mode(0o640, 0o002) == (0, 0o640)
                    and replaced_mode(0o644, 0o077) == (0, 0o600) and replaced_mode(None, 0o022) == (0, 0o644))

    # ... nor a wider access list (Linux): a vocabulary replaced keeps its own list, or none, whatever entries the
    # folder's default list passes on to the file written beside it; a named user the folder passed on read a 0640
    # file through its mask (CodeRabbit #321, round 42). Controls: a list the file has is kept, and a new file takes the
    # folder's, as any file made there does
    def vocab_list(entries):
        """A POSIX access list as Linux keeps it (acl(5)): version 2, then each entry's tag, permissions and id."""
        return struct.pack("<I", 2) + b"".join(struct.pack("<HHI", tag, perm, who) for tag, perm, who in entries)

    OTHER_USER = 4242   # a named user's id, no account needed
    FOLDER_LIST = vocab_list([(0x01, 6, 0xFFFFFFFF), (0x02, 4, OTHER_USER), (0x04, 4, 0xFFFFFFFF),
                              (0x10, 4, 0xFFFFFFFF), (0x20, 0, 0xFFFFFFFF)])

    # build_vocab.py run with os.setxattr and os.chmod saying how much of the new file was written when each set its
    # access: none, so a named reader of a list copied from the file there could read nothing through the list's mask
    # before chmod() narrowed it (CodeRabbit #321, round 48: the list and mode were set once the vocabulary was written)
    ACCESS_RUN = ("import os, runpy, sys\n"
                  "script = sys.argv[1]\n"
                  "def sized(name, real):\n"
                  "    def call(p, *a, **k):\n"
                  "        if isinstance(p, str) and p.endswith('.tmp'):\n"
                  "            sys.stderr.write(f'{name} with {os.path.getsize(p)} bytes\\n')\n"
                  "        return real(p, *a, **k)\n"
                  "    return call\n"
                  "os.setxattr, os.chmod = sized('listed', os.setxattr), sized('moded', os.chmod)\n"
                  "sys.argv = [script] + sys.argv[2:]\n"
                  "runpy.run_path(script, run_name='__main__')\n")

    # ... and the same run with the folder's default list taken away right after the private folder took it: the
    # private folder and the file made in it keep the entries it passed on, and a new file made in the folder since has
    # none (CodeRabbit #321, round 52)
    GONE_RUN = ("import os, runpy, sys, tempfile\n"
                "script = sys.argv[1]\n"
                "real_mkdtemp = tempfile.mkdtemp\n"
                "def mkdtemp(*a, **k):\n"
                "    made = real_mkdtemp(*a, **k)\n"
                "    os.removexattr(os.path.dirname(made), 'system.posix_acl_default')\n"
                "    return made\n"
                "tempfile.mkdtemp = mkdtemp\n"
                "sys.argv = [script] + sys.argv[2:]\n"
                "runpy.run_path(script, run_name='__main__')\n")

    def replaced_list(file_list, there=True, folder_list=FOLDER_LIST, run=ACCESS_RUN):
        """(exit status, the access list of the vocabulary build_vocab.py writes, as read back, or None for none, the
        list the file there had, its mode, the folder's files, and each setting of the new file's list or mode with the
        bytes it held then) in a folder whose default list (`folder_list`) names OTHER_USER; `file_list` the list of the
        file there (None for none, `there` false for no file there); `run` the code build_vocab.py is run by."""
        folder = tempfile.mkdtemp(dir=tmp)
        os.setxattr(folder, "system.posix_acl_default", folder_list)
        out, before = os.path.join(folder, "listed.json"), None
        if there:
            with open(out, "w", encoding="utf-8") as fh:
                fh.write("{}")
            os.chmod(out, 0o640)
            if file_list is not None:
                os.setxattr(out, "system.posix_acl_access", file_list)
                before = os.getxattr(out, "system.posix_acl_access")
            else:   # made here, it took the folder's list: the file there has none
                os.removexattr(out, "system.posix_acl_access")
        r = subprocess.run([sys.executable, "-I", "-c", run, os.path.join(GEN3, "build_vocab.py"),
                            os.path.join(tmp, "export.csv.gz"), out], capture_output=True, text=True, umask=0o022)
        try:
            after = os.getxattr(out, "system.posix_acl_access")
        except OSError as e:
            after = None if e.errno == errno.ENODATA else e.errno
        return (r.returncode, after, before, stat.S_IMODE(os.stat(out).st_mode), sorted(os.listdir(folder)),
                re.findall(r"(listed|moded) with (\d+) bytes", r.stderr))

    lists_here = hasattr(os, "setxattr")
    if lists_here:
        probe_folder = tempfile.mkdtemp(dir=tmp)
        try:
            os.setxattr(probe_folder, "system.posix_acl_default", FOLDER_LIST)
        except OSError:   # noqa: silent — a file system that keeps no lists: the case cannot be made here
            lists_here = False
    if lists_here:
        unlisted = replaced_list(None)
        own = replaced_list(vocab_list([(0x01, 6, 0xFFFFFFFF), (0x02, 6, OTHER_USER + 1), (0x04, 4, 0xFFFFFFFF),
                                        (0x10, 4, 0xFFFFFFFF), (0x20, 0, 0xFFFFFFFF)]))
        fresh = replaced_list(None, there=False)
        # ... and a new vocabulary takes the list and mode a file open() makes there gets, the umask aside: a folder
        # whose list's mask keeps the named user out keeps them out of it, and its others' entry, none, gives others
        # nothing; on d184f62 chmod() to the umask's 0644 set the mask to r, letting the named user in, and others
        # read it (CodeRabbit #321, round 45). Nothing else is left in the folder
        blocked = replaced_list(None, there=False, folder_list=vocab_list([
            (0x01, 6, 0xFFFFFFFF), (0x02, 4, OTHER_USER), (0x04, 4, 0xFFFFFFFF), (0x10, 0, 0xFFFFFFFF),
            (0x20, 0, 0xFFFFFFFF)]))
        gone = replaced_list(None, there=False, run=GONE_RUN)
        vocab_ok = (vocab_ok and unlisted[0] == 0 and unlisted[1] is None and unlisted[3] == 0o640
                    and own[0] == 0 and own[2] is not None and own[1] == own[2]
                    and fresh[0] == 0 and isinstance(fresh[1], bytes)
                    and struct.pack("<HHI", 0x02, 4, OTHER_USER) in fresh[1]
                    and struct.pack("<HHI", 0x10, 4, 0xFFFFFFFF) in fresh[1] and fresh[3] == 0o640
                    and fresh[4] == ["listed.json"]
                    and blocked[0] == 0 and isinstance(blocked[1], bytes)
                    and struct.pack("<HHI", 0x10, 0, 0xFFFFFFFF) in blocked[1] and blocked[3] == 0o600
                    and blocked[4] == ["listed.json"]
                    # ... the folder's list gone: none, the named user out, and the mode a new file there gets
                    and gone[0] == 0 and gone[1] is None and gone[3] == 0o644 and gone[4] == ["listed.json"]
                    # ... each list and mode set on the new file while it was empty
                    and unlisted[5] == [("moded", "0")] and own[5] == [("listed", "0"), ("moded", "0")]
                    and fresh[5] == [("listed", "0")] and blocked[5] == [("listed", "0")])

    # ... and the vocabulary written in a folder of its own, its owner's alone (0700), not beside its place: given the
    # access of its place while still empty, a file made beside it was readable half written by every user that access
    # lets in, and so was one whose write failed (CodeRabbit #321, round 50). Control: that folder gone once the
    # vocabulary is in its place, alone there, 0644 under a umask of 022
    PRIVATE_RUN = ("import json, os, runpy, stat, sys, tempfile\n"
                   "script, dst = sys.argv[1], sys.argv[-1]\n"
                   "made, real_mkstemp, real_dump = [], tempfile.mkstemp, json.dump\n"
                   "def mkstemp(*a, **k):\n"
                   "    fd, p = real_mkstemp(*a, **k)\n"
                   "    made.append(p)\n"
                   "    return fd, p\n"
                   "def dump(*a, **k):\n"
                   "    d = os.path.dirname(made[0])\n"
                   "    beside = os.path.samefile(d, os.path.dirname(os.path.abspath(dst)))\n"
                   "    sys.stderr.write(f'written in {stat.S_IMODE(os.stat(d).st_mode):o} beside {beside}\\n')\n"
                   "    return real_dump(*a, **k)\n"
                   "tempfile.mkstemp, json.dump = mkstemp, dump\n"
                   "sys.argv = [script] + sys.argv[2:]\n"
                   "runpy.run_path(script, run_name='__main__')\n")
    private_folder = tempfile.mkdtemp(dir=tmp)
    private_out = os.path.join(private_folder, "private.json")
    private = subprocess.run([sys.executable, "-I", "-c", PRIVATE_RUN, os.path.join(GEN3, "build_vocab.py"),
                              os.path.join(tmp, "export.csv.gz"), private_out], capture_output=True, text=True,
                             umask=0o022)
    # ... the modes on POSIX: Windows reads a mode from a file's attributes, not its access list, 0666 or 0777 for any
    # it can write, and there the folder is its owner's alone by the only Pythons build_vocab.py runs with
    # (run_output._private_mkdir, below); its place and its removal are read everywhere (CodeRabbit #321, round 51)
    written = re.findall(r"written in (\d+) beside (\w+)", private.stderr)
    vocab_ok = (vocab_ok and private.returncode == 0 and [beside for _, beside in written] == ["False"]
                and os.listdir(private_folder) == ["private.json"]
                and (os.name != "posix" or (written == [("700", "False")]
                                            and stat.S_IMODE(os.stat(private_out).st_mode) == 0o644)))
    # ... and so beside a folder whose default access list gives a new entry's owner rw- alone, as a list made for files
    # does: the private folder made there took that list, rw- for its owner, and nothing could be made in it by any user
    # but root, which CI is not (CodeRabbit #321, round 50). Its mode shows it here, root or not (the owner's entry)
    if lists_here:
        listed_folder = tempfile.mkdtemp(dir=tmp)
        os.setxattr(listed_folder, "system.posix_acl_default", FOLDER_LIST)
        listed_run = subprocess.run([sys.executable, "-I", "-c", PRIVATE_RUN, os.path.join(GEN3, "build_vocab.py"),
                                     os.path.join(tmp, "export.csv.gz"), os.path.join(listed_folder, "private.json")],
                                    capture_output=True, text=True, umask=0o022)
        vocab_ok = (vocab_ok and listed_run.returncode == 0
                    and re.findall(r"written in (\d+) beside (\w+)", listed_run.stderr) == [("700", "False")]
                    and os.listdir(listed_folder) == ["private.json"])

    # ... and the vocabulary there looked at once more right before the new one takes its place: its access narrowed
    # while the vocabulary was built (here as the new file's list or mode is set) refuses the run, the file there kept
    # with its content and its narrower access; the first look's mode was set on the new file, which was published over
    # it, a list's mask opened again (CodeRabbit #321, round 49). Controls: the same runs with no change publish
    NARROW_RUN = ("import os, runpy, sys\n"
                  "script, dst, how = sys.argv[1], sys.argv[3], os.environ.get('GEN3_NARROW', '')\n"
                  "real_chmod, real_setxattr = os.chmod, getattr(os, 'setxattr', None)\n"
                  "def narrowed(p):\n"
                  "    if isinstance(p, str) and p.endswith('.tmp') and how == 'mode':\n"
                  "        real_chmod(dst, 0o600)\n"
                  "    if isinstance(p, str) and p.endswith('.tmp') and how == 'list':\n"
                  "        real_setxattr(dst, 'system.posix_acl_access', bytes.fromhex(os.environ['GEN3_LIST']))\n"
                  "def chmod(p, *a, **k):\n"
                  "    narrowed(p)\n"
                  "    return real_chmod(p, *a, **k)\n"
                  "def setxattr(p, *a, **k):\n"
                  "    narrowed(p)\n"
                  "    return real_setxattr(p, *a, **k)\n"
                  "os.chmod = chmod\n"
                  "if real_setxattr is not None:\n"
                  "    os.setxattr = setxattr\n"
                  "sys.argv = [script] + sys.argv[2:]\n"
                  "runpy.run_path(script, run_name='__main__')\n")
    NAMED_READ = vocab_list([(0x01, 6, 0xFFFFFFFF), (0x02, 4, OTHER_USER), (0x04, 4, 0xFFFFFFFF),
                             (0x10, 4, 0xFFFFFFFF), (0x20, 0, 0xFFFFFFFF)])
    NAMED_KEPT_OUT = vocab_list([(0x01, 6, 0xFFFFFFFF), (0x02, 4, OTHER_USER), (0x04, 4, 0xFFFFFFFF),
                                 (0x10, 0, 0xFFFFFFFF), (0x20, 0, 0xFFFFFFFF)])

    def narrowed_during(how, listed=None):
        """(exit status, the file there's content, its mode, its list or None, what its folder holds, stderr) of
        build_vocab.py over a vocabulary 0640 (with `listed`, its list), its access narrowed as the new file's own is
        set (`how`: "mode", "list", or "" for no change), under umask 022."""
        folder = tempfile.mkdtemp(dir=tmp)
        out = os.path.join(folder, "narrowed.json")
        with open(out, "w", encoding="utf-8") as fh:
            fh.write("{}")
        os.chmod(out, 0o640)
        if listed is not None:
            os.setxattr(out, "system.posix_acl_access", listed)
        r = subprocess.run([sys.executable, "-I", "-c", NARROW_RUN, os.path.join(GEN3, "build_vocab.py"),
                            os.path.join(tmp, "export.csv.gz"), out], capture_output=True, text=True, umask=0o022,
                           env=dict(os.environ, GEN3_NARROW=how, GEN3_LIST=NAMED_KEPT_OUT.hex()))
        try:
            after = os.getxattr(out, "system.posix_acl_access") if hasattr(os, "getxattr") else None
        except OSError as e:
            after = None if e.errno in (errno.ENODATA, getattr(errno, "ENOTSUP", -1)) else e.errno
        with open(out, encoding="utf-8") as fh:
            content = fh.read()
        return (r.returncode, content, stat.S_IMODE(os.stat(out).st_mode), after, sorted(os.listdir(folder)),
                r.stderr)

    if os.name == "posix":
        moded = narrowed_during("mode")
        unmoved = narrowed_during("")
        vocab_ok = (vocab_ok and moded[:3] == (1, "{}", 0o600) and moded[4] == ["narrowed.json"]
                    and "changed while the vocabulary was built" in moded[5] and "nothing was published" in moded[5]
                    and unmoved[0] == 0 and unmoved[1] != "{}" and unmoved[2] == 0o640)
    if lists_here:
        relisted = narrowed_during("list", NAMED_READ)
        kept_list = narrowed_during("", NAMED_READ)
        vocab_ok = (vocab_ok and relisted[:2] == (1, "{}")
                    and isinstance(relisted[3], bytes) and struct.pack("<HHI", 0x10, 0, 0xFFFFFFFF) in relisted[3]
                    and relisted[4] == ["narrowed.json"] and "changed while the vocabulary was built" in relisted[5]
                    and kept_list[0] == 0 and kept_list[1] != "{}" and isinstance(kept_list[3], bytes)
                    and struct.pack("<HHI", 0x10, 4, 0xFFFFFFFF) in kept_list[3])

    # ... and on macOS, where the folder's entries can neither be copied nor compared with the old file's, a new file
    # whose list lets others in is refused, whatever the old file's list holds: refused only beside an old file that
    # let no one in, one that let a user in replaced one that let another in (CodeRabbit #321, round 43).
    # build_vocab.py runs as on macOS, os.getxattr taken away, and run_output._allows_others answers for each file,
    # saying how much of the new one was written when it was looked at: nothing, beside an old file or none, so a
    # refused vocabulary was never readable by the user the list lets in (CodeRabbit #321, round 46). And an old file
    # with entries of its own, any entry, a deny entry among them, is refused, nothing written, the old file as it was:
    # the new one, given its mode, let in a user a deny entry kept out (run_output._lists_any answers for it, saying
    # how much of the new file was written then) (CodeRabbit #321, round 47). Controls: a new file whose list lets no
    # one in replaces an old one with no entries, or is written where none was
    MAC_RUN = ("import os, runpy, sys\n"
               "gen3, script, dst, new_allows, old_listed, folder_allows = sys.argv[1:7]\n"
               "sys.path.insert(0, gen3)\n"
               "import run_output\n"
               "looks = []\n"
               "def allows(p):\n"
               "    if os.path.isdir(p):\n"
               "        sys.stderr.write('looked at a folder\\n')\n"
               "        return folder_allows == '1'\n"
               "    if os.path.abspath(p) != os.path.abspath(dst):\n"
               "        sys.stderr.write(f'looked at {os.path.getsize(p)} bytes\\n')\n"
               "    return new_allows == '1'\n"
               "def listed(p):\n"
               "    if os.path.abspath(p) != os.path.abspath(dst):\n"
               "        raise AssertionError('a list looked at that is not the old file')\n"
               "    size = sum(os.path.getsize(os.path.join(r, n)) for r, _, ns in os.walk(os.path.dirname(dst))\n"
               "               for n in ns if n.endswith('.tmp'))\n"
               "    sys.stderr.write(f'listed with {size} bytes\\n')\n"
               "    looks.append(size)\n"
               "    if not os.path.lexists(p):\n"
               "        raise FileNotFoundError(2, 'No such file or directory', p)\n"
               "    return old_listed == '1' or (old_listed == '2' and len(looks) > 1)\n"
               "run_output._allows_others = allows\n"
               "run_output._lists_any = listed\n"
               "if hasattr(os, 'getxattr'):\n"
               "    del os.getxattr\n"
               "sys.argv = [script] + sys.argv[7:]\n"
               "runpy.run_path(script, run_name='__main__')\n")

    def mac_replaced(new_allows, old_listed, there=True, folder_allows=False):
        """(exit status, the old vocabulary left as it was (None: none there), what the folder holds after, stderr) of
        build_vocab.py run as on macOS over a vocabulary there (`there`), the new file's list letting others in or not,
        and the old one holding entries of its own or not (old_listed "2": from the second look on, entries added while
        the vocabulary was written), the private folder's own list letting others in or not (`folder_allows`)."""
        folder = tempfile.mkdtemp(dir=tmp)
        out = os.path.join(folder, "mac.json")
        if there:
            with open(out, "w", encoding="utf-8") as fh:
                fh.write("{}")
        r = subprocess.run([sys.executable, "-I", "-c", MAC_RUN, GEN3, os.path.join(GEN3, "build_vocab.py"), out,
                            "1" if new_allows else "0", {True: "1", False: "0"}.get(old_listed, old_listed),
                            "1" if folder_allows else "0", os.path.join(tmp, "export.csv.gz"), out],
                           capture_output=True, text=True)
        kept = None
        if os.path.exists(out):
            with open(out, encoding="utf-8") as fh:
                kept = fh.read() == "{}"
        return r.returncode, kept, sorted(os.listdir(folder)), r.stderr

    if os.name == "posix":
        mac_runs = {(n, o): mac_replaced(n, o) for n in (True, False) for o in (True, False)}
        mac_new = {n: mac_replaced(n, False, there=False) for n in (True, False)}
        looked = [run[3] for run in list(mac_runs.values()) + list(mac_new.values())]
        vocab_ok = (vocab_ok and all(mac_runs[(True, o)][:3] == (1, True, ["mac.json"])
                                     and "let other users read the vocabulary" in mac_runs[(True, o)][3]
                                     for o in (True, False))
                    and mac_runs[(False, True)][:3] == (1, True, ["mac.json"])
                    and "has access-list entries of its own" in mac_runs[(False, True)][3]
                    and re.findall(r"listed with (\d+) bytes", mac_runs[(False, True)][3]) == ["0"]
                    and mac_runs[(False, False)][:3] == (0, False, ["mac.json"])
                    and mac_new[True][:3] == (1, None, []) and "let other users read" in mac_new[True][3]
                    and mac_new[False][:3] == (0, False, ["mac.json"])
                    and all(re.findall(r"looked at (\d+) bytes", e) == ["0"] for e in looked))
        # ... the private folder the vocabulary is written in looked at too, before the file is made: one whose own
        # list lets others in is refused, nothing written, nothing left (CodeRabbit #321, round 50); and the vocabulary
        # there looked at once more for entries of its own before the rename: a deny entry added while the new one was
        # written refuses the run, the file there kept, where the replacement dropped it (CodeRabbit #321, round 50).
        # Controls: every run above looked at its folder; the same run with no entry added publishes
        open_folder = mac_replaced(False, False, folder_allows=True)
        late_entry = mac_replaced(False, "2")
        late_sizes = [int(n) for n in re.findall(r"listed with (\d+) bytes", late_entry[3])]
        vocab_ok = (vocab_ok and open_folder[:3] == (1, True, ["mac.json"])
                    and "let other users read" in open_folder[3] and "looked at a folder" in open_folder[3]
                    and not re.findall(r"looked at (\d+) bytes", open_folder[3])
                    and all("looked at a folder" in e for e in looked)
                    and late_entry[:3] == (1, True, ["mac.json"])
                    and "has access-list entries of its own" in late_entry[3]
                    and len(late_sizes) == 2 and late_sizes[0] == 0 and late_sizes[1] > 0
                    and len(re.findall(r"listed with \d+ bytes", mac_runs[(False, False)][3])) == 2)

    # ... and a vocabulary path that is a symbolic link is refused, nothing written, the link and the file it names as
    # they were: os.replace() put the new file in the link's place, while the file it names, which readers read, kept
    # the old lists, and the build said it wrote them (CodeRabbit #321, round 47). Control: the file's own path is
    # written. Where no link can be made (Windows without the privilege, where os.symlink is there all the same), only
    # the control runs: the link's os.symlink() raised there and stopped the test (CodeRabbit #321, round 48)
    link_dir = tempfile.mkdtemp(dir=tmp)
    named, link = os.path.join(link_dir, "named.json"), os.path.join(link_dir, "link.json")
    with open(named, "w", encoding="utf-8") as fh:
        fh.write("{}")
    try:
        os.symlink(named, link)
        file_links = True
    except (AttributeError, OSError, NotImplementedError):   # noqa: silent — no link here: the control alone runs
        file_links = False
    if file_links:
        linked = subprocess.run([sys.executable, "-I", os.path.join(GEN3, "build_vocab.py"),
                                 os.path.join(tmp, "export.csv.gz"), link], capture_output=True, text=True)
        with open(named, encoding="utf-8") as fh:
            named_kept = fh.read() == "{}"
        vocab_ok = (vocab_ok and linked.returncode == 1 and "is a symbolic link" in linked.stderr and named_kept
                    and os.path.islink(link) and os.readlink(link) == named
                    and sorted(os.listdir(link_dir)) == ["link.json", "named.json"])
    own_path = subprocess.run([sys.executable, "-I", os.path.join(GEN3, "build_vocab.py"),
                               os.path.join(tmp, "export.csv.gz"), named], capture_output=True, text=True)
    vocab_ok = (vocab_ok and own_path.returncode == 0 and "dyn_codes" in json.load(open(named, encoding="utf-8"))
                and (file_links or os.name == "nt"))

    # ... and the vocabulary replaced keeps its owner and group, whose users its mode and list let in: a file made
    # beside it had the writer's group, and a vocabulary 0640 of another group was published 0640 of the writer's
    # (CodeRabbit #321, round 43). A file of another owner and group, as root makes it, or of another group of the
    # user's own, keeps them; build_vocab.py run with os.chown refused (as for a user who cannot give them), or taken
    # without effect, leaves the old file as it was and no file beside it. Control: a file of the writer's own is
    # replaced as before
    OWNER_RUN = ("import os, runpy, sys\n"
                 "script, dst, how = sys.argv[1:4]\n"
                 "real_stat = os.stat\n"
                 "def other_owner(p, *a, **k):\n"
                 "    st = real_stat(p, *a, **k)\n"
                 "    if isinstance(p, str) and os.path.abspath(p) == os.path.abspath(dst):\n"
                 "        f = list(st)\n"
                 "        f[4], f[5] = st.st_uid + 1, st.st_gid + 1\n"
                 "        return os.stat_result(f)\n"
                 "    return st\n"
                 "def refused(*a, **k):\n"
                 "    raise PermissionError(1, 'Operation not permitted')\n"
                 "os.stat = other_owner\n"
                 "os.chown = refused if how == 'refused' else (lambda *a, **k: None)\n"
                 "sys.argv = [script] + sys.argv[4:]\n"
                 "runpy.run_path(script, run_name='__main__')\n")

    def owner_replaced(how):
        """(exit status, the old vocabulary left as it was, what the folder holds after, stderr) of build_vocab.py over
        a vocabulary that reads as another user's and group's, os.chown `how` ("refused", or "no effect")."""
        folder = tempfile.mkdtemp(dir=tmp)
        out = os.path.join(folder, "owned.json")
        with open(out, "w", encoding="utf-8") as fh:
            fh.write("{}")
        r = subprocess.run([sys.executable, "-I", "-c", OWNER_RUN, os.path.join(GEN3, "build_vocab.py"), out, how,
                            os.path.join(tmp, "export.csv.gz"), out], capture_output=True, text=True)
        with open(out, encoding="utf-8") as fh:
            kept = fh.read() == "{}"
        return r.returncode, kept, sorted(os.listdir(folder)), r.stderr

    def owned_by(uid, gid):
        """(exit status, owner and group, mode) of the vocabulary build_vocab.py writes over a file 0640 of `uid` and
        `gid`."""
        out = os.path.join(tempfile.mkdtemp(dir=tmp), "theirs.json")
        with open(out, "w", encoding="utf-8") as fh:
            fh.write("{}")
        os.chown(out, uid, gid)
        os.chmod(out, 0o640)
        r = subprocess.run([sys.executable, "-I", os.path.join(GEN3, "build_vocab.py"),
                            os.path.join(tmp, "export.csv.gz"), out], capture_output=True, text=True, umask=0o022)
        st = os.stat(out)
        return r.returncode, (st.st_uid, st.st_gid), stat.S_IMODE(st.st_mode)

    if os.name == "posix":
        owner_runs = {how: owner_replaced(how) for how in ("refused", "no effect")}
        vocab_ok = (vocab_ok and all(run[:3] == (1, True, ["owned.json"])
                                     and "could not be given the owner and group of" in run[3]
                                     and "nothing was written" in run[3] for run in owner_runs.values())
                    and "Operation not permitted" in owner_runs["refused"][3]
                    and "the file system did not take them" in owner_runs["no effect"][3]
                    and owned_by(os.geteuid(), os.getegid()) == (0, (os.geteuid(), os.getegid()), 0o640))
        other_group = next((g for g in os.getgroups() if g != os.getegid()), None)
        if os.geteuid() == 0:
            vocab_ok = vocab_ok and owned_by(4321, 4322) == (0, (4321, 4322), 0o640)
        elif other_group is not None:
            vocab_ok = vocab_ok and owned_by(os.geteuid(), other_group) == (0, (os.geteuid(), other_group), 0o640)

    # ... and the old file gone between the look at it and the read of its list (Linux): the run stops, nothing is
    # published and no file is left beside it; on 53719ef the look's own except took the failed read for no file
    # there, and the new one went out with the list the folder passed on (CodeRabbit #321, round 44). Control: the
    # read that works replaces it (the cases above)
    GONE_RUN = ("import errno, os, runpy, sys\n"
                "script, dst = sys.argv[1:3]\n"
                "real = os.getxattr\n"
                "def gone(p, *a, **k):\n"
                "    if isinstance(p, str) and os.path.abspath(p) == os.path.abspath(dst):\n"
                "        raise FileNotFoundError(errno.ENOENT, 'No such file or directory', p)\n"
                "    return real(p, *a, **k)\n"
                "os.getxattr = gone\n"
                "sys.argv = [script] + sys.argv[3:]\n"
                "runpy.run_path(script, run_name='__main__')\n")
    if hasattr(os, "getxattr"):
        gone_folder = tempfile.mkdtemp(dir=tmp)
        gone_out = os.path.join(gone_folder, "gone.json")
        with open(gone_out, "w", encoding="utf-8") as fh:
            fh.write("{}")
        gone_run = subprocess.run([sys.executable, "-I", "-c", GONE_RUN, os.path.join(GEN3, "build_vocab.py"), gone_out,
                                   os.path.join(tmp, "export.csv.gz"), gone_out], capture_output=True, text=True)
        with open(gone_out, encoding="utf-8") as fh:
            vocab_ok = (vocab_ok and gone_run.returncode == 1 and fh.read() == "{}"
                        and os.listdir(gone_folder) == ["gone.json"] and "FileNotFoundError" in gone_run.stderr)

    # ... and where no vocabulary was there, the new one is put there only if none is yet: a file put there by another
    # writer between the last look and the rename is kept, the run refused, where os.replace() put the new vocabulary
    # over it (CodeRabbit #321, round 50). Here the file comes right before the new one is put in place (os.link, or
    # where the file system makes no hard links, the rename that refuses a file there). Controls: with nothing put
    # there it is published, and a file system with no hard links publishes by that rename, or refuses once a file is
    # there. And so on such a file system when the file comes after the last look, right before the rename: looked at
    # with os.path.lexists() and then put in place by os.replace(), the new vocabulary replaced it (CodeRabbit #321,
    # round 51); and where no rename that refuses a file there can be made, nothing is published
    LATE_RUN = ("import errno, os, runpy, sys\n"
                "script, dst, how = sys.argv[1], sys.argv[3], os.environ.get('GEN3_LATE', '')\n"
                "sys.path.insert(0, os.path.dirname(script))\n"
                "import run_output\n"
                "real_link, real_replace, real_new = os.link, os.replace, run_output._NO_REPLACE\n"
                "def put(now=True):\n"
                "    if now:\n"
                "        with open(dst, 'w', encoding='utf-8') as fh:\n"
                "            fh.write('{\"theirs\": 1}')\n"
                "def link(src, to, *a, **k):\n"
                "    put('put' in how)\n"
                "    if 'nolinks' in how:\n"
                "        raise OSError(errno.EPERM, 'Operation not permitted', to)\n"
                "    return real_link(src, to, *a, **k)\n"
                "def replace(src, to, *a, **k):\n"
                "    put('late' in how)\n"
                "    return real_replace(src, to, *a, **k)\n"
                "def new(src, to):\n"
                "    put('late' in how)\n"
                "    return real_new(src, to)\n"
                "real_unlink = os.unlink\n"
                "def unlink(p, *a, **k):\n"
                "    if 'unlinkfail' in how and str(p).endswith('.tmp'):\n"
                "        raise OSError(errno.EPERM, 'Operation not permitted', p)\n"
                "    return real_unlink(p, *a, **k)\n"
                "os.link, os.replace, os.unlink = link, replace, unlink\n"
                "run_output._NO_REPLACE = None if 'norename' in how else new\n"
                "sys.argv = [script] + sys.argv[2:]\n"
                "runpy.run_path(script, run_name='__main__')\n")

    def late_file(how):
        """(exit status, what is at the vocabulary's place, what its folder holds) of build_vocab.py into a place no
        file is at, another writer putting one there right before the new one is put in place (`how`: "put",
        "nolinks", "put nolinks", "late nolinks", "norename nolinks", or "" for none; with "unlinkfail" the temporary
        name cannot be removed)."""
        folder = tempfile.mkdtemp(dir=tmp)
        out = os.path.join(folder, "late.json")
        r = subprocess.run([sys.executable, "-I", "-c", LATE_RUN, os.path.join(GEN3, "build_vocab.py"),
                            os.path.join(tmp, "export.csv.gz"), out], capture_output=True, text=True,
                           env=dict(os.environ, GEN3_LATE=how))
        there = json.load(open(out, encoding="utf-8")) if os.path.exists(out) else None
        return r.returncode, there, sorted(os.listdir(folder)), r.stderr

    # (a system whose C library has no such rename, CI's has, runs the cases that need none)
    import run_output   # gen3/ is on the path (above); this check runs before the module's own import below
    renames = run_output._NO_REPLACE is not None
    hows = (("put", "", "norename nolinks", "unlinkfail", "put unlinkfail")
            + (("nolinks", "put nolinks", "late nolinks") if renames else ()))
    late = {how: late_file(how) for how in hows}
    vocab_ok = (vocab_ok and late["put"][:3] == (1, {"theirs": 1}, ["late.json"])
                and "a file was put there while the vocabulary was built" in late["put"][3]
                and late[""][0] == 0 and "dyn_codes" in late[""][1] and late[""][2] == ["late.json"]
                and late["norename nolinks"][:3] == (1, None, [])
                and "nor a rename that refuses a file there" in late["norename nolinks"][3]
                # ... and a temporary name that cannot be removed is said, the run's outcome kept: the vocabulary
                # linked in its place published (exit 0), and a refusal said as itself; the removal's error took the
                # place of both (CodeRabbit #321, round 52). The private folder, its name in it, is left and said
                and late["unlinkfail"][0] == 0 and "dyn_codes" in late["unlinkfail"][1]
                and len(late["unlinkfail"][2]) == 2 and "late.json" in late["unlinkfail"][2]
                and "the vocabulary's temporary name, was not removed" in late["unlinkfail"][3]
                and "the vocabulary's private folder, was not removed" in late["unlinkfail"][3]
                and late["put unlinkfail"][:2] == (1, {"theirs": 1})
                and "a file was put there while the vocabulary was built" in late["put unlinkfail"][3]
                and "the vocabulary's temporary name, was not removed" in late["put unlinkfail"][3]
                and "Traceback" not in late["unlinkfail"][3] + late["put unlinkfail"][3])
    if renames:
        vocab_ok = (vocab_ok and late["nolinks"][0] == 0 and "dyn_codes" in late["nolinks"][1]
                    and late["nolinks"][2] == ["late.json"]
                    and late["put nolinks"][:3] == (1, {"theirs": 1}, ["late.json"])
                    and late["late nolinks"][:3] == (1, {"theirs": 1}, ["late.json"])
                    and "a file was put there while the vocabulary was built" in late["late nolinks"][3])
    print(f"a vocabulary put where none was only if none is there yet: "
          f"{ {how: run[:1] + run[2:3] for how, run in late.items()} }")

    # ... and the vocabulary takes the group a file open() makes in its folder takes: one whose set-group-ID bit gives
    # new files its group gave the private folder the bit, which its chmod() cleared, and the file took the process's
    # group (CodeRabbit #321, round 51). Control: a folder without the bit. Run where this user can give a folder a
    # group other than its own: root, or a member of another group (CI's user is)
    others = ([g for g in ([65534] if os.geteuid() == 0 else os.getgroups()) if g != os.getegid()]
              if hasattr(os, "chown") else [])   # (no groups on Windows)
    grouped = {}
    for name, bits in (("sgid", 0o2755), ("plain", 0o755)) if others else ():
        folder = tempfile.mkdtemp(dir=tmp)
        os.chown(folder, -1, others[0])
        os.chmod(folder, bits)
        with open(os.path.join(folder, "probe"), "w", encoding="utf-8"):
            pass
        opened = os.stat(os.path.join(folder, "probe")).st_gid
        os.unlink(os.path.join(folder, "probe"))
        out = os.path.join(folder, "grouped.json")
        r = subprocess.run([sys.executable, "-I", os.path.join(GEN3, "build_vocab.py"),
                            os.path.join(tmp, "export.csv.gz"), out], capture_output=True, text=True)
        grouped[name] = (r.returncode, os.stat(out).st_gid == opened if r.returncode == 0 else None,
                         opened == others[0], sorted(os.listdir(folder)))
    vocab_ok = vocab_ok and (not others or grouped == {"sgid": (0, True, True, ["grouped.json"]),
                                                       "plain": (0, True, sys.platform == "darwin", ["grouped.json"])})
    print(f"a vocabulary takes the group a new file takes in its folder: {grouped or 'no other group to give'}")

    # ... and on Windows a Python whose os.mkdir() makes no folder its owner's alone (run_output._private_mkdir) is
    # refused before anything is made: the private folder took the access its parent passes on, chmod() setting no
    # list there, and another user read the vocabulary half written (CodeRabbit #321, round 51). Control: one that does
    WINDOWS_RUN = ("import os, runpy, sys\n"
                   "script = sys.argv[1]\n"
                   "sys.path.insert(0, os.path.dirname(script))\n"
                   "import run_output\n"
                   "run_output._private_mkdir = lambda version=None: os.environ['GEN3_PRIVATE'] == 'yes'\n"
                   "sys.argv = [script] + sys.argv[2:]\n"
                   "runpy.run_path(script, run_name='__main__')\n")
    windows = {}
    for private_here in ("no", "yes"):
        folder = tempfile.mkdtemp(dir=tmp)
        r = subprocess.run([sys.executable, "-I", "-c", WINDOWS_RUN, os.path.join(GEN3, "build_vocab.py"),
                            os.path.join(tmp, "export.csv.gz"), os.path.join(folder, "windows.json")],
                           capture_output=True, text=True, env=dict(os.environ, GEN3_PRIVATE=private_here))
        windows[private_here] = (r.returncode, sorted(os.listdir(folder)),
                                 "makes no folder its owner's alone on Windows" in r.stderr)
    vocab_ok = vocab_ok and windows == {"no": (1, [], True), "yes": (0, ["windows.json"], False)}
    print(f"a vocabulary refused where this Python makes no private folder on Windows: {windows}")

    # --until names an instant: a time with an offset is that instant in UTC, 04:40+02:00 being 02:40 UTC, which the
    # vocabulary's until_utc, the cutoff training checks, then holds; a date alone is its midnight UTC (CodeRabbit
    # #321). Every made-up visit starts before both, so the lists are full either way.
    UNTIL_RUNS = iter(range(100))

    def vocab_until(until):
        """build_vocab.py --until `until`, into a file no run before wrote: (exit status, the vocabulary it wrote, or
        None, its stderr, the file). A run that fails cannot hand on an earlier run's file (CodeRabbit #321)."""
        out = os.path.join(tmp, f"until_{next(UNTIL_RUNS)}.json")
        r = subprocess.run([sys.executable, "-I", os.path.join(GEN3, "build_vocab.py"),
                            os.path.join(tmp, "export.csv.gz"), out, "--until", until], capture_output=True, text=True)
        return r.returncode, (json.load(open(out)) if r.returncode == 0 else None), r.stderr, out

    def until_written(until):
        code, vocab, err, _ = vocab_until(until)
        return vocab.get("until_utc") if code == 0 else err[-300:]

    until_ok = (until_written("2026-11-25T04:40:00+02:00") == "2026-11-25T02:40:00+00:00"
                and until_written("2026-11-26") == "2026-11-26T00:00:00+00:00"
                and until_written("2026-11-25T02:40:00") == "2026-11-25T02:40:00+00:00")
    # ... the visits that start from it on shape no list: the late campaign, path and code, the most frequent of the
    # whole export, are in no list counted --until the day before them (CodeRabbit #321)
    cut_code, cut_lists, _, _ = vocab_until("2026-11-26")
    until_ok = (until_ok and cut_code == 0 and "late-sale" not in cut_lists["campaign_top"]
                and "/late" not in cut_lists["landing_top"] and "c00" in cut_lists["campaign_top"]
                and "xlate" not in cut_lists["dyn_codes"] and cut_lists["dyn_codes"][:2] == ["V", "x00"])
    # ... in whole seconds of UTC, as the export writes start_unix: a cutoff with a fraction of one is refused, also when
    # the fraction is in its offset, which leaves none in the local time (00:00:02+00:00:01.5 is 00:00:00.5 UTC), and
    # nothing is written; the same second without one is read, and so is a local fraction its offset makes whole
    # (CodeRabbit #321)
    fraction = subprocess.run([sys.executable, "-I", os.path.join(GEN3, "build_vocab.py"),
                               os.path.join(tmp, "export.csv.gz"), os.path.join(tmp, "fraction.json"), "--until",
                               "2026-11-25T02:40:00.500+00:00"], capture_output=True, text=True)
    in_offset = vocab_until("2026-11-25T02:40:02+00:00:01.5")
    until_ok = (until_ok and fraction.returncode != 0 and "whole second" in fraction.stderr
                and not os.path.exists(os.path.join(tmp, "fraction.json"))
                and in_offset[0] != 0 and in_offset[1] is None and "whole second" in in_offset[2]
                and not os.path.exists(in_offset[3])
                and until_written("2026-11-25T02:40:00.000+00:00") == "2026-11-25T02:40:00+00:00"
                and until_written("2026-11-25T02:40:00.500+00:00:00.5") == "2026-11-25T02:40:00+00:00")
    # ... finer than a microsecond, which datetime cannot hold and fromisoformat dropped (00:00:00.0000001Z read as a
    # whole second), in the time or in its offset, is refused too; zeros past the sixth digit are none. And --until
    # with no time after it is refused with what is missing, not with a traceback, and nothing is written (CodeRabbit
    # #321)
    bare = subprocess.run([sys.executable, "-I", os.path.join(GEN3, "build_vocab.py"),
                           os.path.join(tmp, "export.csv.gz"), os.path.join(tmp, "bare.json"), "--until"],
                          capture_output=True, text=True)
    until_ok = (until_ok and "finer than a microsecond" in until_written("2026-11-25T02:40:00.0000001Z")
                and "finer than a microsecond" in until_written("2026-11-25T02:40:00+00:00:00.0000001")
                and until_written("2026-11-25T02:40:00.0000000Z") == "2026-11-25T02:40:00+00:00"
                and until_written("2026-11-25T02:40:00.5000000+00:00:00.5") == "2026-11-25T02:40:00+00:00"
                and bare.returncode != 0 and "--until needs a time" in bare.stderr and "Traceback" not in bare.stderr
                and not os.path.exists(os.path.join(tmp, "bare.json")))

    # ... and --until given twice, or arguments the usage does not name, stop the run before the export is read: on
    # 53719ef the second --until was ignored, and the vocabulary counted through the first (CodeRabbit #321, round 44).
    # Control: the documented form, with one cutoff, writes the file
    def args_run(*args):
        """build_vocab.py with `args` after the export, into a file no run wrote: (exit status, stderr, written)."""
        out = os.path.join(tmp, f"args{len(os.listdir(tmp))}.json")
        r = subprocess.run([sys.executable, "-I", os.path.join(GEN3, "build_vocab.py"),
                            os.path.join(tmp, "export.csv.gz"), out, *args], capture_output=True, text=True)
        return r.returncode, r.stderr, os.path.exists(out)

    twice, extra, word = (args_run(*a) for a in (("5", "--until", "2026-11-26", "--until", "2026-11-27"),
                                                 ("5", "more"), ("five",)))
    until_ok = (until_ok and twice[0] == 1 and "--until is given more than once" in twice[1] and not twice[2]
                and all(r[0] == 1 and "usage: build_vocab.py" in r[1] and "Traceback" not in r[1] and not r[2]
                        for r in (extra, word))
                and args_run("--until", "2026-11-26")[0::2] == (0, True))

    # ... and an offset's fraction is read as given on every Python here the trainer runs on, 3.11 to 3.14: 3.11 and
    # 3.12 dropped it when the offset's whole seconds are 0, and read 02:40:00+00:00:00.5, which is 02:39:59.5 UTC, as
    # 02:40:00 UTC, a cutoff half a second late; it is refused, and a local fraction such an offset makes whole, of
    # either sign, is read (CodeRabbit #321)
    def offset_runs(python):
        def one(until):
            out = os.path.join(tmp, f"until_{next(UNTIL_RUNS)}.json")
            r = subprocess.run([python, "-I", os.path.join(GEN3, "build_vocab.py"), os.path.join(tmp, "export.csv.gz"),
                                out, "--until", until], capture_output=True, text=True)
            if r.returncode == 0:
                return json.load(open(out))["until_utc"]
            if os.path.exists(out):
                return r.stderr
            return ("refused" if "whole second" in r.stderr else "no seconds" if "comes after its seconds" in r.stderr
                    else r.stderr)
        return [one(until) for until in OFFSET_CASES]

    # ... and an offset's fraction written with a seventh digit, a zero, read as its six: 0.5 s, not 5 s (CodeRabbit
    # #321); and one with the offset's seconds left out, or its minutes too, with or without their colons, refused on
    # every Python, whatever the time: 3.11 to 3.13 read it, while the CI runner's Python 3.14 gave other results, so the
    # cutoff was the running Python's (CodeRabbit #321)
    OFFSET_CASES = ["2026-11-25T02:40:00+00:00:00.5", "2026-11-25T02:40:00.500+00:00:00.5",
                    "2026-11-25T02:39:59.500-00:00:00.5", "2026-11-25T02:40:00.5+00:00:00.5000000",
                    "2026-11-25T02:40:00+00:00.5", "2026-11-25T02:40:00+0000.5", "2026-11-25T02:40:00+00.5",
                    "2026-11-25T02:40:00.5+00:00.5", "2026-11-25T02:39:59.5-00.5"]

    WANT = ["refused", "2026-11-25T02:40:00+00:00", "2026-11-25T02:40:00+00:00", "2026-11-25T02:40:00+00:00",
            "no seconds", "no seconds", "no seconds", "no seconds", "no seconds"]
    pythons = sorted({sys.executable} | {p for p in (shutil.which(f"python3.{n}") for n in range(11, 15)) if p})
    offsets = {p: offset_runs(p) for p in pythons}
    until_ok = until_ok and all(got == WANT for got in offsets.values())
    print(f"--until with a fraction in its offset, on {len(pythons)} Pythons: "
          + ", ".join(f"{os.path.basename(p)}: {got == WANT}" for p, got in offsets.items()))
    # each case a Python reads otherwise, with what it gave: the times are made up, and the log then says which input
    # and what message, where it said only which Python (CodeRabbit #321)
    for p, got in offsets.items():
        for until, gave, want in zip(OFFSET_CASES, got, WANT):
            if gave != want:
                print(f"  {os.path.basename(p)}: --until {until} gave {gave[-300:]!r}, not {want!r}")
    # A frozen_vocab.json left malformed is replaced by the next build: gen3_features reads it the first time a feature
    # asks for it, not as build_vocab.py imports the module, which failed before it could write the new file; a reader
    # that asks for it still meets the error (CodeRabbit #321)
    # The copy holds every module build_vocab.py imports, run_output.py too, which it imports where os.getxattr is not
    # (macOS): without it the rebuild failed there on its import (CodeRabbit #321, round 45). It is run as on macOS as
    # well, os.getxattr taken away; control: a copy without run_output.py fails so, the macOS path met
    def isolated(folder, names, mac):
        """build_vocab.py's run in `folder`, holding `names` copied from gen3/ and a malformed frozen_vocab.json,
        written over that file; as on macOS (no os.getxattr) when `mac`."""
        os.mkdir(folder)
        for name in names:
            shutil.copy(os.path.join(GEN3, name), os.path.join(folder, name))
        with open(os.path.join(folder, "frozen_vocab.json"), "w", encoding="utf-8") as fh:
            fh.write('{"dyn_codes": ["V"')
        mac_run = ["-c", "import os, runpy, sys\nif hasattr(os, 'getxattr'):\n    del os.getxattr\n"
                         "sys.argv = sys.argv[1:]\nrunpy.run_path(sys.argv[0], run_name='__main__')\n"] if mac else []
        return subprocess.run([sys.executable, "-I", *mac_run, os.path.join(folder, "build_vocab.py"),
                               os.path.join(tmp, "export.csv.gz"), os.path.join(folder, "frozen_vocab.json")],
                              capture_output=True, text=True)

    rebuild = os.path.join(tmp, "rebuild")
    rebuilt = isolated(rebuild, ("build_vocab.py", "gen3_features.py", "run_output.py"), False)
    rebuilt_mac = isolated(os.path.join(tmp, "rebuild-mac"), ("build_vocab.py", "gen3_features.py", "run_output.py"),
                           True)
    unmoduled_mac = isolated(os.path.join(tmp, "rebuild-mac-short"), ("build_vocab.py", "gen3_features.py"), True)
    os.mkdir(os.path.join(tmp, "rebuild-broken"))
    shutil.copy(os.path.join(GEN3, "gen3_features.py"), os.path.join(tmp, "rebuild-broken", "gen3_features.py"))
    with open(os.path.join(tmp, "rebuild-broken", "frozen_vocab.json"), "w", encoding="utf-8") as fh:
        fh.write('{"dyn_codes": ["V"')
    asked = subprocess.run([sys.executable, "-I", "-c", "import sys; sys.path.insert(0, sys.argv[1]); import gen3_features;"
                            " gen3_features.VOCAB", os.path.join(tmp, "rebuild-broken")], capture_output=True, text=True)
    imported = subprocess.run([sys.executable, "-I", "-c", "import sys; sys.path.insert(0, sys.argv[1]); import gen3_features",
                               os.path.join(tmp, "rebuild-broken")], capture_output=True, text=True)
    with open(os.path.join(rebuild, "frozen_vocab.json"), encoding="utf-8") as fh:
        try:
            rebuilt_lists = json.load(fh)
        except ValueError:
            rebuilt_lists = None
    rebuild_ok = (rebuilt.returncode == 0 and isinstance(rebuilt_lists, dict) and rebuilt_lists.get("dyn_codes")
                  and imported.returncode == 0 and asked.returncode != 0 and "JSONDecodeError" in asked.stderr
                  and rebuilt_mac.returncode == 0 and unmoduled_mac.returncode != 0
                  and "No module named 'run_output'" in unmoduled_mac.stderr)
    until_ok = until_ok and rebuild_ok
    print(f"a malformed frozen_vocab.json replaced by build_vocab.py, still refused to a reader: {rebuild_ok}")
    # The bot filter the lists are counted on is the column bot_rules.py writes: an export without it, or with no visit
    # flagged in it, is refused with what is missing, and nothing is written (gen3_features.bot_rule_problem); train.py,
    # train_final.py and tests/make_fixtures.py check it before anything else (CodeRabbit #321)
    def bot_refusal(export_rows, cols):
        made_up_export(os.path.join(tmp, "bots.csv.gz"), export_rows, cols)
        r = subprocess.run([sys.executable, "-I", os.path.join(GEN3, "build_vocab.py"), os.path.join(tmp, "bots.csv.gz"),
                            os.path.join(tmp, "bots.json")], capture_output=True, text=True)
        return r.returncode != 0 and not os.path.exists(os.path.join(tmp, "bots.json")) and r.stderr

    no_column = bot_refusal(rows, [c for c in COLS if c != "bot_rule"])
    all_blank = bot_refusal([dict(r, bot_rule="") for r in rows], COLS)
    bots_ok = (bool(no_column) and "has no bot_rule column" in no_column
               and bool(all_blank) and "no visit of the export is flagged" in all_blank)
    # A run that stops while it writes the vocabulary leaves the one before as it was, and no file beside it: here
    # json.dump writes half a list and fails, as a full disk would (CodeRabbit #321)
    kept_path = os.path.join(tmp, "kept", "vocab.json")
    os.makedirs(os.path.dirname(kept_path))
    with open(kept_path, "w", encoding="utf-8") as fh:
        json.dump(lists, fh)
    HALF = ("import json, runpy, sys\n"
            "def half(obj, fh, **kw):\n"
            "    fh.write('{\"dyn_codes\": [')\n"
            "    raise OSError('the disk is full')\n"
            "json.dump = half\n"
            "sys.argv = sys.argv[1:]\n"
            "runpy.run_path(sys.argv[0], run_name='__main__')\n")
    stopped = subprocess.run([sys.executable, "-I", "-c", HALF, os.path.join(GEN3, "build_vocab.py"),
                              os.path.join(tmp, "export.csv.gz"), kept_path], capture_output=True, text=True)
    with open(kept_path, encoding="utf-8") as fh:
        kept_text = fh.read()
    until_ok = (until_ok and stopped.returncode != 0 and "the disk is full" in stopped.stderr
                and kept_text == json.dumps(lists) and os.listdir(os.path.dirname(kept_path)) == ["vocab.json"])
    vocab_ok = vocab_ok and until_ok and bots_ok

    # the four visits' widths as an export file can write them, a missing one as \N or NULL too (CodeRabbit #321)
    WIDTHS = ("", "\\N", "NULL", "390")

    # ... and three entry fields that look like personal data, a campaign, a landing path and a source: the cases hold
    # the page's stand-ins for them, which give the same features, and no personal value (screened_entry) (CodeRabbit
    # #321)
    PERSONAL_ENTRY = {1: {"utm_campaign": "traveler%40example.org"}, 2: {"landing_path": "/lp/jane.doe%40mail.com"},
                      3: {"utm_source": "John%40mail.com"}}
    # ... and a campaign and a path as long as the export's cut, whose end is part of an address the rule no longer
    # sees: the stand-ins too, the path's group kept; a shorter campaign is kept as it is (CodeRabbit #321)
    CUT_CAMPAIGN = ("summer-business-class-sale-" + "x" * 80)[:80 - len("traveler%40example")] + "traveler%40example"
    CUT_PATH = ("/lp/" + "y" * 120)[:120 - len("jane.doe%40mail")] + "jane.doe%40mail"
    PERSONAL_ENTRY[0] = {"utm_campaign": CUT_CAMPAIGN, "landing_path": CUT_PATH}
    SHORT_CAMPAIGN = {3: {"utm_campaign": "spring-sale"}}

    def fixtures(contact):
        made_up_export(os.path.join(tmp, "contact.csv.gz"),
                       [dict(visit_row(i, "", "/", contact), viewport_width=WIDTHS[i],
                             **dict(SHORT_CAMPAIGN.get(i, {}), **PERSONAL_ENTRY.get(i, {}))) for i in range(4)]
                       + [dict(visit_row(4, "", "/", contact), bot_rule="no_client")])
        out = os.path.join(tmp, "fx-" + (contact or "none"))
        run = subprocess.run([sys.executable, "-I", os.path.join(GEN3, "tests", "make_fixtures.py"),
                              os.path.join(tmp, "contact.csv.gz"), os.path.join(GEN3, "parity"), out],
                             capture_output=True, text=True)
        written = os.path.join(out, "features_sample.json")
        return run, (json.load(open(written)) if os.path.exists(written) else None)

    at_start, at_start_cases = fixtures("0")
    none, none_cases = fixtures("")
    # ... and the one visit with a moment to score among 3,001, the one a sample of 3,000 of them all leaves out: its
    # five cases are written, where no file was (CodeRabbit #321, round 46). Control: every visit with its contact at
    # 0 s (at_start) still writes none
    LEFT_OUT = (set(range(3001)) - set(random.Random(11).sample(range(3001), 3000))).pop()
    made_up_export(os.path.join(tmp, "one.csv.gz"),
                   [visit_row(i, "", "/", "" if i == LEFT_OUT else "0") for i in range(3001)]
                   + [dict(visit_row(3001, "", "/", "0"), bot_rule="no_client")])
    one_run = subprocess.run([sys.executable, "-I", os.path.join(GEN3, "tests", "make_fixtures.py"),
                              os.path.join(tmp, "one.csv.gz"), os.path.join(GEN3, "parity"),
                              os.path.join(tmp, "fx-one")],
                             capture_output=True, text=True)
    one_path = os.path.join(tmp, "fx-one", "features_sample.json")
    one_cases = json.load(open(one_path, encoding="utf-8")) if os.path.exists(one_path) else None
    # each of the four visits exactly once at each moment: a duplicated case cannot stand in for a missing one, which
    # the count alone would not tell (CodeRabbit #321)
    moments = sorted((c["visit_key"], c["t"]) for c in none_cases or [])
    fixtures_ok = (at_start.returncode != 0 and "no feature cases written" in at_start.stderr and at_start_cases is None
                   and one_run.returncode == 0 and one_cases is not None
                   and sorted((c["visit_key"], c["t"]) for c in one_cases)
                   == [(f"v{LEFT_OUT:04d}", t) for t in (0, 15, 30, 60, 120)]
                   and none.returncode == 0 and none_cases is not None and len(none_cases) == 4 * 5
                   and moments == sorted((f"v{i:04d}", t) for i in range(4) for t in (0, 15, 30, 60, 120))
                   and not any(v in json.dumps(none_cases) for x in PERSONAL_ENTRY.values() for v in x.values())
                   and all((c["static"]["utm_campaign"], c["expected"]["campaign_top"]) == ("#unlisted", "other")
                           for c in none_cases if c["visit_key"] == "v0001")
                   and all((c["static"]["landing_path"], c["expected"]["landing"], c["expected"]["landing_top"])
                           == ("/lp/#unlisted", "/lp/*", "other") for c in none_cases if c["visit_key"] == "v0002")
                   and all((c["static"]["utm_source"], c["expected"]["src"]) == ("#unlisted", None)
                           for c in none_cases if c["visit_key"] == "v0003")
                   and len(CUT_CAMPAIGN) == 80 and len(CUT_PATH) == 120 and not looks_personal(CUT_CAMPAIGN)
                   and not looks_personal(CUT_PATH)
                   and all((c["static"]["utm_campaign"], c["static"]["landing_path"], c["expected"]["landing"],
                            c["expected"]["campaign_top"], c["expected"]["landing_top"])
                           == ("#unlisted", "/lp/#unlisted", "/lp/*", "other", "other")
                           for c in none_cases if c["visit_key"] == "v0000")
                   and all(c["static"]["utm_campaign"] == "spring-sale" for c in none_cases if c["visit_key"] == "v0003")
                   and all(c["static"]["viewport_width"] == c["expected"]["viewport_width"]
                           == (390 if c["visit_key"] == "v0003" else None) for c in none_cases))
    # files of the parity sample that hold their headers alone give no visit: no fixture is written, as the
    # browser-clock check compares nothing on them and stops (CodeRabbit #321). The headers are those of the five files
    # the sample is, read by name: a folder or another file beside them in parity/ (a backup) is none of them, and the
    # copy taken here holds one of each, which a read of every entry would meet and stop on (CodeRabbit #321)
    PARITY_FILES = ("raw_events_sample.psv", "raw_events_clock_sample.psv", "entry_urls_sample.psv",
                    "browser_clock_expected_sample.psv", "visit_starts_sample.psv")
    # The copy is of the five files alone, the folder and files beside them added here: a backup/ a developer keeps in
    # parity/ was copied too, and the mkdir below stopped this test (CodeRabbit #321, round 45)
    parity_copy = os.path.join(tmp, "parity_copy")
    os.mkdir(parity_copy)
    for name in PARITY_FILES:
        shutil.copyfile(os.path.join(GEN3, "parity", name), os.path.join(parity_copy, name))
    os.mkdir(os.path.join(parity_copy, "backup"))
    with open(os.path.join(parity_copy, "notes.txt"), "w", encoding="utf-8") as fh:
        fh.write("not a file of the sample\n")
    # ... and a backup of one of the five, a .psv of its own that no reader of the sample may take (CodeRabbit #321)
    with open(os.path.join(parity_copy, "raw_events_sample.backup.psv"), "w", encoding="utf-8") as fh:
        fh.write("not|the|sample\n1|2\n")
    empty_parity = os.path.join(tmp, "empty_parity")
    os.mkdir(empty_parity)
    for name in PARITY_FILES:
        with open(os.path.join(parity_copy, name), encoding="utf-8") as fh:
            head = fh.readline()
        with open(os.path.join(empty_parity, name), "w", encoding="utf-8") as fh:
            fh.write(head)
    empty_run = subprocess.run([sys.executable, "-I", os.path.join(GEN3, "tests", "make_fixtures.py"), "-",
                                empty_parity, os.path.join(tmp, "fx-empty")], capture_output=True, text=True)
    # ... and the copy itself, the folder and the files beside the sample, gives the sample's fixture whole: the
    # generator reads the five files by name too (CodeRabbit #321). The five are checked by name in parity/ itself, not
    # by a count of its .psv files, so a backup a developer keeps there fails nothing (CodeRabbit #321)
    # The copy's fixture is compared with the one parity/ itself gives, whole: any fixture at all passed, one of the
    # first visit alone too (CodeRabbit #321, round 39)
    def parity_fixture(folder, out):
        """make_fixtures.py's run on `folder`, and the parity fixture it wrote (None for none)."""
        run = subprocess.run([sys.executable, "-I", os.path.join(GEN3, "tests", "make_fixtures.py"), "-", folder,
                              os.path.join(tmp, out)], capture_output=True, text=True)
        path = os.path.join(tmp, out, "parity_browser_clock.json")
        with contextlib.suppress(FileNotFoundError):
            with open(path, encoding="utf-8") as fh:
                return run, json.load(fh)
        return run, None

    copy_run, copied = parity_fixture(parity_copy, "fx-copy")
    clean_run, clean = parity_fixture(os.path.join(GEN3, "parity"), "fx-clean")
    fixtures_ok = (fixtures_ok and empty_run.returncode != 0 and "no visits in the parity sample" in empty_run.stderr
                   and not os.path.exists(os.path.join(tmp, "fx-empty", "parity_browser_clock.json"))
                   and all(os.path.isfile(os.path.join(GEN3, "parity", n)) for n in PARITY_FILES)
                   and copy_run.returncode == 0 and clean_run.returncode == 0 and copied
                   and copied == clean)

    # tests/make_fixtures.py refuses an export without the bot filter as training does, with what is missing, and
    # writes no feature case from it (gen3_features.bot_rule_problem) (CodeRabbit #321)
    def fixtures_refused(name, export_rows, cols):
        made_up_export(os.path.join(tmp, name + ".csv.gz"), export_rows, cols)
        out = os.path.join(tmp, "fx-" + name)
        r = subprocess.run([sys.executable, "-I", os.path.join(GEN3, "tests", "make_fixtures.py"),
                            os.path.join(tmp, name + ".csv.gz"), os.path.join(GEN3, "parity"), out],
                           capture_output=True, text=True)
        return (r.returncode != 0 and "no feature cases written" in r.stderr
                and not os.path.exists(os.path.join(out, "features_sample.json")) and r.stderr)

    four = [visit_row(i, "", "/", "") for i in range(4)]
    fx_no_column = fixtures_refused("nobot", four, [c for c in COLS if c != "bot_rule"])
    fx_all_blank = fixtures_refused("blank", four, COLS)
    fixtures_ok = (fixtures_ok and bool(fx_no_column) and "has no bot_rule column" in fx_no_column
                   and bool(fx_all_blank) and "no visit of the export is flagged" in fx_all_blank)
    # ... and one with two rows of one visit, at two starts: its history would be the last row's for the cases of both
    # (gen3_features.export_problem); two visits of one visitor give both their cases, the later one's history counting
    # the earlier (CodeRabbit #321)
    bot = dict(visit_row(4, "", "/", ""), bot_rule="no_client")
    fx_twice = fixtures_refused("twice", four[:1] + [dict(four[1], visit_key="v0000")] + four[2:] + [bot], COLS)
    one_visitor = os.path.join(tmp, "fx-visitor")
    made_up_export(os.path.join(tmp, "visitor.csv.gz"),
                   four[:1] + [dict(four[1], visitor_key="p0000")] + four[2:] + [bot])
    visitor_run = subprocess.run([sys.executable, "-I", os.path.join(GEN3, "tests", "make_fixtures.py"),
                                  os.path.join(tmp, "visitor.csv.gz"), os.path.join(GEN3, "parity"), one_visitor],
                                 capture_output=True, text=True)
    visitor_file = os.path.join(one_visitor, "features_sample.json")
    visitor_cases = json.load(open(visitor_file, encoding="utf-8")) if os.path.exists(visitor_file) else []
    # ... each case of it, at each of the five moments: a dict of each visit's last case kept one visit_no of five, and
    # a moment given twice in place of one missing still made twenty cases (CodeRabbit #321)
    fixtures_ok = (fixtures_ok and bool(fx_twice) and "names the visit row 1 names" in fx_twice
                   and visitor_run.returncode == 0
                   and sorted((c["visit_key"], c["t"], c["history"]["visit_no"]) for c in visitor_cases) == sorted(
                       (k, t, n) for k, n in {"v0000": 1, "v0001": 2, "v0002": 1, "v0003": 1}.items()
                       for t in (0, 15, 30, 60, 120)))
print(f"the lists leave out personal data, --until read as the instant it names and a stopped write leaving the "
      f"lists before it ({until_ok}), an export without the bot filter refused ({bots_ok}): {vocab_ok}; no feature "
      f"case when no moment can be scored, nor a fixture from an empty sample or an export without the bot filter: "
      f"{fixtures_ok}")
# A vocabulary the features can read holds its three lists, each of strings: train.py and train_final.py refuse any
# other before they take or touch their output folder (CodeRabbit #321)
FROZEN = json.load(open(os.path.join(GEN3, "frozen_vocab.json"), encoding="utf-8"))
lists_ok = (vocab_problems(FROZEN) == [] and vocab_problems([]) == ["it is no JSON object"]
            and vocab_problems({k: x for k, x in FROZEN.items() if k != "dyn_codes"}) == ["dyn_codes is missing"]
            and vocab_problems(dict(FROZEN, landing_top="/lp/")) == ["landing_top is no list of strings"]
            and vocab_problems(dict(FROZEN, campaign_top=["spring-sale", 1])) == ["campaign_top is no list of strings"])
print(f"a vocabulary's lists checked: {lists_ok}")
# Every reader of the export checks its columns and cells before it uses a row (gen3_features.export_problem): a column
# named twice, whose first cells csv.DictReader drops for the last one's (a contact of 1 read as 0); a row with fewer
# cells than the header, whose bot_rule DictReader reads as None, which neither filter took; and one with more. An
# explicitly empty bot_rule is a person's. build_vocab.py and tests/make_fixtures.py refuse the short row and write
# nothing (CodeRabbit #321)


def read_export(text):
    reader = csv.DictReader(io.StringIO(text))
    return reader.fieldnames, list(reader)


SHAPE_HEAD = "visit_key,y_chat_contact,bot_rule\n"
TIMES_HEAD = "visit_key,t_exit_s,t_first_contact_s,bot_rule\n"
START_HEAD = "visit_key,start_unix,bot_rule\n"
problem_of = lambda text: export_problem(*read_export(text)) or ""  # noqa: E731
# Both made-up files in one folder removed however the checks end, a subprocess or a check that fails among them:
# cut.csv.gz's own mkdtemp() folder was never removed (CodeRabbit #321)
with tempfile.TemporaryDirectory() as shape_dir:
    short_path = os.path.join(shape_dir, "short", "short.csv.gz")
    os.mkdir(os.path.dirname(short_path))
    with gzip.open(short_path, "wt", encoding="utf-8", newline="") as fh:
        fh.write(SHAPE_HEAD + "k1,0\nk2,0,dc\n")
    short_run = subprocess.run([sys.executable, "-I", os.path.join(GEN3, "build_vocab.py"), short_path,
                                short_path + ".json"], capture_output=True, text=True)
    # ... and so does tests/make_fixtures.py, which writes no feature case from it (CodeRabbit #321)
    short_cases = os.path.join(os.path.dirname(short_path), "fx", "features_sample.json")
    short_fixtures = subprocess.run([sys.executable, "-I", os.path.join(GEN3, "tests", "make_fixtures.py"), short_path,
                                     os.path.join(GEN3, "parity"), os.path.dirname(short_cases)],
                                    capture_output=True, text=True)
    shape_ok = (export_problem(*read_export(SHAPE_HEAD + "k1,1,\nk2,0,dc\n")) is None
                and "names y_chat_contact more than once" in problem_of(
                    "visit_key,y_chat_contact,y_chat_contact,bot_rule\nk1,1,0,\nk2,0,0,dc\n")
                and "row 1 after the header has fewer cells" in problem_of(SHAPE_HEAD + "k1,0\nk2,0,dc\n")
                and "row 2 after the header has more cells" in problem_of(SHAPE_HEAD + "k1,0,\nk2,0,dc,x\n")
                # a visit two rows name, whose history one of them would give both (visitor_histories), and not two
                # visits of one visitor (CodeRabbit #321)
                and "row 3 after the header names the visit row 1 names" in problem_of(
                    SHAPE_HEAD + "k1,0,\nk2,0,dc\nk1,1,\n")
                and export_problem(*read_export("visit_key,visitor_key,bot_rule\nk1,p1,\nk2,p1,dc\n")) is None
                # the times a reader takes as numbers of seconds: t_exit_s finite, t_first_contact_s blank or finite;
                # an exit of "inf" put a visit whose last event came at 8 s in the frame at 15 s, and a contact of
                # "nan" became a visitor's earliest, no later one replacing it (CodeRabbit #321). Controls: no contact
                # (""), one at the start ("0") and an exit at 0 are taken
                and export_problem(*read_export(TIMES_HEAD + "k1,8.4,,\nk2,0,0,dc\nk3,30,4.5,\n")) is None
                and all(f"row 2 after the header has t_exit_s {x!r}, no finite number of seconds" in problem_of(
                    TIMES_HEAD + f"k1,8.4,,\nk2,{x},,\nk3,1,,dc\n") for x in ("inf", "nan", "-inf", "", "8s"))
                and all(f"row 1 after the header has t_first_contact_s {x!r}, no finite number of seconds"
                        in problem_of(TIMES_HEAD + f"k1,8.4,{x},\nk2,1,,dc\n") for x in ("nan", "inf", "x", " "))
                # ... and a start that is no whole number, said with its row, where the trainers' sort raised a
                # ValueError (CodeRabbit #321, round 46). Controls: a start before 1970 and one int() reads with spaces
                # around it are taken, as the readers take them
                and export_problem(*read_export(START_HEAD + "k1,1796585132,\nk2,-5,dc\nk3, 7 ,\n")) is None
                and all(f"row 2 after the header has start_unix {x!r}, no whole number of seconds" in problem_of(
                    START_HEAD + f"k1,1796585132,\nk2,{x},\nk3,1,dc\n") for x in ("", "1.5", "1e9", "x", "nan"))
                and short_run.returncode != 0 and "fewer cells" in short_run.stderr
                and not os.path.exists(short_path + ".json")
                and short_fixtures.returncode != 0 and "fewer cells" in short_fixtures.stderr
                and not os.path.exists(short_cases))
    # ... and a gzip stream cut short, which fails in the decompression before the CSV reader sees it: said as an
    # export that cannot be read, no traceback, nothing written, by both readers here and in train.py and
    # train_final.py alike; on 53719ef EOFError went out as a traceback (CodeRabbit #321, round 44). Control: the
    # whole stream is read (the cases above)
    cut_path = os.path.join(shape_dir, "short", "cut.csv.gz")
    with open(short_path, "rb") as fh:
        whole_gz = fh.read()
    with open(cut_path, "wb") as fh:
        fh.write(whole_gz[:-12])
    cut_runs = [subprocess.run([sys.executable, "-I", os.path.join(GEN3, *script), cut_path, *rest],
                               capture_output=True, text=True)
                for script, rest in ((("build_vocab.py",), (cut_path + ".json",)),
                                     (("tests", "make_fixtures.py"), (os.path.join(GEN3, "parity"),
                                                                     os.path.join(shape_dir, "cutfx"))))]
    READ_BOUNDARY = "except (csv.Error, EOFError, gzip.BadGzipFile, zlib.error, UnicodeDecodeError) as e:"
    shape_ok = (shape_ok and all(r.returncode == 1 and "no whole CSV file" in r.stderr and "Traceback" not in r.stderr
                                 for r in cut_runs)
                and not os.path.exists(cut_path + ".json")
                and not os.path.exists(os.path.join(shape_dir, "cutfx", "features_sample.json"))
                and all(READ_BOUNDARY in open(os.path.join(GEN3, name), encoding="utf-8").read()
                        for name in ("train.py", "train_final.py")))
    # ... and the columns each reader reads (export_problem's `needed`): an export without visitor_key passed, and the
    # trainer stopped with a KeyError in visitor_histories; its message names the columns missing, after the bot
    # filter's own (CodeRabbit #321, round 39). Controls: with them all, an empty t_first_contact_s is a visit with no
    # contact
    every = TRAIN_COLUMNS + ("bot_rule",)
    full_row = {c: "0" for c in every}
    full_row.update(visit_key="k1", visitor_key="p1", start_unix="1796585132", t_first_contact_s="", bot_rule="")
    robot_row = dict(full_row, visit_key="k2", bot_rule="dc")

    def export_of(cols, rows):
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
        return read_export(buf.getvalue())

    without = lambda *gone: [c for c in every if c not in gone]   # noqa: E731
    shape_ok = (shape_ok and export_problem(*export_of(every, [full_row, robot_row]), TRAIN_COLUMNS) is None
                and export_problem(*export_of(without("visitor_key"), [full_row, robot_row]), TRAIN_COLUMNS)
                == "the export has no visitor_key column, which this reader reads: export it with "
                   "sql/full_visits_browser_clock.sql"
                and "has no t_exit_s, y_form_sent columns" in export_problem(
                    *export_of(without("t_exit_s", "y_form_sent"), [full_row, robot_row]), TRAIN_COLUMNS)
                and export_problem(*export_of(without("t_exit_s", "y_form_sent"), [full_row, robot_row]),
                                   FEATURE_COLUMNS) is None
                and export_problem(*export_of(without("visitor_key"), [full_row, robot_row])) is None
                and "has no bot_rule column" in export_problem(*export_of(without("bot_rule", "visitor_key"),
                                                                           [full_row, robot_row]), TRAIN_COLUMNS)
                and set(VOCAB_COLUMNS) <= set(FEATURE_COLUMNS) <= set(TRAIN_COLUMNS) and "bot_rule" not in TRAIN_COLUMNS
                and set(TRAIN_COLUMNS) <= set(re.findall(r"\bAS (\w+)", SQL)))   # the export writes each
    # ... and a file cut inside a quoted cell, its last row whole but for that cell: read strictly, it is refused, where
    # the cell's text so far was taken as its whole value, the row's cells all there (CodeRabbit #321). build_vocab.py
    # and tests/make_fixtures.py, run here, write nothing; train.py and train_final.py read it the same way (READERS,
    # below)
    cut_path = os.path.join(shape_dir, "cut", "cut.csv.gz")
    os.mkdir(os.path.dirname(cut_path))
    with gzip.open(cut_path, "wt", encoding="utf-8", newline="") as fh:
        fh.write(SHAPE_HEAD + 'k1,0,\nk2,0,"dc')
    cut_run = subprocess.run([sys.executable, "-I", os.path.join(GEN3, "build_vocab.py"), cut_path, cut_path + ".json"],
                             capture_output=True, text=True)
    cut_cases = os.path.join(os.path.dirname(cut_path), "fx", "features_sample.json")
    cut_fixtures = subprocess.run([sys.executable, "-I", os.path.join(GEN3, "tests", "make_fixtures.py"), cut_path,
                                   os.path.join(GEN3, "parity"), os.path.dirname(cut_cases)],
                                  capture_output=True, text=True)
    shape_ok = (shape_ok and cut_run.returncode != 0 and "no whole CSV file" in cut_run.stderr
                and not os.path.exists(cut_path + ".json")
                and cut_fixtures.returncode != 0 and "no whole CSV file" in cut_fixtures.stderr
                and not os.path.exists(cut_cases))
print(f"an export's header and rows checked whole before any row is used: {shape_ok}")
# tests/test_posthog_parity.py replays every sampled visit from its raw rows: a visit with no raw event, or a raw row of
# a visit the starts do not name, stops the run rather than comparing nothing; a visit whose events are all uncoded
# replays, with no code (CodeRabbit #321)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_posthog_parity import export_rows, one_per_visit, read_export, replay  # noqa: E402


def raw_row(k, ts, ev, fld="", host=None):
    row = {"k": k, "ts": str(ts), "ev": ev, "fld": fld, "et": "", "ep": "", "fls": "", "tr": "", "fq": "0", "wg": "0"}
    return row if host is None else dict(row, host=host)


def replayed(starts, rows):
    try:
        clocks, n_events, n_tokens = replay(starts, rows)
        return {k: tokens_to_string(c.tokens()) for k, c in clocks.items()}, n_events, n_tokens
    except SystemExit as e:
        return str(e)


STARTS = {"k1": 1796585132000, "k2": 1796585140000}
both = replayed(STARTS, [raw_row("k1", 1796585132000, "$pageview"),
                         raw_row("k1", 1796585133000, "quote_field_focus", "email"),
                         raw_row("k2", 1796585140000, "$web_vitals")])
one_missing = replayed(STARTS, [raw_row("k1", 1796585132000, "$pageview")])
stranger = replayed({"k1": 1796585132000}, [raw_row("k1", 1796585132000, "$pageview"),
                                             raw_row("k9", 1796585132000, "$pageview")])
# ... and a raw event at each visit's start, coded or not: k2's only row a millisecond before its start replays no
# event that starts it, and the run stops; an uncoded row at the start replays, with no code (both, above)
# (CodeRabbit #321)
before_start = replayed(STARTS, [raw_row("k1", 1796585132000, "$pageview"),
                                 raw_row("k2", 1796585139999, "$web_vitals")])
replay_ok = (isinstance(both, tuple) and both[1:] == (3, 2) and both[0]["k1"] == "V:0 Fe:1" and both[0]["k2"] == ""
             # ... each with its own message: a visit with no raw event at all is named so, not as one with no
             # raw event at its start, which it also is (CodeRabbit #321)
             and isinstance(one_missing, str)
             and "1 sampled visits have no raw event, so nothing of them would be replayed" in one_missing
             and "'k2'" in one_missing and isinstance(stranger, str) and "does not name (k9)" in stranger
             and isinstance(before_start, str) and "1 sampled visits have no raw event at their start" in before_start
             and "'k2'" in before_start)
# ... and with the host column, the start is the visit's earliest row on a businessclass host, at s0_ms: k2's only row
# at its start an uncoded one on checkout.example.com is no start, and the run stops, as it does for a businessclass row
# before s0_ms; an uncoded businessclass row at the start replays, with no code (CodeRabbit #321)
SITE, OFF = "www.buybusinessclass.com", "checkout.example.com"


def hosted(k2_rows):
    return replayed(STARTS, [raw_row("k1", 1796585132000, "$pageview", host=SITE)] + k2_rows)


off_site_start = hosted([raw_row("k2", 1796585140000, "$web_vitals", host=OFF)])
site_start = hosted([raw_row("k2", 1796585140000, "$web_vitals", host=SITE)])
site_before = hosted([raw_row("k2", 1796585139999, "$web_vitals", host=SITE),
                      raw_row("k2", 1796585140000, "$pageview", host=SITE)])
replay_ok = (replay_ok and isinstance(off_site_start, str) and "'k2'" in off_site_start
             and "1 sampled visits have no businessclass event at their start" in off_site_start
             and isinstance(site_start, tuple) and site_start[0] == {"k1": "V:0", "k2": ""}
             and isinstance(site_before, str) and "no businessclass event at their start (s0_ms), or one before it"
             in site_before)
# ... and a raw row's trp that is neither 0 nor 1 stops the run: read as "0", a proactive_shown with trp "2" replayed
# no code, and an empty export sequence matched it (CodeRabbit #321, round 39). Control: "1" with an empty trigger is
# "P"
shown_rows = lambda trp: [raw_row("k1", 1796585132000, "$pageview", host=SITE),
                          dict(raw_row("k1", 1796585133000, "proactive_shown", host=SITE), trp=trp),
                          raw_row("k2", 1796585140000, "$pageview", host=SITE)]
odd_trp, shown_trp = replayed(STARTS, shown_rows("2")), replayed(STARTS, shown_rows("1"))
replay_ok = (replay_ok and isinstance(odd_trp, str) and "k1: a raw row's trp is '2', not 0 or 1" in odd_trp
             and isinstance(shown_trp, tuple) and shown_trp[0]["k1"] == "V:0 P:1")
print(f"the PostHog parity replay needs a raw event of every sampled visit at its start, coded or not: {replay_ok}")
# ... and takes one row of each sampled visit from the export and from the starts: a second one stops the run, rather
# than the last one standing for the visit; a visit not sampled is left out, twice or not (CodeRabbit #321)


def per_visit(rows, keep=None):
    try:
        return one_per_visit(rows, "the export", keep)
    except SystemExit as e:
        return str(e)


row = lambda k, seq: {"visit_key": k, "sequence_from_start": seq}
single = per_visit([row("k1", "V:0"), row("k2", "V:0 q:1"), row("k9", "V:0"), row("k9", "V:0 D:1")], keep=STARTS)
twice = per_visit([row("k1", "V:0 D:1"), row("k2", "V:0 q:1"), row("k1", "V:0")], keep=STARTS)
twice_starts = per_visit([row("k1", ""), row("k1", "")])
# ... and reads the export only when its header names each column once: with sequence_from_start twice, the wrong
# sequence first, the run stops, where a reader kept the second copy alone and passed; unique columns in another order
# are read (CodeRabbit #321)


def exported(text, keep):
    try:
        return export_rows(io.StringIO(text), keep)
    except SystemExit as e:
        return str(e)


named_twice = exported("visit_key,sequence_from_start,sequence_from_start\nk1,V:0 D:1,V:0\n", {"k1": 0})
reordered = exported("sequence_from_start,visit_key\nV:0 q:1,k1\nV:0,k9\n", {"k1": 0})
# ... and a sampled row with a cell more or fewer than the header names stops the run: with its sequence cell missing,
# a visit of uncoded events passed; an empty cell is read, as no code, and a short row of a visit not sampled is left
# out with it (CodeRabbit #321)
short = exported("visit_key,sequence_from_start\nk1\n", {"k1": 0})
long_row = exported("visit_key,sequence_from_start\nk1,V:0,V:0 D:1\n", {"k1": 0})
empty_cell = exported("visit_key,sequence_from_start\nk1,\nk9\n", {"k1": 0})
# ... and so does a header without either column the comparison reads, which stopped it on a KeyError (CodeRabbit #321)
no_sequence = exported("visit_key,bot_rule\nk1,\n", {"k1": 0})
no_key = exported("sequence_from_start,bot_rule\nV:0,\n", {"k1": 0})
# ... and so does a file cut inside a quoted cell, which a lenient reader took as an empty sequence; a whole record
# with an empty sequence (empty_cell, above) is read (CodeRabbit #321)
cut_quote = exported('visit_key,sequence_from_start\nk1,"', {"k1": 0})
cut_quote_newline = exported('visit_key,sequence_from_start\nk1,"V:0 D:1\n', {"k1": 0})
# ... and an export whose gzip stream is cut short, its CSV whole but its trailer gone, or damaged, or that is no gzip
# file, stops the run with the file named, not a traceback (CodeRabbit #321, round 52). Control: the whole file is read


def read_gz(data):
    """What read_export() gives of a gzip file of `data`, its file's own name taken out of a message."""
    folder = tempfile.mkdtemp()
    path = os.path.join(folder, "parity_export.csv.gz")
    try:
        with open(path, "wb") as fh:
            fh.write(data)
        try:
            return read_export(path, {"k1": 0})
        except SystemExit as e:
            return str(e).replace(path, "<export>")
    finally:
        shutil.rmtree(folder)


WHOLE_GZ = gzip.compress(b"visit_key,sequence_from_start\nk1,V:0 D:1\nk9,V:0\n")
gz_whole, gz_cut = read_gz(WHOLE_GZ), read_gz(WHOLE_GZ[:-8])
gz_damaged = read_gz(WHOLE_GZ[:-8] + bytes(8))
gz_none = read_gz(b"visit_key,sequence_from_start\nk1,V:0\n")
# ... a stream whose compressed data is no deflate stream, a block of the type it reserves (zlib.error), and text that
# is no UTF-8 (UnicodeDecodeError): each stops the run so too
GZ_HEADER = bytes([0x1F, 0x8B, 8, 0, 0, 0, 0, 0, 0, 0xFF])
gz_inflate = read_gz(GZ_HEADER + bytes([7]) + bytes(8))
gz_text = read_gz(gzip.compress(b"visit_key,sequence_from_start\nk1,V:0 " + bytes([0xFF, 0xFE]) + b"\n"))
replay_ok = (replay_ok and isinstance(single, dict) and sorted(single) == ["k1", "k2"]
             and single["k2"]["sequence_from_start"] == "V:0 q:1"
             and twice == "the export holds visit k1 twice" and twice_starts == "the export holds visit k1 twice"
             and named_twice == "the export names a column twice: sequence_from_start"
             and isinstance(reordered, dict) and list(reordered) == ["k1"]
             and reordered["k1"]["sequence_from_start"] == "V:0 q:1"
             and short == "the export's row of visit k1 has fewer cells than its header names"
             and long_row == "the export's row of visit k1 has more cells than its header names"
             and isinstance(empty_cell, dict) and empty_cell == {"k1": {"visit_key": "k1", "sequence_from_start": ""}}
             and no_sequence == "the export has no sequence_from_start column"
             and no_key == "the export has no visit_key column"
             and cut_quote == "the export is no whole CSV file: unexpected end of data"
             and cut_quote_newline.startswith("the export is no whole CSV file")
             and gz_whole == {"k1": {"visit_key": "k1", "sequence_from_start": "V:0 D:1"}}
             and all(isinstance(x, str) and x.startswith("<export>: the export cannot be read whole (")
                     and x.endswith("); nothing compared") for x in (gz_cut, gz_damaged, gz_none, gz_inflate, gz_text))
             and "invalid block type" in gz_inflate and "codec can't decode" in gz_text)
print(f"one export row and one start of each sampled visit, each row as long as the header: {replay_ok}")
# The visitor history training builds (gen3_features.visitor_histories): a visitor's visits that start in the same
# second, as the export writes starts, are none before another, in either order of the rows; a contact counts once it
# came before the visit's start, never one at it; another visitor's visits count for none (CodeRabbit #321)


def visit(k, who, st, contact=""):
    return {"visit_key": k, "visitor_key": who, "start_unix": str(st), "t_first_contact_s": contact}


VISITS = [visit("a1", "a", 100, "5"), visit("a2", "a", 200), visit("a3", "a", 200, "0"), visit("a4", "a", 300),
          visit("b1", "b", 100, "50"), visit("b2", "b", 150), visit("b3", "b", 151), visit("c1", "c", 200)]
WANT_HISTORY = {"a1": (1, 0, None), "a2": (2, 1, 100 / 3600), "a3": (2, 1, 100 / 3600), "a4": (4, 1, 100 / 3600),
                "b1": (1, 0, None), "b2": (2, 0, 50 / 3600), "b3": (3, 1, 1 / 3600), "c1": (1, 0, None)}
as_tuples = lambda h: {k: (x["visit_no"], x["prior_contact"], x["prev_gap_h"]) for k, x in h.items()}
history_ok = all(as_tuples(visitor_histories(order)) == WANT_HISTORY
                 for order in (VISITS, VISITS[::-1], [VISITS[i] for i in (2, 1, 0, 3, 6, 5, 4, 7)]))
# ... and a visitor's visits cost one step each: the visits of one visitor, none with a contact, each a second after
# the last, took the square of their number on 27b6a7f (every earlier visit looked at for a contact: 2e8 steps for
# 20,000). The work is measured by how it grows, ten times the visits against ten times the time, as this process's
# CPU time (time.process_time), the least of three runs each: a pause of the runner, which a bound in seconds of wall
# time met as a failure, is no time of this process (CodeRabbit #321). Here about twelve times; the square, a hundred.


def cpu_for(rows):
    best = None
    for _ in range(3):
        began = time.process_time()
        got = visitor_histories(rows)
        spent = time.process_time() - began
        best = spent if best is None else min(best, spent)
    return best, got


few_cpu, _ = cpu_for([visit(f"m{i}", "m", 1796585132 + i) for i in range(2_000)])
many_cpu, many = cpu_for([visit(f"m{i}", "m", 1796585132 + i) for i in range(20_000)])
history_ok = (history_ok and many_cpu < 40 * max(few_cpu, 1e-4) and many["m19999"]["visit_no"] == 20_000
              and many["m19999"]["prior_contact"] == 0 and many["m19999"]["prev_gap_h"] == 1 / 3600)
print(f"the visitor history: visits of one second none before another, a contact before the start alone, one step "
      f"a visit ({many_cpu / max(few_cpu, 1e-4):.1f} times the time for ten times the visits): {history_ok}")

# browser-clock timing: UUIDv7 time, order by uuid, drop codes before the start, dedupe, first 200
u = lambda ms, n=0: f"{ms:012x}"[:8] + "-" + f"{ms:012x}"[8:] + f"-7{n:03x}-8000-000000000000"
# ... and an id whose time reads but which is no UUID of version 7 as a whole, no hex after the time, a group of
# another length or other separators, has none: it starts no visit and gives no code; an id in capitals reads, as
# gen3_tracker.js uuidMs (CodeRabbit #321)
NOT_UUIDS = ("00000000-0000-7000-8000-zzzzzzzzzzzz", u(1796585132148)[:24] + "zzzzzzzzzzzz",
             "0000000g" + u(1796585132148)[8:], u(1796585132148).replace("-", "_"), u(1796585132148)[:35],
             u(1796585132148) + "0", " " + u(1796585132148)[1:])
no_uuid = Visit()
uuid_ok = (uuid_ms(u(1796585132148)) == 1796585132148 and uuid_ms("01a24cd1-9074-486a-a7bf-9d92f6237b03") is None
           and uuid_ms("not-a-uuid") is None and all(uuid_ms(x) is None for x in NOT_UUIDS)
           and uuid_ms(u(1796585132148).upper()) == 1796585132148
           and not no_uuid.add(NOT_UUIDS[1], "$pageview", {"$host": "buybusinessclass.com"})
           and no_uuid.start is None and no_uuid.tokens() == [])
toks = tokens_from_events([(u(1050, 1), "K"), (u(1050, 0), "V"), (u(900), "L"), (u(1000), ""), (u(1050, 0), "V"), (u(2349), "q")], 1000)
order_ok = toks == [("V", 0.0), ("K", 0.0), ("q", 1.3)]
# ... one event given by both cases of its id is one code, and ids in capitals are ordered as the same ids in small
# letters, as Visit.add reads them: in capitals, 041A-700B sorted before 041a-700a (CodeRabbit #321)
mixed = tokens_from_events([(u(1050, 0xb).upper(), "K"), (u(1050, 0xa), "V"), (u(1050, 0xb), "K"),
                            (u(2349).upper(), "q")], 1000)
order_ok = order_ok and mixed == [("V", 0.0), ("K", 0.0), ("q", 1.3)]
# ... and two codes given for one uuid, by two tabs' rows that disagree, give one whatever their order: a contact over
# any other, else the code that sorts first; one event given twice is one code (CodeRabbit #321, round 46: the first
# given was kept, and the storage's order chose the sequence; tests/test_js_vs_python.js: the same cases)
def both_orders(rows):
    return tokens_from_events(rows, 1000), tokens_from_events(rows[::-1], 1000)


order_ok = (order_ok and both_orders([(u(1050), "s"), (u(1050), "q")]) == ([("q", 0.0)],) * 2
            and both_orders([(u(1050), "s"), (u(1050), "D")]) == ([("D", 0.0)],) * 2
            and both_orders([(u(1050), "B"), (u(1050), "D")]) == ([("D", 0.0)],) * 2
            and both_orders([(u(1050), "U"), (u(1050), "D")]) == ([("D", 0.0)],) * 2
            and both_orders([(u(1050), "s"), (u(1050).upper(), "s")]) == ([("s", 0.0)],) * 2
            and kept_code("s", "D") == kept_code("D", "s") == "D")


# ... and so in one Visit, its events given in either order: a pageview and a form sent with one uuid give D, and the
# visit is no longer eligible; one event given twice is one code; the first given was kept, and a pageview that came
# first hid the contact (CodeRabbit #321, round 47). Control: two events of their own uuids keep both
def visit_both_orders(rows):
    seen = []
    for order in (rows, rows[::-1]):
        x = Visit()
        for uuid, event in order:
            x.add(uuid, event, {"$host": "buybusinessclass.com"})
        seen.append(x.tokens())
    return seen


order_ok = (order_ok and visit_both_orders([(u(1000), "$pageview"), (u(1000), "quote_form_submitted")])
            == [[("D", 0.0)]] * 2
            and visit_both_orders([(u(1000), "$pageview"), (u(1000), "$pageview")]) == [[("V", 0.0)]] * 2
            and visit_both_orders([(u(1000), "$pageview"), (u(1200), "quote_form_submitted")])
            == [[("V", 0.0), ("D", 0.2)]] * 2)
cap_ok = len(tokens_from_events([(u(1000 + i), "K") for i in range(250)], 1000)) == 200
# a contact after the 200th code is kept and ends eligibility (tests/test_js_vs_python.js checks the same visit in JS)
late = tokens_from_events([(u(1796585132000 + i * 1000), "D" if i == 219 else ("V" if i == 0 else "s")) for i in range(230)],
                          1796585132000)
cap_ok = (cap_ok and len(late) == 201 and late[200] == ("D", 219.0) and late[199] == ("s", 199.0)
          and eligible_at(late, 218) and not eligible_at(late, 219)
          and tokens_to_string(late) == " ".join(["V:0"] + [f"s:{i}" for i in range(1, 200)] + ["D:219"]))
for code in ("D", "U", "H", "O"):   # each of the four contact codes, not only D
    c = tokens_from_events([(u(1000 + i * 1000), code if i == 219 else "s") for i in range(230)], 1000)
    cap_ok = cap_ok and len(c) == 201 and c[200] == (code, 219.0) and eligible_at(c, 218) and not eligible_at(c, 219)
# a training row at t: an event after t and no contact by t, the contact also read from t_first_contact_s, since an
# export cut at 200 codes loses a later one (here at 220 s); '' is no contact, '0' a contact at the start
cut = [("V", 0.0)] + [("s", float(i)) for i in range(1, 200)]
frame_ok = (in_training_frame(cut, 120, 300.0, "220") and not in_training_frame(cut, 240, 300.0, "220")
            and in_training_frame(cut, 240, 300.0, "") and not in_training_frame(cut, 0, 300.0, "0")
            and in_training_frame(cut, 0, 300.0, "") and not in_training_frame(cut, 120, 100.0, "")
            and not in_training_frame([("V", 0.0), ("D", 5.0)], 15, 300.0, "")
            # the feature cases of tests/make_fixtures.py by the same rule, whatever the exit: a contact at 40 s the
            # export lost keeps the case at 30 s and ends the one at 60 s (CodeRabbit #321)
            and no_contact_by(cut, 30, "40") and not no_contact_by(cut, 60, "40") and not no_contact_by(cut, 40, "40")
            and not no_contact_by(cut, 0, "0") and no_contact_by(cut, 0, "") and no_contact_by(cut, 60, None)
            and not no_contact_by([("V", 0.0), ("D", 5.0)], 15, ""))
# An earlier event on another host neither starts the visit nor gives a field. The fields are those of the visit's
# first event, the only one the page has at second 0: here it has no URL and no OS, so they stay empty although the
# pageview a second later has both; without that event the pageview starts the visit and gives them, and a later
# event's OS never replaces its own (tests/test_js_vs_python.js: the same visits)
def mixed_visit(with_start):
    x = Visit()
    x.add(u(3000), "$pageview", {"$host": "checkout.example.com", "$current_url": "https://checkout.example.com/x?utm_source=Y",
                                 "$os": "Linux"})
    x.add(u(5000), "$pageview", {"$host": "buybusinessclass.com", "$current_url": "https://buybusinessclass.com/?utm_source=X",
                                 "$os": "iOS"})
    if with_start:
        x.add(u(4000), "$web_vitals", {"$host": "buybusinessclass.com"})   # delivered later, the earliest: starts the visit
    x.add(u(9000), "quote_form_opened", {"$host": "buybusinessclass.com", "$os": "Android"})
    return x


v, w = mixed_visit(True), mixed_visit(False)
# a visit whose events are all on other hosts has no start, no codes and no entry fields (CodeRabbit #321)
off_site = Visit()
off_site.add(u(3000), "$pageview", {"$host": "checkout.example.com", "$current_url": "https://checkout.example.com/x"})
visit_ok = (off_site.start_ms() is None and off_site.tokens() == [] and off_site.static() is None
            and v.static() is not None and v.start_ms() == 4000 and v.tokens() == [("V", 1.0), ("q", 5.0)] and v.static().os == ""
            and v.static().utm_source == "" and v.static().landing_path == "" and v.static().site == "main"
            and w.start_ms() == 5000 and w.tokens() == [("V", 0.0), ("q", 4.0)] and w.static().os == "iOS"
            and w.static().utm_source == "x" and w.static().landing_path == "/")


# An empty or blank viewport width is none, as the export reads it (HogQL's toFloat gives NULL), not 0 nor an error; a
# width of 0, or one given as text, is that number (gen3_tracker.js staticOf: the same) (CodeRabbit #321)
def width_of(value):
    x = Visit()
    x.add(u(4000), "$pageview", {"$host": "buybusinessclass.com", "$viewport_width": value})
    return x.static().viewport_width


# A width as an export file writes it, as training and the fixtures read it (export_width): a missing number in any of
# the export's spellings is none, and so is a number that is not finite ("1e400", "inf"), which the ONNX adapters read
# as missing when they score: no model is trained on a width scoring never gives, and no fixture holds a number JSON
# cannot write. A number is that number, in whole pixels cut toward zero, as scoring reads it (Visit.static,
# gen3_tracker.js staticOf): "390.5" was 390.5 in training and 390 in scoring (CodeRabbit #321); anything else stops the
# run. train.py, train_final.py and tests/make_fixtures.py read the column through it (CodeRabbit #321)
def export_width_of(text):
    try:
        return export_width(text)
    except ValueError:
        return "stopped"


GEN3 = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
READERS = {}
for name in ("train.py", "train_final.py", os.path.join("tests", "make_fixtures.py"), "build_vocab.py"):
    with open(os.path.join(GEN3, name), encoding="utf-8") as fh:
        READERS[name] = fh.read()
export_width_ok = (all(export_width_of(t) is None for t in ("", "\\N", "null", "NULL", "1e400", "-1e400", "inf", "nan"))
                   # one a float32 cannot hold, which the ONNX adapters read as missing; the largest it can, kept
                   # (CodeRabbit #321)
                   and export_width_of("1e39") is None and export_width_of("-1e39") is None
                   and export_width_of("3.4028234663852886e38") == 3.4028234663852886e38
                   and export_width_of("390") == 390.0 and export_width_of("0") == 0.0
                   and export_width_of("390.5") == 390.0 == width_of("390.5")
                   and export_width_of("-390.5") == -390.0 and export_width_of("1920.99") == 1920.0
                   and export_width_of("abc") == "stopped"
                   and all('export_width(r["viewport_width"])' in src for name, src in READERS.items()
                           if name != "build_vocab.py")
                   # every reader of the export reads it strictly, and stops on a file cut inside a cell (above)
                   # (CodeRabbit #321)
                   and all(src.count("csv.DictReader(fh, strict=True)") == 1
                           and "except (csv.Error, EOFError, gzip.BadGzipFile, zlib.error, UnicodeDecodeError) as e:"
                           in src
                           and src.count("csv.DictReader(") == 1 for src in READERS.values()))
visit_ok = (visit_ok and export_width_ok and width_of("") is None and width_of("  ") is None and width_of(0) == 0.0
            and width_of(390) == 390.0 and width_of("390") == 390.0)
# the IP country as the export writes it, two capital letters: training stops at any other spelling, and the scorer
# refuses it, so is_us is never read off " US " or "us" (CodeRabbit #321)
country_ok = (all(country_written(c) for c in ("US", "GB", "MD"))
              and not any(country_written(c)
                          for c in (" US ", "us", "Us", "USA", "U.S.", "US\n", "", "unknown", None, 1))
              and static_features(VisitStatic(start_unix=1796585132, country="US"))["is_us"] == 1
              and static_features(VisitStatic(start_unix=1796585132, country="GB"))["is_us"] == 0
              # the rows training stops on: none in rows the export wrote, any other spelling named
              and odd_countries([{"country": c} for c in ("US", "", "GB")]) == []
              and odd_countries([{"country": c} for c in ("US", " us", "", "usa", " us")]) == [" us", "usa"])
# The contact flags as the export writes them, 0 or 1: training stops on any other value, before it takes its output
# folder (train.py) or its lock (train_final.py), each named once; a flag of 2 passes the check that each split has
# both labels by the sum, and would stop the run in the AUC, after the folder was taken. And train.py's frames hold
# the visits of its splits only, none from the end of the last one on (CodeRabbit #321)
FLAGS = {"y_form_sent": "0", "y_partial_email": "0", "y_chat_contact": "1", "y_contact_click": "0"}
TRAIN, FINAL = READERS["train.py"], READERS["train_final.py"]
labels_ok = (odd_labels([FLAGS, dict(FLAGS, y_chat_contact="0")]) == []
             and odd_labels([dict(FLAGS, y_form_sent="2"), dict(FLAGS, y_form_sent="2"), dict(FLAGS, y_contact_click="")])
             == ["y_contact_click=''", "y_form_sent='2'"]
             and odd_labels([dict(FLAGS, y_partial_email=" 1")]) == ["y_partial_email=' 1'"]
             and TRAIN.index("odd_labels(win)") < TRAIN.index("run_output.claim(OUT)")
             and FINAL.index("odd_labels(win)") < FINAL.index("run_output.claim(OUT)")
             # the export's columns, cells and bot filter checked first, by every reader of it (export_problem)
             # (CodeRabbit #321)
             and all(READERS[name].index(f"export_problem(reader.fieldnames, rows, {cols})")
                     < READERS[name].index('r["bot_rule"] == ""')
                     for name, cols in (("train.py", "TRAIN_COLUMNS"), ("train_final.py", "TRAIN_COLUMNS"),
                                        (os.path.join("tests", "make_fixtures.py"), "FEATURE_COLUMNS"),
                                        ("build_vocab.py", "VOCAB_COLUMNS")))
             and 'WINDOW_START, WINDOW_END = BOUNDS["fit"][0], BOUNDS["test"][1]' in FINAL
             and 'win = [r for r in rows if WINDOW_START <= int(r["start_unix"]) < WINDOW_END]' in FINAL
             and 'win = [r for r in rows if WINDOW_START <= int(r["start_unix"]) < WINDOW_END]' in TRAIN
             and 'WINDOW_END = max(pd.Timestamp(z, tz="UTC").timestamp() for _, z in SPLITS.values())' in TRAIN)
# A training run's output: written into <out>.partial and published as <out> in one rename once whole. A second run for
# the same <out> stops at the claim; a run that fails releases its folder, so the same <out> can be given again; an
# <out> that is there, an empty folder too, is refused at the claim and left as it was, its group and access list never
# replaced by the stage's, and one another hand made after the claim, empty or filled, is not published over, the stage
# kept for its cleanup (CodeRabbit #321). train.py writes nothing into <out> itself, and publishes after features.json
# is written and closed (run_output.py) (CodeRabbit #321)
import run_output  # noqa: E402
RUN_OUTPUT = open(os.path.join(GEN3, "run_output.py"), encoding="utf-8").read()


class FullStderr(io.TextIOBase):
    """A stderr on a file system with no space left: every write raises."""

    def write(self, text):
        raise OSError(28, "No space left on device")


def closed_stderr():
    """A stderr that was closed: print() raises ValueError."""
    gone = io.StringIO()
    gone.close()
    return gone


def cleaned_as_this_system_does(answer, stage, said=None):
    """Whether a cleanup that answered `answer` for `stage`, a stage holding files, did what this system does: removed
    it, True, where a folder opens (run_output._FD_REMOVAL); left it, False, recorded and there, said when `said` (what
    it wrote on stderr) is given, where none does (Windows), the stage then removed here, the test's own fixture, and
    dropped from the record, so the checks after it begin as they do on POSIX. The checks expected the removal on every
    system, and failed a Windows run that left the stage as it should (CodeRabbit #321, round 46)."""
    if run_output._FD_REMOVAL:
        return answer is True and not os.path.exists(stage)
    left = (answer is False and os.path.isdir(stage) and stage in run_output._claimed
            and (said is None or "removes a folder only by its path" in said))
    shutil.rmtree(stage, ignore_errors=True)
    run_output._forget(stage)
    return left


with tempfile.TemporaryDirectory() as tmp:
    out = os.path.join(tmp, "run1")
    stage = run_output.claim(out)
    try:
        run_output.claim(out)
        second = "claimed twice"
    except FileExistsError:
        second = "refused"
    with open(os.path.join(stage, "results.csv"), "w", encoding="utf-8") as fh:
        fh.write("t\n")
    with contextlib.redirect_stderr(io.StringIO()) as said_release:
        answer = run_output.release(stage)   # the run failed
    released = cleaned_as_this_system_does(answer, stage, said_release.getvalue()) and not os.path.exists(out)
    stage = run_output.claim(out)   # the same <out> given again
    os.mkdir(os.path.join(stage, "models"))
    for name in ("results.csv", os.path.join("models", "features.json")):
        with open(os.path.join(stage, name), "w", encoding="utf-8") as fh:
            fh.write("{}")
    run_output.publish(stage, out)
    published = sorted(os.listdir(out)) == ["models", "results.csv"] and not os.path.exists(stage)
    empty, late, filled = (os.path.join(tmp, n) for n in ("run2", "run3", "run4"))
    os.mkdir(empty)
    try:
        run_output.claim(empty)
        empty_refused = False
    except run_output.OutTaken as e:
        empty_refused = ("a run is published only as a new folder" in str(e) and os.listdir(empty) == []
                         and not os.path.exists(run_output.stage_of(empty)) and run_output._claimed == [])
    s3, s4 = run_output.claim(late), run_output.claim(filled)
    for folder in (s3, s4):
        with open(os.path.join(folder, "results.csv"), "w", encoding="utf-8") as fh:
            fh.write("t\n")
    os.mkdir(late)   # another hand, after the claim: an empty folder
    os.mkdir(filled)   # ... and one with a file of its own
    with open(os.path.join(filled, "theirs"), "w", encoding="utf-8") as fh:
        fh.write("x")
    kept, left_cleaned = True, True
    for folder, its_stage, inside in ((late, s3, []), (filled, s4, ["theirs"])):
        try:
            run_output.publish(its_stage, folder)
            kept = False
        except FileExistsError:
            kept = (kept and os.listdir(folder) == inside and os.listdir(its_stage) == ["results.csv"]
                    and its_stage in run_output._claimed)
        # the stage, which holds a file, cleaned as this system does: removed where a folder opens, left and said where
        # none does (Windows), the test's fixture then removed here; left recorded there, it stayed for the checks after
        # it (CodeRabbit #321, round 47)
        with contextlib.redirect_stderr(io.StringIO()) as said_left:
            left_cleaned = (cleaned_as_this_system_does(run_output.release(its_stage), its_stage, said_left.getvalue())
                            and left_cleaned)
    # ... and a folder another hand makes at <out> as the rename runs, after every look before it, empty or not: the
    # rename refuses it in the same step, FileExistsError, and that folder keeps its inode, its mode and what it holds,
    # the stage left for its cleanup. A folder made first for the rename to take the place of left a moment in which another hand that can
    # write the parent could put a folder of its own there, which the rename replaced (run_output._rename_new)
    # (CodeRabbit #321). A kernel or file system with no such rename (EINVAL, ENOSYS) raises NotNew, and any other
    # failure the rename's own error, nothing renamed and no <out> made; a system with no such rename at all refuses
    # the claim, and no stage is made (CodeRabbit #321). Where a rename takes no folder's place (Windows), os.rename()
    # refuses a destination that is there (below)
    swap_ok = True
    if run_output._RENAME_REPLACES_EMPTY:
        real_no_replace, theirs_made = run_output._NO_REPLACE, {}

        def theirs_first(filled):
            """The no-replace rename, another hand's folder made at the destination first: an empty one, as one put in
            the place of a folder the run made for its rename to take was (CodeRabbit #321), or one `filled` with a
            file of theirs."""
            def call(src, dst):
                os.mkdir(dst, 0o750)
                if filled:
                    with open(os.path.join(os.fsdecode(dst), "theirs"), "w", encoding="utf-8") as fh:
                        fh.write("x")
                made = os.stat(dst)
                theirs_made[os.path.basename(os.fsdecode(dst))] = (made.st_ino, made.st_mode)
                return real_no_replace(src, dst)
            return call

        def fails_with(err):
            """A no-replace rename that fails with errno `err`, renaming nothing."""
            def call(src, dst):
                ctypes.set_errno(err)
                return -1
            return call

        swap_seen = []
        for name, call in (("run5e", theirs_first(False)), ("run5", theirs_first(True)), ("run6", fails_with(errno.EINVAL)),
                           ("run7", fails_with(errno.ENOSYS)), ("run8", fails_with(errno.EXDEV))):
            target = os.path.join(tmp, name)
            its_stage = run_output.claim(target)
            run_output._NO_REPLACE = call
            try:
                run_output.publish(its_stage, target)
                swap_seen.append(None)
            except (OSError, run_output.NotNew) as e:
                there = os.stat(target) if os.path.lexists(target) else None
                swap_seen.append((type(e).__name__, getattr(e, "errno", None),
                                  ((there.st_ino, there.st_mode) == theirs_made.get(name), os.listdir(target))
                                  if there else None, its_stage in run_output._claimed and os.listdir(its_stage) == []))
            finally:
                run_output._NO_REPLACE = real_no_replace
            run_output.release(its_stage)
        run_output._NO_REPLACE = None
        try:
            run_output.claim(os.path.join(tmp, "run9"))
            none_refused = False
        except run_output.NotNew as e:
            none_refused = ("renameat2 or renamex_np" in str(e) and run_output._claimed == []
                            and not os.path.exists(run_output.stage_of(os.path.join(tmp, "run9"))))
        finally:
            run_output._NO_REPLACE = real_no_replace
        swap_ok = (swap_seen == [("FileExistsError", errno.EEXIST, (True, []), True),
                                 ("FileExistsError", errno.EEXIST, (True, ["theirs"]), True),
                                 ("NotNew", None, None, True), ("NotNew", None, None, True),
                                 ("OSError", errno.EXDEV, None, True)] and none_refused)
    # ... and only the folder this process made at the stage's name is published (CodeRabbit #321, round 46): one a
    # recovery or another hand put there since, the run's own moved aside, raises NotOurs before the rename, and both
    # are left as they are; so does a stage this process has no record of. One put there between the look and the
    # rename is renamed, and NotOurs raised once <out> is looked at again, nothing moved: a rename back took to the
    # stage's name whatever was at <out> then, which a recovery may have put there since (CodeRabbit #321, round 47).
    # Each with descriptors (POSIX) and without them, a folder looked at by its path (Windows)
    ours_seen = {}
    open_fds = (lambda: len(os.listdir("/proc/self/fd"))) if os.path.isdir("/proc/self/fd") else (lambda: 0)
    fds_before = open_fds()
    for fd_on in ((True, False) if run_output._FD_REMOVAL else (False,)):
        real_fd = run_output._FD_REMOVAL
        run_output._FD_REMOVAL = fd_on
        try:
            for how in ("before", "unrecorded", "between"):
                if how.startswith("between") and not run_output._RENAME_REPLACES_EMPTY:
                    continue
                target = os.path.join(tmp, f"ours-{how}-{fd_on}")
                aside = target + "-aside"
                if how == "unrecorded":
                    its_stage = run_output.stage_of(target)
                    os.mkdir(its_stage, 0o700)
                else:
                    its_stage = run_output.claim(target)
                with open(os.path.join(its_stage, "results.csv"), "w", encoding="utf-8") as fh:
                    fh.write("t\n")

                def theirs_at_stage():
                    """The run's stage moved aside, and another hand's folder at its name, with a file of theirs."""
                    os.rename(its_stage, aside)
                    os.mkdir(its_stage, 0o750)
                    with open(os.path.join(its_stage, "theirs"), "w", encoding="utf-8") as fh:
                        fh.write("x")

                if how == "before":
                    theirs_at_stage()
                real_no_replace, calls = run_output._NO_REPLACE, []
                if how.startswith("between"):
                    def swapped(src, dst):
                        """The no-replace rename, counted, the stage swapped before its first call."""
                        calls.append(os.fsdecode(src))
                        if len(calls) == 1:
                            theirs_at_stage()
                        return real_no_replace(src, dst)
                    run_output._NO_REPLACE = swapped
                said = io.StringIO()
                try:
                    with contextlib.redirect_stderr(said):
                        run_output.publish(its_stage, target)
                    result = "published"
                except run_output.NotOurs as e:
                    result = ("NotOurs", "nothing is moved" in str(e), "made no stage there" in str(e))
                finally:
                    run_output._NO_REPLACE = real_no_replace
                at_stage = sorted(os.listdir(its_stage)) if os.path.isdir(its_stage) else None
                at_out = sorted(os.listdir(target)) if os.path.isdir(target) else None
                at_aside = sorted(os.listdir(aside)) if os.path.isdir(aside) else None
                # the stage still recorded for its cleanup: a name of its own, as `kept` above is the verdict that
                # a folder at <out> keeps what it holds, which output_ok reads (CodeRabbit #321, round 47)
                recorded = its_stage in run_output._claimed
                run_output.release(its_stage)
                ours_seen[(how, fd_on)] = (result, at_stage, at_out, at_aside, recorded,
                                           os.path.isdir(its_stage) and os.listdir(its_stage) == at_stage, len(calls))
        finally:
            run_output._FD_REMOVAL = real_fd
    # (the result, what the stage's name, <out> and the aside hold, the stage recorded, the stage's name as it was once
    # released, the renames made)
    ours_want = {
        "before": (("NotOurs", False, False), ["theirs"], None, ["results.csv"], True, True, 0),
        "unrecorded": (("NotOurs", False, True), ["results.csv"], None, None, False, True, 0),
        "between": (("NotOurs", True, False), None, ["theirs"], ["results.csv"], True, False, 1),
    }
    # ... every descriptor the publication opened closed again, published or not
    ours_ok = (bool(ours_seen) and all(v == ours_want[how] for (how, _fd), v in ours_seen.items())
               and open_fds() == fds_before)
    # ... and a look at <out> after the rename that fails is tried once more: once, and the run is published as it is
    # otherwise; twice, and Unconfirmed is raised, the run not counted as published, its access left its owner's alone,
    # and what is at <out> left there, the run's cleanup removing nothing of it. Before, a look that failed was said and
    # the run went on as published, its access set (CodeRabbit #321, round 47). Each with descriptors and without them
    unconfirmed_seen = {}
    real_seen = run_output._folder_seen
    for fd_on in ((True, False) if run_output._FD_REMOVAL else (False,)):
        real_fd = run_output._FD_REMOVAL
        run_output._FD_REMOVAL = fd_on
        try:
            for fails in (1, 2):
                target = os.path.join(tmp, f"look-{fails}-{fd_on}")
                its_stage = run_output.claim(target)
                with open(os.path.join(its_stage, "results.csv"), "w", encoding="utf-8") as fh:
                    fh.write("t\n")
                left = [fails]

                def flaky(path, target=target, left=left):
                    """The look at <out> failing as often as `left` says, EIO; any other look as it is."""
                    if os.path.normpath(path) == target and left[0] > 0:
                        left[0] -= 1
                        raise OSError(errno.EIO, "Input/output error", path)
                    return real_seen(path)

                run_output._folder_seen = flaky
                said = io.StringIO()
                try:
                    with contextlib.redirect_stderr(said):
                        run_output.publish(its_stage, target)
                    result = "published"
                except run_output.Unconfirmed as e:
                    result = ("Unconfirmed", e.errno == errno.EIO, "may be published there" in str(e))
                finally:
                    run_output._folder_seen = real_seen
                recorded = its_stage in run_output._claimed
                with contextlib.redirect_stderr(io.StringIO()):
                    cleaned = run_output.release_claimed()
                mode = stat.S_IMODE(os.stat(target).st_mode) if os.path.isdir(target) else None
                unconfirmed_seen[(fails, fd_on)] = (
                    result, recorded, cleaned, sorted(os.listdir(target)) if os.path.isdir(target) else None,
                    os.path.exists(its_stage),
                    None if os.name != "posix" else mode == (0o700 if fails == 2 or not fd_on
                                                             else run_output._NEW_FOLDER_MODE & 0o7777))
        finally:
            run_output._FD_REMOVAL = real_fd
    posix_mode = True if os.name == "posix" else None
    unconfirmed_ok = (bool(unconfirmed_seen) and all(
        v == (("published", False, True, ["results.csv"], False, posix_mode) if fails == 1 else
              (("Unconfirmed", True, True), True, True, ["results.csv"], False, posix_mode))
        for (fails, _fd), v in unconfirmed_seen.items()))
    # ... and the published folder's access is set through the folder the rename published: one another hand puts at
    # <out> after the rename, the run's own moved aside, or a link there to a folder of theirs, keeps its own mode, and
    # the run's folder takes the new folder's mode where it is (CodeRabbit #321, round 46)
    # ... and so without descriptors (a POSIX system where folders do not open so, _FD_REMOVAL off): no access is set
    # by name, and the run stays its owner's alone, said; a folder or link put at <out> then took the access (CodeRabbit
    # #321, round 47)
    through_seen = {}
    if os.name == "posix":
        real_check = run_output._check_published
        for fd_on in ((True, False) if run_output._FD_REMOVAL else (False,)):
            real_fd = run_output._FD_REMOVAL
            run_output._FD_REMOVAL = fd_on
            try:
                for how in ("folder", "link"):
                    target = os.path.join(tmp, f"through-{how}-{fd_on}")
                    its_stage = run_output.claim(target)
                    moved, decoy = target + "-moved", os.path.join(tmp, f"decoy-{how}-{fd_on}")
                    os.mkdir(decoy, 0o700)

                    def then_swapped(*args, how=how, target=target, moved=moved, decoy=decoy):
                        """The check after the rename, then the published folder moved aside and another thing at
                        <out>."""
                        real_check(*args)
                        os.rename(target, moved)
                        if how == "folder":
                            os.rename(decoy, target)
                        else:
                            os.symlink(decoy, target)

                    run_output._check_published = then_swapped
                    said = io.StringIO()
                    try:
                        with contextlib.redirect_stderr(said):
                            run_output.publish(its_stage, target)
                    finally:
                        run_output._check_published = real_check
                    theirs = target if how == "folder" else decoy
                    through_seen[(how, fd_on)] = (
                        stat.S_IMODE(os.stat(moved).st_mode)
                        == (run_output._NEW_FOLDER_MODE & 0o7777 if fd_on else 0o700),
                        stat.S_IMODE(os.stat(theirs).st_mode) == 0o700,
                        ("this system opens no folder to set its access through" in said.getvalue()) == (not fd_on))
            finally:
                run_output._FD_REMOVAL = real_fd
        through_ok = bool(through_seen) and all(v == (True, True, True) for v in through_seen.values())
    else:
        through_ok = True
    # ... and a stage open whose look (fstat) fails: publish() closes the descriptor it opened and raises that error,
    # nothing renamed, where before it left the descriptor open; release() says it, removes nothing, gives False and
    # keeps the stage recorded, where before the error took the place of the run's own; the cleanup then looks again,
    # and removes it (CodeRabbit #321, round 48). Controls: a look that does not fail publishes, and removes
    look_fails_seen = {}
    if run_output._FD_REMOVAL:
        real_fstat = os.fstat
        for step in ("publish", "release", "neither"):
            target = os.path.join(tmp, f"fstat-{step}")
            its_stage = run_output.claim(target)
            with open(os.path.join(its_stage, "results.csv"), "w", encoding="utf-8") as fh:
                fh.write("t\n")
            fds_then = open_fds()
            failing = [step != "neither"]

            def fstat_once(fd, failing=failing):
                """The first look at an open folder failing, EIO, when `failing` says so; any other as it is."""
                if failing[0] and isinstance(fd, int):
                    failing[0] = False
                    raise OSError(errno.EIO, "Input/output error")
                return real_fstat(fd)

            said = io.StringIO()
            result = None
            os.fstat = fstat_once if step in ("publish", "neither") else real_fstat
            try:
                if step != "release":
                    with contextlib.redirect_stderr(said):
                        run_output.publish(its_stage, target)
                    result = "published"
            except OSError as e:
                result = ("raised", e.errno)
            finally:
                os.fstat = real_fstat
            after_publish = (open_fds() == fds_then, its_stage in run_output._claimed)
            if step == "release":
                os.fstat = fstat_once
                try:
                    with contextlib.redirect_stderr(said):
                        first = run_output.release(its_stage)
                except OSError as e:
                    first = ("raised", e.errno)
                finally:
                    os.fstat = real_fstat
                result = (first, its_stage in run_output._claimed, os.listdir(its_stage) == ["results.csv"],
                          "could not be removed in full" in said.getvalue() and "Input/output error" in said.getvalue())
            with contextlib.redirect_stderr(io.StringIO()):
                cleaned = run_output.release_claimed()
            look_fails_seen[step] = (result, after_publish, cleaned, os.path.exists(its_stage),
                                     os.path.isdir(target), open_fds() == fds_then)
        look_fails_ok = look_fails_seen == {
            "publish": (("raised", errno.EIO), (True, True), True, False, False, True),
            "release": ((False, True, True, True), (True, True), True, False, False, True),
            "neither": ("published", (True, False), True, False, True, True),
        }
    else:
        look_fails_ok = True
    # ... and a descriptor whose close fails (EIO, which Linux may give once the descriptor is gone) takes the place of
    # no error and stops no removal: publish() refused by an <out> made since the claim raises FileExistsError, a stage
    # that is not this run's NotOurs, each with the close's error said; a folder in the stage, and the stage itself, are
    # removed all the same, the close said, and release() gives True. Before, the close's error was raised in place of
    # the run's own, or stopped the removal and release() with it (CodeRabbit #321, round 52). Linux's /proc names the
    # folder each descriptor is of; run where it is there
    close_seen = {}
    if run_output._FD_REMOVAL and os.path.isdir("/proc/self/fd"):
        real_close = os.close

        def closing_fails(folders):
            """os.close() that closes, then raises EIO, for a descriptor of one of `folders`; any other as it is."""
            def close(fd):
                try:
                    of = os.readlink(f"/proc/self/fd/{fd}")
                except OSError:   # noqa: silent — a descriptor /proc cannot name is none of `folders`
                    of = None
                real_close(fd)
                if of in folders:
                    raise OSError(errno.EIO, "Input/output error")
            return close

        def failing_close(folders, run):
            """(what `run`() gave or raised, what was said) with the closes of `folders` failing."""
            said = io.StringIO()
            os.close = closing_fails({os.path.realpath(f) for f in folders})
            try:
                with contextlib.redirect_stderr(said):
                    try:
                        got = ("gave", run())
                    except Exception as e:   # noqa: silent — the error raised is what this case reads
                        got = ("raised", type(e).__name__)
            finally:
                os.close = real_close
            return got, "did not close: [Errno 5] Input/output error" in said.getvalue()

        fds_then = open_fds()
        taken_target = os.path.join(tmp, "close-taken")
        taken_stage = run_output.claim(taken_target)
        os.mkdir(taken_target)   # an <out> made since the claim
        close_seen["publish"] = failing_close([taken_stage], lambda: run_output.publish(taken_stage, taken_target))
        with contextlib.redirect_stderr(io.StringIO()):
            run_output.release(taken_stage)
        other_stage = run_output.claim(os.path.join(tmp, "close-other"))
        close_seen["not ours"] = failing_close([other_stage], lambda: run_output._hold_own(other_stage, (0, 0)))
        nested_stage = run_output.claim(os.path.join(tmp, "close-nested"))
        os.mkdir(os.path.join(nested_stage, "models"))
        with open(os.path.join(nested_stage, "models", "m.txt"), "w", encoding="utf-8") as fh:
            fh.write("x")
        close_seen["nested"] = failing_close([os.path.join(nested_stage, "models")],
                                             lambda: run_output.release(nested_stage)) + (os.path.exists(nested_stage),)
        root_stage = run_output.claim(os.path.join(tmp, "close-root"))
        with open(os.path.join(root_stage, "results.csv"), "w", encoding="utf-8") as fh:
            fh.write("t\n")
        close_seen["root"] = failing_close([root_stage], lambda: run_output.release(root_stage)) + (
            os.path.exists(root_stage),)
        with contextlib.redirect_stderr(io.StringIO()):
            run_output.release(other_stage)
        close_ok = (close_seen == {"publish": (("raised", "FileExistsError"), True),
                                   "not ours": (("raised", "NotOurs"), True),
                                   "nested": (("gave", True), True, False), "root": (("gave", True), True, False)}
                    and open_fds() == fds_then)
    else:
        close_ok = True
    print(f"a descriptor whose close fails takes the place of no error and stops no removal: {close_seen or 'skipped'}")
    after_claim = TRAIN[TRAIN.index("run_output.claim(OUT)"):]
    output_ok = (second == "refused" and released and published and empty_refused and kept and left_cleaned and swap_ok
                 and ours_ok and unconfirmed_ok and through_ok and look_fails_ok and close_ok
                 and "os.path.join(OUT" not in after_claim
                 and after_claim.index('run_output.makedir(os.path.join(STAGE, "models"))')
                 < after_claim.index('json.dump({"vocab_file"') < after_claim.index("run_output.publish(STAGE, OUT)")
                 and "except BaseException:\n    run_output.release_claimed()" in after_claim
                 # the claim inside the scope that removes the stage (CodeRabbit #321)
                 and "try:\n    try:\n        STAGE = run_output.claim(OUT)" in TRAIN
                 # a run that published <out_dir> after the check stops this one with the check's message, not a
                 # traceback (CodeRabbit #321)
                 and "    except run_output.OutTaken:\n        sys.exit(f\"{OUT} is there already: give each run a new "
                     "directory" in TRAIN
                 and all(text.count('sys.exit(f"{OUT} is there already: give each run a new directory, one not made '
                                    'yet') == 2 for text in (TRAIN, FINAL))
                 # ... and a system with no rename that refuses a folder there stops the run at its claim, before it
                 # trains, with that said, not a traceback (CodeRabbit #321)
                 and all(text.count("    except run_output.NotNew as e:") == 1
                         and text.index("STAGE = run_output.claim(OUT)") < text.index("except run_output.NotNew")
                         < text.index("for t in MOMENTS:", text.index("STAGE = run_output.claim(OUT)"))
                         for text in (TRAIN, FINAL))
                 # ... and so does a Windows Python that makes no folder its owner's alone, or a stage that took
                 # entries letting others in (macOS), the message whole: on 6db7112 both said to train with a newer
                 # Python, which mends no access list (CodeRabbit #321)
                 and all(text.count("    except run_output.NotPrivate as e:") == 1
                         and text.index("STAGE = run_output.claim(OUT)") < text.index("except run_output.NotPrivate")
                         < text.index("for t in MOMENTS:", text.index("STAGE = run_output.claim(OUT)"))
                         and text.count('sys.exit(f"{e}; nothing was written")') == 1
                         and "train with Python" not in text for text in (TRAIN, FINAL))
                 # ... and a stage whose identity cannot be read stops the run at its claim with that said, the
                 # stage left to its cleanup, which says it is left (CodeRabbit #321, round 44)
                 and all(text.count("    except run_output.Unverified as e:") == 1
                         and text.count("        sys.exit(str(e))   # what to do is in the message") == 1
                         and text.index("STAGE = run_output.claim(OUT)") < text.index("except run_output.Unverified")
                         < text.index("for t in MOMENTS:", text.index("STAGE = run_output.claim(OUT)"))
                         for text in (TRAIN, FINAL))
                 and TRAIN.index("run_output.reserved(OUT)") < TRAIN.index("VOCAB = json.load"))
# ... a name that ends in ".partial" is a stage's, never a run's output; a stage another run made is never this run's
# to remove; a run that makes its stage after another run published the same <out> stops there, its stage removed; a
# Ctrl-C while the stage is made is held until the stage is this run's, so the run's cleanup removes it; and what the
# cleanup cannot remove is reported on stderr with the stage's path, the run's own error still the one raised
# (CodeRabbit #321)
with tempfile.TemporaryDirectory() as tmp:
    try:
        run_output.claim(os.path.join(tmp, "run.partial"))
        reserved_ok = False
    except ValueError:
        reserved_ok = not os.path.exists(os.path.join(tmp, "run.partial.partial"))
    reserved_ok = (reserved_ok and run_output.reserved(os.path.join(tmp, "x.partial"))
                   and not run_output.reserved(os.path.join(tmp, "x"))
                   # in any case: on a volume that ignores it, "run.PARTIAL" is the stage "run.partial"; a name that
                   # only holds the word is no stage's (CodeRabbit #321)
                   and run_output.reserved(os.path.join(tmp, "run.PARTIAL"))
                   and run_output.reserved(os.path.join(tmp, "Run.Partial", "child"))
                   and not run_output.reserved(os.path.join(tmp, "partial-runs", "run")))
    # ... nor is a folder inside a stage, which the cleanup of the run that owns that stage removes; a folder beside
    # one is (CodeRabbit #321)
    try:
        run_output.claim(os.path.join(tmp, "run.partial", "child"))
        reserved_ok = False
    except ValueError:
        reserved_ok = (reserved_ok and not os.path.exists(os.path.join(tmp, "run.partial"))
                       and run_output.reserved(os.path.join(tmp, "run.partial", "child", "deeper"))
                       and not run_output.reserved(os.path.join(tmp, "run2", "child")))
    # A symbolic link needs a privilege on Windows (Developer Mode, or SeCreateSymbolicLinkPrivilege): where none can be
    # made, the cases below that make one are left out, and every other case runs; os.symlink() raised there, and the
    # test stopped before the rest (CodeRabbit #321)
    probe = os.path.join(tmp, "link-probe")
    try:
        os.symlink(tmp, probe, target_is_directory=True)   # a folder's link, as the cases below make (round 48)
        LINKS = True
        os.unlink(probe)
    except (OSError, NotImplementedError):   # no link can be made here: those cases are left out
        LINKS = False
    resolved_ok = ("OUT = run_output.destination(sys.argv[2])" in TRAIN
                   and "OUT = run_output.destination(sys.argv[3])" in FINAL
                   and all(text.count("except run_output.NoParent as e:   # a file named in the path, before training")
                           == 1 and text.index("run_output.NoParent as e:   # a file named")
                           < text.index("run_output.taken(OUT)") for text in (TRAIN, FINAL)))

    def resolved(given):
        try:
            return run_output.destination(given)
        except run_output.NoParent as e:
            return e

    # <out> as the system resolves it (destination): "link/../run", the link to other/nested, is other/run, where the
    # checks look and where the run is published, not "run" beside the link (CodeRabbit #321)
    if LINKS:
        os.makedirs(os.path.join(tmp, "other", "nested"))
        os.symlink(os.path.join(tmp, "other", "nested"), os.path.join(tmp, "link"))
        given = os.path.join(tmp, "link", "..", "runl")
        dest = run_output.destination(given)
        linked = run_output.claim(dest)
        with open(os.path.join(linked, "results.csv"), "w", encoding="utf-8") as fh:
            fh.write("t\n")
        run_output.publish(linked, dest)
        resolved_ok = (resolved_ok and dest == os.path.join(os.path.realpath(tmp), "other", "runl")
                       and os.listdir(os.path.join(tmp, "other", "runl")) == ["results.csv"]
                       and not os.path.exists(os.path.join(tmp, "runl")) and resolved(given) == dest)
    # ... and a file named in the path before more of it is refused before anything is resolved or made: the system
    # refuses "input.csv/../run", which realpath() alone read as "run" beside the file, and "input.csv/", the file named
    # as a folder, whose last name, empty, no stat looks at; a folder not made yet is taken (CodeRabbit #321)
    with open(os.path.join(tmp, "input.csv"), "w", encoding="utf-8") as fh:
        fh.write("k\n")
    through_file = [resolved(os.path.join(tmp, "input.csv", *rest)) for rest in (("..", "runf"), ("runf",), ("",))]
    # ... and a ".." after a name not there yet, which the system cannot go back from, where realpath() read
    # "missing/../input.csv/../run" as "run" (CodeRabbit #321)
    back_past = resolved(os.path.join(tmp, "missing", "..", "input.csv", "..", "runm"))
    try:
        run_output.claim(run_output.destination(os.path.join(tmp, "input.csv")))
        file_claim = None
    except run_output.OutTaken as e:
        file_claim = e
    resolved_ok = (resolved_ok and all(isinstance(r, run_output.NoParent) and "input.csv" in str(r) for r in through_file)
                   and isinstance(file_claim, run_output.OutTaken)
                   and not os.path.exists(os.path.join(tmp, "input.csv" + run_output.SUFFIX))
                   and not os.path.exists(os.path.join(tmp, "runf"))
                   and resolved(os.path.join(tmp, "not-made", "yet", "run")) == os.path.join(os.path.realpath(tmp),
                                                                                       "not-made", "yet", "run")
                   and isinstance(back_past, run_output.NoParent) and "missing" in str(back_past)
                   and not os.path.exists(os.path.join(tmp, "runm")))
    if LINKS:
        # ... and a link that leads to itself, which the system cannot follow and realpath() passes over: NoParent, not
        # the OSError of the look, which the trainers would meet as a traceback (CodeRabbit #321)
        loop = os.path.join(tmp, "loop")
        os.symlink(loop, loop)
        looped = resolved(os.path.join(loop, "run"))
        # ... also when <out> itself is that link: NoParent before claim() makes a stage, where realpath() gave the
        # link's path, which taken() read as free, and the run trained before its rename failed; a link to a name not
        # made yet is the run's to make, and a file given as <out> is taken (OutTaken, above) (CodeRabbit #321)
        loop_out = resolved(loop)
        os.symlink(os.path.join(tmp, "made-later"), os.path.join(tmp, "to-later"))
        try:
            run_output.claim(loop)
            loop_claim = None
        except run_output.NoParent as e:
            loop_claim = e
        resolved_ok = (resolved_ok and isinstance(looped, run_output.NoParent) and loop in str(looped)
                       and isinstance(loop_out, run_output.NoParent) and loop in str(loop_out)
                       and isinstance(loop_claim, run_output.NoParent) and not os.path.exists(loop + run_output.SUFFIX)
                       and resolved(os.path.join(tmp, "to-later")) == os.path.join(os.path.realpath(tmp), "made-later"))
        # ... and a link the look cannot follow, to "missing/../runq": its target is walked in its place, as the system
        # walks it, and the ".." after the name not there raises NoParent, as <out> or before more of the path;
        # realpath() read the link as "runq" beside it, a folder the link does not lead to, where the run was published
        # (CodeRabbit #321). Controls: a link to that link to a name not made yet leads to that name; a link gone since
        # the look, and more links in a row than the look follows, raise NoParent
        os.symlink(os.path.join("missing", "..", "runq"), os.path.join(tmp, "via-missing"))
        via_missing = [resolved(os.path.join(tmp, "via-missing", *rest)) for rest in ((), ("deeper",))]
        os.symlink("to-later", os.path.join(tmp, "to-to-later"))
        real_readlink = os.readlink

        def readlink_gone(path, *args, **kwargs):
            raise FileNotFoundError(2, "No such file or directory", str(path))

        os.readlink = readlink_gone
        try:
            gone_link = resolved(os.path.join(tmp, "to-later"))
        finally:
            os.readlink = real_readlink
        real_max_links = run_output._MAX_LINKS
        run_output._MAX_LINKS = 1
        try:
            too_many = resolved(os.path.join(tmp, "to-to-later"))
            one_link = resolved(os.path.join(tmp, "to-later"))
        finally:
            run_output._MAX_LINKS = real_max_links
        later = os.path.join(os.path.realpath(tmp), "made-later")
        resolved_ok = (resolved_ok and all(isinstance(r, run_output.NoParent) and "missing" in str(r) for r in via_missing)
                       and not os.path.exists(os.path.join(tmp, "runq"))
                       and resolved(os.path.join(tmp, "to-to-later")) == later
                       and isinstance(gone_link, run_output.NoParent) and "to-later" in str(gone_link)
                       and isinstance(too_many, run_output.NoParent) and "links in a row" in str(too_many)
                       and one_link == later)
    # ... the link cases run where the test runs in CI (Linux), and on any system that can make a link
    resolved_ok = resolved_ok and (LINKS or os.name == "nt")
    theirs = run_output.stage_of(os.path.join(tmp, "a"))
    os.mkdir(theirs)
    try:
        run_output.claim(os.path.join(tmp, "a"))
        others_ok = False
    except FileExistsError:
        others_ok = run_output.release_claimed() and os.path.isdir(theirs)
    done = os.path.join(tmp, "b")
    os.mkdir(done)
    with open(os.path.join(done, "results.csv"), "w", encoding="utf-8") as fh:
        fh.write("t\n")
    try:
        run_output.claim(done)
        taken_ok = False
    except run_output.OutTaken:
        taken_ok = not os.path.exists(run_output.stage_of(done)) and os.listdir(done) == ["results.csv"]
    real_mkdir = os.mkdir

    # The Ctrl-C of these checks is raised in this process with signal.raise_signal, which runs the SIGINT handler on
    # every system: os.kill(os.getpid(), SIGINT) ends the process on Windows, before the run's report (CodeRabbit #321)
    def mkdir_then_ctrl_c(path, *args, **kwargs):
        real_mkdir(path, *args, **kwargs)
        if str(path).endswith(run_output.SUFFIX):
            signal.raise_signal(signal.SIGINT)

    # a handler of the test's own, not Python's, so the one put back is told from Python's default (CodeRabbit #321)
    def own_handler(signum, frame):
        raise KeyboardInterrupt

    python_handler = signal.signal(signal.SIGINT, own_handler)
    before_claim = signal.getsignal(signal.SIGINT)
    os.mkdir = mkdir_then_ctrl_c
    # ... under a umask of 0777: the stage is its owner's to open (0700) by the time the Ctrl-C is raised, so its
    # cleanup can remove it; on 6db7112 it was left 0000 (CodeRabbit #321). The mode is checked, not the removal: root
    # removes whatever it is
    whole_mask = os.umask(0o777)
    try:
        run_output.claim(os.path.join(tmp, "c"))
        interrupted = False
    except KeyboardInterrupt:
        interrupted = True
    finally:
        os.mkdir = real_mkdir
        os.umask(whole_mask)
    c_stage = run_output.stage_of(os.path.join(tmp, "c"))
    interrupted_mode = stat.S_IMODE(os.stat(c_stage).st_mode) if os.path.isdir(c_stage) else None
    ctrl_c_ok = (interrupted and (os.name != "posix" or interrupted_mode == 0o700) and run_output.release_claimed()
                 and not os.path.exists(c_stage) and signal.getsignal(signal.SIGINT) is before_claim)

    # ... and one that comes as a folder <out> is to be in is made waits until that folder is its owner's to write in:
    # under a umask of 0200 it was left 0577, with no stage to clean up, and the next run could make no stage in it
    # (CodeRabbit #321). Control: that run claims
    def parent_then_ctrl_c(path, *args, **kwargs):
        real_mkdir(path, *args, **kwargs)
        if os.path.basename(str(path)) == "made-first":
            signal.raise_signal(signal.SIGINT)

    os.mkdir, write_mask = parent_then_ctrl_c, os.umask(0o200)
    try:
        run_output.claim(os.path.join(tmp, "made-first", "run"))
        parent_interrupted = False
    except KeyboardInterrupt:
        parent_interrupted = True
    finally:
        os.mkdir = real_mkdir
        os.umask(write_mask)
    made_first = os.path.join(tmp, "made-first")
    first_mode = stat.S_IMODE(os.stat(made_first).st_mode) if os.path.isdir(made_first) else None
    rerun_stage = run_output.claim(os.path.join(made_first, "run"))
    ctrl_c_ok = (ctrl_c_ok and parent_interrupted and (os.name != "posix" or first_mode == 0o777)
                 and run_output._claimed == [rerun_stage] and run_output.release_claimed()
                 and signal.getsignal(signal.SIGINT) is before_claim)
    # ... and a Ctrl-C held while the block raises gives way to the block's own error, the handler put back
    # (run_output.sigint_held) (CodeRabbit #321)
    try:
        with run_output.sigint_held():
            signal.raise_signal(signal.SIGINT)
            raise RuntimeError("the block's own error")
    except RuntimeError as e:
        ctrl_c_ok = ctrl_c_ok and str(e) == "the block's own error" and signal.getsignal(signal.SIGINT) is before_claim
    except KeyboardInterrupt:
        ctrl_c_ok = False
    # ... and one that comes between the rename that publishes a run and its stage's leaving the record is held until
    # both are done: the run is published, and its cleanup leaves alone a stage of that name another run has made since
    # (run_output.publish) (CodeRabbit #321). It came once the run was published: publish() returns, and says so on
    # stderr, so the run ends as published; on 20bf490 it raised, the run read as stopped, and a rerun given that <out>
    # found it taken (CodeRabbit #321)
    real_rename_new = run_output._rename_new

    def rename_then_ctrl_c(src, dst):
        """The rename that publishes the run (run_output._rename_new), then a Ctrl-C."""
        real_rename_new(src, dst)
        signal.raise_signal(signal.SIGINT)

    e_out = os.path.join(tmp, "e")
    e_stage = run_output.claim(e_out)
    run_output._rename_new = rename_then_ctrl_c
    said = io.StringIO()
    try:
        with contextlib.redirect_stderr(said):
            run_output.publish(e_stage, e_out)
        published_whole = True
    except KeyboardInterrupt:
        published_whole = False
    finally:
        run_output._rename_new = real_rename_new
    unrecorded = e_stage not in run_output._claimed
    os.mkdir(e_stage)   # another run's stage of that name, made since
    ctrl_c_ok = (ctrl_c_ok and published_whole and "the run is published whole" in said.getvalue() and unrecorded
                 and os.path.isdir(e_out) and run_output.release_claimed() and os.path.isdir(e_stage)
                 and signal.getsignal(signal.SIGINT) is before_claim)
    os.rmdir(e_stage)
    # ... and a second Ctrl-C while that is said, and one that comes as the hold ends, its handler put back: publish()
    # still returns, the run published and said to be; on c3217d6 the word came after the hold, and a Ctrl-C then
    # ended the published run as a stopped one (CodeRabbit #321, round 43). Control: one that comes before the hold is
    # raised, nothing is published, and the run's cleanup removes the stage
    real_say, real_held = run_output._say, run_output.sigint_held

    def say_then_ctrl_c(message):
        if "published whole" in message:
            signal.raise_signal(signal.SIGINT)
        real_say(message)

    @contextlib.contextmanager
    def ctrl_c_at(when):
        """The hold, with a Ctrl-C raised as Python raises one that comes with no hold on: "before" it, or "after" it
        has put the handler back."""
        if when == "before":
            raise KeyboardInterrupt
        with real_held(reraise=False) as held:
            yield held
        raise KeyboardInterrupt

    def ctrl_c_published(name, rename_ctrl_c, say=None, held=None):
        """publish() of a claimed run with those Ctrl-Cs: whether it returned, what it said, and whether the run is
        published, its stage recorded still."""
        p_out = os.path.join(tmp, name)
        p_stage = run_output.claim(p_out)
        run_output._rename_new = rename_then_ctrl_c if rename_ctrl_c else real_rename_new
        run_output._say, run_output.sigint_held = say or real_say, held or real_held
        err = io.StringIO()
        try:
            with contextlib.redirect_stderr(err):
                run_output.publish(p_stage, p_out)
            returned = True
        except KeyboardInterrupt:
            returned = False
        finally:
            run_output._rename_new, run_output._say, run_output.sigint_held = real_rename_new, real_say, real_held
        return returned, "published whole" in err.getvalue(), os.path.isdir(p_out), p_stage in run_output._claimed

    ctrl_c_ok = (ctrl_c_ok and ctrl_c_published("twice", True, say=say_then_ctrl_c) == (True, True, True, False)
                 and ctrl_c_published("as-it-ends", False, held=lambda reraise: ctrl_c_at("after"))
                 == (True, True, True, False)
                 and ctrl_c_published("before-it", False, held=lambda reraise: ctrl_c_at("before"))
                 == (False, False, False, True)
                 and run_output.release_claimed()
                 and not os.path.lexists(run_output.stage_of(os.path.join(tmp, "before-it")))
                 and signal.getsignal(signal.SIGINT) is before_claim)
    # ... and one held while the stage is looked at, before the rename, stops the run there: nothing is published,
    # the stage stays recorded, and the run's cleanup removes it; on 2a16ea4 the rename went on and the run was
    # published (CodeRabbit #321, round 49). Control: the look with no Ctrl-C publishes
    real_hold_own = run_output._hold_own

    def hold_then_ctrl_c(stage, made):
        own = real_hold_own(stage, made)
        signal.raise_signal(signal.SIGINT)
        return own

    def held_at_look(name, ctrl_c):
        """publish() of a claimed run, a Ctrl-C raised during its look at the stage or none: whether it returned,
        whether the run is published, and whether its stage is recorded still."""
        p_out = os.path.join(tmp, name)
        p_stage = run_output.claim(p_out)
        run_output._hold_own = hold_then_ctrl_c if ctrl_c else real_hold_own
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                run_output.publish(p_stage, p_out)
            returned = True
        except KeyboardInterrupt:
            returned = False
        finally:
            run_output._hold_own = real_hold_own
        return returned, os.path.isdir(p_out), p_stage in run_output._claimed

    ctrl_c_ok = (ctrl_c_ok and held_at_look("at-the-look", True) == (False, False, True)
                 and run_output.release_claimed()
                 and not os.path.lexists(run_output.stage_of(os.path.join(tmp, "at-the-look")))
                 and held_at_look("no-ctrl-c", False) == (True, True, False)
                 and signal.getsignal(signal.SIGINT) is before_claim)
    # ... and one during the close of the published folder's descriptor is held too: the run is published, publish()
    # returns, saying so; on 6ad2c6a the close came after the hold, and the Ctrl-C was raised out of a published run
    # (CodeRabbit #321, round 50). Control: the close with no Ctrl-C returns as published, nothing said of one
    def closed_with(ctrl_c):
        """publish() of a claimed run, a Ctrl-C raised as the folder's descriptor is closed or none: whether it
        returned, whether the run is published, and whether a Ctrl-C was said."""
        p_out = os.path.join(tmp, f"close-{ctrl_c}")
        p_stage = run_output.claim(p_out)
        real_close, owned = os.close, []

        def hold_own(stage, made):
            owned.append(real_hold_own(stage, made))
            return owned[-1]

        def close(fd):
            real_close(fd)
            if ctrl_c and owned and fd == owned[-1]:
                signal.raise_signal(signal.SIGINT)

        run_output._hold_own, os.close, err = hold_own, close, io.StringIO()
        try:
            with contextlib.redirect_stderr(err):
                run_output.publish(p_stage, p_out)
            returned = True
        except KeyboardInterrupt:
            returned = False
        finally:
            run_output._hold_own, os.close = real_hold_own, real_close
        return returned, os.path.isdir(p_out), "a Ctrl-C came" in err.getvalue()

    if os.name == "posix":
        ctrl_c_ok = (ctrl_c_ok and closed_with(True) == (True, True, True) and closed_with(False) == (True, True, False)
                     and signal.getsignal(signal.SIGINT) is before_claim)
    # ... and one during a cleanup is held until the stage is gone, and not raised: the run's own error is still the
    # one raised, and no part of the stage is left for the next run to refuse; on 20bf490 it stopped the removal part
    # way and took the place of the run's error (run_output.release) (CodeRabbit #321)
    g_stage = run_output.claim(os.path.join(tmp, "g"))
    for name in ("model_1.txt", "model_2.txt"):
        with open(os.path.join(g_stage, name), "w", encoding="utf-8") as fh:
            fh.write("tree\n")
    real_unlink_g = os.unlink

    def unlink_then_ctrl_c(path, *args, **kwargs):
        real_unlink_g(path, *args, **kwargs)
        if str(path).endswith("model_1.txt"):
            signal.raise_signal(signal.SIGINT)

    cleaned, kept_error, said = False, False, io.StringIO()
    os.unlink = unlink_then_ctrl_c
    try:
        with contextlib.redirect_stderr(said):
            try:
                try:
                    raise OSError(28, "No space left on device")
                except BaseException:
                    cleaned = run_output.release_claimed()
                    raise
            except OSError as e:
                kept_error = e.errno == 28
    except KeyboardInterrupt:
        kept_error = False
    finally:
        os.unlink = real_unlink_g
    # ... where no folder opens (Windows) nothing is removed, no file is unlinked and no Ctrl-C comes: the stage is
    # left, said (cleaned_as_this_system_does) (CodeRabbit #321, round 46)
    ctrl_c_ok = (ctrl_c_ok and kept_error and signal.getsignal(signal.SIGINT) is before_claim
                 and (cleaned and not os.path.exists(g_stage) and "the removal went on to its end" in said.getvalue()
                      if run_output._FD_REMOVAL else cleaned_as_this_system_does(cleaned, g_stage, said.getvalue())))
    signal.signal(signal.SIGINT, python_handler)
    ctrl_c_ok = ctrl_c_ok and before_claim is own_handler
    stage = run_output.claim(os.path.join(tmp, "d"))
    with open(os.path.join(stage, "model.txt"), "w", encoding="utf-8") as fh:
        fh.write("tree\n")
    real_unlink, err, own_error = os.unlink, io.StringIO(), False

    def unlink_refused(path, *args, **kwargs):
        if str(path).endswith("model.txt"):
            raise PermissionError(13, "Permission denied", str(path))
        return real_unlink(path, *args, **kwargs)

    os.unlink = unlink_refused
    try:
        with contextlib.redirect_stderr(err):
            try:
                try:
                    raise RuntimeError("the run's own error")
                except BaseException:
                    run_output.release_claimed()
                    raise
            except RuntimeError as e:
                own_error = str(e) == "the run's own error"
    finally:
        os.unlink = real_unlink
    # ... and a stderr that cannot be written, full or closed, loses the report and nothing else: the run's own error
    # is still the one raised, and release() still says the stage is left; on 4f6c718 the print's OSError, or
    # ValueError, took the place of the run's error (run_output._say) (CodeRabbit #321)
    os.unlink = unlink_refused
    lost_ok = True
    try:
        for gone in (FullStderr(), closed_stderr()):
            try:
                with contextlib.redirect_stderr(gone):
                    try:
                        raise RuntimeError("the run's own error")
                    except BaseException:
                        lost_ok = lost_ok and run_output.release(stage) is False
                        raise
            except RuntimeError as e:
                lost_ok = lost_ok and str(e) == "the run's own error"
            except (OSError, ValueError):
                lost_ok = False
    finally:
        os.unlink = real_unlink
    said = io.StringIO()
    with contextlib.redirect_stderr(said):
        run_output._say("run_output: said")
    # every word on stderr goes through _say, one print() in all
    lost_ok = (lost_ok and said.getvalue() == "run_output: said\n" and len(re.findall(r"^ *print\(", RUN_OUTPUT, re.M)) == 1
               and RUN_OUTPUT.count("file=sys.stderr") == 1)
    reported_ok = (own_error and stage in err.getvalue() and "could not be removed" in err.getvalue() and lost_ok
                   and os.path.isdir(stage) and cleaned_as_this_system_does(run_output.release(stage), stage))
    # A stage whose removal fails stays this process's to remove: the run's cleanup tries it again, the one claim()
    # gives up when <out> is there by then (OutTaken) too, and removes it once it can; dropped from the record, it was
    # never tried again, and its leftovers stopped the next run given that <out> (CodeRabbit #321). Tried again, it is
    # removed only while its path is still the folder this process made: one another hand made there since, another
    # run's stage say, stays as it is, and the cleanup finds nothing of this process's left (CodeRabbit #321)
    def failed_once(out, then=None):
        """A stage of `out` with a file its first cleanup cannot remove: that cleanup's answer, whether the stage is
        still recorded and there after it, the next cleanup's answer, `then` run on the stage before it, and the
        stage."""
        s = run_output.claim(out)
        with open(os.path.join(s, "model.txt"), "w", encoding="utf-8") as fh:
            fh.write("tree\n")
        os.unlink = unlink_refused
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                first = run_output.release_claimed()
        finally:
            os.unlink = real_unlink
        kept = s in run_output._claimed and os.path.isdir(s)
        if then is not None:
            then(s)
        return first, kept, run_output.release_claimed(), s

    none_before = run_output._claimed == []
    first, kept, second, r_stage = failed_once(os.path.join(tmp, "retry"))
    retry_ok = (none_before and first is False and kept and cleaned_as_this_system_does(second, r_stage)
                and run_output._claimed == [])

    def theirs_there(s):   # another hand moves the leftovers away and makes a folder of that name, with a file
        os.rename(s, s + "-moved")
        os.mkdir(s)
        with open(os.path.join(s, "theirs.txt"), "w", encoding="utf-8") as fh:
            fh.write("theirs\n")

    first, kept, second, o_stage = failed_once(os.path.join(tmp, "replaced"), theirs_there)
    retry_ok = (retry_ok and first is False and kept and second is True and run_output._claimed == []
                and os.path.isfile(os.path.join(o_stage, "theirs.txt")) and os.path.isdir(o_stage + "-moved"))
    shutil.rmtree(o_stage)
    shutil.rmtree(o_stage + "-moved")
    # ... also where the stage is removed by its path (_FD_REMOVAL off, as on Windows): the look before the removal
    # leaves the other hand's folder (CodeRabbit #321, round 41)
    real_fd_removal, run_output._FD_REMOVAL = run_output._FD_REMOVAL, False
    try:
        first, kept, second, p_stage = failed_once(os.path.join(tmp, "replaced-by-path"), theirs_there)
    finally:
        run_output._FD_REMOVAL = real_fd_removal
    retry_ok = (retry_ok and first is False and kept and second is True and run_output._claimed == []
                and os.path.isfile(os.path.join(p_stage, "theirs.txt")) and os.path.isdir(p_stage + "-moved"))
    shutil.rmtree(p_stage)
    shutil.rmtree(p_stage + "-moved")

    # ... and so while it is removed: a recovery that moves the stage aside right after release() looked at it, or once
    # its removal opened it, and a run that makes its own stage there with a file, keep that run's file; on 9798d57 the
    # removal by path took it (CodeRabbit #321, round 41). The stage moved aside once opened is emptied, and left there.
    # Where no folder opens (Windows, _FD_REMOVAL off) nothing is removed by its path, which reads each name anew: the
    # stage is left whole, said, False, and kept recorded, and a move right after the look leaves the other run's file;
    # on d184f62 the removal by path took it (CodeRabbit #321, round 45). Control: with no move, the stage goes whole
    # where folders open
    def moved_while_removed(name, when):
        """A failed run's stage with a file, moved aside and its name given another run's stage with a file `when`
        ("looked": right after release() looked at it; "opened": once its removal opened it; None: never): release()'s
        answer, the other run's files, what the moved stage holds (None: not there), whether the stage is still
        recorded, and whether stderr says the stage is left."""
        s = run_output.claim(os.path.join(tmp, name))
        with open(os.path.join(s, "model.txt"), "w", encoding="utf-8") as fh:
            fh.write("tree\n")

        def swap():
            os.rename(s, s + "-aside")
            os.mkdir(s)
            with open(os.path.join(s, "theirs.txt"), "w", encoding="utf-8") as fh:
                fh.write("theirs\n")

        real_id, real_through, looks = run_output._folder_id, run_output._remove_through, []

        def id_then_swap(path):
            got = real_id(path)
            looks.append(path)
            if when == "looked" and len(looks) == 1:
                swap()
            return got

        def swap_then_remove(fd, path, note):
            if when == "opened":
                swap()
            real_through(fd, path, note)

        run_output._folder_id, run_output._remove_through, err = id_then_swap, swap_then_remove, io.StringIO()
        try:
            with contextlib.redirect_stderr(err):
                answer = run_output.release(s)
        finally:
            run_output._folder_id, run_output._remove_through = real_id, real_through
        theirs = sorted(os.listdir(s)) if os.path.isdir(s) else None
        aside = sorted(os.listdir(s + "-aside")) if os.path.isdir(s + "-aside") else None
        recorded = s in run_output._claimed
        run_output._forget(s)
        for left in (s, s + "-aside"):
            if os.path.isdir(left):
                shutil.rmtree(left)
        return answer, theirs, aside, recorded, f"{s}: this system removes a folder only by its path" in err.getvalue()

    real_fd_removal = run_output._FD_REMOVAL
    run_output._FD_REMOVAL = False
    try:
        by_path = (moved_while_removed("by-path", None), moved_while_removed("by-path-looked", "looked"))
    finally:
        run_output._FD_REMOVAL = real_fd_removal
    retry_ok = (retry_ok and by_path == ((False, ["model.txt"], None, True, True),
                                         (False, ["theirs.txt"], ["model.txt"], True, True))
                and moved_while_removed("unmoved", None) == ((True, None, None, False, False) if run_output._FD_REMOVAL
                                                             else (False, ["model.txt"], None, True, True))
                and (os.name != "posix"
                     or (moved_while_removed("looked", "looked") == (True, ["theirs.txt"], ["model.txt"], False, False)
                         and moved_while_removed("opened", "opened") == (True, ["theirs.txt"], [], False, False))))
    # ... and a stage this process has no record of, at the name release() is given, with a file: nothing of it is
    # removed by its path, said, False; on d184f62 it was removed by its path. Control: with nothing there, True and
    # nothing said (CodeRabbit #321, round 45)
    def unrecorded(name, made):
        s = run_output.stage_of(os.path.join(tmp, name))
        if made:
            os.mkdir(s)
            with open(os.path.join(s, "theirs.txt"), "w", encoding="utf-8") as fh:
                fh.write("theirs\n")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            answer = run_output.release(s)
        found = (answer, sorted(os.listdir(s)) if os.path.isdir(s) else None, s in run_output._claimed,
                 f"{s}: no stage this process made" in err.getvalue(), err.getvalue() == "")
        if os.path.isdir(s):
            shutil.rmtree(s)
        return found

    retry_ok = (retry_ok and unrecorded("unrecorded", True) == (False, ["theirs.txt"], False, True, False)
                and unrecorded("unrecorded-none", False) == (True, None, False, False, True))

    # ... and where no folder opens, a look at the stage that fails (EIO) is no stage gone: said, False, and kept
    # recorded, not forgotten (CodeRabbit #321, round 45)
    def path_look_fails():
        s = run_output.claim(os.path.join(tmp, "by-path-eio"))
        real_lstat, real_fd_removal = os.lstat, run_output._FD_REMOVAL

        def lstat_eio(path, *args, **kwargs):
            if os.fspath(path) == s:
                raise OSError(errno.EIO, "Input/output error", path)
            return real_lstat(path, *args, **kwargs)

        os.lstat, run_output._FD_REMOVAL, err = lstat_eio, False, io.StringIO()
        try:
            with contextlib.redirect_stderr(err):
                answer = run_output.release(s)
        finally:
            os.lstat, run_output._FD_REMOVAL = real_lstat, real_fd_removal
        found = (answer, f"{s}: [Errno {errno.EIO}] Input/output error" in err.getvalue(), s in run_output._claimed,
                 os.path.isdir(s))
        run_output._forget(s)
        shutil.rmtree(s)
        return found

    retry_ok = retry_ok and path_look_fails() == (False, True, True, True)

    # ... and the last look at the emptied stage failing (EIO), not finding it gone: release() says the stage is left
    # (False), with the error on stderr, and keeps it recorded, so the run's cleanup removes it once the look works;
    # on c3217d6 the failed look read as no folder there, and the empty stage was left and forgotten (CodeRabbit #321,
    # round 43). Control: the look that works removes it, and nothing is said
    def last_look_fails(name, fails):
        s = run_output.claim(os.path.join(tmp, name))
        with open(os.path.join(s, "model.txt"), "w", encoding="utf-8") as fh:
            fh.write("tree\n")
        real_lstat = os.lstat

        def lstat_eio(path, *args, **kwargs):
            """os.lstat, failing with EIO on the stage once it is empty: the last look of its removal."""
            if fails and os.fspath(path) == s and os.path.isdir(path) and not os.listdir(path):
                raise OSError(errno.EIO, "Input/output error", path)
            return real_lstat(path, *args, **kwargs)

        os.lstat, err = lstat_eio, io.StringIO()
        try:
            with contextlib.redirect_stderr(err):
                answer = run_output.release(s)
        finally:
            os.lstat = real_lstat
        kept = (s in run_output._claimed, os.path.isdir(s) and os.listdir(s) == [])
        again = run_output.release(s) if s in run_output._claimed else None
        return answer, "Input/output error" in err.getvalue(), kept, again, os.path.lexists(s), s in run_output._claimed

    retry_ok = (retry_ok and (os.name != "posix" or not run_output._FD_REMOVAL
                              or (last_look_fails("eio", True) == (False, True, (True, True), True, False, False)
                                  and last_look_fails("no-eio", False) == (True, False, (False, False), None, False,
                                                                           False))))

    # ... and a stage whose identity cannot be read once it is made (EIO from os.lstat as claim() looks at it): the
    # claim raises Unverified, the stage stays recorded, and its cleanup removes nothing by its path, also once it has
    # been moved aside and another run's stage, with a file, is at its name; release() says so and gives False. On
    # 53719ef the unread identity was recorded as none, and the cleanup removed by path whatever was there (CodeRabbit
    # #321, round 44). Control: a stage whose identity was read is removed (the cases above)
    def identity_unread(name, swap):
        out = os.path.join(tmp, name)
        stage = run_output.stage_of(out)
        real_lstat = os.lstat

        def lstat_eio(path, *args, **kwargs):
            if os.fspath(path) == stage:
                raise OSError(errno.EIO, "Input/output error", path)
            return real_lstat(path, *args, **kwargs)

        os.lstat, raised = lstat_eio, None
        try:
            run_output.claim(out)
        except run_output.Unverified as e:
            raised = str(e)
        finally:
            os.lstat = real_lstat
        recorded = stage in run_output._claimed
        if swap:   # a recovery moved it aside, and another run's stage is at its name
            os.rename(stage, stage + "-aside")
            os.mkdir(stage)
            with open(os.path.join(stage, "theirs.txt"), "w", encoding="utf-8") as fh:
                fh.write("theirs\n")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            answer = run_output.release(stage)
        found = (raised is not None and "could not be read" in raised, recorded, answer,
                 "could not be read when it was made" in err.getvalue(),
                 sorted(os.listdir(stage)) if os.path.isdir(stage) else None, stage in run_output._claimed)
        run_output._forget(stage)
        for left in (stage, stage + "-aside"):
            if os.path.isdir(left):
                shutil.rmtree(left)
        return found

    retry_ok = (retry_ok and identity_unread("unread", False) == (True, True, False, True, [], True)
                and identity_unread("unread-swapped", True) == (True, True, False, True, ["theirs.txt"], True))
    # ... and the stage claim() gives up, <out> there by then, with a file in it its removal is refused (a file the
    # look at <out> puts there, as a run that writes into it would): OutTaken, the stage recorded still, and the run's
    # cleanup removes it
    late_out = os.path.join(tmp, "late")
    real_taken = run_output.taken

    def taken_late(out):
        with open(os.path.join(run_output.stage_of(out), "model.txt"), "w", encoding="utf-8") as fh:
            fh.write("tree\n")
        return True

    run_output.taken, os.unlink, late_refused = taken_late, unlink_refused, False
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            run_output.claim(late_out)
    except run_output.OutTaken:
        late_refused = True
    finally:
        run_output.taken, os.unlink = real_taken, real_unlink
    late_stage = run_output.stage_of(late_out)
    late_recorded = late_stage in run_output._claimed and os.path.isdir(late_stage)
    with contextlib.redirect_stderr(io.StringIO()) as said_late:
        late_cleaned = run_output.release_claimed()
    retry_ok = (retry_ok and late_refused and late_recorded
                and cleaned_as_this_system_does(late_cleaned, late_stage, said_late.getvalue())
                and run_output._claimed == [])
    reported_ok = reported_ok and retry_ok
    # An <out> under a regular file: the folder it is to be in cannot be made, NoParent, and no stage is made; on
    # 20bf490 that FileExistsError read as another run's stage, which was not there. Control: another run's stage is
    # still FileExistsError (CodeRabbit #321)
    report = os.path.join(tmp, "report")
    with open(report, "w", encoding="utf-8") as fh:
        fh.write("a file\n")
    try:
        run_output.claim(os.path.join(report, "run"))
        parent_ok = False
    except run_output.NoParent as e:
        parent_ok = report in str(e) and not os.path.exists(run_output.stage_of(os.path.join(report, "run")))
    except FileExistsError:
        parent_ok = False
    # ... and a folder the system will not make, past every name the look can follow (here no space for it): claim()
    # raises NoParent itself, and no stage is made (CodeRabbit #321). The folders are made one at a time, by os.mkdir
    # (run_output._make_parents)
    real_mkdir = os.mkdir

    def no_space(path, *args, **kwargs):
        if "no-space" in os.fsdecode(path):
            raise OSError(28, "No space left on device")
        return real_mkdir(path, *args, **kwargs)

    os.mkdir = no_space
    try:
        run_output.claim(os.path.join(tmp, "no-space", "run"))
        unmade_ok = False
    except run_output.NoParent as e:
        unmade_ok = "no-space" in str(e)
    finally:
        os.mkdir = real_mkdir
    parent_ok = parent_ok and unmade_ok and not os.path.exists(os.path.join(tmp, "no-space"))
    os.mkdir(run_output.stage_of(os.path.join(tmp, "h")))   # another run's stage
    try:
        run_output.claim(os.path.join(tmp, "h"))
        parent_ok = False
    except FileExistsError:
        parent_ok = parent_ok and os.path.isdir(run_output.stage_of(os.path.join(tmp, "h")))
    parent_ok = parent_ok and all(
        text.count("    except run_output.NoParent as e:") == 1
        and text.index("    except run_output.NoParent as e:") < text.index("    except FileExistsError:")
        for text in (TRAIN, FINAL))
    reported_ok = reported_ok and parent_ok
    output_ok = output_ok and reserved_ok and resolved_ok and others_ok and taken_ok and ctrl_c_ok and reported_ok
    if not output_ok:
        print(f"run_output: an <out> there, made since the claim, or a rename that fails {empty_refused} {kept} "
              f"{unmade_ok}, the stages left cleaned {left_cleaned}, the folder at <out> checked (ours {ours_ok}, "
              f"its look failing {unconfirmed_ok}: {unconfirmed_seen}, the stage's look failing {look_fails_ok}: "
              f"{look_fails_seen}), reserved {reserved_ok}, resolved once "
              f"{resolved_ok}, another run's stage {others_ok}, a run published first {taken_ok}, a Ctrl-C while "
              f"the stage is made, published or removed {ctrl_c_ok}, a "
              f"cleanup that fails, tried again ({retry_ok}), a stderr that cannot be written, and a file in the path "
              f"{reported_ok}")
# ... the stage is its owner's alone while the run writes (0700, here under a umask of 022), and still at its rename,
# where no folder is there for it to take the place of (the rename refuses one: run_output._rename_new): only the
# published folder takes the mode a new folder gets under the process's umask; set before the rename, it let other
# users into the stage while the rename was slow (CodeRabbit #321). An <out> that is there, empty, private or shared, is refused at the claim and left as it was: put
# in its place, the run took its mode but neither its group nor its access list (CodeRabbit #321). A stage that fails to
# publish, its <out> made, filled and made 0555 by another hand since the claim, stays 0700, and its cleanup removes it
# (CodeRabbit #321). Where a rename does not take the place of a folder (Windows), an <out> that is there is refused as
# well, a new one is published, and one made since the claim leaves the run unpublished, the stage there for its
# cleanup (CodeRabbit #321)
REAL_RENAME = os.rename


def windows_rename(src, dst):
    """os.rename as Windows has it: a destination that is there raises, an empty folder too."""
    if os.path.exists(dst):
        raise FileExistsError(17, "Cannot create a file when that file already exists", dst)
    return REAL_RENAME(src, dst)


REAL_NO_REPLACE = run_output._NO_REPLACE


def rename_seen(src, dst):
    """The no-replace rename (run_output._NO_REPLACE), the stage's mode and whether anything is at the destination
    noted as the rename takes them."""
    if os.fsdecode(src).endswith(run_output.SUFFIX):
        AT_RENAME[os.path.basename(os.fsdecode(dst))] = (stat.S_IMODE(os.stat(src).st_mode), os.path.lexists(dst))
    return REAL_NO_REPLACE(src, dst)


def acl_bytes(entries):
    """A POSIX access list as Linux keeps it in system.posix_acl_* (acl(5)): version 2, then each entry's tag,
    permissions and id, by tag and then id, as the kernel requires."""
    return struct.pack("<I", 2) + b"".join(struct.pack("<HHI", tag, perm, who) for tag, perm, who in entries)


NO_ID = 0xFFFFFFFF
# the owner rwx; a named user (this process's own uid, which every user namespace maps) r-x; the group r-x; a mask r--,
# which keeps everyone but the owner out of a folder made there; all others nothing
LISTED = acl_bytes([(0x01, 7, NO_ID), (0x02, 5, os.getuid() if hasattr(os, "getuid") else 0), (0x04, 5, NO_ID),
                    (0x10, 4, NO_ID), (0x20, 0, NO_ID)])
AT_RENAME = {}
with tempfile.TemporaryDirectory() as tmp:
    process_mask = os.umask(0o022)
    modes = {}
    run_output._NO_REPLACE = rename_seen if REAL_NO_REPLACE is not None else None
    try:
        new = os.path.join(tmp, "new")
        stage = run_output.claim(new)
        modes["new stage"] = stat.S_IMODE(os.stat(stage).st_mode)
        with open(os.path.join(stage, "results.csv"), "w", encoding="utf-8") as fh:
            fh.write("t\n")
        run_output.publish(stage, new)
        modes["new"] = stat.S_IMODE(os.stat(new).st_mode)
    finally:
        os.umask(process_mask)
        run_output._NO_REPLACE = REAL_NO_REPLACE
    # the published run's mode is that of a folder os.mkdir() makes beside it, with the umask run_output read at its
    # import (process_mask): the umask's mode, or, where this folder has a default access list, the list's, which a
    # mode taken from the umask alone failed on a correct run (CodeRabbit #321)
    beside = os.path.join(tmp, "beside")
    os.mkdir(beside)
    modes["beside"] = stat.S_IMODE(os.stat(beside).st_mode)
    published_new = os.listdir(new) == ["results.csv"] and not os.path.exists(stage)
    private, shared = (os.path.join(tmp, n) for n in ("private", "shared"))
    os.mkdir(private)
    os.chmod(private, 0o700)
    os.mkdir(shared)
    os.chmod(shared, 0o755)
    refused_there = []
    for out in (private, shared):
        try:
            run_output.claim(out)
        except run_output.OutTaken:
            refused_there.append((os.path.basename(out), os.listdir(out), os.path.exists(run_output.stage_of(out)),
                                  stat.S_IMODE(os.stat(out).st_mode)))
    there_ok = ([r[:3] for r in refused_there] == [("private", [], False), ("shared", [], False)]
                and (os.name != "posix" or [r[3] for r in refused_there] == [0o700, 0o755]))
    readonly = os.path.join(tmp, "readonly")
    ro_stage = run_output.claim(readonly)
    with open(os.path.join(ro_stage, "results.csv"), "w", encoding="utf-8") as fh:
        fh.write("t\n")
    os.mkdir(readonly)   # another hand, after the claim
    with open(os.path.join(readonly, "theirs"), "w", encoding="utf-8") as fh:
        fh.write("x")
    os.chmod(readonly, 0o555)
    try:
        run_output.publish(ro_stage, readonly)
        ro_refused = False
    except FileExistsError:
        ro_refused = os.listdir(readonly) == ["theirs"]
    ro_mode = stat.S_IMODE(os.stat(ro_stage).st_mode)
    with contextlib.redirect_stderr(io.StringIO()) as said_ro:
        ro_cleaned = run_output.release(ro_stage)
    ro_ok = ro_refused and cleaned_as_this_system_does(ro_cleaned, ro_stage, said_ro.getvalue())
    os.chmod(readonly, 0o755)
    # ... and a mode that cannot be set once the rename is done leaves the run published, its owner's alone (0700),
    # said on stderr, or not said where stderr cannot be written: never a run that fails once it is published, whose
    # <out> a rerun finds taken (CodeRabbit #321)
    stuck_ok = True
    if os.name == "posix":
        real_chmod, stuck_said = os.chmod, io.StringIO()
        stuck_seen = []
        for name, said in (("stuck", stuck_said), ("stuck-unsaid", FullStderr())):
            stuck = os.path.join(tmp, name)
            stuck_stage = run_output.claim(stuck)
            with open(os.path.join(stuck_stage, "results.csv"), "w", encoding="utf-8") as fh:
                fh.write("t\n")

            def chmod_refused(path, mode, *args, **kwargs):
                """os.chmod, refused on the published <out> (a file system that keeps no modes, say), by its path or
                through a descriptor of it, as publish() sets it (CodeRabbit #321, round 46)."""
                same = (os.path.samestat(os.fstat(path), os.stat(stuck)) if isinstance(path, int)
                        else os.path.abspath(path) == os.path.abspath(stuck))
                if same:
                    raise PermissionError(1, "Operation not permitted", path)
                return real_chmod(path, mode, *args, **kwargs)

            os.chmod = chmod_refused
            try:
                with contextlib.redirect_stderr(said):
                    run_output.publish(stuck_stage, stuck)
                stuck_published = True
            except (OSError, ValueError):
                stuck_published = False
            finally:
                os.chmod = real_chmod
            stuck_seen.append(stuck_published and os.listdir(stuck) == ["results.csv"]
                              and not os.path.exists(stuck_stage) and stat.S_IMODE(os.stat(stuck).st_mode) == 0o700)
        stuck_ok = stuck_seen == [True, True] and "its mode stays its owner's alone (0700)" in stuck_said.getvalue()
    # ... and under a parent with a default access list (acl(5), Linux) the published folder takes that list, as a
    # folder os.mkdir() makes there does, not the umask's mode: chmod() set the list's mask, and the mode for all others,
    # from the mode's bits, and let in a named user the list kept out of a new folder (its mask r--), all others with it
    # (CodeRabbit #321). The stage is its owner's alone (0700) under the list too. A parent's list that cannot be read
    # leaves the run published and private, said on stderr; no list there (ENOTSUP), or no reading of lists (macOS,
    # Windows: no os.getxattr), gives the umask's mode
    acl_ok, lists_kept = True, False
    if os.name == "posix":
        listed = os.path.join(tmp, "listed")
        os.mkdir(listed)
        try:
            os.setxattr(listed, run_output._ACL_DEFAULT, LISTED)
            lists_kept = True
        except (AttributeError, OSError):   # noqa: silent — no lists here (macOS, or a file system that keeps none)
            pass
        acl_seen = {}
        if lists_kept:
            listed_mask = os.umask(0o022)
            try:
                plain = os.path.join(listed, "plain")
                os.mkdir(plain)   # a new folder there, as os.mkdir() makes it: the list, the umask aside
                listed_out = os.path.join(listed, "run")
                listed_stage = run_output.claim(listed_out)
                acl_seen["stage"] = stat.S_IMODE(os.stat(listed_stage).st_mode)
                with open(os.path.join(listed_stage, "results.csv"), "w", encoding="utf-8") as fh:
                    fh.write("t\n")
                run_output.publish(listed_stage, listed_out)
            finally:
                os.umask(listed_mask)
            acl_seen["published"] = stat.S_IMODE(os.stat(listed_out).st_mode)
            acl_seen["plain"] = stat.S_IMODE(os.stat(plain).st_mode)
            acl_ok = (acl_seen == {"stage": 0o700, "published": 0o740, "plain": 0o740}
                      and os.getxattr(listed_out, run_output._ACL_ACCESS) == LISTED
                      and os.getxattr(plain, run_output._ACL_ACCESS) == LISTED
                      and os.listdir(listed_out) == ["results.csv"] and not os.path.exists(listed_stage))

            # ... and a parent whose list goes, or is replaced, while the run writes: the run stays its owner's alone
            # (0700), said on stderr, as its files keep the list they were made under and the folder's own default list
            # passes that list on (ListChanged); opened, a user the new list lets search the folder but not read could
            # read the files by name. On 79e910e the folder alone followed the parent (CodeRabbit #321). A folder made
            # there since takes the parent's list as it is now. Control: the list unchanged gives the published list
            # (above)
            def access_list(path, which=run_output._ACL_ACCESS):
                """The access list `which` of the path, None for none."""
                try:
                    return os.getxattr(path, which)
                except OSError as e:
                    if e.errno == errno.ENODATA:
                        return None
                    raise

            # the new list: the named user may search the folder, not read it
            SEARCH_ONLY = acl_bytes([(0x01, 7, NO_ID), (0x02, 1, os.getuid() if hasattr(os, "getuid") else 0),
                                     (0x04, 5, NO_ID), (0x10, 1, NO_ID), (0x20, 0, NO_ID)])
            lost, changed_said = {}, {}
            for name, after in (("lost", None), ("replaced", SEARCH_ONLY)):
                parent = os.path.join(tmp, name + "-list")
                os.mkdir(parent)
                os.setxattr(parent, run_output._ACL_DEFAULT, LISTED)
                lost_out = os.path.join(parent, "run")
                lost_stage = run_output.claim(lost_out)
                with open(os.path.join(lost_stage, "results.csv"), "w", encoding="utf-8") as fh:
                    fh.write("t\n")
                file_list = access_list(os.path.join(lost_stage, "results.csv"))
                if after is None:
                    os.removexattr(parent, run_output._ACL_DEFAULT)
                else:
                    os.setxattr(parent, run_output._ACL_DEFAULT, after)
                since = os.path.join(parent, "since")
                os.mkdir(since)
                changed_said[name] = io.StringIO()
                with contextlib.redirect_stderr(changed_said[name]):
                    run_output.publish(lost_stage, lost_out)
                lost[name] = (file_list is not None, stat.S_IMODE(os.stat(lost_out).st_mode),
                              os.listdir(lost_out), not os.path.exists(lost_stage),
                              access_list(since, run_output._ACL_DEFAULT) == after)
            acl_ok = (acl_ok and lost == {n: (True, 0o700, ["results.csv"], True, True) for n in ("lost", "replaced")}
                      and all("its mode stays its owner's alone (0700)" in s.getvalue()
                              and "its default access list changed while the run was made" in s.getvalue()
                              for s in changed_said.values()))

        def unreadable(path, name):
            """os.getxattr, refused: a parent whose list this process may not read."""
            raise PermissionError(errno.EACCES, "Permission denied", path)

        def unkept(path, name):
            """os.getxattr on a file system that keeps no lists."""
            raise OSError(errno.ENOTSUP, "Operation not supported", path)

        real_getxattr, unread_said = run_output._getxattr, io.StringIO()
        for name, reader in (("unread", unreadable), ("unkept", unkept), ("unlisted", None)):
            acl_out = os.path.join(tmp, name)
            run_output._getxattr = reader
            try:
                out_stage = run_output.claim(acl_out)
                with open(os.path.join(out_stage, "results.csv"), "w", encoding="utf-8") as fh:
                    fh.write("t\n")
                with contextlib.redirect_stderr(unread_said if name == "unread" else io.StringIO()):
                    run_output.publish(out_stage, acl_out)
            finally:
                run_output._getxattr = real_getxattr
            acl_seen[name] = (stat.S_IMODE(os.stat(acl_out).st_mode), os.listdir(acl_out), os.path.exists(out_stage))
        acl_ok = (acl_ok and acl_seen["unread"] == (0o700, ["results.csv"], False)
                  and all(acl_seen[n] == (run_output._NEW_FOLDER_MODE, ["results.csv"], False)
                          for n in ("unkept", "unlisted"))
                  and "its mode stays its owner's alone (0700)" in unread_said.getvalue()
                  and "Permission denied" in unread_said.getvalue())
    mode_ok = os.name != "posix" or (
        modes == {"new stage": 0o700, "new": modes["beside"], "beside": modes["beside"]}
        and AT_RENAME == {"new": (0o700, False)} and ro_mode == 0o700 and ro_ok and stuck_ok and acl_ok)
    mode_ok = mode_ok and published_new and there_ok

    # ... and the set-group-ID bit a folder made under a parent that has it takes there (Linux): the published run
    # keeps it, as a folder os.mkdir() makes there has it, so files added to the run take the project's group; chmod()
    # to the umask's mode cleared it. Under a parent without it the run has none, as such a folder (CodeRabbit #321)
    def beside_direct(parent_mode):
        """(the published run's mode, a folder's os.mkdir() makes beside it), under a parent of `parent_mode`."""
        with tempfile.TemporaryDirectory() as d:
            parent = os.path.join(d, "parent")
            os.mkdir(parent)
            os.chmod(parent, parent_mode)
            direct = os.path.join(parent, "direct")
            os.mkdir(direct)
            out = os.path.join(parent, "run")
            run_output.publish(run_output.claim(out), out)
            return os.stat(out).st_mode & 0o7777, os.stat(direct).st_mode & 0o7777

    # ... and under a umask that takes the owner's write (0200), or all but the owner's read (0277), the stage is still
    # its owner's to write in, 0700: mkdir's 0700 gave 0500, and the run could make nothing in it, its models/ folder
    # say; its group and others stay out, and a parent's set-group-ID bit stays (Linux). The mode is checked, not a
    # write: root writes whatever it is (CodeRabbit #321). Control: under 022 the stage is 0700, as mkdir made it. So is
    # the run's models/ folder its owner's to write in (run_output.makedir), under 0200 and 0277 too, its group's and
    # others' bits as the umask left them: mkdir gave it 0577 under 0200, and the run's first model could not be saved;
    # under 022 it is mkdir's 0755 (CodeRabbit #321)
    def stage_mode(mask, parent_mode):
        """The modes of a stage claimed under `mask`, in a parent of `parent_mode`, and of a folder made in it."""
        with tempfile.TemporaryDirectory() as d:
            parent = os.path.join(d, "parent")
            os.mkdir(parent)
            os.chmod(parent, parent_mode)
            kept_mask = os.umask(mask)
            try:
                masked = run_output.claim(os.path.join(parent, "run"))
                run_output.makedir(os.path.join(masked, "models"))
            finally:
                os.umask(kept_mask)
            mode = (os.stat(masked).st_mode & 0o7777, os.stat(os.path.join(masked, "models")).st_mode & 0o7777)
            run_output.release(masked)
            return mode

    # ... and the folders <out> is to be in that are not there yet are made one at a time, each its owner's to read,
    # write and search, under a umask that takes the owner's write (0200) too: os.makedirs() made them 0577, and a user
    # who is not root could make no stage in them, nor the next folder; the folders left stopped a rerun as well. The
    # mode is checked, not a write (root writes whatever it is). A folder there already keeps its mode, and so does one
    # made there as the claim runs. Control: under 022 they are as mkdir made them, 0755 (CodeRabbit #321)

    def parents_made(mask):
        """The modes of the folder there already, the two the claim made under `mask`, and the stage, from the top."""
        with tempfile.TemporaryDirectory() as d:
            there_already = os.path.join(d, "there")
            os.mkdir(there_already)
            os.chmod(there_already, 0o750)
            kept_mask = os.umask(mask)
            try:
                made_stage = run_output.claim(os.path.join(there_already, "a", "b", "run"))
            finally:
                os.umask(kept_mask)
            seen = [stat.S_IMODE(os.stat(p).st_mode) for p in (there_already, os.path.join(there_already, "a"),
                                                                os.path.join(there_already, "a", "b"), made_stage)]
            run_output.release(made_stage)
            return seen

    def made_meanwhile():
        """The mode of a folder another hand makes, 0750, right as the claim is about to make it, the claim going on in
        it; None when the claim stopped there. The claim takes the folder as there already, not as a file in the path
        (CodeRabbit #321)."""
        with tempfile.TemporaryDirectory() as d:
            theirs = os.path.join(d, "theirs")
            real_mkdir = os.mkdir

            def racing(path, *args, **kwargs):
                if path == theirs and not os.path.exists(theirs):   # the other hand first
                    real_mkdir(theirs)
                    os.chmod(theirs, 0o750)
                return real_mkdir(path, *args, **kwargs)

            os.mkdir = racing
            try:
                made_stage = run_output.claim(os.path.join(theirs, "run"))
            except run_output.NoParent:   # noqa: silent — the claim stopped at the folder: the check's failure
                return None
            finally:
                os.mkdir = real_mkdir
            seen = stat.S_IMODE(os.stat(theirs).st_mode)
            run_output.release(made_stage)
            return seen

    # ... and a path with no folder in it, the parent of a stage beside the current folder ("run"), is the current
    # folder, there already: nothing to make (CodeRabbit #321)
    try:
        run_output._make_parents("")
        no_folder_ok = True
    except OSError:   # noqa: silent — "" was taken as a folder to make: the check's failure
        no_folder_ok = False
    parents_ok = no_folder_ok
    mode_ok = mode_ok and no_folder_ok
    if os.name == "posix":
        parents_ok = (parents_ok and parents_made(0o200) == [0o750, 0o777, 0o777, 0o700]
                      and parents_made(0o022) == [0o750, 0o755, 0o755, 0o700] and made_meanwhile() == 0o750)
        mode_ok = mode_ok and parents_ok
        group_run, group_direct = beside_direct(0o2755)
        plain_run, plain_direct = beside_direct(0o755)
        setgid_ok = (group_run == group_direct and plain_run == plain_direct and not plain_run & stat.S_ISGID
                     and (bool(group_run & stat.S_ISGID) or not sys.platform.startswith("linux")))
        linux = sys.platform.startswith("linux")
        masked_ok = ([stage_mode(m, 0o755) for m in (0o200, 0o277, 0o022)]
                     == [(0o700, 0o777), (0o700, 0o700), (0o700, 0o755)]
                     and stage_mode(0o200, 0o2755) == ((0o2700, 0o2777) if linux else (0o700, 0o777))
                     and 'run_output.makedir(os.path.join(STAGE, "models"))' in TRAIN
                     and 'os.mkdir(os.path.join(STAGE, "models"))' not in TRAIN)

        # ... and each model's file is made its owner's to read and write before LightGBM writes it, whatever the umask:
        # LightGBM opens it again to append the category lists, which a umask of 0200 refused a trainer that is not
        # root, after the fit (CodeRabbit #321, round 42). Its group and others keep what the umask gives, and a file
        # there is refused
        def file_mode(mask):
            """The mode of a file run_output.makefile() makes under the umask `mask`, and whether a second call on it
            raises FileExistsError."""
            with tempfile.TemporaryDirectory() as d:
                made_file = os.path.join(d, "m.txt")
                was = os.umask(mask)
                try:
                    run_output.makefile(made_file)
                finally:
                    os.umask(was)
                try:
                    run_output.makefile(made_file)
                    again = False
                except FileExistsError:
                    again = True
                return stat.S_IMODE(os.stat(made_file).st_mode), again

        # ... and so is every other file the trainers write in the stage, its reports, its manifest and its test rows:
        # under a umask of 0400 they were published unreadable to their owner, and make_fixture.py could open none
        # (CodeRabbit #321, round 45). Each write's file is made with makefile() on the line before
        def writes_made(text):
            """Each file the trainer's text writes (to_csv, to_pickle, open(..., "w")), by the name it is written to,
            and whether the line before makes it (run_output.makefile)."""
            lines = text.splitlines()
            found = []
            for i, line in enumerate(lines):
                for m in re.finditer(r"\.to_(?:csv|pickle)\((\w+)|\bopen\((\w+), \"w\"", line):
                    name = m.group(1) or m.group(2)
                    found.append((name, i > 0 and lines[i - 1].strip() == f"run_output.makefile({name})"))
            return found

        model_files_ok = ([file_mode(m) for m in (0o200, 0o277, 0o022, 0o077, 0o400)]
                          == [(0o666, True), (0o600, True), (0o644, True), (0o600, True), (0o666, True)]
                          and all(re.search(r"run_output\.makefile\(path\)[^\n]*\n\s+\w+\.booster_\.save_model\(path",
                                            text) is not None and len(re.findall(r"\.save_model\(", text)) == 1
                                  for text in (TRAIN, FINAL))
                          and writes_made(TRAIN) == [("report", True), ("features", True)]
                          and writes_made(FINAL) == [("pkl", True), ("csv", True), ("manifest", True)]
                          and all(len(re.findall(r"\.to_(?:csv|pickle)\(|\bopen\([^)]*\"w", text))
                                  == len(writes_made(text)) for text in (TRAIN, FINAL)))
        masked_ok = masked_ok and model_files_ok
        mode_ok = mode_ok and setgid_ok and masked_ok

        # ... and a parent whose group, or set-group-ID bit, changes while the run writes: the run stays its owner's
        # alone (0700), said on stderr (GroupChanged), as its files keep the group they were made in; opened, it gave
        # group access to the old group, whose members could read the visit keys, where a new folder there now
        # belongs to the new one. Control: the policy unchanged gives a new folder's mode there (CodeRabbit #321)
        def group_moved(change):
            """(the published run's mode, what publish() said, its record kept) when `change` is made to its
            set-group-ID parent between the claim and the publication, and whether that parent has the bit."""
            with tempfile.TemporaryDirectory() as d:
                parent = os.path.join(d, "parent")
                os.mkdir(parent)
                os.chmod(parent, 0o2755)
                had = os.stat(parent)
                out = os.path.join(parent, "run")
                moved_stage = run_output.claim(out)
                change(parent, had.st_gid)
                moved_said = io.StringIO()
                with contextlib.redirect_stderr(moved_said):
                    run_output.publish(moved_stage, out)
                return (stat.S_IMODE(os.stat(out).st_mode) & 0o777, moved_said.getvalue(),
                        moved_stage in run_output._claimed_groups, had.st_gid, bool(had.st_mode & stat.S_ISGID))

        CHANGED = "its group or set-group-ID bit changed while the run was made"
        kept_mode, kept_said, kept_record, _gid, _bit = group_moved(lambda p, g: None)
        lost_mode, lost_said, lost_record, gid, bit = group_moved(lambda p, g: os.chmod(p, 0o755))
        group_ok = ((kept_mode, kept_said, kept_record) == (run_output._NEW_FOLDER_MODE & 0o777, "", False)
                    and not lost_record and (not bit or (
                        lost_mode == 0o700 and CHANGED in lost_said
                        and f"(group {gid}, set-group-ID then, {gid} now)" in lost_said)))
        other = [g for g in ([os.getegid() + 1] if os.geteuid() == 0 else os.getgroups()) if g != gid][:1]
        if other:
            moved_mode, moved_said, moved_record, gid, bit = group_moved(lambda p, g: os.chown(p, -1, other[0]))
            group_ok = (group_ok and (moved_mode, moved_record) == (0o700, False) and CHANGED in moved_said
                        and f"{other[0]}{', set-group-ID' if bit else ''} now)" in moved_said)

        # ... and a parent whose policy changes as the stage is made, right before os.mkdir() or right after it, or
        # changes to another group and back while the stage takes that group: the policy is read on both sides of
        # os.mkdir(), and the stage's group checked against a set-group-ID parent's, so each run is published 0700,
        # said on stderr. Read once after os.mkdir(), the change was recorded as the stage's policy, and the run was
        # opened to the old group (CodeRabbit #321). Control: nothing changed (above)
        def made_while_moved(before_mkdir, after_mkdir, start=0o2755):
            """(the published run's mode, what publish() said) when `before_mkdir` and `after_mkdir` change its parent,
            of mode `start`, right before and right after the stage's os.mkdir(); None where a set-group-ID parent does
            not keep its bit, or does not pass it on to a folder made in it (not Linux)."""
            with tempfile.TemporaryDirectory() as d:
                parent = os.path.join(d, "parent")
                os.mkdir(parent)
                os.chmod(parent, start)
                had = os.stat(parent)
                if bool(had.st_mode & stat.S_ISGID) != bool(start & stat.S_ISGID) or not sys.platform.startswith(
                        "linux"):
                    return None
                out, real_mkdir = os.path.join(parent, "run"), os.mkdir

                def mkdir_moving(path, *args, **kwargs):
                    staged = str(path).endswith(run_output.SUFFIX)
                    if staged:
                        before_mkdir(parent, had.st_gid)
                    real_mkdir(path, *args, **kwargs)
                    if staged:
                        after_mkdir(parent, had.st_gid)

                os.mkdir = mkdir_moving
                try:
                    moving_stage = run_output.claim(out)
                finally:
                    os.mkdir = real_mkdir
                moving_said = io.StringIO()
                with contextlib.redirect_stderr(moving_said):
                    run_output.publish(moving_stage, out)
                return stat.S_IMODE(os.stat(out).st_mode) & 0o777, moving_said.getvalue()

        AS_MADE = "its group or set-group-ID bit changed as the run's stage was made"
        unchanged = lambda p, g: None  # noqa: E731
        cleared = lambda p, g: os.chmod(p, 0o755)  # noqa: E731
        moved = [made_while_moved(cleared, unchanged), made_while_moved(unchanged, cleared)]
        if other:
            moved.append(made_while_moved(lambda p, g: os.chown(p, -1, other[0]), lambda p, g: os.chown(p, -1, g)))
        group_ok = group_ok and all(m is None or (m[0] == 0o700 and AS_MADE in m[1]) for m in moved)
        # ... and the bit cleared right before os.mkdir() and set again right after, or set only while os.mkdir() runs
        # on a parent without it: the parent reads the same on both sides, and the stage's own bit tells of the change
        # (Linux) (CodeRabbit #321, round 42: on cc5db3f each run was opened as made under the policy read)
        restored = lambda p, g: os.chmod(p, 0o2755)  # noqa: E731
        moved_bit = [made_while_moved(cleared, restored),
                     made_while_moved(restored, cleared, start=0o755)]
        group_ok = group_ok and all(m is None or (m[0] == 0o700 and AS_MADE in m[1]) for m in moved_bit)
        # ... the controls through the same os.mkdir(): nothing changed on either side, of a set-group-ID parent or
        # a plain one, a new folder's mode, nothing said
        still = [made_while_moved(unchanged, unchanged), made_while_moved(unchanged, unchanged, start=0o755)]
        group_ok = group_ok and all(m is None or m == (run_output._NEW_FOLDER_MODE & 0o777, "") for m in still)
        mode_ok = mode_ok and group_ok

    # ... and on macOS a stage that took access-list entries from its parent that allow (ACL_TYPE_EXTENDED) is refused
    # at the claim, its stage removed: such an entry lets its user in whatever the folder's mode, and mode 0700 kept no
    # one out while the run wrote visit keys, labels and scores (CodeRabbit #321). Deny entries alone, no list and
    # every other system keep the claim; a list, or an entry, that cannot be read refuses it, as does a C library
    # without the calls, and a file system that says it reads no lists (ENOTSUP, EOPNOTSUPP: 45 and 102 on macOS),
    # which says nothing of the lists it keeps by its own rules (CodeRabbit #321, round 41: on 9798d57 it kept the
    # claim). The calls are macOS's C library's, played here (CI is Linux)
    class MacLists:
        """acl_get_file() and its kin as macOS's C library answers them (acl(3)), for a folder whose own list holds
        entries of `tags` (1 allow, 2 deny), none (None), or one that cannot be read (`err`); `tag_err` for an entry
        whose tag cannot be read. Every list read is to be freed."""

        def __init__(self, tags, err=None, tag_err=None):
            self.tags, self.err, self.tag_err = tags, err, tag_err
            self.asked, self.freed, self.at, self.calls = [], [], -1, 0

        def acl_get_file(self, path, kind):
            self.asked.append((path, kind))
            if self.err or self.tags is None:
                ctypes.set_errno(self.err or errno.ENOENT)
                return None
            return 7

        def acl_get_entry(self, acl, which, entry):
            self.calls += 1
            if self.calls > 20:
                raise RuntimeError("the entries were read round and round")
            self.at = {run_output._ACL_FIRST_ENTRY: 0, run_output._ACL_NEXT_ENTRY: self.at + 1}.get(which, 99)
            if acl != 7 or which not in (0, -1) or self.at >= len(self.tags):
                ctypes.set_errno(errno.EINVAL)   # past the last entry, as macOS says it
                return -1
            entry._obj.value = 100 + self.at
            return 0

        def acl_get_tag_type(self, entry, tag):
            if self.tag_err:
                ctypes.set_errno(self.tag_err)
                return -1
            tag._obj.value = self.tags[entry.value - 100]
            return 0

        def acl_free(self, acl):
            self.freed.append(acl)
            return 0

    def mac_read(lists):
        """What _allows_others() says of a folder with `lists`: True, False or the errno it raises; and the calls."""
        real_calls, run_output._MAC_ACL = run_output._MAC_ACL, lists
        try:
            return run_output._allows_others(tmp), (lists.asked, lists.freed) if isinstance(lists, MacLists) else None
        except OSError as e:
            return e.errno, (lists.asked, lists.freed) if isinstance(lists, MacLists) else None
        finally:
            run_output._MAC_ACL = real_calls

    def mac_gone(lists):
        """What _allows_others() says, with `lists`, of a folder that is not there: True, False or the errno."""
        real_calls, run_output._MAC_ACL = run_output._MAC_ACL, lists
        try:
            return run_output._allows_others(os.path.join(tmp, "not-there"))
        except OSError as e:
            return e.errno
        finally:
            run_output._MAC_ACL = real_calls

    ASKED = [(os.fsencode(tmp), 0x100)]
    mac_ok = (mac_read(MacLists(None)) == (False, (ASKED, []))
              and mac_read(MacLists([])) == (False, (ASKED, [7]))
              and mac_read(MacLists([2, 2])) == (False, (ASKED, [7]))
              and mac_read(MacLists([2, 2, 1])) == (True, (ASKED, [7]))
              and mac_read(MacLists([1, 2])) == (True, (ASKED, [7]))
              and mac_read(MacLists(None, err=errno.ENOTSUP)) == (errno.ENOTSUP, (ASKED, []))
              and mac_read(MacLists(None, err=errno.EOPNOTSUPP)) == (errno.EOPNOTSUPP, (ASKED, []))
              # ... and ENOENT is no list only while the folder is there: for a path that is not there, it is a list
              # not read (CodeRabbit #321, round 42)
              and mac_gone(MacLists(None)) == errno.ENOENT
              and mac_read(MacLists(None, err=errno.EACCES)) == (errno.EACCES, (ASKED, []))
              and mac_read(MacLists([2], tag_err=errno.EIO)) == (errno.EIO, (ASKED, [7]))
              and mac_read(OSError(errno.ENOSYS, "no calls")) == (errno.ENOSYS, None)
              and (sys.platform == "darwin" or (run_output._MAC_ACL is None
                                                and run_output._extended_list_calls() is None
                                                and run_output._allows_others(tmp) is False)))
    mac_claims = {}
    for name, lists in (("allowed", MacLists([2, 1])), ("unread", MacLists(None, err=errno.EACCES)),
                        ("no-calls", OSError(errno.ENOSYS, "no calls")), ("denied", MacLists([2])),
                        ("unsupported", MacLists(None, err=errno.EOPNOTSUPP)), ("none", MacLists(None))):
        mac_out = os.path.join(tmp, "mac-" + name)
        real_calls, run_output._MAC_ACL = run_output._MAC_ACL, lists
        try:
            mac_stage = run_output.claim(mac_out)
            mac_claims[name] = os.path.isdir(mac_stage) and run_output.release(mac_stage)
        except run_output.NotPrivate as e:
            mac_claims[name] = (str(e).split(": ", 1)[1][:42], os.path.exists(run_output.stage_of(mac_out)),
                                run_output._claimed, run_output._claimed_groups)
        finally:
            run_output._MAC_ACL = real_calls
    mac_ok = mac_ok and mac_claims == {
        "allowed": ("a folder made there takes access-list entr", False, [], {}),
        "unread": (f"its access list cannot be read ([Errno {errno.EACCES}]"[:42], False, [], {}),
        # ... the errno as this platform numbers it: ENOSYS is 38 on Linux, 78 on macOS, 40 on Windows (CodeRabbit
        # #321)
        "no-calls": (f"its access list cannot be read ([Errno {errno.ENOSYS}]"[:42], False, [], {}),
        "unsupported": (f"its access list cannot be read ([Errno {errno.EOPNOTSUPP}]"[:42], False, [], {}),
        "denied": True, "none": True}
    # ... and _lists_any(), which build_vocab.py asks of the vocabulary there (unlisted_there): a list with any entry, a
    # deny entry alone among them, is one; no list, and an empty one, are none; a path that is not there raises
    # FileNotFoundError, and a list, or its first entry, that cannot be read, a file system that reads no lists and a C
    # library without the calls raise their errors, none read as no list. Every list read is freed (CodeRabbit #321,
    # round 47)
    class FirstEntryFails(MacLists):
        """A list whose first entry cannot be read (EIO)."""

        def acl_get_entry(self, acl, which, entry):
            ctypes.set_errno(errno.EIO)
            return -1

    def mac_listed(lists, path=None):
        """What _lists_any() says, with `lists`, of `path` (the test's folder by default): True, False, or the name and
        errno of what it raises; and the calls."""
        real_calls, run_output._MAC_ACL = run_output._MAC_ACL, lists
        calls = (lists.asked, lists.freed) if isinstance(lists, MacLists) else None
        try:
            return run_output._lists_any(path or tmp), calls
        except OSError as e:
            return (type(e).__name__, e.errno), calls
        finally:
            run_output._MAC_ACL = real_calls

    gone = os.path.join(tmp, "not-there")
    listed_seen = [mac_listed(MacLists(None)), mac_listed(MacLists([])), mac_listed(MacLists([2])),
                   mac_listed(MacLists([1, 2])), mac_listed(MacLists(None), gone),
                   mac_listed(MacLists(None, err=errno.EACCES)), mac_listed(MacLists(None, err=errno.ENOTSUP)),
                   mac_listed(FirstEntryFails([2])), mac_listed(OSError(errno.ENOSYS, "no calls"))]
    mac_ok = mac_ok and listed_seen == [
        (False, (ASKED, [])), (False, (ASKED, [7])), (True, (ASKED, [7])), (True, (ASKED, [7])),
        (("FileNotFoundError", errno.ENOENT), ([(os.fsencode(gone), 0x100)], [])),
        (("PermissionError", errno.EACCES), (ASKED, [])), (("OSError", errno.ENOTSUP), (ASKED, [])),
        (("OSError", errno.EIO), (ASKED, [7])), (("OSError", errno.ENOSYS), None)]
    mac_ok = mac_ok and (sys.platform == "darwin" or run_output._lists_any(tmp) is False)
    mode_ok = mode_ok and mac_ok
    there, fresh_out, late = (os.path.join(tmp, n) for n in ("there", "fresh", "late"))
    os.mkdir(there)
    os.rename = windows_rename
    run_output._RENAME_REPLACES_EMPTY = False
    try:
        try:
            run_output.claim(there)
            refused_win = None
        except run_output.OutTaken as e:
            refused_win = str(e)
        fresh_stage = run_output.claim(fresh_out)
        with open(os.path.join(fresh_stage, "results.csv"), "w", encoding="utf-8") as fh:
            fh.write("t\n")
        run_output.publish(fresh_stage, fresh_out)
        late_stage = run_output.claim(late)
        os.mkdir(late)   # another hand, after the claim
        try:
            run_output.publish(late_stage, late)
            late_refused = False
        except FileExistsError:
            late_refused = True
        win_ok = (refused_win is not None and "a run is published only as a new folder" in refused_win
                  and os.listdir(there) == [] and not os.path.exists(run_output.stage_of(there))
                  and os.listdir(fresh_out) == ["results.csv"] and not os.path.exists(fresh_stage)
                  and late_refused and os.listdir(late) == [] and os.path.isdir(late_stage))
    finally:
        os.rename = REAL_RENAME
        run_output._RENAME_REPLACES_EMPTY = os.name != "nt"
    # the stage the refused publication left, cleaned as this system does: removed where a folder opens, left and said
    # where none does (CodeRabbit #321, round 47)
    with contextlib.redirect_stderr(io.StringIO()) as said_late_win:
        late_win_cleaned = run_output.release_claimed()
    win_ok = (win_ok and cleaned_as_this_system_does(late_win_cleaned, late_stage, said_late_win.getvalue())
              and run_output.taken(there) and not run_output.taken(os.path.join(tmp, "not-made")))
    # ... and on Windows a Python whose os.mkdir() makes no folder its owner's alone (before 3.11.10, 3.12.4 and 3.13:
    # CVE-2024-4030) is refused at the claim, no stage made, and one that makes it so claims; the run it publishes
    # keeps the stage's private access, said on stderr, where chmod() would set only the read-only flag. Elsewhere
    # every Python's stage is private by its mode (CodeRabbit #321)
    PYTHONS = {(3, 11, 9, "final", 0): False, (3, 11, 10, "final", 0): True, (3, 12, 3, "final", 0): False,
               (3, 12, 4, "final", 0): True, (3, 13, 0, "alpha", 6): False, (3, 13, 0, "beta", 1): True,
               (3, 13, 18, "final", 0): True, (3, 14, 0, "final", 0): True, (3, 10, 14, "final", 0): False,
               (3, 10, 15, "final", 0): True, (3, 7, 17, "final", 0): False}
    real_private, old_out, kept_out = run_output._private_mkdir, os.path.join(tmp, "old"), os.path.join(tmp, "kept")
    said, old_refused = io.StringIO(), None
    run_output._WINDOWS = True
    try:
        windows_versions = {v: run_output._private_mkdir(v) for v in PYTHONS} == PYTHONS
        run_output._private_mkdir = lambda version=None: False
        try:
            run_output.claim(old_out)
        except run_output.NotPrivate as e:
            old_refused = str(e)
        run_output._private_mkdir = lambda version=None: True
        kept_stage = run_output.claim(kept_out)
        with contextlib.redirect_stderr(said):
            run_output.publish(kept_stage, kept_out)
    finally:
        run_output._WINDOWS, run_output._private_mkdir = os.name == "nt", real_private
    private_ok = (windows_versions and (os.name == "nt" or all(run_output._private_mkdir(v) for v in PYTHONS))
                  and old_refused is not None and "CVE-2024-4030" in old_refused and run_output._claimed == []
                  and old_refused.endswith("; train with Python 3.11.10, 3.12.4, 3.13 or later")
                  and not os.path.exists(run_output.stage_of(old_out)) and not os.path.exists(old_out)
                  and "its owner's alone: on Windows it keeps the stage's private access list" in said.getvalue()
                  and os.path.isdir(kept_out) and not os.path.exists(kept_stage)
                  and (os.name != "posix" or stat.S_IMODE(os.stat(kept_out).st_mode) == 0o700))
    win_ok = win_ok and private_ok
output_ok = output_ok and mode_ok and win_ok
if not (mode_ok and win_ok):
    print(f"run_output: the stage private through its rename and the published folder with a new folder's mode, an "
          f"<out> there refused {mode_ok} ({modes}, at the rename {AT_RENAME}, refused {refused_there}; a mode that "
          f"cannot be set, the run published {stuck_ok}; under a default access list, or none read, {acl_ok} "
          f"{acl_seen if os.name == 'posix' else ''}, lists kept here {lists_kept}; the folders made for it its "
          f"owner's to write {parents_ok}), the same where a rename does not replace a folder {win_ok}; a parent's "
          f"group changed, the run private {group_ok if os.name == 'posix' else ''}; entries that let others in "
          f"(macOS) refused {mac_ok} {mac_claims}, entries of a file there {listed_seen if os.name == 'posix' else ''}")
# train_final.py claims and publishes its <out dir> as train.py does (run_output.py): every file into <out dir>.partial,
# then one rename, so no rerun writes into a completed run or leaves it without its manifest, and a run that fails
# publishes nothing; <out dir> checked, new and outside any stage, before anything is computed (CodeRabbit
# #321). The run itself needs LightGBM, which CI has not: its text is checked here, its run in the round's local check
after_final_claim = FINAL[FINAL.index("run_output.claim(OUT)"):]
final_ok = ("os.path.join(OUT" not in after_final_claim and after_final_claim.count("os.path.join(STAGE") == 4
            and "try:\n    try:\n        STAGE = run_output.claim(OUT)" in FINAL
            and after_final_claim.index("json.dump(meta, fh, indent=1)") < after_final_claim.index(
                "run_output.publish(STAGE, OUT)")
            and "except BaseException:\n    run_output.release_claimed()" in after_final_claim
            and "    except run_output.OutTaken:\n        sys.exit(f\"{OUT} is there already: give each run a new "
                "directory" in FINAL
            and FINAL.index("run_output.taken(OUT)") < FINAL.index("VOCAB = counted_before")
            and FINAL.index("run_output.reserved(OUT)") < FINAL.index("VOCAB = counted_before")
            and ".train_final.lock" not in FINAL and "os.replace(" not in FINAL)
# ... and each trainer prints its summary before it publishes, and nothing after: a Ctrl-C, or a stdout gone, while
# it printed after the publication ended a published run as a failed one, which a rerun found taken; before it, the
# run stops unpublished and can be run again (CodeRabbit #321)
RELEASED = ("except BaseException:\n    run_output.release_claimed()   # this run's own stage, if it made one (claim)"
            "\n    raise")
final_ok = (final_ok and TRAIN.index("AUC change vs full on 4-7 Dec") < TRAIN.index("run_output.publish(STAGE, OUT)")
            and FINAL.index("for name, m in meta[\"models\"].items():\n        print(") < FINAL.index(
                "run_output.publish(STAGE, OUT)")
            and all(text.rstrip().endswith(RELEASED) and text.count("run_output.publish(") == 1
                    and text[text.index("run_output.publish(STAGE, OUT)"):].count("print(") == 0
                    for text in (TRAIN, FINAL)))
output_ok = output_ok and final_ok
labels_ok = labels_ok and output_ok
country_ok = country_ok and labels_ok
# the time since the last code is from the latest one, whatever order the codes come in (gen3_tracker.js: the same)
recency_ok = (dynamic_features([("V", 15.0), ("K", 0.0)], 15)["t_since_last"] == 0
              and dynamic_features([("K", 0.0), ("V", 15.0)], 15)["t_since_last"] == 0
              and dynamic_features([("V", 0.0), ("K", 4.1)], 15)["t_since_last"] == 15 - 4.1
              and dynamic_features([], 15)["t_since_last"] == 15
              # a contact code is a label, no activity: "V:0 D:1" at 15 s is "V:0" there, as a call with it no longer
              # counts it (CodeRabbit #321)
              and {k: v for k, v in dynamic_features([("V", 0.0), ("D", 1.0)], 15).items()}
              == dynamic_features([("V", 0.0)], 15)
              and dynamic_features([("V", 0.0), ("D", 1.0)], 15)["n_tok"] == 1
              and dynamic_features([("V", 0.0), ("D", 1.0)], 15)["t_since_last"] == 15)
# The bot rules that split the afj setup by country need it known: a live visit has none (Visit.static leaves it
# blank), nor does "unknown", the scorer's word for an IP that gave none, and then neither rule applies, so a US visit
# is never flagged afj_machine for a country no one knows. On 20bf490 a blank country read as not US, and every live
# visit of that setup was afj_machine (CodeRabbit #321). Controls: a known country splits the setup as before.
AFJ = dict(start_unix=1796585132, viewport_width=1920.0, os="Windows", browser="Chrome")
bot_ok = (bot_rule_codes(VisitStatic(**AFJ), "America/Los_Angeles") == []
          and bot_rule_codes(VisitStatic(**AFJ, country="unknown"), "America/Los_Angeles") == []
          and bot_rule_codes(VisitStatic(**AFJ, country="US"), "America/Los_Angeles") == ["afj_us_unpaid"]
          and bot_rule_codes(VisitStatic(**AFJ, country="DE"), "America/Los_Angeles") == ["afj_machine"]
          and bot_rule_codes(VisitStatic(**AFJ, country="US", utm_source="google"), "America/Los_Angeles") == []
          and bot_rule_codes(VisitStatic(**AFJ), "America/Los_Angeles", "afjfyfggfe") == ["afj_source"])
print(f"bot rules: the afj setup split by country only when the country is known: {bot_ok}")
print(f"uuid time: {uuid_ok}; order, start and dedupe: {order_ok}; cap at 200, a later contact kept: {cap_ok}; "
      f"first-event fields from the start event alone, other hosts left out, none without a start, an empty "
      f"viewport width none, a width the export writes read as training reads it ({export_width_ok}): {visit_ok}; "
      f"training rows end at the contact: {frame_ok}; "
      f"time since the last code: {recency_ok}; the country and the contact flags as the export writes them, and a "
      f"training run's output published whole or not at all ({output_ok}) ({labels_ok}): {country_ok}")
sys.exit(0 if not failed and replay_ok and ties_ok and fmt_ok and url_ok and entry_ok and personal_ok and cut_ok and horizon_ok and sample_ok and uuid_ok and order_ok
         and cap_ok and visit_ok and frame_ok and recency_ok and vocab_ok and fixtures_ok and lists_ok
         and country_ok and same_row_ok and bot_ok and cohort_ok and monitor_ok and history_ok and shape_ok
         and utc_ok else 1)
