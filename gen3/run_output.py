"""A training run's output folder, published whole or not at all (train.py, train_final.py) (CodeRabbit #321).

The run writes into <out>.partial, beside <out>, and only once every file of it is written and closed is that folder
renamed to <out>, in one step: no reader meets results.csv without models/features.json, nor a manifest beside models
of another run, and a run that fails removes its folder, so the same <out> can be given again once the cause is mended
(where a folder opens: on Windows it is left, said, for you to remove; release).
Of two runs given the same <out> at once, the first to make <out>.partial writes, and the other stops before it writes
anything; a run that makes it after another run published <out> sees that output and stops too. A name that ends in
".partial" is a stage's alone: no run is given one as its <out>, nor a folder inside one, so no run publishes into
another run's stage, which that run's cleanup would remove (CodeRabbit #321). <out> is resolved once, links and ".."
followed as the system follows them (destination), and the checks, the stage and the rename all take that one path
(CodeRabbit #321). The stage is its owner's alone while the run writes (0700): the test files hold visit keys, labels
and scores, and a stage made with the umask's mode (0755) let other users of the machine read them (CodeRabbit #321).
It stays so until the rename, and only the published folder then takes the access a new folder gets there: a stage
made traversable before a rename that was slow, or failed, showed what it held (publish) (CodeRabbit #321). That
access is the parent's default access list where it has one (acl(5), Linux), the umask's mode and no access list
where it has none: a mode set under such a list widened its mask, and let in users the list kept out of a new folder,
as did the entries a stage kept of a list the parent has lost since (CodeRabbit #321). On
Windows, where os.mkdir() makes the stage its owner's alone only from Python 3.11.10, 3.12.4 and 3.13 on
(CVE-2024-4030), an older Python is refused before the run starts (NotPrivate), and the published run keeps the
stage's private access list, as said on stderr (CodeRabbit #321). A
run is published only as a new folder, on every system: an <out> that is there, an empty folder too, is refused before
the run starts (taken), and one made since the claim is never replaced (publish). Put in an empty folder's place, the
run took that folder's mode but not its group nor its access list, the stage's own replacing them, so the visit keys
went to users the folder's owner never gave them to (CodeRabbit #321). The rename itself refuses a folder there, in the
one step that renames (renameat2 with RENAME_NOREPLACE on Linux, renamex_np with RENAME_EXCL on macOS, rename on
Windows): a folder made first for the rename to take the place of left a moment in which another hand that can write
the parent could put a folder of its own there, which the rename then replaced (CodeRabbit #321). Where the system has
no such rename, the run is refused before it starts, and where the file system <out> is on has none, at its
publication (NotNew) (CodeRabbit #321). What it says on stderr is said as far as stderr can be written, never in place
of the error the run raises (_say) (CodeRabbit #321).
"""
import contextlib
import ctypes
import errno
import os
import signal
import stat
import sys
import threading

SUFFIX = ".partial"
# the stages this process made and has neither published nor removed: release_claimed() removes them, and only them,
# each known by its path and by the folder made there, its device and inode (_folder_id): a stage whose removal failed
# stays here for the next cleanup, which removes it only while its path is still that folder (release)
_claimed = []
_claimed_ids = {}
# ... and the group policy of the folder each is in as the stage was made, its group and set-group-ID bit (_group_of):
# the published run takes the group access a new folder gets there only while that policy is the one its files were
# made under (_open_as_new) (CodeRabbit #321)
_claimed_groups = {}
# ... where that policy changed as the stage was made, between the reads on either side of os.mkdir(), or the stage did
# not take the group a set-group-ID parent passes on: the group the stage took is not known to be the one recorded, and
# the run is published its owner's alone (_open_as_new) (CodeRabbit #321)
_GROUP_MOVED = "changed as the stage was made"
# Whether os.rename() takes the place of an empty folder (rename(2), POSIX): there the run is published with the
# system's own rename that refuses a folder there (_NO_REPLACE); on Windows os.rename() takes no folder's place, and
# raises FileExistsError for an <out> that is there (CodeRabbit #321). A name of its own, so the tests take the Windows
# path on any system.
_RENAME_REPLACES_EMPTY = os.name != "nt"
# Windows, where a folder's access is its access list: os.mkdir()'s mode 0o700 gives the stage a list of its owner's
# alone only in the releases _PRIVATE_MKDIR_FROM names, and the rename keeps that list, which publish() then leaves
# as it is (CodeRabbit #321). A name of its own, as above.
_WINDOWS = os.name == "nt"
# The first release of each branch whose os.mkdir() makes a folder its owner's alone on Windows for mode 0o700
# (CVE-2024-4030); 3.13 has it from its first beta. Before it the mode is ignored there, and the stage took the access
# the parent passes on to a new folder, another user's read among it, while the run wrote visit keys, labels and
# scores into it (CodeRabbit #321).
_PRIVATE_MKDIR_FROM = {(3, 8): 20, (3, 9): 20, (3, 10): 15, (3, 11): 10, (3, 12): 4}


def _private_mkdir(version=None) -> bool:
    """Whether os.mkdir(path, 0o700) of the Python `version` (sys.version_info when None) makes a folder its owner's
    alone: everywhere but Windows, by its mode; on Windows, from the releases _PRIVATE_MKDIR_FROM names, and in 3.13
    from its first beta on (CodeRabbit #321)."""
    if not _WINDOWS:
        return True
    v = sys.version_info if version is None else version
    branch = tuple(v[:2])
    if branch in _PRIVATE_MKDIR_FROM:
        return v[2] >= _PRIVATE_MKDIR_FROM[branch]
    return branch > (3, 13) or (branch == (3, 13) and (v[2] > 0 or v[3] != "alpha"))


def _no_replace_call():
    """The C library's rename that refuses a destination that is there, with EEXIST, in the one step that renames, as
    (source, destination) -> 0, or -1 with errno set: renameat2() with RENAME_NOREPLACE (Linux, glibc 2.28 and later),
    else renamex_np() with RENAME_EXCL (macOS); None where the library has neither, and on Windows, whose own rename
    refuses a destination that is there (CodeRabbit #321)."""
    if not _RENAME_REPLACES_EMPTY:
        return None
    try:
        libc = ctypes.CDLL(None, use_errno=True)
    except (OSError, TypeError):   # noqa: silent — no C library to call: no such rename, NotNew at the claim
        return None
    renameat2 = getattr(libc, "renameat2", None)
    if renameat2 is not None:
        renameat2.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
        renameat2.restype = ctypes.c_int
        return lambda src, dst: renameat2(-100, src, -100, dst, 1)   # AT_FDCWD both, RENAME_NOREPLACE
    renamex_np = getattr(libc, "renamex_np", None)
    if renamex_np is not None:
        renamex_np.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
        renamex_np.restype = ctypes.c_int
        return lambda src, dst: renamex_np(src, dst, 0x4)   # RENAME_EXCL
    return None


_NO_REPLACE = _no_replace_call()
# what that rename's errno says when the kernel or the file system has no such rename: the run is not published then
_NO_SUCH_RENAME = {errno.ENOSYS, errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP}
# the links destination() follows in a row, as Linux's own limit: more, and the path cannot be followed (NoParent)
_MAX_LINKS = 40


def _new_folder_mode() -> int:
    """The mode os.mkdir() gives a new folder: 0777 less the umask, read and put back in one step."""
    mask = os.umask(0o077)
    os.umask(mask)
    return 0o777 & ~mask


# read once, as the module is imported, before a run starts any thread
_NEW_FOLDER_MODE = _new_folder_mode()
# Where the parent has a default access list (acl(5), Linux), a folder os.mkdir() makes there takes that list as its
# own, the umask aside: the published folder takes it as such a folder would (_open_as_new) (CodeRabbit #321)
_ACL_DEFAULT, _ACL_ACCESS = "system.posix_acl_default", "system.posix_acl_access"
# what getxattr()'s errno says of a parent with no default list, or on a file system that keeps no lists
_NO_ACL = {getattr(errno, name) for name in ("ENODATA", "ENOTSUP", "EOPNOTSUPP") if hasattr(errno, name)}
# Linux's alone in Python: elsewhere (macOS, Windows) no POSIX default list is read, and the umask's mode is set
_getxattr = getattr(os, "getxattr", None)
# macOS: a folder made in one whose access list has entries it passes on (ACL_TYPE_EXTENDED, file_inherit or
# directory_inherit) takes those entries, and one that allows lets its user in whatever the folder's mode: mode 0700
# kept no one out then, and the run wrote visit keys, labels and scores where that user could read them (CodeRabbit
# #321). Linux masks a default list's entries by mkdir's mode (0700: the mask ---), and Windows is NotPrivate's
_ACL_TYPE_EXTENDED, _ACL_FIRST_ENTRY, _ACL_NEXT_ENTRY, _ACL_EXTENDED_ALLOW = 0x00000100, 0, -1, 1


def _extended_list_calls():
    """macOS's C library, its acl_get_file(), acl_get_entry(), acl_get_tag_type() and acl_free() typed as acl(3)
    declares them; None on every other system. On macOS a library without them gives the OSError that says so, which
    the claim raises as NotPrivate rather than read no list as none (_allows_others)."""
    if sys.platform != "darwin":
        return None
    calls = (("acl_get_file", (ctypes.c_char_p, ctypes.c_int), ctypes.c_void_p),
             ("acl_get_entry", (ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)), ctypes.c_int),
             ("acl_get_tag_type", (ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)), ctypes.c_int),
             ("acl_free", (ctypes.c_void_p,), ctypes.c_int))
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        for name, argtypes, restype in calls:
            call = getattr(libc, name)
            call.argtypes, call.restype = argtypes, restype
    except (OSError, TypeError, AttributeError) as e:   # noqa: silent — kept, and raised at the claim (NotPrivate)
        return OSError(errno.ENOSYS, f"the C library has no access-list calls ({e})")
    return libc


_MAC_ACL = _extended_list_calls()


class OutTaken(Exception):
    """<out> is there already: a run published there, or a folder or file of another hand, empty or not."""


class NoParent(Exception):
    """The folder <out> is to be in cannot be made, or is no folder: a file has a name in its path, or the system
    refused it. No stage is there, nor is any other run's in the way (CodeRabbit #321)."""


class NotNew(Exception):
    """The system, or the file system <out> is on, has no rename that refuses a folder there: the run is not published
    rather than renamed in two steps, between which another hand could put a folder of its own in the way, which the
    rename would replace (CodeRabbit #321)."""


class ListChanged(OSError):
    """The default access list of the folder <out> is in is not the one the run's stage was made under (acl(5), Linux):
    the stage, and every file the run wrote in it, took the list the folder had then, and the run stays its owner's
    alone rather than open under the new list with its files under the old (CodeRabbit #321)."""


class GroupChanged(OSError):
    """The group, or the set-group-ID bit, of the folder <out> is in is not the one it had as the run's stage was made:
    a new folder there now takes another group than the one the run's files were made in, and the run stays its
    owner's alone rather than open its files to the old group's members (CodeRabbit #321)."""


class Unverified(OSError):
    """The stage was made, but which folder it is (its device and inode) could not be read: the run does not go on in
    a folder its cleanup could not tell from another run's, and the cleanup leaves it where it is, said on stderr, for
    a hand to remove (release) (CodeRabbit #321, round 44)."""


class Unconfirmed(OSError):
    """The run was renamed to its output, but which folder is there could not be read, twice: the run is not counted as
    published, its access left its owner's alone, and the folder at the output is left as it is, for a hand to look at
    (CodeRabbit #321, round 47)."""


class NotOurs(OSError):
    """The folder at the stage's name is not the one this process made there (its device and inode), or this process
    made none there: moved aside and replaced since, by a recovery or another hand that can write the parent. The run
    is not published, the folder there is left as it is, and the run's cleanup leaves it too (release) (CodeRabbit #321,
    round 46)."""


class NotPrivate(Exception):
    """This Python makes no folder its owner's alone on Windows (_private_mkdir), or the stage took access-list entries
    that let other users in whatever its mode (macOS, _allows_others): the run keeps no stage, rather than write visit
    keys, labels and scores into a folder other users of the machine may read (CodeRabbit #321)."""


def _rename_new(stage: str, target: str) -> None:
    """`stage` renamed to `target` in one step that refuses a `target` that is there: FileExistsError then, for any
    folder or file another hand made there, however late (_NO_REPLACE; on Windows, os.rename() itself) (CodeRabbit
    #321). NotNew where no such rename can be made, and OSError for any other failure: nothing is renamed then."""
    if not _RENAME_REPLACES_EMPTY:
        os.rename(stage, target)   # Windows: FileExistsError for a target that is there
        return
    if _NO_REPLACE is None:
        raise NotNew(f"{target}: this system has no rename that refuses a folder there (renameat2 or renamex_np)")
    if _NO_REPLACE(os.fsencode(stage), os.fsencode(target)) != 0:
        err = ctypes.get_errno()
        if err in _NO_SUCH_RENAME:
            raise NotNew(f"{target}: its file system has no rename that refuses a folder there ({os.strerror(err)})")
        raise OSError(err, os.strerror(err), stage, None, target)   # FileExistsError for EEXIST


def _default_list(path: str):
    """The folder's default access list (acl(5)) as Linux keeps it, None for none: none there, a file system that keeps
    none (_NO_ACL), or no reading of lists here (macOS, Windows). OSError for a list there that cannot be read, which is
    not read as none."""
    if _getxattr is None:
        return None
    try:
        return _getxattr(path, _ACL_DEFAULT) or None
    except OSError as e:
        if e.errno not in _NO_ACL:
            raise
        return None


def _group_of(path: str):
    """The group policy the folder `path` passes on to a folder made in it: its group and its set-group-ID bit."""
    st = os.stat(path)
    return st.st_gid, bool(st.st_mode & stat.S_ISGID)


# Whether a set-group-ID folder passes its bit on to a folder made in it (Linux); elsewhere a new folder takes the
# parent's group and no bit (_made_under)
_PASSES_SETGID = sys.platform.startswith("linux")


def _made_under(parent: str, stage: str, before):
    """The group policy of `parent` the stage was made under: `before`, read right before os.mkdir(), when the parent
    still has it right after and the stage has the group a set-group-ID parent passes on; _GROUP_MOVED when not. Read
    once after os.mkdir() alone, a change made between the two was recorded as the policy the stage took, and the run
    was opened to the old group's members at its publication (CodeRabbit #321). On Linux the stage's own
    set-group-ID bit is the policy's too: the parent's bit cleared right before os.mkdir() and set again right after
    read the same on both sides, and the stage, its group the process's, took no bit; set only while os.mkdir() ran, it
    gave the stage another group and the bit; either was published as made under the policy read (CodeRabbit #321)."""
    st = os.stat(stage)
    if (_group_of(parent) != before or (before[1] and st.st_gid != before[0])
            or (_PASSES_SETGID and bool(st.st_mode & stat.S_ISGID) != before[1])):
        return _GROUP_MOVED
    return before


def _allows_others(path: str) -> bool:
    """Whether the folder's own access list (macOS, ACL_TYPE_EXTENDED) has an entry that allows, which lets its user in
    whatever the folder's mode: a folder takes such entries from a parent that passes them on (CodeRabbit #321). Deny
    entries alone keep no one in. False for no list (ENOENT), and on every other system (_MAC_ACL None); OSError for a
    list, or an entry, that cannot be read, which is not read as none, and so for a file system that says it reads no
    lists (ENOTSUP, EOPNOTSUPP): acl(3) says no more than that, and lists the file system keeps by its own rules may
    still let others in (CodeRabbit #321). Every list read is freed."""
    libc = _MAC_ACL
    if libc is None:
        return False
    if isinstance(libc, OSError):
        raise libc
    ctypes.set_errno(0)
    acl = libc.acl_get_file(os.fsencode(path), _ACL_TYPE_EXTENDED)
    if not acl:
        err = ctypes.get_errno()
        if err == errno.ENOENT:
            # no list, as acl_get_file() says it of a folder that has none, only while the folder is there: acl(3)
            # names ENOENT for a path that is not there too, which is no proof of no list (CodeRabbit #321); a folder
            # gone raises FileNotFoundError, a list not read
            os.lstat(path)
            return False
        raise OSError(err, os.strerror(err), path)
    try:
        entry, tag, which = ctypes.c_void_p(), ctypes.c_int(), _ACL_FIRST_ENTRY
        while True:
            ctypes.set_errno(0)
            if libc.acl_get_entry(acl, which, ctypes.byref(entry)) != 0:
                err = ctypes.get_errno()
                if err == errno.EINVAL:   # past the last entry (acl_get_entry(3), macOS)
                    return False
                raise OSError(err, os.strerror(err), path)
            which = _ACL_NEXT_ENTRY
            if libc.acl_get_tag_type(entry, ctypes.byref(tag)) != 0:
                err = ctypes.get_errno()
                raise OSError(err, os.strerror(err), path)
            if tag.value == _ACL_EXTENDED_ALLOW:
                return True
    finally:
        libc.acl_free(acl)


def _lists_any(path: str) -> bool:
    """Whether the file's own access list (macOS, ACL_TYPE_EXTENDED) has any entry, one that allows or one that denies:
    a deny entry keeps its user out whatever the file's mode, so a file made without it, given the same mode, lets that
    user in (build_vocab.py) (CodeRabbit #321, round 47). False for no list, and on every other system (_MAC_ACL None);
    FileNotFoundError for a path that is not there; OSError for a list that cannot be read, which is not read as none.
    Every list read is freed."""
    libc = _MAC_ACL
    if libc is None:
        return False
    if isinstance(libc, OSError):
        raise libc
    ctypes.set_errno(0)
    acl = libc.acl_get_file(os.fsencode(path), _ACL_TYPE_EXTENDED)
    if not acl:
        err = ctypes.get_errno()
        if err == errno.ENOENT:
            os.lstat(path)   # no list only while the file is there: one gone raises FileNotFoundError
            return False
        raise OSError(err, os.strerror(err), path)
    try:
        entry = ctypes.c_void_p()
        ctypes.set_errno(0)
        if libc.acl_get_entry(acl, _ACL_FIRST_ENTRY, ctypes.byref(entry)) == 0:
            return True
        err = ctypes.get_errno()
        if err == errno.EINVAL:   # no first entry: an empty list (acl_get_entry(3), macOS)
            return False
        raise OSError(err, os.strerror(err), path)
    finally:
        libc.acl_free(acl)


def _open_as_new(target: str, group=None, held=None) -> None:
    """The published folder's access, as os.mkdir() gives a new folder there: on Linux, where the parent has a default
    access list (acl(5)), that list, the umask aside; where it has none, and elsewhere, the umask's mode
    (_NEW_FOLDER_MODE). chmod() under a default list set the list's mask, and the mode for all others, from the mode's
    bits: a named user the list kept out of a new folder there, its mask without x, was let into the run, all others
    with it (CodeRabbit #321). The set-group-ID bit the stage took from a parent that has it (Linux) is kept, as a new
    folder there has it: chmod() to the umask's mode alone cleared it, and files added to the run took their maker's
    group, not the project's (CodeRabbit #321). Only while the parent's default list is the one the stage was made
    under: the stage took it as its own default list (os.mkdir), and every file and folder the run wrote in it took
    their access from it. A list the parent gained, lost or changed since raises ListChanged, the run its owner's alone
    (0700): opened, its files kept the old list's access, which the new one may take away (a user it lets search the
    folder but no longer read could read the files by name), and the folder's own default list passed the old list on
    to files added later; on 79e910e only the folder's own access list followed the parent (CodeRabbit #321). So too
    only while the parent's group policy is `group`, the one recorded as the stage was made (_group_of; None for a
    stage no claim recorded): a parent whose group, or set-group-ID bit, changed since, or as the stage was made
    (_GROUP_MOVED), raises GroupChanged, the run its owner's alone (0700). Opened, the run gave group access to the
    old group, whose members could still read the visit keys, where a new folder there now belongs to the new one
    (CodeRabbit #321). OSError, the folder still as the stage was, its owner's alone (0700), when a list cannot be read
    or the folder's access cannot be set. `held`, a descriptor of the folder the rename published (publish), is the
    folder whose own list is read and whose access is set: by its path, a folder another hand that can write the parent
    put at `target` after the rename, or a link there, took the access the run's folder was to get (CodeRabbit #321,
    round 46). The parent's policy is read by its path."""
    parent = os.path.dirname(target)
    own = target if held is None else held   # os.getxattr(), os.setxattr(), os.chmod() and os.stat() take either
    acl = _default_list(parent)
    if acl != _default_list(own):   # the stage's own: the parent's when the claim made it
        raise ListChanged(f"{parent}: its default access list changed while the run was made, and the run's files "
                          "keep the one they were made under; give other users access by hand, if the list now lets "
                          "them in")
    if group == _GROUP_MOVED:
        raise GroupChanged(f"{parent}: its group or set-group-ID bit changed as the run's stage was made, and the "
                           "run's files may keep the group it had then; give other users access by hand, if they need "
                           "it")
    now = _group_of(parent) if group is not None else None
    if now != group:
        raise GroupChanged(f"{parent}: its group or set-group-ID bit changed while the run was made (group {group[0]}"
                           f"{', set-group-ID' if group[1] else ''} then, {now[0]}{', set-group-ID' if now[1] else ''}"
                           " now), and the run's files keep the group they were made in; give other users access by "
                           "hand, if they need it")
    if acl:
        os.setxattr(own, _ACL_ACCESS, acl)   # the list whole: os.mkdir()'s mode, 0777, takes nothing from it
    else:
        os.chmod(own, _NEW_FOLDER_MODE | (os.stat(own).st_mode & stat.S_ISGID))


def _say(message: str) -> None:
    """A word on stderr, as far as stderr can be written: one redirected to a file system with no space left, or
    closed, raises on print(), and that error then took the place of the run's own, which the caller was raising, or
    stopped publish() after the run was published (CodeRabbit #321). What could not be said is not said again."""
    try:
        print(message, file=sys.stderr)
    except (OSError, ValueError):   # stderr full, gone or closed: nowhere left to say it; the caller's error stands
        return


def destination(out: str, _links: int = 0) -> str:
    """The folder `out` names, as the system resolves it: links and ".." followed in order, as os.path.exists() does.
    normpath() alone read "link/../run" as "run" beside the link, where the system goes to the link's own parent
    (CodeRabbit #321). The caller takes it once and gives this path to every function below. Each name in `out` with more
    of the path after it is looked at first, in order, as the system walks it: one that is there and is no folder, a
    file, raises NoParent, as the system refuses "input.csv/../run", "input.csv/run" and "input.csv/" when input.csv is
    a file, where realpath() alone read the first as "run" beside it (CodeRabbit #321). The last of these ends in an
    empty name, which no stat looks at: only the look at input.csv refuses it. A name the system cannot follow, a loop
    of links or a name too long, which realpath() passes over, raises NoParent too. Links to folders are followed, and
    a folder not made yet ends the look: claim() makes it. `out`'s own last name is looked at too: a link there that leads to
    itself raises NoParent before any stage is made, where realpath() gave the link's own path, which no check saw
    taken, and the run trained every model before its publication failed (CodeRabbit #321); a name not there yet, or
    a link to one, is the run's to make, and one there that is no folder is taken (claim, OutTaken). A ".." after a name
    not there yet raises NoParent: the system cannot go back from a folder that is not there, while realpath() read
    "missing/../input.csv/../run" as "run", past the file input.csv no look reached (CodeRabbit #321). A link the look
    cannot follow, to "missing/../run" say, is walked in its own place, its target and what follows it in `out`, as the
    system walks it: the ".." after a name not there raises NoParent there too, where realpath() read the link as "run"
    beside it, a folder `out` does not lead to (CodeRabbit #321); a link to a name not made yet, or to another such
    link, leads to that name. More than _MAX_LINKS of them in a row raises NoParent."""
    parts = out.split(os.sep)
    for k in range(1, len(parts) + 1):
        if parts[k - 1] in ("", "."):
            continue
        walked = os.sep.join(parts[:k])
        try:
            mode = os.stat(walked).st_mode
        except FileNotFoundError:
            if os.path.islink(walked):   # there, not what it leads to: its target walked in its place, as the system
                if _links >= _MAX_LINKS:
                    raise NoParent(f"{walked}: more than {_MAX_LINKS} links in a row: the path cannot be followed")
                try:
                    target = os.path.join(os.path.dirname(walked), os.readlink(walked))
                except OSError as e:   # gone, or made another thing, since the look
                    raise NoParent(f"{walked}: the path cannot be followed past it ({e.strerror})") from e
                return destination(os.sep.join([target] + parts[k:]), _links + 1)
            if ".." in parts[k:]:
                raise NoParent(f"{walked} is not there, and {out} goes back past it (..): the path cannot be followed")
            break
        except OSError as e:   # a file before it in the path, a loop of links, a name too long: no path past it
            raise NoParent(f"{walked}: the path cannot be followed past it ({e.strerror})") from e
        if k < len(parts) and not stat.S_ISDIR(mode):
            raise NoParent(f"{walked} is no folder, and {out} goes on past it")
    return os.path.realpath(out)


def _folder_seen(path: str):
    """The folder at `path`, by its device and inode; None when nothing, or no folder, is there. A look that fails
    otherwise (EIO, EACCES) is raised: the name may still be the folder, which a caller that removes it must not take
    for gone (CodeRabbit #321, round 43)."""
    try:
        st = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    return (st.st_dev, st.st_ino) if stat.S_ISDIR(st.st_mode) else None


def _folder_id(path: str):
    """The folder at `path`, by its device and inode; None when nothing, or no folder, is there, or the look fails."""
    try:
        return _folder_seen(path)
    except OSError:
        return None


def _forget(stage: str) -> None:
    """The stage out of this process's record (claim): published, or removed."""
    if stage in _claimed:
        _claimed.remove(stage)
    _claimed_ids.pop(stage, None)
    _claimed_groups.pop(stage, None)


def stage_of(out: str) -> str:
    """The folder a run given `out` writes into: <out>.partial, in the same parent folder, so the rename is one step."""
    return os.path.normpath(os.path.abspath(out)) + SUFFIX


def reserved(out: str) -> bool:
    """Whether `out`, or a folder it is in, ends in ".partial", the stages' names, in any case: no run is given one as
    its output, nor a folder inside one, which the cleanup of the run that owns that stage removes (CodeRabbit #321).
    On a volume that ignores case (macOS's APFS as it ships), "run.PARTIAL" is the folder "run.partial", another run's
    stage (CodeRabbit #321)."""
    return any(part.lower().endswith(SUFFIX) for part in destination(out).split(os.sep))


def taken(out: str) -> bool:
    """Whether `out` is there at all, an empty folder too, or a link: a run is published only as a new folder. One put
    in an empty folder's place took that folder's mode but not its group nor its access list, which the stage's own
    replaced, so the run's visit keys and scores went to users its owner never gave them to (CodeRabbit #321)."""
    return os.path.lexists(out)


# the holds open in the main thread, the first the one whose handler is set (sigint_held)
_holds = []


@contextlib.contextmanager
def sigint_held(reraise: bool = True):
    """A Ctrl-C (SIGINT) that comes inside the block is held, and raised as KeyboardInterrupt once the block is done,
    so what the block makes is recorded for the run's cleanup before the run stops; one that comes while the block
    raises gives way to the block's own error. The handler before it is put back, Python's own for one set outside
    Python (it reads as None). Only in the main thread, where Python runs signal handlers (CodeRabbit #321). With
    `reraise` false it is not raised: the block's list, given to `as`, holds it, for a block whose work is done once it
    ends, the run's publication or its cleanup (publish, release) (CodeRabbit #321). A hold inside another sets no
    handler of its own: the Ctrl-C goes to the outer one, which raises it, or not, once its whole block is done; an
    inner hold raised it at its own end, and a publication held whole (make_end_to_end.publishing) stopped before its
    move (CodeRabbit #321)."""
    held = []
    main = threading.current_thread() is threading.main_thread()
    outer = main and not _holds
    previous = signal.signal(signal.SIGINT, lambda signum, frame: held.append(signum)) if outer else None
    if main:
        _holds.append(held)
    try:
        yield held
    finally:
        if main:
            del _holds[next(i for i, h in enumerate(_holds) if h is held)]
        if outer:
            signal.signal(signal.SIGINT, previous if previous is not None else signal.default_int_handler)
    if held and reraise:
        raise KeyboardInterrupt


def claim(out: str) -> str:
    """The run's own folder, <out>.partial, made in one step (os.mkdir) and recorded as this process's before a Ctrl-C
    can stop the run: a SIGINT that comes meanwhile is held and raised once it is recorded, so the run's cleanup
    (release_claimed) finds it (sigint_held) (CodeRabbit #321). ValueError for an `out` that ends in ".partial", or
    lies in a folder that does (reserved); NoParent when the folder `out` is to be in cannot be made or is no folder,
    a file in its path: no stage is there (CodeRabbit #321); FileExistsError when another run's stage is there, a run
    that is writing or one that stopped without removing it, which is not this process's and is never removed here;
    OutTaken when `out` is there by then, a run published there before this one made its stage, or a folder another
    hand made, empty too, whose stage is then removed (CodeRabbit #321); NotNew, with no stage made, where the system
    has no rename that refuses a folder there, which the run's publication needs (_rename_new) (CodeRabbit #321);
    NotPrivate, with no stage made, where this Python makes no folder its owner's alone (Windows before 3.11.10 or
    3.12.4, _private_mkdir) (CodeRabbit #321), and, its stage removed, where the stage took access-list entries that
    let other users in whatever its mode, or a list that cannot be read (macOS, _allows_others) (CodeRabbit #321). The
    group policy of the folder the stage is in is recorded with it (_group_of), for its publication (_open_as_new).
    Unverified where which folder the stage is cannot be read once it is made: it stays recorded, and the run's cleanup
    leaves it there, said, rather than remove by its path what may be another run's by then (CodeRabbit #321, round
    44)."""
    if reserved(out):
        raise ValueError(f"{out}: a name that ends in {SUFFIX} is a run's stage, not its output, nor is a folder in one")
    if _RENAME_REPLACES_EMPTY and _NO_REPLACE is None:   # known before training: no stage for a run never published
        raise NotNew(f"{out}: this system has no rename that refuses a folder there (renameat2 or renamex_np), which "
                     "publishing the run needs")
    if not _private_mkdir():   # known before training too: no stage another user could read
        raise NotPrivate(f"{out}: Python {'.'.join(str(x) for x in sys.version_info[:3])} makes no folder its "
                         "owner's alone on Windows (os.mkdir ignores mode 0o700 before 3.11.10, 3.12.4 and 3.13; "
                         "CVE-2024-4030), and the run's visit keys, labels and scores would take the access the parent "
                         "passes on; train with Python 3.11.10, 3.12.4, 3.13 or later")
    stage = stage_of(out)
    parent = os.path.dirname(stage)
    try:
        _make_parents(parent)
    except OSError as e:   # a file in the path raised FileExistsError, which read as another run's stage
        raise NoParent(f"{parent} cannot be made, or is no folder ({e})") from e
    before = _group_of(parent)   # read on both sides of os.mkdir() (_made_under)
    with sigint_held():
        os.mkdir(stage, 0o700)   # its owner's alone, whatever the umask (the module's docstring)
        _claimed.append(stage)
        # which folder it is, read once it is made: a look that fails (EIO, EACCES), or finds no folder, records none,
        # and the claim fails below; taken for no folder there, it left the stage to a removal by path, which could take
        # another run's files once a recovery had moved this one aside (CodeRabbit #321, round 44)
        try:
            _claimed_ids[stage] = _folder_seen(stage)
            unread = None if _claimed_ids[stage] is not None else "no folder is there"
        except OSError as e:   # noqa: silent — the claim raises Unverified below, with this error in it
            _claimed_ids[stage], unread = None, str(e)
        if unread is None:
            _claimed_groups[stage] = _made_under(parent, stage, before)
        # ... and its owner's to read, write and search, whatever the umask: under a umask of 0200, mkdir's 0700 gave
        # 0500, and the run could make nothing in its own stage, its models/ folder say. Its group and others stay
        # out, as mkdir left them, and a set-group-ID bit the parent passes on (Linux) stays (CodeRabbit #321). Before
        # a Ctrl-C held meanwhile is raised: under a umask of 0777 the stage was left 0000, which its cleanup could not
        # open, and the next run given that <out> stopped at it (CodeRabbit #321)
        if unread is None:
            _owner_rwx(stage)
    if unread is not None:
        raise Unverified(errno.EIO, f"{stage} was made, but which folder it is could not be read ({unread}): the run "
                                    "does not write into a folder its cleanup could not tell from another run's; its "
                                    "cleanup leaves it there for you to remove")
    if taken(out):
        release(stage)
        raise OutTaken(f"{out} is there: a run is published only as a new folder, never in place of one there, whose "
                       "group and access list it would not keep; give a name not made yet")
    try:
        opened = _allows_others(stage)
    except OSError as e:   # a list that cannot be read is not read as none: no run where it may let others in
        release(stage)
        raise NotPrivate(f"{stage}: its access list cannot be read ({e}), and the run's visit keys, labels and scores "
                         "may be open to other users there; give <out> in a folder of your own, on a volume whose "
                         "lists can be read (APFS)") from e
    if opened:
        release(stage)
        raise NotPrivate(f"{parent}: a folder made there takes access-list entries that let other users in whatever "
                         f"its mode (ls -led {parent}), and the run's visit keys, labels and scores would be open to "
                         "them; give <out> in a folder whose list passes no such entry on")
    return stage


def _make_parents(path: str) -> None:
    """The folder `path` and the folders it is in, those not there made one at a time, from the top, each its owner's to
    read, write and search (_owner_rwx), as the stage is: under a umask of 0200, os.makedirs() made them without their
    owner's write, the next one in them could not be made, and the stage could not be made in the last; the folders it
    left stopped the next run given that <out> as well (CodeRabbit #321). A folder there already is left as it is, and
    so is one another hand makes meanwhile. FileExistsError for a name in the path that is there and is no folder (a
    file, a link to nothing), as os.makedirs() raises it. A Ctrl-C waits until the folder it comes in is its owner's to
    write in: raised between, it left a folder the next run could make no stage in, and no stage to clean up
    (CodeRabbit #321)."""
    missing = []
    path = path or os.curdir   # a name with no folder in it is in the current one
    while not os.path.isdir(path):
        missing.append(path)
        up = os.path.dirname(path)
        if up == path:
            break
        path = up
    for folder in reversed(missing):
        with sigint_held():
            try:
                os.mkdir(folder)
            except FileExistsError:
                if os.path.isdir(folder):   # made by another hand meanwhile: theirs, left as it is
                    continue
                raise
            _owner_rwx(folder)


def _owner_rwx(path: str) -> None:
    """The folder its owner's to read, write and search, where the umask took any of these: its group's and others'
    bits as they are, and a set-group-ID bit too; a folder the owner has all three of is not changed. Not on Windows,
    where chmod() sets the read-only flag alone."""
    if not _WINDOWS:
        mode = stat.S_IMODE(os.stat(path).st_mode)
        if mode & stat.S_IRWXU != stat.S_IRWXU:
            os.chmod(path, mode | stat.S_IRWXU)


def makedir(path: str) -> None:
    """A folder inside a stage (claim), made as os.mkdir() makes one, then its owner's to read, write and search as the
    stage is, whatever the umask: under a umask of 0200 the run's models/ folder came without its owner's write, and the
    run's first model could not be saved in it, nor a rerun's (CodeRabbit #321). Its group and others keep what the
    umask gave them, which the stage's own mode (0700) keeps out anyway, and under an ordinary umask it is as mkdir
    made it."""
    os.mkdir(path)
    _owner_rwx(path)


def makefile(path: str) -> None:
    """An empty file inside a stage, made as open() makes one, its mode the umask's, then its owner's to read and write
    whatever the umask: LightGBM writes a model, then opens it again to append its category lists (Booster.save_model),
    and under a umask of 0200 that second open failed for a trainer that is not root, after the fit, the stage then
    removed (CodeRabbit #321). Its group and others keep what the umask gave them. A file there raises
    FileExistsError: the stage is the run's own, and each model's file is made once."""
    os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666))
    if not _WINDOWS:
        mode = stat.S_IMODE(os.stat(path).st_mode)
        if mode & 0o600 != 0o600:
            os.chmod(path, mode | 0o600)


def publish(stage: str, out: str) -> None:
    """The run as `out`, every file of it written and closed, in one rename, and only as a new folder: an `out` made
    since the claim, an empty folder too, raises FileExistsError, and the run is not published, its stage left for its
    cleanup (CodeRabbit #321). The rename refuses an `out` that is there in the one step that renames (_rename_new): put
    in place of an empty `out` of another hand, the run took its mode but neither its group nor its access list, the
    stage's own replacing them (CodeRabbit #321), and a folder made first for the rename to take the place of left a
    moment in which another hand that can write the parent could put its own folder there instead (CodeRabbit #321). A
    file system with no such rename raises NotNew, the stage left for its cleanup too. The stage stays its owner's alone
    (0700) through the rename, and only the published folder then takes the access a new folder gets there, as
    os.makedirs() would have made it (_open_as_new): the parent's default access list, where it has one, or the umask's
    mode (CodeRabbit #321). Set before the rename, that access let other users into the stage while the rename was
    slow, and left a stage that failed to publish open to them (CodeRabbit #321). An access that cannot be set, a
    parent's list that cannot be read, or a parent whose list or group policy changed since the claim (ListChanged,
    GroupChanged), leaves the run published and private, said on stderr. On Windows the run keeps
    the stage's access list, its owner's alone, said on stderr too: chmod() sets only the read-only flag there, and a
    reader the parent lets into a new folder was not let in, while publish() said nothing (CodeRabbit #321). The rename
    and the stage's leaving this process's record are one step
    to a Ctrl-C (sigint_held): one between them would leave the stage's name recorded after the rename, and the run's
    cleanup could remove a stage of that name another run has made since (CodeRabbit #321). A Ctrl-C held there is not
    raised: once the rename is done the run is published, and publish() returns, saying so on stderr, so the run ends as
    published, never as a stopped one whose `out` a rerun would find taken (OutTaken); one that comes before publish()
    stops the run as before, and its cleanup removes the stage (CodeRabbit #321). That is said while the hold is on, so
    a second Ctrl-C then is held too, and one that comes as the hold ends, its handler put back, is taken here, the run
    published: said after the hold, it reached the handler put back, and the run ended as a stopped one (CodeRabbit
    #321, round 43). One that comes before the rename is raised, as before. Only the folder this process made at the
    stage's name is published (claim, its device and inode): one a recovery or another hand put there since raises
    NotOurs, and is left as it is (CodeRabbit #321, round 46). The look and the rename are two calls, so the folder is
    looked at again once renamed: one that is not this run's raises NotOurs, nothing moved, and one that cannot be
    looked at, twice, raises Unconfirmed, its access left its owner's alone (_check_published) (CodeRabbit #321, round
    47)."""
    target = os.path.normpath(os.path.abspath(out))
    group = _claimed_groups.get(stage)   # the parent's group policy as the stage was made, read before _forget()
    made = _claimed_ids.get(stage)
    published, said, own = False, False, None
    try:
        with sigint_held(reraise=False) as held:
            own = _hold_own(stage, made)   # NotOurs for a folder there that is not this process's
            # ... a Ctrl-C held meanwhile stops the run before the rename, its stage still recorded, so its cleanup
            # removes it: the hold took it, and the rename went on, the run published (CodeRabbit #321, round 49)
            if held:
                raise KeyboardInterrupt
            _rename_new(stage, target)   # FileExistsError for an <out> made since the claim, which is never replaced
            _check_published(stage, target, made, out)
            _forget(stage)
            published = True
            if _WINDOWS:   # the stage's access list stays, its owner's alone: said, as no other access is set here
                _say(f"run_output: {out} is published, its owner's alone: on Windows it keeps the stage's private "
                     "access list; give other users access to it, if they need it (icacls)")
            elif own is None:   # no descriptor of the folder (a system where folders do not open so): its access is
                # not set by name, which another folder, or a link, put at <out> since would take; it stays its owner's
                # alone, said (CodeRabbit #321, round 47)
                _say(f"run_output: {out} is published, its owner's alone (0700): this system opens no folder to set "
                     "its access through, and it is not set by name; give other users access to it, if they need it")
            else:
                try:
                    _open_as_new(target, group, own)
                except OSError as e:   # the run is published, its mode the stage's own: said, and it ends as published
                    _say(f"run_output: {out} is published, but its mode stays its owner's alone (0700): {e}")
            # ... and the folder's descriptor closed while the hold is on: closed after it, a Ctrl-C during the close
            # was raised out of publish(), the run published and the trainer told it stopped, a rerun then refused as
            # the output taken; a close that fails is said, the run published (CodeRabbit #321, round 50)
            if own is not None:
                fd, own = own, None
                try:
                    os.close(fd)
                except OSError as e:
                    _say(f"run_output: {out} is published; its folder's descriptor did not close: {e}")
            if held:
                said = True
                _say(f"run_output: a Ctrl-C came while {out} was published: the run is published whole, and goes on")
        if held and not said:   # one held after the word above
            said = True
            _say(f"run_output: a Ctrl-C came while {out} was published: the run is published whole, and goes on")
    except KeyboardInterrupt:   # before the hold: the run is not published, and its cleanup removes the stage
        if not published:
            raise
        if not said:
            _say(f"run_output: a Ctrl-C came as {out} was published: the run is published whole, and goes on")
    finally:
        if own is not None:   # not published: closed here, and the run's own error, or Ctrl-C, stands
            _close_said(own, lambda e: _say(f"run_output: {out} is not published; the stage's descriptor did not "
                                            f"close: {e}"))


def _close_said(fd: int, said) -> None:
    """`fd` closed, and a close that fails given to `said`(error), never raised: closed where an error is already on
    its way, or a removal goes on after it, a close that failed (Linux can give EIO) took the place of the run's own
    error (FileExistsError for an <out> made since the claim, NotOurs for a stage not this run's), or stopped the
    removal of an emptied folder and the cleanup after it (CodeRabbit #321, round 52). The descriptor is not closed
    again: its number may already be another file's (close(2))."""
    try:
        os.close(fd)
    except OSError as e:
        said(e)


def _hold_own(stage: str, made):
    """The stage this process made (`made`, its device and inode, claim), before its rename: where a folder opens
    (_FD_REMOVAL), a descriptor of the folder at its name, no link followed, which is that folder or NotOurs; the
    published folder's access is set through it (_open_as_new). Elsewhere (Windows) the name is looked at once, and
    None. NotOurs too for a stage this process has no record of. A folder that cannot be opened or looked at raises
    that error, nothing renamed (CodeRabbit #321, round 46), its descriptor closed first: a look that failed once the
    folder was open left the descriptor open, with no caller to close it (CodeRabbit #321, round 48)."""
    if made is None:
        raise NotOurs(errno.EPERM, f"{stage}: this process made no stage there that it knows, so nothing is published")
    if not _FD_REMOVAL:
        if _folder_seen(stage) != made:
            raise NotOurs(errno.EPERM, f"{stage}: the folder there is not the one this run made, moved aside and "
                                       "replaced since; it is left as it is, and the run is not published")
        return None
    fd = os.open(stage, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if (st.st_dev, st.st_ino) != made:
            raise NotOurs(errno.EPERM, f"{stage}: the folder there is not the one this run made, moved aside and "
                                       "replaced since; it is left as it is, and the run is not published")
    except BaseException:   # the descriptor is returned only for the folder this process made
        _close_said(fd, lambda e: _say(f"run_output: {stage}: its descriptor did not close: {e}"))
        raise
    return fd


def _check_published(stage: str, target: str, made, out: str) -> None:
    """The folder at `target` once the rename is done, looked at again: the one this process made (`made`), or NotOurs
    raised, nothing moved; a folder put at the stage's name between the look and the rename was the one renamed
    (CodeRabbit #321, round 46). A folder at `target` that is not this run's is left as it is: it need not be the one
    the rename moved, as a recovery may have put another there since, which a rename back took to the stage's name
    (CodeRabbit #321, round 47). A look that fails is tried once more, and one that fails again raises Unconfirmed,
    the run not counted as published: it went on as published, its access set by name, with which folder was at `out`
    unknown (CodeRabbit #321, round 47)."""
    try:
        there = _folder_seen(target)
    except OSError:   # noqa: silent — looked at once more below, and raised there if that fails too
        try:
            there = _folder_seen(target)
        except OSError as e:
            raise Unconfirmed(e.errno or errno.EIO, f"{out}: which folder is there could not be read after the run "
                                                    f"was renamed to it, twice ({e}): the run may be published there, "
                                                    "its access still its owner's alone (0700); look at it before "
                                                    "anything is published there again") from e
    if there == made:
        return
    raise NotOurs(errno.EPERM, f"{stage}: the folder at {out} once renamed is not the one this run made (one put at "
                               "the stage's name as it was renamed, or at the output since): nothing is moved, and the "
                               f"run is not published; look at {out}, and at {stage}, by hand")


# A stage removed through a descriptor of the folder this process made (_remove_own): open on POSIX, where a folder
# opens, and calls take a folder's descriptor (dir_fd) and list one (scandir); elsewhere it is left, said (release)
_FD_REMOVAL = (os.name == "posix" and hasattr(os, "O_DIRECTORY") and hasattr(os, "O_NOFOLLOW")
               and {os.open, os.unlink, os.rmdir} <= os.supports_dir_fd and os.scandir in os.supports_fd)


def _remove_through(fd: int, path: str, note) -> None:
    """What the folder open as `fd` (at `path`, for the reports) holds, removed through it: each name by the folder's
    descriptor, never by a path, a folder in it opened with no link followed and emptied the same way first. What
    cannot be removed goes to `note`(path, error), and the rest goes on."""
    with os.scandir(fd) as entries:
        names = [(e.name, e.is_dir(follow_symlinks=False)) for e in entries]
    for name, folder in names:
        try:
            if folder:
                inner = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                try:
                    _remove_through(inner, os.path.join(path, name), note)
                finally:
                    _close_said(inner, lambda e: _say(f"run_output: {os.path.join(path, name)}: its descriptor did "
                                                      f"not close: {e}"))   # said, and its removal goes on
                os.rmdir(name, dir_fd=fd)
            else:
                os.unlink(name, dir_fd=fd)
        except OSError as e:
            note(os.path.join(path, name), e)


def _remove_own(stage: str, made, note) -> bool:
    """The stage this process made (`made`, its device and inode) removed through a descriptor of it (_remove_through),
    then its name, while the name is still that folder, empty: a recovery that moved the stage aside after release()
    looked at it, and a run that made its own stage there then, lost that run's files to a removal by path
    (shutil.rmtree reads the path anew), the folder there no longer this process's (CodeRabbit #321). False when the
    folder there is not this process's: nothing of it is removed, as release() leaves another hand's folder. A folder
    open that cannot be looked at goes to `note`, nothing of it removed, and the stage stays recorded for the run's
    cleanup to look at again: raised, that error took the place of the run's own, and release() neither said what was
    left nor gave False (CodeRabbit #321, round 48)."""
    try:
        fd = os.open(stage, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:   # nothing there: nothing left
        return True
    except OSError as e:
        note(stage, e)
        return True
    try:
        try:
            st = os.fstat(fd)
        except OSError as e:   # which folder it is unread: nothing removed, said, and the stage kept recorded
            note(stage, e)
            return True
        if (st.st_dev, st.st_ino) != made:
            return False
        try:
            _remove_through(fd, stage, note)
        except OSError as e:   # the stage itself not listed
            note(stage, e)
    finally:
        # said, and the removal of its name below goes on
        _close_said(fd, lambda e: _say(f"run_output: {stage}: its descriptor did not close: {e}"))
    # its name last, only while it names this folder, emptied: rmdir() removes no folder that holds anything, so a
    # folder made there since keeps what it holds; this one, moved aside meanwhile, is left there empty. One moved aside
    # between this look and the removal, with an empty stage of another run made at the name in that call's time, is
    # the one removed: that run stops at its first write there (an owner's decision, gen3/README.md, Open decisions)
    # (CodeRabbit #321, round 42). A look that fails, not a name that is gone, goes to `note` with the stage, which then
    # stays recorded for the run's cleanup to try again: taken for gone, the stage was left there empty, forgotten,
    # and the next run given that `out` stopped at it (CodeRabbit #321, round 43)
    try:
        there = _folder_seen(stage)
    except OSError as e:
        note(stage, e)
        return True
    if there == made:
        try:
            os.rmdir(stage)
        except OSError as e:
            note(stage, e)
    return True


def release(stage: str) -> bool:
    """A run that failed: its folder and what it holds go, so a run can be given the same `out` again. What cannot be
    removed is reported on stderr, with the stage's path: the next run given that `out` would stop at it (claim), and
    nothing is raised, so the error of the run itself is the one its caller raises (CodeRabbit #321), a stderr that
    cannot be written too (_say): the report is lost then, and False still says that part of the stage is left
    (CodeRabbit #321). A Ctrl-C during the removal is held until it is done, and not raised: the removal goes on to its
    end, and the run's own error, or the Ctrl-C that stopped it, is still the one its caller raises; it only stops a run
    that is stopping already. Raised there, it left part of the stage, which the next run given that `out` refused
    (CodeRabbit #321). True once nothing of it is left. A stage of this process's that is not removed in full stays
    recorded (claim), so the run's cleanup (release_claimed) tries it again, the one claim() gives up when `out` is
    there by then (OutTaken) too; dropped from the record, it was never tried again, and its leftovers stopped the next
    run given that `out` (CodeRabbit #321). Tried again, it is removed only while its path is still the folder this
    process made there, by its device and inode: a folder made there since by another hand, another run's stage say,
    is left as it is, and nothing of this process's is left there (CodeRabbit #321). On POSIX it is removed through a
    descriptor of that folder (_remove_own), so a folder made there while it is removed is left as it is too (CodeRabbit
    #321). Where no folder opens so (Windows), and for a stage this process has no record of, nothing is removed by its
    path, which reads each name anew, another run's stage by then: the stage is left, said, and False (CodeRabbit #321,
    round 45)."""
    left = []

    def note(path, exc):
        if not isinstance(exc, FileNotFoundError):
            left.append(f"{path}: {exc}")

    with sigint_held(reraise=False) as held:
        made = _claimed_ids.get(stage)
        there = _folder_id(stage)
        if stage in _claimed and made is None:   # which folder it is never read (claim): nothing removed by its path,
            # which another run may hold by now; said, and kept recorded (CodeRabbit #321, round 44)
            left.append(f"{stage}: which folder it is could not be read when it was made, so nothing of it is removed "
                        "by its path, which another run may hold by now")
        elif stage in _claimed and made is not None and there is not None and there != made:
            _forget(stage)   # another hand's folder: not removed, and this process's is gone
        elif _FD_REMOVAL and made is not None:
            if not _remove_own(stage, made, note):
                _forget(stage)   # another hand's folder since the look: not removed
        else:   # no removal by its path, which reads each name anew: a recovery that moved the stage aside after the
            # look above, and a run that made its own stage at the name then, lost that run's files to it; left there,
            # said, where no folder opens (Windows) or for a stage this process has no record of (CodeRabbit #321,
            # round 45)
            try:
                os.lstat(stage)
                left.append(f"{stage}: " + ("this system removes a folder only by its path, which another run may hold "
                                            "by the time each name in it is read" if made is not None else
                                            "no stage this process made, so nothing of it is removed"))
            except (FileNotFoundError, NotADirectoryError):   # noqa: silent — nothing there: nothing of it is left
                pass
            except OSError as e:   # a look that fails is no stage gone: said, and kept recorded
                note(stage, e)
        if not left:
            _forget(stage)
    if held:
        _say(f"run_output: a Ctrl-C came while {stage} was removed: the removal went on to its end")
    if left:
        _say(f"run_output: {stage} could not be removed in full ({'; '.join(left[:3])}): this run has stopped writing "
             "into it; remove it, once no other run writes there, before the same <out_dir> is given again")
        return False
    return True


def release_claimed() -> bool:
    """Every stage this process made and has neither published nor removed (claim): a run's cleanup, whatever stopped
    it, never another run's stage. True once none is left."""
    return all([release(stage) for stage in list(_claimed)])
