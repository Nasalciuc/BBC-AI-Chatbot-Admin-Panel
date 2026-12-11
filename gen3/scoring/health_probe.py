"""One probe of the scoring service's /health for check_local.sh, timed by the process that makes it.

Usage: python3 -I health_probe.py <deadline> <port>
deadline: a time.monotonic() value, the clock check_local.sh keeps its deadline on (one clock for the whole machine on
Linux and macOS). The probe takes the time its answer was read in full, in this process and on that clock, and
compares it with the deadline here: no later process's start-up stands between the answer and the check, so an answer
read before the deadline counts whatever the machine's load (CodeRabbit #321). The whole request is cut at the
deadline, or after REQUEST_MAX seconds, whichever comes first, by a timer this process sets (setitimer): a service that
answers a byte at a time cannot hold it either.

Exit 0: a 2xx answer, read in full by the deadline. 10: none yet (the connection refused or reset, an error status, no
answer within REQUEST_MAX seconds): try again. 11: an answer read in full after the deadline. 12: the deadline passed
before an answer was read. Codes of their own, so that no exit of Python itself (1 for an error, 2 for a file it cannot
open) reads as one of them (check_local.sh stops on any other).
"""
import http.client
import signal
import sys
import time

ANSWERED, AGAIN, LATE, OUT_OF_TIME = 0, 10, 11, 12   # the exit codes (above)
CONNECT_MAX = 2.0   # seconds to connect, at most (curl's --connect-timeout, before)
REQUEST_MAX = 5.0   # seconds for the whole request, at most (curl's --max-time, before)


class _OutOfTime(Exception):
    """The request's time ran out (the timer probe() sets)."""


def _out_of_time(signum, frame):
    raise _OutOfTime()


def probe(deadline: float, port: int, path: str = "/health") -> int:
    """One GET of `path` on 127.0.0.1:`port`, by `deadline` (time.monotonic()): the exit code the docstring names."""
    started = time.monotonic()
    left = deadline - started
    if left <= 0:
        return OUT_OF_TIME
    budget = min(left, REQUEST_MAX)
    done, status = None, None
    previous = signal.signal(signal.SIGALRM, _out_of_time)
    signal.setitimer(signal.ITIMER_REAL, budget)
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=min(budget, CONNECT_MAX))
        try:
            conn.connect()
            conn.sock.settimeout(max(0.001, started + budget - time.monotonic()))
            conn.request("GET", path)
            response = conn.getresponse()
            # The status first, the time last: the timer's signal can cut the probe between any two steps, and an
            # answer whose time is taken then has its status, while one cut before its time is no answer, whatever
            # its status (CodeRabbit #321).
            status = response.status
            response.read()
            done = time.monotonic()   # the answer read in full, here, on the deadline's clock
        finally:
            conn.close()
    except (_OutOfTime, OSError, http.client.HTTPException):
        pass  # noqa: silent — whether an answer was read is the exit code below: AGAIN, or OUT_OF_TIME
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
    return verdict(done, status, deadline, time.monotonic())


def verdict(done, status, deadline: float, now: float) -> int:
    """The exit code for an answer read in full at `done` with `status` (None and None for no answer), against
    `deadline`, all on the clock of time.monotonic(): an answer read after the deadline does not count, also one read
    before the timer cut the request (its signal a moment late)."""
    if done is None:
        return OUT_OF_TIME if now >= deadline else AGAIN
    if done > deadline:
        return LATE
    return ANSWERED if 200 <= status < 300 else AGAIN


if __name__ == "__main__":
    sys.exit(probe(float(sys.argv[1]), int(sys.argv[2])))
