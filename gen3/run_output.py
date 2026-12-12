"""A training run's output folder, published whole or not at all (train.py, train_final.py) (CodeRabbit #321).

The run writes into <out>.partial, beside <out>, and only once every file of it is written and closed is that folder
renamed to <out>, in one step: no reader meets results.csv without models/features.json, nor a manifest beside models
of another run, and a run that fails removes its folder, so the same <out> can be given again once the cause is mended.
Of two runs given the same <out> at once, the first to make <out>.partial writes, and the other stops before it writes
anything; a run that makes it after another run published <out> sees that output and stops too. A name that ends in
".partial" is a stage's alone: no run is given one as its <out>, nor a folder inside one, so no run publishes into
another run's stage, which that run's cleanup would remove (CodeRabbit #321). <out> is resolved once, links and ".."
followed as the system follows them (destination), and the checks, the stage and the rename all take that one path
(CodeRabbit #321). The stage is its owner's alone while the run writes (0700): the test files hold visit keys, labels
and scores, and a stage made with the umask's mode (0755) let other users of the machine read them (CodeRabbit #321).
It stays so until the rename, and only the published folder then takes the mode a new folder gets under the umask: a
stage made traversable before a rename that was slow, or failed, showed what it held (publish) (CodeRabbit #321). A
run is published only as a new folder, on every system: an <out> that is there, an empty folder too, is refused before
the run starts (taken), and one made since the claim is never replaced (publish). Put in an empty folder's place, the
run took that folder's mode but not its group nor its access list, the stage's own replacing them, so the visit keys
went to users the folder's owner never gave them to (CodeRabbit #321). What it says on stderr is said as far as stderr
can be written, never in place of the error the run raises (_say) (CodeRabbit #321).
"""
import contextlib
import os
import shutil
import signal
import stat
import sys
import threading

SUFFIX = ".partial"
# the stages this process made and has neither published nor removed: release_claimed() removes them, and only them
_claimed = []
# Whether a rename takes the place of an empty folder (rename(2)): there publish() first makes <out> itself, its
# owner's alone, in one step that fails when another hand made it since the claim, and the rename takes the place of
# that folder alone; on Windows a rename takes no folder's place, and raises FileExistsError for an <out> that is there
# (CodeRabbit #321). A name of its own, so the tests take the Windows path on any system.
_RENAME_REPLACES_EMPTY = os.name != "nt"
# the links destination() follows in a row, as Linux's own limit: more, and the path cannot be followed (NoParent)
_MAX_LINKS = 40


def _new_folder_mode() -> int:
    """The mode os.mkdir() gives a new folder: 0777 less the umask, read and put back in one step."""
    mask = os.umask(0o077)
    os.umask(mask)
    return 0o777 & ~mask


# read once, as the module is imported, before a run starts any thread
_NEW_FOLDER_MODE = _new_folder_mode()


class OutTaken(Exception):
    """<out> is there already: a run published there, or a folder or file of another hand, empty or not."""


class NoParent(Exception):
    """The folder <out> is to be in cannot be made, or is no folder: a file has a name in its path, or the system
    refused it. No stage is there, nor is any other run's in the way (CodeRabbit #321)."""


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


@contextlib.contextmanager
def sigint_held(reraise: bool = True):
    """A Ctrl-C (SIGINT) that comes inside the block is held, and raised as KeyboardInterrupt once the block is done,
    so what the block makes is recorded for the run's cleanup before the run stops; one that comes while the block
    raises gives way to the block's own error. The handler before it is put back, Python's own for one set outside
    Python (it reads as None). Only in the main thread, where Python runs signal handlers (CodeRabbit #321). With
    `reraise` false it is not raised: the block's list, given to `as`, holds it, for a block whose work is done once it
    ends, the run's publication or its cleanup (publish, release) (CodeRabbit #321)."""
    held = []
    main = threading.current_thread() is threading.main_thread()
    previous = signal.signal(signal.SIGINT, lambda signum, frame: held.append(signum)) if main else None
    try:
        yield held
    finally:
        if main:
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
    hand made, empty too, whose stage is then removed (CodeRabbit #321)."""
    if reserved(out):
        raise ValueError(f"{out}: a name that ends in {SUFFIX} is a run's stage, not its output, nor is a folder in one")
    stage = stage_of(out)
    parent = os.path.dirname(stage)
    try:
        os.makedirs(parent, exist_ok=True)
    except OSError as e:   # a file in the path raised FileExistsError, which read as another run's stage
        raise NoParent(f"{parent} cannot be made, or is no folder ({e})") from e
    with sigint_held():
        os.mkdir(stage, 0o700)   # its owner's alone, whatever the umask (the module's docstring)
        _claimed.append(stage)
    if taken(out):
        release(stage)
        raise OutTaken(f"{out} is there: a run is published only as a new folder, never in place of one there, whose "
                       "group and access list it would not keep; give a name not made yet")
    return stage


def publish(stage: str, out: str) -> None:
    """The run as `out`, every file of it written and closed, in one rename, and only as a new folder: an `out` made
    since the claim, an empty folder too, raises FileExistsError, and the run is not published, its stage left for its
    cleanup (CodeRabbit #321). Where a rename takes the place of an empty folder (rename(2)), `out` is first made here,
    its owner's alone (0700), in one step that fails when it is there (os.mkdir), and the rename takes the place of that
    folder alone: put in place of an empty `out` of another hand, the run took its mode but neither its group nor its
    access list, the stage's own replacing them (CodeRabbit #321). A rename that fails removes that folder again; one
    that cannot be removed, another hand's files put in it, is said on stderr, and the rename's error is raised. On
    Windows the rename itself refuses an `out` that is there. The stage stays its owner's alone (0700) through the
    rename, and only the published folder then takes the mode a new folder gets under the umask, as os.makedirs() would
    have made it. Set before the rename, that mode let other users into the stage while the rename was slow, and left a
    stage that failed to publish open to them (CodeRabbit #321). A mode that cannot be set leaves the run published and
    private, said on stderr. The rename and the stage's leaving this process's record are one step to a Ctrl-C
    (sigint_held): one between them would leave the stage's name recorded after the rename, and the run's cleanup could
    remove a stage of that name another run has made since (CodeRabbit #321). A Ctrl-C held there is not raised: once
    the rename is done the run is published, and publish() returns, saying so on stderr, so the run ends as published,
    never as a stopped one whose `out` a rerun would find taken (OutTaken); one that comes before publish() stops the
    run as before, and its cleanup removes the stage (CodeRabbit #321)."""
    target = os.path.normpath(os.path.abspath(out))
    with sigint_held(reraise=False) as held:
        if _RENAME_REPLACES_EMPTY:
            os.mkdir(target, 0o700)   # FileExistsError for an <out> made since the claim, which is never replaced
            try:
                os.rename(stage, target)
            except OSError:
                try:
                    os.rmdir(target)
                except OSError as e:   # another hand's files in it: said, and the rename's own error raised
                    _say(f"run_output: {target}, made to publish the run in, could not be removed again: {e}")
                raise
        else:
            os.rename(stage, target)   # Windows: FileExistsError for an <out> that is there
        if stage in _claimed:
            _claimed.remove(stage)
        try:
            os.chmod(target, _NEW_FOLDER_MODE)
        except OSError as e:   # the run is published, its mode the stage's own: said, and the run ends as published
            _say(f"run_output: {out} is published, but its mode stays its owner's alone (0700): {e}")
    if held:
        _say(f"run_output: a Ctrl-C came while {out} was published: the run is published whole, and goes on")


def release(stage: str) -> bool:
    """A run that failed: its folder and what it holds go, so a run can be given the same `out` again. What cannot be
    removed is reported on stderr, with the stage's path: the next run given that `out` would stop at it (claim), and
    nothing is raised, so the error of the run itself is the one its caller raises (CodeRabbit #321), a stderr that
    cannot be written too (_say): the report is lost then, and False still says that part of the stage is left
    (CodeRabbit #321). A Ctrl-C during the removal is held until it is done, and not raised: the removal goes on to its
    end, and the run's own error, or the Ctrl-C that stopped it, is still the one its caller raises; it only stops a run
    that is stopping already. Raised there, it left part of the stage, which the next run given that `out` refused
    (CodeRabbit #321). True once nothing of it is left."""
    left = []

    def note(path, exc):
        if not isinstance(exc, FileNotFoundError):
            left.append(f"{path}: {exc}")

    with sigint_held(reraise=False) as held:
        if sys.version_info >= (3, 12):
            shutil.rmtree(stage, onexc=lambda _fn, path, exc: note(path, exc))
        else:
            shutil.rmtree(stage, onerror=lambda _fn, path, info: note(path, info[1]))
        if stage in _claimed:
            _claimed.remove(stage)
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
