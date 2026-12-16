"""One probe of the scoring service's /health for check_local.sh, timed by the process that makes it.

Usage: python3 -I health_probe.py <deadline> <port>
deadline: a time.monotonic() value, the clock check_local.sh keeps its deadline on (one clock for the whole machine on
Linux and macOS). The probe records the time its answer was read in full (`done`), in this process and on that clock,
and compares it with the deadline here: no later process's start-up stands between the answer and the check, whatever
the machine's load (CodeRabbit #321). The recorded time is the boundary: an answer counts once its time is recorded by
the deadline, and one whose read the timer's signal cuts off before its time is recorded counts as none, however close
to the deadline its last byte came (CodeRabbit #321). The whole request is cut at the
deadline, or after REQUEST_MAX seconds, whichever comes first, by a timer this process sets (setitimer): a service that
answers a byte at a time cannot hold it either. The timer gets the time left until that cutoff as it is set, so a pause
of this process before then is not time the request is given, and with none left no connection is opened (CodeRabbit
#321); the time left is taken again once the timer is set, for the connection, so a pause as it is set is not time the
connection gets either, and with none left none is opened (CodeRabbit #321).

Exit 0: a 2xx answer, its read in full recorded by the deadline and by the request's cutoff. 10: none yet (the
connection refused or reset, an error status, no answer within REQUEST_MAX seconds, one recorded after the request's
cutoff): try again. 11: an answer read in full after the deadline. 12: the deadline passed before an answer was read. Codes of their own, so that no exit of Python itself (1 for an error, 2 for a file it cannot
open) reads as one of them (check_local.sh stops on any other).

python3 -I health_probe.py --deadline <seconds>: the deadline that many seconds from now (deadline_in), printed; exit
1 for seconds that are no finite number above 0 (check_local.sh's HEALTH_WAIT).
"""
import http.client
import io
import math
import signal
import socket
import sys
import time

ANSWERED, AGAIN, LATE, OUT_OF_TIME = 0, 10, 11, 12   # the exit codes (above)
CONNECT_MAX = 2.0   # seconds to connect, at most (curl's --connect-timeout, before)
REQUEST_MAX = 5.0   # seconds for the whole request, at most (curl's --max-time, before)


class _OutOfTime(Exception):
    """The request's time ran out (the timer probe() sets)."""


def _out_of_time(signum, frame):
    raise _OutOfTime()


REARM_SLACK = 0.001   # seconds a timer may be armed past the time left before it is armed again


def _rearmed(armed: float, left: float) -> float:
    """The timer armed again with `left`, the time left until the request's cutoff, when it was armed with more than
    that (`armed`, its delay as last set) by over REARM_SLACK: a pause of this process after the delay was taken. The
    delay the timer has now."""
    if left < armed - REARM_SLACK:
        signal.setitimer(signal.ITIMER_REAL, left)
        return left
    return armed


def _left_after(end: float) -> float:
    """The time left until the request's cutoff `end`, taken once the timer is armed again (_rearmed): a pause as it
    was armed is no time the connection or the GET gets, and with none left neither is made (_OutOfTime). The time
    taken before it gave the socket a timeout past the cutoff, and the GET was sent after it; the verdict refused the
    answer, but the request was made (CodeRabbit #321, round 48)."""
    left = end - time.monotonic()
    if left <= 0:
        raise _OutOfTime()
    return left


class _ByEnd:
    """The connection's socket with every read and send given only the time left until the request's cutoff `end`,
    _OutOfTime once none is left: the timer, armed with a delay, fires late by a pause of this process as it was armed
    again, and the socket's timeout bounds each read alone, so an answer a byte at a time, read after such a pause,
    held the probe past the cutoff until the timer fired (CodeRabbit #321, round 52). The rest is the socket's."""

    def __init__(self, sock, end):
        self._sock, self._end = sock, end

    def _left(self):
        self._sock.settimeout(_left_after(self._end))

    def sendall(self, data, *args):
        self._left()
        return self._sock.sendall(data, *args)

    def recv_into(self, buffer, *args):
        self._left()
        return self._sock.recv_into(buffer, *args)

    def recv(self, size, *args):
        self._left()
        return self._sock.recv(size, *args)

    def makefile(self, mode="rb", *args, **kwargs):
        """The answer's reader, http.client's, read through this wrapper. It holds the socket open, counted as
        socket.makefile() counts its readers: uncounted, the connection's close() once the headers said "close"
        closed the socket under the reader, and the body's read failed (EBADF)."""
        self._sock._io_refs += 1   # given back by the reader's close() (SocketIO.close, _decref_socketios)
        return io.BufferedReader(socket.SocketIO(self, "rb"))

    def __getattr__(self, name):
        return getattr(self._sock, name)


def probe(deadline: float, port: int, path: str = "/health") -> int:
    """One GET of `path` on 127.0.0.1:`port`, by `deadline` (time.monotonic()): the exit code the docstring names."""
    started = time.monotonic()
    if deadline - started <= 0:
        return OUT_OF_TIME
    end = min(deadline, started + REQUEST_MAX)   # the request's cutoff, on the deadline's clock
    done, status = None, None
    previous = signal.signal(signal.SIGALRM, _out_of_time)
    # The timer is set and stopped inside the scope that catches its signal: the signal can come right after the timer
    # is set, before the request starts, or as the timer is stopped, after an answer or a reset; its exception is then
    # caught like any other, and `done` and `status` keep an answer read by then. The timer fires once, so after the
    # inner stop it is stopped or has fired, and the outer stop and the handler put back meet no signal (CodeRabbit
    # #321).
    try:
        try:
            # The time left until the cutoff, taken right before the timer is set (setitimer takes a delay, not a
            # time): a pause of this process since `started` is not time the request gets, and with none left no
            # connection is opened; the verdict below still checks an answer that completes as the timer runs out
            # (CodeRabbit #321).
            budget = end - time.monotonic()
            if budget <= 0:
                raise _OutOfTime()
            signal.setitimer(signal.ITIMER_REAL, budget)
            armed = budget
            # ... and again once it is set (setitimer counts its delay from the moment it runs): a pause as the timer
            # was set is no time the connection gets, and with none left no connection is opened; a timer set before
            # such a pause runs that long past the cutoff at most, and the verdict takes an answer by its time against
            # the cutoff, not by the timer (CodeRabbit #321)
            left = end - time.monotonic()
            if left <= 0:
                raise _OutOfTime()
            # ... and the timer armed again with it when a pause as it was set left less than it was armed with: armed
            # with the time left before that pause, it fired that long past the cutoff, and an answer read a byte at a
            # time, never idle as long as the socket's timeout, held the probe past it (CodeRabbit #321, round 47)
            armed = _rearmed(armed, left)
            left = _left_after(end)   # ... and the time left taken once more, after that (below)
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=min(left, CONNECT_MAX))
            try:
                conn.connect()
                # ... and again once connected: a pause as connect() returned is no time the request gets, and with
                # none left the GET is not sent; a timeout of a millisecond sent it, the cutoff past, and the run
                # waited for an answer the verdict then refused (CodeRabbit #321, round 43)
                left = end - time.monotonic()
                if left <= 0:
                    raise _OutOfTime()
                armed = _rearmed(armed, left)   # the timer too, as above
                left = _left_after(end)
                conn.sock.settimeout(left)
                conn.sock = _ByEnd(conn.sock, end)   # ... and each read and send by the cutoff itself (_ByEnd)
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
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
    except (_OutOfTime, OSError, http.client.HTTPException):
        pass  # noqa: silent — whether an answer was read is the exit code below: AGAIN, OUT_OF_TIME or ANSWERED
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
    return verdict(done, status, deadline, time.monotonic(), end)


def deadline_in(wait: str) -> float:
    """The deadline `wait` seconds from now, on the probe's clock (time.monotonic()): `wait` a finite number of seconds
    above 0 as Python reads one ("60", "0.5"). Anything else raises ValueError: float() takes "inf" and "nan", which give
    a deadline the wait for /health never reaches (CodeRabbit #321)."""
    seconds = float(wait)
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError(f"no finite number of seconds above 0: {wait!r}")
    return time.monotonic() + seconds


def verdict(done, status, deadline: float, now: float, end: float = math.inf) -> int:
    """The exit code for an answer read in full at `done` with `status` (None and None for no answer), against
    `deadline` and the request's cutoff `end` (the earlier of the deadline and REQUEST_MAX seconds), all on the clock of
    time.monotonic(): an answer read after the deadline does not count, also one read before the timer cut the
    request (its signal a moment late); one read after the cutoff but before the deadline is tried again, as one the
    timer cut in time is (CodeRabbit #321)."""
    if done is None:
        return OUT_OF_TIME if now >= deadline else AGAIN
    if done > deadline:
        return LATE
    if done > end:
        return AGAIN
    return ANSWERED if 200 <= status < 300 else AGAIN


if __name__ == "__main__":
    if sys.argv[1] == "--deadline":
        try:
            print(repr(deadline_in(sys.argv[2])))
        except ValueError:
            sys.exit(f"HEALTH_WAIT must be a finite number of seconds above 0, not {sys.argv[2]!r}")
        sys.exit(0)
    sys.exit(probe(float(sys.argv[1]), int(sys.argv[2])))
