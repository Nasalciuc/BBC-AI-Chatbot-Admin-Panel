"""Freeze the lists the features depend on, from the training export.

Usage: python -I build_vocab.py <export .csv.gz> frozen_vocab.json [expected row count] [--until <UTC date>]

dyn_codes     the 40 most frequent codes in the export, outcome codes left out (as in the v1 analysis)
landing_top   the 40 most frequent landing paths of visits from 25 Nov 01:00 UTC, not flagged
campaign_top  the 25 most frequent utm_campaign values of the same visits
--until       count only visits that start before this time, e.g. 2026-12-09: give it the start of the test period,
              so that no test visit shapes the lists the models are fitted with. The vocabulary of the models of
              10 Dec was counted without it, on the whole export, test days included. A date alone is its midnight
              UTC, and so is a time without an offset; a time with one is that instant (2026-12-09T01:00:00+02:00 is
              23:00 UTC on 8 Dec), which until_utc then holds in UTC (CodeRabbit #321). A whole second only: the
              export writes start_unix in whole seconds, so a visit that starts at 00:00:00.900 reads 00:00:00 and
              would pass a cutoff of 00:00:00.500; a time with a fraction of a second in UTC is refused, also when
              the fraction is in its offset (00:00:02+00:00:01.5 is 00:00:00.5 UTC) (CodeRabbit #321).
bot_rule      the column bot_rules.py adds to the export, blank for a visit of a person: landing_top and
              campaign_top leave the others out. bot_rules.py is not in this repository (gen3/README.md, Going live): an export without the
              column, or with no visit flagged, is refused (CodeRabbit #321).
site_sources  not written here: after training, the UTM sources the five site models know (the union of their `src`
              categories in onnx/models.json); gen3_tracker.js scoringStatic() sends only these. tests/test_js_vs_python.js
              checks that the two agree.
A landing path or campaign that looks like personal data (an email address or a phone number a link carried,
gen3_features.looks_personal) is never listed, however frequent: the lists ship with the models, and the page sends a
listed value as it is (CodeRabbit #321). Nor is one as long as the export's cut (gen3_features.CAMPAIGN_CUT, PATH_CUT):
the export holds only its first characters, and the rest could have been personal data (the end of an email address),
which the page, checking the whole value before its cut, keeps out (CodeRabbit #321).
Ties are broken by value in all three lists, so that the order of the export's rows never changes them (the dyn_codes
of 10 Dec left ties in the order the codes were first seen).
These lists are part of the model: change them only together with a retrain.
The file is written in a folder of its own beside its place, its owner's alone, and moved over it in one step once
whole: a run stopped while it writes leaves the vocabulary before it as it was, so the next run can start (CodeRabbit
#321), and no other user opens it before it is whole, whatever access it is given for its place: given that access
while empty beside its place, a vocabulary 0644 there was readable half written (CodeRabbit #321, round 50).
gen3_features reads that file only when a feature first asks for it, never as this script imports it, so a file left
malformed is replaced by the next run (CodeRabbit #321).
"""
import collections
import csv
import errno
import gzip
import json
import os
import re
import stat
import sys
import tempfile
import zlib
from datetime import datetime, timedelta, timezone

sys.path.insert(0, __import__("os").path.dirname(__import__("os").path.abspath(__file__)))
from gen3_features import (CAMPAIGN_CUT, OUTCOME_CODES, PATH_CUT, VOCAB_COLUMNS, export_problem,  # noqa: E402
                           looks_personal, parse_sequence)

# The access list a file keeps on Linux (acl(5)), and what getxattr() says of a file with none or a file system that
# keeps none
ACCESS_LIST = "system.posix_acl_access"
NO_LIST = {getattr(errno, name) for name in ("ENODATA", "ENOTSUP", "EOPNOTSUPP") if hasattr(errno, name)}
# What os.link() says on a file system that makes no hard links (or none more to that file)
NO_LINKS = {getattr(errno, name) for name in ("EPERM", "ENOTSUP", "EOPNOTSUPP", "EMLINK") if hasattr(errno, name)}


def private_now(tmp: str) -> None:
    """The temporary vocabulary `tmp`, just made (mkstemp), still its owner's alone before anything is written to it:
    on macOS a folder passes on access-list entries that let a user in whatever the file's mode (0600), and the
    vocabulary was written, readable by that user, before the list was looked at, beside a file there or not (CodeRabbit
    #321, round 46). Such entries can neither be copied nor compared with those of a file there, so `tmp` with one that
    lets others in is refused, whatever that file has (run_output._allows_others): refused only beside a file that had
    none, it replaced a file that let one user in with one that let another in (CodeRabbit #321, round 43). A list that
    cannot be read raises too, and nothing is written. On Linux mkstemp's 0600 masks the entries a default list passes
    on (the mask takes the mode's group bits, none), and Windows takes what the folder passes on, as any file there:
    _allows_others() reads no list but macOS's, and says False elsewhere. The private folder the vocabulary is written
    in is looked at so too, before the file is made: an entry it took from its parent lets that user into it
    (CodeRabbit #321, round 50)."""
    import run_output   # macOS's lists: the script runs beside gen3_features.py alone, and imports it only here
    if run_output._allows_others(tmp):
        folder = os.path.dirname(os.path.abspath(tmp))
        raise OSError(errno.EPERM, f"{folder} passes on access-list entries that let other users read the vocabulary, "
                                   "which cannot be told from those of a file there: remove the folder's entries "
                                   "(chmod -N) or write it in a folder of your own")


def unlisted_there(dst: str) -> None:
    """The vocabulary there (`dst`), on macOS, with no access-list entries of its own: those entries, a deny entry that
    keeps a user out whatever the file's mode among them, are not copied to the new file, which, given the same mode,
    let that user in (CodeRabbit #321, round 47). A file there with entries is refused, and so is one whose list cannot
    be read: the vocabulary there stays as it was, and nothing is written. No file there, and every other system (no
    such lists: Linux's are kept whole, keep_access), pass."""
    import run_output   # macOS's lists: the script runs beside gen3_features.py alone, and imports it only here
    try:
        listed = run_output._lists_any(dst)
    except FileNotFoundError:   # noqa: silent — no vocabulary there: a new file's access is given (new_access)
        return
    if listed:
        raise OSError(errno.EPERM, f"{dst} has access-list entries of its own (macOS), which this script cannot copy "
                                   "to the new vocabulary: it would let in a user they keep out; nothing was written. "
                                   f"Remove them (chmod -N {dst}) or move the file away first")


def access_of(dst: str):
    """The access the vocabulary there (`dst`) has, as one look gives it: (its os.stat(), then its mode, owner, group
    and, on Linux, its access list, None for none). FileNotFoundError when no file is there; a file gone between the
    two reads is no file never there, and raises EAGAIN. Read before the new file is given that access (keep_owner,
    keep_access, its mode, all from this one look) and once more right before the new file takes its place: a mode
    read first and a list read later, then applied over a list changed in between, opened the list's mask again, and
    an administrator's narrower list was replaced by the wider one (CodeRabbit #321, round 49)."""
    st = os.stat(dst)
    listed = None
    if hasattr(os, "getxattr"):
        try:
            listed = os.getxattr(dst, ACCESS_LIST)
        except FileNotFoundError as e:
            raise OSError(errno.EAGAIN, f"{dst} went away while its access was read") from e
        except OSError as e:
            if e.errno not in NO_LIST:
                raise
    return st, (stat.S_IMODE(st.st_mode), st.st_uid, st.st_gid, listed or None)


def keep_access(tmp: str, listed) -> None:
    """The temporary vocabulary `tmp` given the access list of the file it replaces, `listed` (access_of), before its
    mode is set: on Linux that list whole, or none where that file has none, so the entries the folder's default list
    passed on to `tmp` are not published over a file that did not have them; a mode no wider than the one there let a
    named user in through the list's mask (CodeRabbit #321). A list that cannot be written raises, and nothing is
    published. macOS's lists are looked at before anything is written (private_now), and Windows takes what the folder
    passes on, as any file made there does."""
    if not hasattr(os, "getxattr"):
        return
    if listed:
        os.setxattr(tmp, ACCESS_LIST, listed)
        return
    try:
        os.removexattr(tmp, ACCESS_LIST)
    except OSError as e:
        if e.errno not in NO_LIST:
            raise


def keep_owner(tmp: str, dst: str, there) -> None:
    """The temporary vocabulary `tmp` given the owner and group of `dst`, the file it replaces (`there`, its stat),
    before its access list and mode: those are kept, but the users they let in are the file's owner and group, and a
    file made beside it has the writer's, so a vocabulary 0640 of a group of analysts was published 0640 of the
    writer's group (CodeRabbit #321, round 43). Given where they differ (os.chown), then checked: one that cannot be
    given (only root gives a file another owner, and a user a group of their own), or that the file system did not
    take, raises, and nothing is published, the vocabulary there as it was. Not on Windows, whose files have no owner
    and group of this kind (no os.chown)."""
    if not hasattr(os, "chown"):
        return
    st = os.stat(tmp)
    if (st.st_uid, st.st_gid) == (there.st_uid, there.st_gid):
        return
    why = None
    try:
        os.chown(tmp, there.st_uid if st.st_uid != there.st_uid else -1,
                 there.st_gid if st.st_gid != there.st_gid else -1)
        st = os.stat(tmp)
    except OSError as e:   # noqa: silent — raised below, with the owner and group the file needed
        why = e.strerror
    if why is not None or (st.st_uid, st.st_gid) != (there.st_uid, there.st_gid):
        why = why or "the file system did not take them"
        raise OSError(errno.EPERM, f"the vocabulary could not be given the owner and group of {dst} (user "
                                   f"{there.st_uid}, group {there.st_gid}): {why}; nothing was written. Run it as "
                                   "that user, or move the file away first")


def new_access(tmp: str, folder: str) -> None:
    """The temporary vocabulary `tmp`, its owner's alone as it is written (mkstemp), given the access a file open()
    makes beside it gets, where no vocabulary is there yet: 0666 under the umask, or, on Linux, under the folder's
    default access list, that list as a new file takes it. Read from an empty file made there so, then removed: chmod()
    to the umask's mode set the list's mask from the mode's group bits, and a named user the folder's list kept out of
    a new file there, its mask without r, was let in (CodeRabbit #321, round 45). The empty file is made in `folder`,
    the vocabulary's own, not in the private folder `tmp` is written in (CodeRabbit #321, round 50). Where that empty
    file has no list, `tmp` is left none either, before its mode is set: the private folder took the list `folder`
    passed on when it was made, and `tmp` took it there, so with that default list taken away since, chmod() alone set
    the mask of the entries `tmp` kept, and a named user a new file in `folder` would not let in read the vocabulary
    (CodeRabbit #321, round 52)."""
    for _ in range(100):
        probe = os.path.join(folder, f"{os.path.basename(tmp)}.{os.urandom(4).hex()}.probe")
        try:
            fd = os.open(probe, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
            break
        except FileExistsError:   # noqa: silent — another name is tried, and the last raises below
            continue
    else:
        raise FileExistsError(errno.EEXIST, f"no new file could be made in {folder} to read the access of one")
    try:
        os.close(fd)
        listed = None
        if hasattr(os, "getxattr"):
            try:
                listed = os.getxattr(probe, ACCESS_LIST)
            except OSError as e:
                if e.errno not in NO_LIST:
                    raise
        if listed:
            os.setxattr(tmp, ACCESS_LIST, listed)   # the list whole, the mode's bits with it
        else:
            keep_access(tmp, None)   # none, as the empty file has none: the entries the private folder passed on go
            os.chmod(tmp, stat.S_IMODE(os.stat(probe).st_mode))
    finally:
        os.unlink(probe)


# An offset with a fraction of a second, at the end of a time: CPython 3.11 and 3.12 read "+00:00:00.5" as "+00:00",
# the fraction dropped when the offset's whole seconds are 0, where 3.13 keeps it (CodeRabbit #321). A fraction right
# after the offset's hours or minutes, its seconds left out ("+00:00.5", "+0000.5", "+00.5"), is found too, and refused
# on every Python (until_instant): 3.11 to 3.13 read it, the CI runner's 3.14 read it otherwise, and the cutoff was the
# running Python's (CodeRabbit #321)
_FRACTION_OFFSET_RE = re.compile(r"([+-])(\d{2})(?::?(\d{2}))?(?::?(\d{2}))?[.,](\d+)$")
# The digits of a fraction of a second in the text, of its time or of its offset: datetime holds microseconds, and
# fromisoformat drops the digits past the sixth, so 00:00:00.0000001Z read as midnight, a whole second, 100 ns before
# the instant given (CodeRabbit #321)
_FRACTION_DIGITS_RE = re.compile(r"[.,](\d+)")


def until_instant(text):
    """The instant --until names, in seconds since the epoch: a time with an offset is that instant, a date alone or a
    time without an offset is UTC (the docstring). replace(tzinfo=utc) alone read 01:00+02:00 as 01:00 UTC, a cutoff
    two hours later than the one given (CodeRabbit #321). A whole second of UTC only (the docstring): ValueError for a
    fraction of one, read once the time is in UTC, since an offset can carry a fraction of its own: 00:00:02+00:00:01.5
    is 00:00:00.5 UTC (CodeRabbit #321). That offset is read from the text, on every Python the trainer runs on
    (_FRACTION_OFFSET_RE): 3.12 read 00:00:00+00:00:00.5 as midnight UTC, half a second after the instant given, and
    took it (CodeRabbit #321). An offset's fraction right after its hours or minutes, its seconds left out
    (00:00:00+00:00.5), is refused before anything is read, on every Python: 3.11 to 3.13 read it and 3.14 read it
    otherwise, so the same text gave a different cutoff, or none, by the Python it ran on (CodeRabbit #321). A
    fraction finer than a microsecond, a digit past the sixth that is not 0, is refused before anything is read:
    datetime cannot hold it, and fromisoformat dropped it (_FRACTION_DIGITS_RE) (CodeRabbit #321)."""
    if any(m.group(1)[6:].strip("0") for m in _FRACTION_DIGITS_RE.finditer(text)):
        raise ValueError(f"--until {text}: a fraction of a second finer than a microsecond, which the export's whole "
                         f"seconds cannot hold; give a whole second")
    fraction = _FRACTION_OFFSET_RE.search(text)
    if fraction is not None and fraction.group(4) is None:   # no seconds before the fraction
        raise ValueError(f"--until {text}: an offset's fraction of a second comes after its seconds (+HH:MM:SS.f), the "
                         f"one form every Python reads; give the offset's seconds, or no fraction")
    t = datetime.fromisoformat(text)   # the text checked, and its time read, on every version
    if fraction is not None and t.tzinfo is not None:
        sign, hours, minutes, seconds, micro = fraction.groups()
        offset = timedelta(hours=int(hours), minutes=int(minutes or 0), seconds=int(seconds or 0),
                           microseconds=int(micro[:6].ljust(6, "0")))   # past the sixth digit, zeros (above)
        t = t.replace(tzinfo=timezone(-offset if sign == "-" else offset))
    t = t.astimezone(timezone.utc) if t.tzinfo is not None else t.replace(tzinfo=timezone.utc)
    if t.microsecond:
        raise ValueError(f"--until {text}: the export writes start_unix in whole seconds; give a whole second")
    return t.timestamp()


ARGS = sys.argv[1:]
UNTIL = None
# one cutoff, and the arguments the usage names, read before the export is: a second --until was left among the
# positional arguments, or ignored, and the vocabulary was counted through the first (CodeRabbit #321, round 44)
if ARGS.count("--until") > 1:
    sys.exit("--until is given more than once: give one cutoff; nothing was written")
if "--until" in ARGS:
    i = ARGS.index("--until")
    if i + 1 >= len(ARGS):   # the option last, with no time after it (CodeRabbit #321)
        sys.exit("--until needs a time after it (a date, or a time with or without an offset); nothing was written")
    try:
        UNTIL = until_instant(ARGS[i + 1])
    except ValueError as e:   # a time it cannot read, or a fraction of a second (until_instant)
        sys.exit(f"{e}; nothing was written")
    del ARGS[i:i + 2]
if len(ARGS) not in (2, 3) or (len(ARGS) == 3 and not (ARGS[2].isascii() and ARGS[2].isdigit())):
    sys.exit("usage: build_vocab.py <export .csv.gz> <vocab .json> [expected row count] [--until <time>], the count a "
             f"whole number: not {ARGS}; nothing was written")
SRC, DST = ARGS[0], ARGS[1]
EXPECT = int(ARGS[2]) if len(ARGS) > 2 else None
# the window's start, which the rows are filtered by and the vocabulary reports (window_start_utc): one value, so a
# window moved here is the one reported; a literal of its own reported 25 Nov whatever the filter read (CodeRabbit
# #321, round 48)
WINDOW_START_AT = datetime(2026, 11, 25, 1, 0, tzinfo=timezone.utc)
WINDOW_START = WINDOW_START_AT.timestamp()

csv.field_size_limit(10**8)
# strict: a file cut inside a quoted cell is refused, never read with that cell's text so far as its whole value, a
# sequence "V:0" for one cut short (CodeRabbit #321)
try:
    with gzip.open(SRC, "rt", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh, strict=True)
        rows = list(reader)
# ... nor a gzip stream cut short or damaged, which fails in the decompression before the CSV reader sees it (EOFError,
# gzip.BadGzipFile, zlib.error), nor text that is no UTF-8: each said as an export that cannot be read, not a traceback
# (CodeRabbit #321, round 44)
except (csv.Error, EOFError, gzip.BadGzipFile, zlib.error, UnicodeDecodeError) as e:
    sys.exit(f"{SRC}: no whole CSV file ({e}); nothing was written")
# checked as the run goes, not asserted: python -O drops an assert, and an export one visit short then replaced the
# vocabulary (CodeRabbit #321)
if EXPECT is not None and len(rows) != EXPECT:
    sys.exit(f"{SRC}: {len(rows)} visits, not the {EXPECT} expected; nothing was written")
# the export's columns and cells, each named once and each row whole, and the bot filter the window's lists are
# counted on: a column bot_rules.py wrote, not one missing or blank on every row (gen3_features.export_problem)
# (CodeRabbit #321)
problem = export_problem(reader.fieldnames, rows, VOCAB_COLUMNS)
if problem:
    sys.exit(f"{SRC}: {problem}; nothing was written")
if UNTIL is not None:
    rows = [r for r in rows if int(r["start_unix"]) < UNTIL]


def top(counter, n):
    # most_common keeps first-seen order on ties; sort ties by value so the list never depends on row order
    return [k for k, _ in sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))[:n]]


codes = collections.Counter(c for r in rows for c, _ in parse_sequence(r["sequence_from_start"])
                            if c not in OUTCOME_CODES)
dyn = top(codes, 40)
win = [r for r in rows if r["bot_rule"] == "" and int(r["start_unix"]) >= WINDOW_START]
landing = collections.Counter(r["landing_path"] for r in win
                              if not looks_personal(r["landing_path"]) and len(r["landing_path"]) < PATH_CUT)
campaign = collections.Counter(r["utm_campaign"] for r in win
                               if not looks_personal(r["utm_campaign"]) and len(r["utm_campaign"]) < CAMPAIGN_CUT)

vocab = {
    "source": __import__("os").path.basename(SRC),
    "window_start_utc": WINDOW_START_AT.strftime("%Y-%m-%dT%H:%M:%SZ"),
    **({"until_utc": datetime.fromtimestamp(UNTIL, tz=timezone.utc).isoformat()} if UNTIL is not None else {}),
    "dyn_codes": dyn,
    "landing_top": top(landing, 40),
    "campaign_top": top(campaign, 25),
}
# ... and so are the lists' lengths, before any file is made (CodeRabbit #321)
short = [f"{len(vocab[k])} {k}, not {n}" for k, n in (("dyn_codes", 40), ("landing_top", 40), ("campaign_top", 25))
         if len(vocab[k]) != n]
if short:
    sys.exit(f"{SRC}: too few values to list ({'; '.join(short)}); nothing was written")
# beside DST, then moved over it in one step (the docstring), with the mode a file open() makes would have, and never a
# wider one than the file there has: one its owner's alone stays so, where a umask of 022 made it 0644, its campaigns
# open to other users (CodeRabbit #321), nor a wider access list (keep_access) (CodeRabbit #321), with the owner and
# group the file there has (keep_owner) (CodeRabbit #321, round 43)
# A link at DST is refused: os.stat() reads the file it points to, and os.replace() puts the new file in the link's own
# place, so the build said it wrote the vocabulary while every reader of the file the link names still read the old one
# (CodeRabbit #321, round 47)
if os.path.islink(DST):
    sys.exit(f"{DST} is a symbolic link (to {os.readlink(DST)}): give the vocabulary's own path; nothing was written")
# The vocabulary written in a folder of its own beside DST (mkdtemp: its owner's alone), then moved from there: given
# the access of its place while still empty (below), a file made beside DST was open to every user that access lets in
# while it was written, half a vocabulary readable, and one never published readable all the same (CodeRabbit #321,
# round 50). On macOS a folder takes the entries its parent passes on, which can let a user in whatever its mode: the
# folder with one that lets others in is refused, as the file is (private_now)
# ... and on Windows only by a Python whose os.mkdir() makes a folder its owner's alone (run_output._private_mkdir,
# CVE-2024-4030): before 3.11.10 and 3.12.4 mkdtemp's 0700 is ignored there, the folder takes what its parent passes
# on, and chmod() sets no access list, so a user that list lets in read the vocabulary half written. Refused before
# anything is made, as a run's stage is (CodeRabbit #321, round 51)
import run_output   # noqa: E402 — Windows' folders, as macOS's lists (private_now): imported once the export is read
if not run_output._private_mkdir():
    sys.exit(f"{DST}: this Python ({'.'.join(map(str, sys.version_info[:3]))}) makes no folder its owner's alone on "
             "Windows, where the vocabulary is written before it is moved to its place; nothing was written: run it "
             "with Python 3.11.10, 3.12.4 or 3.13 and later")
FOLDER = os.path.dirname(os.path.abspath(DST))
stage = tempfile.mkdtemp(dir=FOLDER, prefix="." + os.path.basename(DST) + ".", suffix=".stage")
tmp = None
try:
    # ... its owner's to enter, whatever FOLDER's default access list gives a new folder: a list made for files, its
    # owner's entry rw-, gave the folder rw- for its owner, and nothing could be made in it but by root (CodeRabbit
    # #321, round 50). Its set-group-ID bit, which it took from a FOLDER that has one, is kept: cleared, the file made
    # in it took the process's group, not FOLDER's, which a new file there takes (new_access), and a vocabulary 0640
    # was published to the wrong group (CodeRabbit #321, round 51)
    os.chmod(stage, 0o700 | (os.stat(stage).st_mode & stat.S_ISGID))
    private_now(stage)
    fd, tmp = tempfile.mkstemp(dir=stage, prefix="." + os.path.basename(DST) + ".", suffix=".tmp")
    try:
        private_now(tmp)   # before the first write: a list that lets others in refused, nothing written (macOS)
        unlisted_there(DST)   # ... and a vocabulary there whose own entries would not be kept (macOS)
        # The file's owner, group, list and mode, all set while it is still empty: set once it held the vocabulary,
        # the list copied from the file there opened its mask to a named reader of that list until chmod() narrowed
        # it, under a umask of 077 say, and that reader could read the campaigns in between (CodeRabbit #321, round
        # 48). Only the access the finished file has is given before a byte is written
        umask = os.umask(0)
        os.umask(umask)
        mode = 0o666 & ~umask
        try:
            there, seen = access_of(DST)   # one look, its mode and its list together (access_of)
        except FileNotFoundError:   # no file there: a new one's owner, group, mode and list
            there, seen = None, None
        # ... and, once one was there, its owner, group and list kept or nothing published: a file gone after the look
        # failed the list's read, which the look's own except took for no file, and the new one went out with the list
        # the folder passed on (CodeRabbit #321, round 44)
        if there is not None:
            mode &= stat.S_IMODE(there.st_mode)
            keep_owner(tmp, DST, there)   # first: the list and mode kept are of the file's owner and group
            keep_access(tmp, seen[3])
            os.chmod(tmp, mode)
        else:   # a new file's mode and list, as open() gives them there (new_access)
            new_access(tmp, FOLDER)
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(vocab, fh, indent=1, ensure_ascii=False)
    # the vocabulary there looked at once more, right before the new one takes its place: its access changed since the
    # first look (an administrator's narrower mode or list, a file put there or taken away), the new file, given the
    # first look's, is not published, and the file there stays as it is (CodeRabbit #321, round 49). So are its own
    # entries on macOS, which access_of() does not read: a deny entry added since the first look (unlisted_there) was
    # dropped by the replacement (CodeRabbit #321, round 50)
    unlisted_there(DST)
    try:
        now = access_of(DST)[1]
    except FileNotFoundError:
        now = None
    if now != seen:
        sys.exit(f"{DST}: its access (mode, owner, group or access list) changed while the vocabulary was built; "
                 "nothing was published, the file there left as it is: run it again")
    # ... and where no file was there, the new one is put there only if none is yet (a hard link, which fails on a file
    # there): one made since the last look kept, where os.replace() put the new file over it, with the access of the
    # folder's new files in place of its own (CodeRabbit #321, round 50). A file system with no hard links takes it by
    # a rename that refuses a file there in the same step (run_output._rename_new), or not at all: looked at once more
    # and then renamed, a file put there in between was replaced (CodeRabbit #321, round 51). A file there is replaced
    # (os.replace): its access changed between the last look and the rename is the gap only a lock the file's other
    # writers take too can close (gen3/README.md, Open decisions)
    if seen is None:
        try:
            os.link(tmp, DST)
        except FileExistsError:
            sys.exit(f"{DST}: a file was put there while the vocabulary was built; nothing was published, that file "
                     "left as it is: run it again")
        except OSError as e:
            if e.errno not in NO_LINKS:
                raise
            try:
                run_output._rename_new(tmp, DST)
            except FileExistsError:
                sys.exit(f"{DST}: a file was put there while the vocabulary was built; nothing was published, that "
                         "file left as it is: run it again")
            except run_output.NotNew:
                sys.exit(f"{DST}: its file system makes no hard links, nor a rename that refuses a file there; nothing "
                         "was published, which a file put there meanwhile would have replaced: give a place on another "
                         "file system")
    else:
        os.replace(tmp, DST)
finally:
    # the private folder and what is left in it, whatever happened: the file not published, or its name once linked.
    # Each removal that fails is said, and the run's own outcome stands, its refusal or the vocabulary published: the
    # temporary name's own error took the place of both, and a vocabulary linked in its place failed the run
    # (CodeRabbit #321, round 52)
    if tmp is not None and os.path.lexists(tmp):
        try:
            os.unlink(tmp)
        except OSError as e:   # said, and the run's own outcome stands
            print(f"{tmp}, the vocabulary's temporary name, was not removed: {e.strerror}", file=sys.stderr)
    try:
        os.rmdir(stage)
    except OSError as e:   # said, and the run's own outcome stands
        print(f"{stage}, the vocabulary's private folder, was not removed: {e.strerror}", file=sys.stderr)
print(f"{len(rows)} visits, {len(win)} in the window; wrote {DST}")
