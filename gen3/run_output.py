"""A training run's output folder, published whole or not at all (train.py) (CodeRabbit #321).

The run writes into <out>.partial, beside <out>, and only once every file of it is written and closed is that folder
renamed to <out>, in one step: no reader meets results.csv without models/features.json, and a run that fails removes
its folder, so the same <out> can be given again once the cause is mended. Of two runs given the same <out> at once, the
first to make <out>.partial writes, and the other stops before it writes anything.
"""
import os
import shutil


def stage_of(out: str) -> str:
    """The folder a run given `out` writes into: <out>.partial, in the same parent folder, so the rename is one step."""
    return os.path.normpath(os.path.abspath(out)) + ".partial"


def claim(out: str) -> str:
    """The run's own folder, made in one step (os.mkdir): FileExistsError when another run's is there, a run that is
    writing or one that stopped without removing it. `out` itself must be new or an empty folder (train.py checks)."""
    os.makedirs(os.path.dirname(stage_of(out)), exist_ok=True)
    stage = stage_of(out)
    os.mkdir(stage)
    return stage


def publish(stage: str, out: str) -> None:
    """The run as `out`, every file of it written and closed: one rename, which takes the place of an empty `out`
    (rename(2)); an `out` that holds anything by then raises OSError, and the run is not published."""
    os.rename(stage, os.path.normpath(os.path.abspath(out)))


def release(stage: str) -> None:
    """A run that failed: its folder and what it holds go, so a run can be given the same `out` again."""
    shutil.rmtree(stage, ignore_errors=True)
