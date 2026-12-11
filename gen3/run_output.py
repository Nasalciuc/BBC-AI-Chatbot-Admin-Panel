"""A training run's output folder, published whole or not at all (train.py) (CodeRabbit #321).

The run writes into <out>.partial, beside <out>, and only once every file of it is written and closed is that folder
renamed to <out>, in one step: no reader meets results.csv without models/features.json, and a run that fails removes
its folder, so the same <out> can be given again once the cause is mended. Of two runs given the same <out> at once, the
first to make <out>.partial writes, and the other stops before it writes anything; a run that makes it after another
run published <out> sees that output and stops too. A name that ends in ".partial" is a stage's alone: no run is given
one as its <out>, so no run publishes over another run's stage (CodeRabbit #321).
"""
import os
import shutil
import signal
import sys
import threading

SUFFIX = ".partial"
# the stages this process made and has neither published nor removed: release_claimed() removes them, and only them
_claimed = []


class OutTaken(Exception):
    """<out> holds something already: a run published there, or files of another hand."""


def stage_of(out: str) -> str:
    """The folder a run given `out` writes into: <out>.partial, in the same parent folder, so the rename is one step."""
    return os.path.normpath(os.path.abspath(out)) + SUFFIX


def reserved(out: str) -> bool:
    """Whether `out` ends in ".partial", the stages' names: no run is given one as its output (CodeRabbit #321)."""
    return os.path.basename(os.path.normpath(os.path.abspath(out))).endswith(SUFFIX)


def taken(out: str) -> bool:
    """Whether `out` is there and is no empty folder."""
    return os.path.exists(out) and (not os.path.isdir(out) or bool(os.listdir(out)))


def claim(out: str) -> str:
    """The run's own folder, <out>.partial, made in one step (os.mkdir) and recorded as this process's before a Ctrl-C
    can stop the run: a SIGINT that comes meanwhile is held and raised once it is recorded, so the run's cleanup
    (release_claimed) finds it (CodeRabbit #321). ValueError for an `out` that ends in ".partial" (reserved);
    FileExistsError when another run's stage is there, a run that is writing or one that stopped without removing it,
    which is not this process's and is never removed here; OutTaken when `out` holds something by then, a run published
    there before this one made its stage, whose stage is then removed (CodeRabbit #321)."""
    if reserved(out):
        raise ValueError(f"{out}: a name that ends in {SUFFIX} is a run's stage, not its output")
    stage = stage_of(out)
    os.makedirs(os.path.dirname(stage), exist_ok=True)
    held = []
    main = threading.current_thread() is threading.main_thread()
    previous = signal.signal(signal.SIGINT, lambda signum, frame: held.append(signum)) if main else None
    try:
        os.mkdir(stage)
        _claimed.append(stage)
    finally:
        if main:   # a handler set outside Python reads as None: Python's own is put in its place
            signal.signal(signal.SIGINT, previous if previous is not None else signal.default_int_handler)
    if held:
        raise KeyboardInterrupt
    if taken(out):
        release(stage)
        raise OutTaken(f"{out} is not a new or empty directory")
    return stage


def publish(stage: str, out: str) -> None:
    """The run as `out`, every file of it written and closed: one rename, which takes the place of an empty `out`
    (rename(2)); an `out` that holds anything by then raises OSError, and the run is not published."""
    os.rename(stage, os.path.normpath(os.path.abspath(out)))
    if stage in _claimed:
        _claimed.remove(stage)


def release(stage: str) -> bool:
    """A run that failed: its folder and what it holds go, so a run can be given the same `out` again. What cannot be
    removed is reported on stderr, with the stage's path: the next run given that `out` would stop at it (claim), and
    nothing is raised, so the error of the run itself is the one its caller raises (CodeRabbit #321). True once nothing
    of it is left."""
    left = []

    def note(path, exc):
        if not isinstance(exc, FileNotFoundError):
            left.append(f"{path}: {exc}")

    if sys.version_info >= (3, 12):
        shutil.rmtree(stage, onexc=lambda _fn, path, exc: note(path, exc))
    else:
        shutil.rmtree(stage, onerror=lambda _fn, path, info: note(path, info[1]))
    if stage in _claimed:
        _claimed.remove(stage)
    if left:
        print(f"run_output: {stage} could not be removed in full ({'; '.join(left[:3])}): remove it before the same "
              "<out_dir> is given again", file=sys.stderr)
        return False
    return True


def release_claimed() -> bool:
    """Every stage this process made and has neither published nor removed (claim): a run's cleanup, whatever stopped
    it, never another run's stage. True once none is left."""
    return all([release(stage) for stage in list(_claimed)])
