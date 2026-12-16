"""Load the PostHog parity sample (31 visits of 4-7 Dec) as browser events, for the browser-clock tests.

parity/raw_events_sample.psv        every event of the visits: the fields the encoder reads, PostHog `timestamp` in ms
parity/raw_events_clock_sample.psv  per visit, uuid time minus `timestamp` for each event, in (timestamp, event, uuid) order
parity/entry_urls_sample.psv        each visit's first $current_url, with only the parameters the entry fields read:
                                    utm_source, utm_campaign, and gclid and msclkid with their values replaced (only
                                    their presence counts)
parity/browser_clock_expected_sample.psv  sql/full_visits_browser_clock.sql run on the same visits: s0_ms, entry fields, sequence
parity/visit_starts_sample.psv      s0 of the server-time export (tests/test_posthog_parity.py), for the same visits

The event uuids here are rebuilt from the uuid time (UUIDv7 layout, same order as the real ones); the real uuids are not
kept. Fetched read-only with the queries in sql/parity_sample.sql.

The loader refuses a sample it cannot rebuild exactly (CodeRabbit #321):
- the five files must hold the same visits;
- the events the export reads are those whose uuid is a UUIDv7 by its version, whatever its time against the
  timestamp: a raw sample with the uv column (sql/parity_sample.sql) names them, and the loader takes those whatever
  their uuid time, as the export does (CodeRabbit #321); without the column (the files of 4-7 Dec), a uuid time more
  than a day from the timestamp marks an event that is no UUIDv7, which the sample would have to name, and the load
  stops (those files hold none);
- the raw and clock files pair rows by order, so rows of one visit that share a timestamp and an event must encode the
  same, and must have the same first-event fields where one of them can start the visit, its time no later than the
  earliest a row that can start it takes (CodeRabbit #321); a raw sample with the rn column (sql/parity_sample.sql)
  numbers its rows in the clock file's order, and its rows pair by that number, tied ones too, the numbers 1 to n in
  (timestamp, event) order (CodeRabbit #321); a raw sample with the d column holds each row's offset, read with the
  row, and its clock file must be that column, written from it (write_clock), not a second read (CodeRabbit #321);
- the files keep no uuid order within a millisecond, so two different codes must not share one at or after the visit's
  start (before it the export counts no code) (CodeRabbit #321), nor two businessclass hosts the millisecond the visit
  starts in: either event could be its first, and give its site (CodeRabbit #321);
- without the host column every event takes its entry URL's host, so a visit with an empty entry URL needs the column;
- a raw sample holds the four first-event fields (FIRST_FIELDS) all or none (CodeRabbit #321);
- no entry URL, nor any value it carries, nor an entry field of the export looks like personal data (CodeRabbit #321).
The replay takes the events the export takes: one captured at or after the export's cutoff by its uuid time (the
number in sql/full_visits_browser_clock.sql, eu) is in no visit of the export, and the loader leaves it out; the raw and
clock files keep it (CodeRabbit #321).
The sample of 4-7 Dec passes all of them. It has no per-event device, OS, browser or viewport: they are filled from the
export's values, so the parity on those four fields is not an independent check. Their rule (the values of the visit's
first event on a businessclass host, empty when it lacks one) is tested on made-up visits in test_encode_event.py and
test_js_vs_python.js. It has no per-event host either: each event gets its entry URL's host, which gives all 31 starts
the export has (test_browser_clock_parity.py); a raw sample with the host column (sql/parity_sample.sql) gives each
event its own, so an event on another host neither starts the visit nor gives its fields.
"""
import errno
import math
import os
import re
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from gen3_features import (FLOAT32_MAX, NO_NUMBER, SITE_HOST_MARK, encode_event, export_width,  # noqa: E402
                           extract_url_parameter, looks_personal, url_path, width_number)


def raw_width(text):
    """An event's own width as the raw sample holds it ($viewport_width, vw), read as the replay reads an event's width
    (Visit.static: width_number's grammar) and as the export keeps it (whole pixels, none beyond a float32,
    export_width): a width of another form, "abc", is none, as HogQL's toFloat and Visit.static read it.
    export_width(), the strict parser of the export's own column, stopped the replay on it, a later pageview's
    malformed width taking the whole sample down (CodeRabbit #321, round 47)."""
    if text in NO_NUMBER:
        return None
    x = width_number(text)
    return float(math.trunc(x)) if math.isfinite(x) and abs(x) <= FLOAT32_MAX else None


def url_host_of(url):
    """The host of a URL as the export writes it (https://host/path), "" for an empty one."""
    parts = url.split("/")
    return parts[2] if len(parts) > 2 else ""


# The sample's entry URLs carry only the parameters the entry fields read, utm_source and utm_campaign, and gclid and
# msclkid with their values replaced (only their presence is a feature): the search form's parameters hold the
# visitor's itinerary (CodeRabbit #321). The loader checks it before it returns a visit (load_v2_visits), as
# make_fixtures.py copies the URL whole into a fixture; test_browser_clock_parity.py checks the sample's files with the
# same two (CodeRabbit #321). Names only are said, never values.
FEATURE_PARAMS = {"utm_source", "utm_campaign", "gclid", "msclkid"}


def url_params(url):
    """The parameters of a URL as the features read them (gen3_features.extract_url_parameter): each name=value after
    the URL's first '?' or '#', at a '?', '#' or '&', a fragment's too ("#gclid=..."); in the query, a part with no '='
    as well. A fragment's part with no '=' ("#section") is none (CodeRabbit #321)."""
    marks = [i for i in (url.find("?"), url.find("#")) if i >= 0]
    if not marks:
        return []
    fragment = url.find("#")
    return [m.group() for m in re.finditer(r"[^?#&]+", url[min(marks) + 1:])
            if "=" in m.group() or fragment < 0 or min(marks) + 1 + m.start() < fragment]


def params_seen(urls):
    """(the names of parameters the features do not read, the click ids whose value is neither "redacted" nor empty: an
    empty one stays empty, as has_gclid reads it (sql/parity_sample.sql) (CodeRabbit #321))"""
    parts = [p for url in urls for p in url_params(url)]
    odd = sorted({p.split("=", 1)[0] for p in parts} - FEATURE_PARAMS)
    shown = sum(1 for p in parts if p.split("=", 1)[0] in ("gclid", "msclkid")
                and p.split("=", 1)[1:] not in ([], [""], ["redacted"]))
    return odd, shown


def fake_uuid7(ms, seq, idx):
    """A UUIDv7 for the event at `idx` of its visit, the `seq`-th in its millisecond: its time, then the two in order.
    The version and variant groups hold three hex digits each, so a count past 4,095 stays at fff there and the last
    group, the event's index, keeps the order: "7{seq:03x}" made "71000" of the 4,097th event of one millisecond, no
    UUID (CodeRabbit #321)."""
    h = f"{ms:012x}"
    return f"{h[:8]}-{h[8:]}-7{min(seq, 0xfff):03x}-8{min(idx, 0xfff):03x}-{idx:012x}"


class SampleError(ValueError):
    """The parity sample cannot be rebuilt exactly."""


class HolderLeft(OSError):
    """write_whole(): the file is written, renamed into place, but the folder of its own it was made in (Windows) could
    not be removed after (CodeRabbit #321, round 48)."""


# The columns of the expected file, as the recipe saves them (sql/parity_sample.sql): any other is refused (load_visits)
EXPECTED_COLUMNS = ("visit_key", "s0_ms", "site", "start_unix", "device", "os", "browser", "viewport_width",
                    "utm_source", "utm_campaign", "has_gclid", "has_msclkid", "landing_path", "seq_tokens_n",
                    "sequence_from_start", "t_exit_s")


def psv_columns(path):
    """The columns a parity file's header names, read whatever rows follow: a file of its header alone has no row to
    read them from (CodeRabbit #321)."""
    with open(path, encoding="utf-8") as fh:
        return fh.readline().rstrip("\n").split("|")


def unlisted_now(part, path):
    """The part file `part`, just made, before anything is written to it, with no entry of macOS's access lists that
    lets another user in: a folder passes such entries on, chmod()'s 0600 does not take them away, and the fixture,
    visit keys and event sequences, was written and published readable by that user (CodeRabbit #321, round 52). A list
    that cannot be read raises too (run_output._allows_others): nothing is written, and `path` stays as it was. No
    list is read on any other system, where the mode, or the folder of its own on Windows, keeps the file its
    owner's."""
    import run_output   # gen3/ is on the path (above)
    if run_output._allows_others(part):
        raise OSError(errno.EPERM, f"{os.path.dirname(part)} passes on access-list entries that let other users read "
                                   f"{path} (macOS); nothing was written: remove the folder's entries (chmod -N) or "
                                   "write it in a folder of your own")


def write_whole(path, text):
    """`text` written to `path` whole or not at all: to a file of its own beside it, closed in a with block, so a write
    or a flush that fails raises, and renamed over `path` only then (os.replace). A write that fails leaves `path` as it
    was and no file of its own: a flush that failed as the file was closed, the disk full, said nothing, and a reader
    took the JSON or the clock file cut short (CodeRabbit #321). make_fixtures.py writes its fixtures with this one. The
    file is its owner's alone (0600), whatever the umask and whatever the file there allowed: its visit keys and event
    sequences stay out of other users' reach, where a fixture of 0600 came back 0644 under a umask of 022 (CodeRabbit
    #321). Each call has a file of its own, made new (tempfile.mkstemp): two writes of one path in one process shared
    one named by the process's id, the second emptied it under the first, and the first published it empty, or its
    rename failed after the second's (CodeRabbit #321, round 43). On Windows, where chmod() sets the read-only flag
    alone and a file takes the access list its folder passes on, the file is made in a folder of its own, its owner's
    alone (os.mkdir's 0o700, the releases run_output._private_mkdir names), whose list it takes and keeps through the
    rename; a Python whose os.mkdir() makes no such folder writes nothing. Made beside the target, it took the folder's
    list, another user's read among it (CodeRabbit #321, round 47). That folder left after the rename raises HolderLeft,
    the file written: raised as any other error, it read as a file not written, its new content there all the same
    (CodeRabbit #321, round 48). A write that fails, its folder not removed either, raises the write's own error, its
    errno too, the folder's said with it: the folder's error alone, EBUSY, hid the full disk that stopped the write, the
    one cause a retry must fix first (CodeRabbit #321, round 49)."""
    parent = os.path.dirname(os.path.abspath(path))
    holder = None
    if _PRIVATE_HOLDER:
        import run_output   # gen3/ is on the path (above)
        if not run_output._private_mkdir():
            raise OSError(13, f"{path}: this Python makes no folder its owner's alone on Windows (CVE-2024-4030), so "
                              "the fixture would take the access its folder passes on; nothing was written. Use Python "
                              "3.11.10, 3.12.4, 3.13 or later")
        holder = tempfile.mkdtemp(dir=parent, prefix="." + os.path.basename(path) + ".", suffix=".private")
    try:
        fd, part = tempfile.mkstemp(dir=holder or parent, prefix=os.path.basename(path) + ".", suffix=".part")
        try:
            try:
                os.chmod(part, 0o600)   # mkstemp's 0600 less the umask's bits: the owner's to read and write, whatever
                unlisted_now(part, path)   # ... and no entry of macOS's that lets another user in, before a byte
                fh = open(fd, "w", encoding="utf-8")
            except BaseException:
                os.close(fd)
                raise
            with fh:
                fh.write(text)
            os.replace(part, path)
        except BaseException as error:   # the write's own error goes on, the part file's removal failing or not
            if os.path.exists(part):
                try:
                    os.remove(part)
                except OSError as e:   # noqa: silent — said with the write's error, which goes on (below)
                    left = f"its part file, {part}, could not be removed either ({e}); remove it by hand"
                    if isinstance(error, OSError):
                        raise OSError(error.errno, f"{path} was not written ({error.strerror or error}); {left}") \
                            from error
                    if hasattr(error, "add_note"):
                        error.add_note(left)
            raise
    except BaseException as error:   # not written: its folder removed, or said with the write's own error
        if holder is not None:
            try:
                os.rmdir(holder)
            except OSError as e:   # noqa: silent — said with the write's error, which goes on (below)
                left = (f"the folder it was to be made in, {holder}, could not be removed either ({e}); remove it by "
                        "hand")
                if isinstance(error, OSError):
                    raise OSError(error.errno, f"{path} was not written ({error.strerror or error}); {left}") from error
                if hasattr(error, "add_note"):
                    error.add_note(left)
        raise
    if holder is not None:
        try:
            os.rmdir(holder)
        except OSError as e:
            raise HolderLeft(e.errno, f"{path} is written, but the folder it was made in, {holder}, could not be "
                                      f"removed ({e}); remove it by hand") from e


# Where the file is made in a folder of its own first, its owner's alone (write_whole): Windows, whose files take
# their folder's access list
_PRIVATE_HOLDER = os.name == "nt"


def read_psv(path):
    """The rows of a parity file, each as many fields as its header names. The export writes a value as it is, so a "|"
    in a URL or a campaign would split it and shift every later field of its row: such a row is refused, not read with
    its values in the wrong columns (CodeRabbit #321). A header that names a column twice is refused too: the row would
    keep the second value of the two, and a right one there would hide a wrong first (CodeRabbit #321).
    make_fixtures.py and test_posthog_parity.py read with this one."""
    return read_psv_whole(path)[1]


def read_psv_whole(path):
    """(the columns its header names, its rows) of a parity file, as read_psv() reads them, from one open of it: a
    header read in another open could be another file's, one put in its place between the two (CodeRabbit #321, round
    45)."""
    rows = []
    with open(path, encoding="utf-8") as fh:
        head = fh.readline().rstrip("\n").split("|")
        twice = sorted({c for c in head if head.count(c) > 1})
        if twice:
            raise SampleError(f"{os.path.basename(path)}: its header names {', '.join(twice)} twice")
        for n, line in enumerate(fh, start=2):
            if not line.strip():
                continue
            values = line.rstrip("\n").split("|")
            if len(values) != len(head):
                raise SampleError(f"{os.path.basename(path)} line {n}: {len(values)} fields, its header names "
                                  f"{len(head)}: a '|' in a value")
            rows.append(dict(zip(head, values)))
    return head, rows


ENCODER_FIELDS = ("fld", "et", "ep", "fls", "tr", "fq", "wg")
DAY_MS = 86_400_000
EXPORT_SQL = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "sql",
                          "full_visits_browser_clock.sql")


# The export's cutoff by uuid time, its expression read token by token with any white space between, line breaks and
# a trailing space too: a query laid out anew keeps its cutoff, where one space after the figure stopped every replay
# (CodeRabbit #321)
_UUID_CUTOFF_RE = re.compile(
    r"\breinterpretAsUInt64\s*\(\s*reverse\s*\(\s*unhex\s*\(\s*substring\s*\(\s*replaceAll\s*\("
    r"\s*toString\s*\(\s*uuid\s*\)"
    r"\s*,\s*'-'\s*,\s*''\s*\)\s*,\s*1\s*,\s*12\s*\)\s*\)\s*\)\s*\)\s*<\s*(\d+)\b")
# ... the figure alone, the comparison's whole operand: what follows it, past white space, ends the condition (the end,
# a ")" or ",", or the next keyword). "< 1796893200000 + 1" read as 1796893200000 kept in SQL an event of that
# millisecond the replay dropped, and "1796893200000.5" the same (CodeRabbit #321, round 46)
_CUTOFF_END_RE = re.compile(r"\s*(?:$|[),]|(?i:and|or|group|order|limit|having|window|union|settings|format)\b)")
# a part of the query: a line that starts it, "WITH s AS (" or "eu AS ("
_CTE_RE = re.compile(r"^[ \t]*(?:WITH\s+)?(\w+)\s+AS\s*\(", re.I | re.M)


def without_comments(sql):
    """The query text `sql` with its comments, "--" to the end of the line and "/* ... */", each character of them a
    space but for its line breaks, so every offset is the text's own: the two readers of the cutoff read the code alone,
    from one scan. Text inside quotes is code, a "--" there no comment. A copy of the cutoff in a block comment was read
    as a second cutoff, and the sample refused (CodeRabbit #321, round 43)."""
    out, i, n = list(sql), 0, len(sql)
    while i < n:
        if sql[i] == "'":   # a quoted text, to its closing quote ('' and \' are quotes inside it)
            i += 1
            while i < n and sql[i] != "'":
                i += 2 if sql[i] == "\\" or sql.startswith("''", i) else 1
            i += 1
        elif sql.startswith("--", i):
            end = sql.find("\n", i)
            end = n if end < 0 else end
            out[i:end] = " " * (end - i)
            i = end
        elif sql.startswith("/*", i):
            end = sql.find("*/", i + 2)
            end = n if end < 0 else end + 2
            out[i:end] = [c if c == "\n" else " " for c in sql[i:end]]
            i = end
        else:
            i += 1
    return "".join(out)


def export_cutoff_ms(sql=None):
    """The export's cutoff by uuid time, in ms, read from sql/full_visits_browser_clock.sql (eu), so the replay and the
    export keep one cutoff: an event captured at or after it is in no visit of the export (CodeRabbit #321). `sql` is
    the query's text, the file's when None. The cutoff is the one comparison of the uuid's time in the query, inside its
    eu part, read with any white space (_UUID_CUTOFF_RE), comments left out (without_comments): SampleError for none,
    for more than one, or for one outside eu. Inside eu's own parentheses: after eu's opening alone, a cutoff in the
    outer SELECT, eu the last part, read as eu's, and the replay cut every visit by it (CodeRabbit #321, round 44). And
    SampleError for a figure that is not the comparison's whole operand (_CUTOFF_END_RE): a "+ 1" after it was left
    out, and the replay cut a millisecond before SQL did (CodeRabbit #321, round 46)."""
    if sql is None:
        with open(EXPORT_SQL, encoding="utf-8") as fh:
            sql = fh.read()
    sql = without_comments(sql)
    found = list(_UUID_CUTOFF_RE.finditer(sql))
    if len(found) != 1:
        raise SampleError(f"sql/full_visits_browser_clock.sql: {len(found)} cutoffs by uuid time, not one")
    opened = next((m for m in reversed(list(_CTE_RE.finditer(sql))) if m.start() < found[0].start()), None)
    part = opened.group(1) if opened else None
    if part == "eu" and found[0].start() > _closing(sql, opened.end()):
        part = "the query after eu"
    if part != "eu":
        raise SampleError(f"sql/full_visits_browser_clock.sql: its cutoff by uuid time is in {part or 'no part'}, "
                          "not eu")
    if not _CUTOFF_END_RE.match(sql, found[0].end()):
        raise SampleError(f"sql/full_visits_browser_clock.sql: its cutoff by uuid time is {found[0].group(1)} followed "
                          f"by {sql[found[0].end():].strip().split(chr(10))[0][:20]!r}, no whole number alone the "
                          "replay can read")
    return int(found[0].group(1))


def _closing(sql, i):
    """Where the ")" is that closes the "(" right before `i` in `sql`, its comments blank (without_comments), quoted
    text skipped; len(sql) for none."""
    depth, quote = 1, None
    while i < len(sql):
        c = sql[i]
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
            if depth == 0:
                return i
        i += 1
    return len(sql)


def cutoff_match(sql):
    """The match of the cutoff by uuid time in the query text `sql` itself (_UUID_CUTOFF_RE), outside its comments, so
    a test can change the query where export_cutoff_ms() reads it, whatever white space is around the figure: a change
    of the text "< <ms>" and a line break missed a figure with a space after it (CodeRabbit #321). Its offsets are the
    text's own: comments are read as spaces of their length (without_comments). None for none, or more than one."""
    found = list(_UUID_CUTOFF_RE.finditer(without_comments(sql)))
    return found[0] if len(found) == 1 else None


def trigger_of(row):
    """The trigger prop of a raw row as its event had it. With the trp column (sql/parity_sample.sql), "1" is an event
    that has one, its value as written, empty too, which proactive_shown encodes as "P", and "0" one that has none, which
    gives no code; the two would else read alike, both an empty `tr` (CodeRabbit #321). The files of 4-7 Dec predate the
    column, and an empty `tr` there reads as none, as before: none of their 12 proactive_shown rows has an empty one.
    Both readers of a raw sample read it so (load_v2_visits, test_posthog_parity.py). SampleError for a trp that is
    neither: read as "0", a "2" gave no code, and the replay could match an empty export (CodeRabbit #321)."""
    if "trp" in row:
        if row["trp"] not in ("0", "1"):
            raise SampleError(f"{row.get('k', '?')}: a raw row's trp is {row['trp']!r}, not 0 or 1 (whether the event "
                              "has a trigger)")
        return row["tr"] if row["trp"] == "1" else None
    return row["tr"] or None


def code_props(row):
    """The props of a raw row its code is read from (encode_event), and its elements chain: those the loader gives
    the event, and those a tie of rows is compared by (row_code)."""
    return ({"field": row["fld"] or None, "$event_type": row["et"] or None, "empty_press": row["ep"] or None,
             "fields": row["fls"] or None, "trigger": trigger_of(row)},
            ("form.qf " if row["fq"] == "1" else "") + ("bbc-widget" if row["wg"] == "1" else ""))


def row_code(row):
    """The code a raw row's event encodes as (encode_event)."""
    return encode_event(row["ev"], *code_props(row))


# The first-event fields a raw sample can hold per event (sql/parity_sample.sql), and the props they are: with them, every
# event has its own, and the visit's come from its start event, as the export reads them; the files of 4-7 Dec predate
# them, and the loader copies the export's into every event, so those fields are not checked there
# (test_browser_clock_parity.py) (CodeRabbit #321).
FIRST_FIELDS = {"dev": "$device_type", "os": "$os", "br": "$browser", "vw": "$viewport_width"}


def one_row_each(rows, key, name):
    """The rows of a file of one row per visit, by their visit (`key`): a second row of one visit stops the load, where a
    dict would keep the last of the two and the comparison read one row of them (CodeRabbit #321)."""
    out = {}
    for r in rows:
        if r[key] in out:
            raise SampleError(f"{name}: visit {r[key]} has two rows")
        out[r[key]] = r
    return out


def offsets_of(rows, k):
    """The d column of a visit's raw rows (sql/parity_sample.sql), in their order, as integers: SampleError for a value
    that is none."""
    try:
        return [int(r["d"]) for r in rows]
    except ValueError:
        raise SampleError(f"{k}: a d of raw_events_sample.psv is no whole number of milliseconds") from None


def numbered_rows(rows, k):
    """A visit's raw rows in their rn order, the numbers 1 to n in (timestamp, event) order, as the sample numbers them
    (sql/parity_sample.sql); SampleError otherwise. The loader and write_clock() read them with this one: write_clock()
    took any numbers 1 to n, and wrote a clock file for rows the loader then refused (CodeRabbit #321). Only ASCII
    digits are a number: "²" is a digit to str.isdigit(), and int() of it raised ValueError past the SampleError the
    clock command says (CodeRabbit #321, round 50)."""
    rows = sorted(rows, key=lambda r: int(r["rn"]) if r["rn"].isascii() and r["rn"].isdigit() else 0)
    if ([r["rn"] for r in rows] != [str(i) for i in range(1, len(rows) + 1)]
            or any((int(a["ts"]), a["ev"]) > (int(b["ts"]), b["ev"]) for a, b in zip(rows, rows[1:]))):
        raise SampleError(f"{k}: rn does not number its rows 1 to {len(rows)} in (timestamp, event) order")
    return rows


def write_clock(parity_dir):
    """raw_events_clock_sample.psv written from raw_events_sample.psv's d column, each visit's offsets in its rows' rn
    order, the clock file's (timestamp, event, uuid): the two files of one read of the events (sql/parity_sample.sql)
    (CodeRabbit #321). SampleError, the clock file left as it was, for a raw file without d and rn, its header alone
    too, which wrote a clock file of no visit (CodeRabbit #321), for one of no row at all, d and rn there: a clock file
    of no visit beside the sample's other files, which hold visits, is no sample (CodeRabbit #321), or with rn not 1
    to n in (timestamp, event) order (numbered_rows); the file is written whole or not at all (write_whole). Its header
    and its rows are read in one open (read_psv_whole): a sample refreshed between two, its header read from the new
    file and its rows from the old, without rn, stopped on a KeyError, not on what to mend (CodeRabbit #321, round
    45)."""
    raw_path = os.path.join(parity_dir, "raw_events_sample.psv")
    head, raw_rows = read_psv_whole(raw_path)
    if not {"d", "rn"} <= set(head):
        raise SampleError("raw_events_sample.psv: no d and rn columns to write the clock file from")
    by_visit = {}
    for r in raw_rows:
        by_visit.setdefault(r["k"], []).append(r)
    if not by_visit:
        raise SampleError("raw_events_sample.psv: no row to write the clock file from")
    lines = [f"{k}|{' '.join(str(d) for d in offsets_of(numbered_rows(rows, k), k))}\n"
             for k, rows in sorted(by_visit.items())]
    write_whole(os.path.join(parity_dir, "raw_events_clock_sample.psv"), "k|uuid_minus_timestamp_ms\n" + "".join(lines))


def load_v2_visits(parity_dir):
    def one_each(name, key):
        return one_row_each(read_psv(os.path.join(parity_dir, name)), key, name)

    raw = read_psv(os.path.join(parity_dir, "raw_events_sample.psv"))   # many rows of one visit, one per event
    clock = {k: [int(x) for x in r["uuid_minus_timestamp_ms"].split()]
             for k, r in one_each("raw_events_clock_sample.psv", "k").items()}
    urls = {k: r["first_url"] for k, r in one_each("entry_urls_sample.psv", "k").items()}
    expected = one_each("browser_clock_expected_sample.psv", "visit_key")
    # ... without the original entry URL the recipe reads with it (url0, sql/parity_sample.sql), which it saves apart,
    # screened (entry_urls_sample.psv): kept in the expected file by mistake, it went whole into the fixtures, which
    # copy the expected row, an itinerary screened out of first_url with it (CodeRabbit #321, round 50). Nor any column
    # but those the recipe names (EXPECTED_COLUMNS) and utm_medium, which an older sample kept and is screened by name
    # below: the URL kept under another name, first_url, passed, and went into the fixtures whole (CodeRabbit #321,
    # round 52). Their names are said, never their values
    extra = [c for c in psv_columns(os.path.join(parity_dir, "browser_clock_expected_sample.psv"))
             if c not in EXPECTED_COLUMNS + ("utm_medium",)]
    if "url0" in extra:
        raise SampleError("browser_clock_expected_sample.psv: it holds url0, the original entry URL, which the recipe "
                          "saves apart as entry_urls_sample.psv (sql/parity_sample.sql); save the file without it")
    if extra:
        raise SampleError(f"browser_clock_expected_sample.psv: it holds {', '.join(extra)}, which the recipe does not "
                          "save (sql/parity_sample.sql names the columns); save the file without them")
    starts = set(one_each("visit_starts_sample.psv", "visit_key"))
    by_visit = {}
    for r in raw:
        by_visit.setdefault(r["k"], []).append(r)
    keys = {"raw_events_sample": set(by_visit), "raw_events_clock_sample": set(clock), "entry_urls_sample": set(urls),
            "browser_clock_expected_sample": set(expected), "visit_starts_sample": starts}
    every = set().union(*keys.values())
    gaps = {name: sorted(every - ks) for name, ks in keys.items() if ks != every}
    if gaps:
        raise SampleError(f"the parity files hold different visits; missing: {gaps}")
    # A value a link carried that looks like personal data (an email address, a phone number: gen3_features.looks_personal)
    # in a visit's entry URL, whole, or in the export's entry fields: the sample leaves such a visit out of every file
    # (sql/parity_sample.sql), and files that hold one are refused, never read on. Its name alone is said, not its
    # value. Ordinary values and the replaced click ids pass (CodeRabbit #321). The URL is screened whole as well, every
    # value it carries with it, as make_fixtures.py copies it whole into a fixture: an address in a fragment with no
    # '=' or in a second utm_campaign, which extract_url_parameter does not read, is in none of the three fields, and is
    # named as the URL's, first_url (CodeRabbit #321).
    for k in sorted(every):
        url = urls[k]
        said = [f for f, mine in (("utm_source", extract_url_parameter(url, "utm_source")),
                                  ("utm_campaign", extract_url_parameter(url, "utm_campaign")),
                                  ("landing_path", url_path(url)))
                if looks_personal(mine) or looks_personal(expected[k][f])]
        # ... and every other field of the export taken from a link's parameters (utm_medium, which the export selects
        # and no reader of the sample needs), as make_fixtures.py copies the expected row whole into the fixtures: a
        # regenerated sample that kept the column kept an address there (CodeRabbit #321)
        said += [f for f in sorted(expected[k]) if f.startswith("utm_") and f not in ("utm_source", "utm_campaign")
                 and looks_personal(expected[k][f])]
        if not said and looks_personal(url):
            said.append("first_url")
        if said:
            raise SampleError(f"{k}: its {', '.join(said)} looks like personal data (an email address or a phone "
                              "number): leave the visit out of every file (sql/parity_sample.sql)")
        # ... and a URL with a parameter the features do not read, or a click id whose value is not replaced, which
        # the export cannot have given (sql/parity_sample.sql): "?gclid=sample-id" passed the check above, and the URL
        # went whole into the replay and the fixtures. An empty click id and "redacted" pass (CodeRabbit #321)
        odd, shown = params_seen([url])
        if odd or shown:
            raise SampleError(f"{k}: its first_url carries "
                              + "; ".join(([f"parameters the features do not read ({', '.join(odd)})"] if odd else [])
                                          + ([f"{shown} click id(s) not replaced (gclid, msclkid)"] if shown else []))
                              + ": the sample keeps only utm_source, utm_campaign and the click ids replaced")
    # the four first-event fields, all or none: with some of them, own_first below would copy the export's four into
    # every event and the comparison skip them, the raw ones it has too (CodeRabbit #321)
    first_cols = [c for c in FIRST_FIELDS if raw and c in raw[0]]
    if first_cols and len(first_cols) != len(FIRST_FIELDS):
        raise SampleError(f"raw_events_sample.psv: it has {', '.join(first_cols)} of the first-event fields "
                          f"{', '.join(FIRST_FIELDS)}, which a sample holds all or none")
    cutoff = export_cutoff_ms()
    visits = []
    for k, rows in sorted(by_visit.items()):
        # the order of the clock sample: by the rows' own numbers where the sample has them (rn), the clock file's
        # order, (timestamp, event, uuid), and its rows then pair with their offsets whatever ties they hold; else by
        # (timestamp, event), the file's order within a tie, which the guards below check (CodeRabbit #321)
        numbered = "rn" in rows[0]
        if numbered:
            rows = numbered_rows(rows, k)
        else:
            rows.sort(key=lambda r: (int(r["ts"]), r["ev"]))
        if len(rows) != len(clock[k]):
            raise SampleError(f"{k}: {len(rows)} raw events, {len(clock[k])} clock offsets")
        # a raw sample with the d column (sql/parity_sample.sql) holds each row's offset, read with the row, and the
        # clock file is written from it (write_clock): an offset the clock file gives a row is then its own, and a
        # clock file of another read of the events, which a copy of an event arrived between the two could make keep
        # another row of its uuid, is refused (CodeRabbit #321)
        if "d" in rows[0] and offsets_of(rows, k) != clock[k]:
            raise SampleError(f"{k}: raw_events_clock_sample.psv is not the d column of raw_events_sample.psv: write "
                              "it from that file (python -I tests/parity_data.py clock <folder>)")
        # what a row's code depends on, and with the host column its host, which decides whether it starts the visit
        # (CodeRabbit #321): tied rows that differ in any of it could have their offsets swapped unseen. A row not from
        # posthog-js (uv not 7), which the sample keeps to be seen and the loader leaves out below, takes no part in
        # this: it is left out whatever offset it gets, a UUIDv7 row given its offset would land far from its own time,
        # which the comparison with the export shows, and it keeps its place in the pairing (CodeRabbit #321). The rows
        # are paired with their offsets first: tied rows that all fall at or after the export's cutoff, whichever offset
        # each takes (they share the timestamp, so the times are the same few), are in no visit, and differing does not
        # matter; with one of them before it, the one kept could be either (CodeRabbit #321). Tied rows that all have the
        # same offset take the same time whichever of them takes which: swapping their offsets changes nothing, and they
        # pass, also when their widths differ, a later pageview's no visit's start (the start's own millisecond has its
        # checks below) (CodeRabbit #321)
        code_fields = (ENCODER_FIELDS + (("trp",) if "trp" in rows[0] else ())
                       + (("host",) if "host" in rows[0] else ()))
        # ... and the first-event fields, the event's own: two such rows with widths 1920 and 390 would give the start
        # the other's width once their offsets swapped (CodeRabbit #321)
        tie_fields = code_fields + tuple(c for c in FIRST_FIELDS if c in rows[0])
        # ... each read as the replay reads it, the width in whole pixels (export_width): two widths of 390.1 and 390.9
        # start the visit with 390 whichever takes which offset, and were refused (CodeRabbit #321, round 46)
        def tie_value(r, f):
            return raw_width(r[f]) if f == "vw" else r[f]
        first_fields = tuple(c for c in FIRST_FIELDS if c in rows[0])
        tied, tied_codes, tied_coded, tied_start, tied_offsets, kept = {}, {}, {}, {}, {}, set()
        for r, d in zip(rows, clock[k]):
            if r.get("uv", "7") == "7":
                tied.setdefault((r["ts"], r["ev"]), set()).add(tuple(tie_value(r, f) for f in tie_fields))
                # ... and for a tie that can start the visit, what the start takes from its row: the code, the host and
                # the first-event fields; two on-site quote_field_focus rows of "passengers" and "constructor", their
                # host and fields alike, start the visit with Fx and give "Fx:0 Fx:0.4" whichever takes the earlier
                # offset, and their raw fields refused them (CodeRabbit #321, round 48)
                tied_start.setdefault((r["ts"], r["ev"]), set()).add(
                    (row_code(r), r.get("host")) + tuple(tie_value(r, f) for f in first_fields))
                tied_codes.setdefault((r["ts"], r["ev"]), set()).add(tuple(r[f] for f in code_fields))
                # ... its code alone, its host aside, for a tie none of whose rows can start the visit: two such
                # quote_field_focus rows of fields the encoder has no letter for, "passengers" and "constructor", both
                # encode as Fx, and swapping their offsets leaves the same codes at the same times; their raw fields
                # refused them (CodeRabbit #321, round 44). An Fx and an Fe still differ
                tied_coded.setdefault((r["ts"], r["ev"]), set()).add(row_code(r))
                tied_offsets.setdefault((r["ts"], r["ev"]), set()).add(d)
                if int(r["ts"]) + d < cutoff:
                    kept.add((r["ts"], r["ev"]))
        # The first-event fields matter only where a row of the tie can start the visit: a tie whose every time falls
        # after the start moves those fields between two rows that start nothing, and swapping their offsets leaves
        # the same codes at the same times; it loads (CodeRabbit #321). The start is the earliest time a row that can
        # start the visit takes before the cutoff, whichever offset each row of a tie takes: a tie whose rows differ and
        # can reach that millisecond is refused below, and one whose rows are alike starts the visit the same way
        # whichever row takes the earlier offset (CodeRabbit #321). A tie that can reach the start's millisecond is read
        # as before.
        def can_start(r):
            host = r["host"] if "host" in r else url_host_of(urls[k])
            return SITE_HOST_MARK in host and not r["ev"].startswith("gen3_")
        certain_start = min((int(r["ts"]) + d for r, d in zip(rows, clock[k])
                             if r.get("uv", "7") == "7" and can_start(r) and int(r["ts"]) + d < cutoff), default=None)
        # ... and only where a row of the tie can start the visit at all: twins on another host, alike but for those
        # fields, give no start whatever offsets they take, and their codes are the same at the same times; refused
        # before, though nothing of the replay changed (CodeRabbit #321)
        startable = {(r["ts"], r["ev"]) for r in rows if r.get("uv", "7") == "7" and can_start(r)}

        # ... and codes that differ matter only where a row can start the visit, or a time of the tie can fall at or
        # after the start: two off-site rows of different fields, whatever offsets they swap, are both before a start
        # they cannot move, and the export counts neither (off >= 0); refused before (CodeRabbit #321). Where none of
        # the tie can start the visit, their hosts do not matter either: two off-site pageviews alike but for their
        # hosts give the same codes at the same times, whichever offset each takes, and were refused for the hosts
        # alone (CodeRabbit #321)
        # ... and only where one of their times falls in the visit, from its start to the cutoff: a row put before the
        # start, and one at or after the cutoff, give no code either way, whichever offset each takes; refused before,
        # the time past the cutoff counted as one at or after the start (CodeRabbit #321)
        # ... and a tie of which a row can start the visit matters as one only while one of its times can reach the
        # start: every time of it after the start, no row of it starts the visit whichever offset it takes, and its
        # codes are compared as those of a tie none of whose rows can, its hosts and first-event fields aside; an
        # on-site and an off-site pageview 2.0 and 2.4 s after the start give "V:2 V:2.4" either way, and were refused
        # for their hosts (CodeRabbit #321, round 43)
        def swap_matters(at):
            after_start = certain_start is not None and int(at[0]) + min(tied_offsets[at]) > certain_start
            if at in startable and not after_start:
                return len(tied_start[at]) > 1
            return len(tied_coded[at]) > 1 and (certain_start is None or any(
                certain_start <= int(at[0]) + d < cutoff for d in tied_offsets[at]))
        if not numbered and any(len(x) > 1 and len(tied_offsets[at]) > 1 and at in kept and swap_matters(at)
                                for at, x in tied.items()):
            raise SampleError(f"{k}: rows that share a timestamp and an event encode differently, are on different "
                              "hosts or have different first-event fields where one can start the visit; the clock file "
                              "pairs rows by order, so their offsets could be swapped")
        # ... and rows of different UUID versions that share a timestamp and an event, with offsets that differ, one of
        # which puts its row before the cutoff: the files keep no uuid order between them, so a UUIDv7 row could take a
        # UUIDv4 row's offset, far from its own time, and be left out at the cutoff, the UUIDv4 row taking its offset
        # out with it. Rows whose offsets are the same can take either, and pass (CodeRabbit #321). A tie of rows none
        # of which is UUIDv7 passes too, whatever their offsets: the replay leaves out every one of them (CodeRabbit
        # #321)
        versions = {}
        for r, d in zip(rows, clock[k]):
            uvs, offsets = versions.setdefault((r["ts"], r["ev"]), (set(), set()))
            uvs.add(r.get("uv", "7"))
            offsets.add(d)
        if not numbered and any("7" in uvs and len(uvs) > 1 and len(offsets) > 1
                                and any(int(ts) + d < cutoff for d in offsets)
                                for (ts, _), (uvs, offsets) in versions.items()):
            raise SampleError(f"{k}: rows of different UUID versions share a timestamp and an event, with different "
                              "clock offsets; the clock file pairs rows by order, and keeps no uuid order between "
                              "them, so a UUIDv7 row could take another's offset")
        # a visit whose first event had no viewport: the export writes no number, and the event gets none, not 0, as
        # the features read a missing one (CodeRabbit #321); the expected value is then ""
        exp = dict(expected[k])
        if exp["viewport_width"] in NO_NUMBER:
            exp["viewport_width"] = ""
        # read as the export's widths are, a fraction too ("390.5"), where int() stopped the loader (CodeRabbit #321)
        viewport = export_width(exp["viewport_width"])
        url = urls[k]
        url_host = url_host_of(url)
        host_column = "host" in rows[0]
        own_first = all(c in rows[0] for c in FIRST_FIELDS)
        # without the host column every event takes its entry URL's host, so a visit whose first event had no URL
        # cannot be loaded; with it, the events' own hosts do and the URL may be empty (CodeRabbit #321)
        if not host_column and not url_host:
            raise SampleError(f"{k}: no entry URL and no host column, so no event's host is known")
        events, seq_in_ms, last_ms, codes_in_ms, start_hosts, start_firsts = [], 0, None, {}, {}, {}
        uv_column = "uv" in rows[0]
        for i, (r, d) in enumerate(zip(rows, clock[k])):
            if uv_column:
                if r["uv"] != "7":   # not from posthog-js: the browser-clock export leaves it out, by the version alone
                    continue
            elif abs(d) > DAY_MS:   # no uv column: no UUIDv7 time is a day from its timestamp in the files of 4-7 Dec
                raise SampleError(f"{k}: event {i} has a uuid time {d} ms from its timestamp, and the sample has no uv "
                                  "column to say whether it is a UUIDv7 event")
            ms = int(r["ts"]) + d
            if ms >= cutoff:   # captured at or after the export's cutoff: in no visit of the export (CodeRabbit #321)
                continue
            seq_in_ms = seq_in_ms + 1 if ms == last_ms else 0
            last_ms = ms
            # the event's own host; the files of 4-7 Dec have none, and the entry URL's host gives all 31 starts the
            # export has (test_browser_clock_parity.py)
            ev_host = r["host"] if host_column else url_host
            if own_first:   # the event's own first-event fields, a missing width as the export writes it
                first = {p: r[c] or None for c, p in FIRST_FIELDS.items()}
                first["$viewport_width"] = raw_width(r["vw"])
            else:   # the export's, copied into every event: not checked against it
                first = {"$device_type": exp["device"], "$os": exp["os"], "$browser": exp["browser"],
                         "$viewport_width": viewport}
            own, chain = code_props(r)
            props = dict(first, **{"$host": ev_host, "$current_url": url}, **own)
            code = encode_event(r["ev"], props, chain)
            if code:
                codes_in_ms.setdefault(ms, set()).add(code)
            # an event that can start the visit: any kind on a businessclass host but gen3_*, which Visit.add leaves
            # out as the export does, so a score before the first pageview hides no tie between two hosts there
            # (CodeRabbit #321)
            if SITE_HOST_MARK in ev_host and not r["ev"].startswith("gen3_"):
                start_hosts.setdefault(ms, set()).add(ev_host)
                start_firsts.setdefault(ms, set()).add(tuple(first[p] for p in sorted(first)))
            events.append({"uuid": fake_uuid7(ms, seq_in_ms, i), "event": r["ev"], "props": props, "chain": chain})
        # The visit's first millisecond, its start's (start_hosts): codes before it are in no sequence, as the export
        # counts none before its start (off >= 0, full_visits_browser_clock.sql), so their order within a millisecond
        # there matters to nothing: an off-host contact_clicked and $pageview sharing one before the first businessclass
        # event stopped the loader (CodeRabbit #321). A visit with no start is checked whole.
        first_ms = min(start_hosts) if start_hosts else None
        shared = sorted(ms for ms, c in codes_in_ms.items() if len(c) > 1 and (first_ms is None or ms >= first_ms))
        if shared:
            raise SampleError(f"{k}: different codes share a millisecond ({shared[:3]}), and the sample keeps no uuid "
                              "order within one")
        # the rebuilt uuids follow the timestamps within a millisecond, not the real order: two businessclass hosts in
        # the visit's first one (tickets and www, say) leave its first event, and so its site, unknown (CodeRabbit #321)
        if first_ms is not None and len(start_hosts[first_ms]) > 1:
            raise SampleError(f"{k}: events on different businessclass hosts ({sorted(start_hosts[first_ms])}) share "
                              "the millisecond the visit starts in, and the sample keeps no uuid order within one")
        # ... and so do two events there with different first-event fields of their own (a device or a width): the
        # export took the fields of the one with the least uuid, which the rebuilt uuids do not keep, so the loader could
        # take the other's; events with the same fields there leave the visit's as they are (CodeRabbit #321)
        if first_ms is not None and len(start_firsts[first_ms]) > 1:
            raise SampleError(f"{k}: events with different first-event fields share the millisecond the visit starts "
                              "in, and the sample keeps no uuid order within one")
        # copied: the first-event fields came from the export (no FIRST_FIELDS in the raw sample), so a comparison of them
        # with it checks nothing
        visits.append({"visit_key": k, "events": events, "expected": exp, "copied": not own_first})
    return visits


if __name__ == "__main__":
    # python -I tests/parity_data.py clock <folder>: a regenerated sample's clock file, written from its raw file's d
    # column (write_clock, sql/parity_sample.sql) (CodeRabbit #321)
    if len(sys.argv) != 3 or sys.argv[1] != "clock":
        sys.exit("usage: python -I tests/parity_data.py clock <the sample's folder>")
    try:
        write_clock(sys.argv[2])
    except HolderLeft as e:   # written, its folder of its own left: said as such (CodeRabbit #321, round 48)
        sys.exit(f"the clock file is written, but: {e}")
    except (SampleError, OSError) as e:
        sys.exit(f"the clock file is not written: {e}")
