"""health_probe.py, the readiness probe of check_local.sh, on both sides of its deadline, against a stand-in /health
served here on a port the system picks. Usage: python -I gen3/scoring/test_health_probe.py

Each case runs the probe as check_local.sh does, in a process of its own, with a deadline 1.5 s ahead on the clock the
probe keeps it on (time.monotonic, one clock for the machine). The stand-in sends its whole answer at a set time on the
same clock, so where an answer falls against the deadline is known here: an answer sent at once counts, its 1.5 s taken
from the probe's own start, however late the machine starts it (CodeRabbit #321), one sent 0.1 s after the deadline
does not, whenever the probe reads it, and
the probe gives up by the deadline when no answer comes, also from a service that sends one byte at a time. Where an
answer read right at the deadline falls is the verdict's, tested on given times below, as no process can be timed to
it (CodeRabbit #321). An answer read just before the deadline, and a pause of the probe before it arms its timer or as
it arms it, are cases on a clock and a timer of the test's own, run here, as no machine's scheduler can be timed to
them either (CodeRabbit #321)."""
import contextlib
import errno
import fcntl
import http.client
import http.server
import inspect
import json
import math
import os
import re
import select
import shlex
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
PROBE = os.path.join(HERE, "health_probe.py")
sys.path.insert(0, HERE)
import health_probe  # noqa: E402
from health_probe import AGAIN, ANSWERED, LATE, OUT_OF_TIME  # noqa: E402   the exit codes
AHEAD = 1.5    # seconds from a case's start to its deadline
# Seconds past the deadline by which a probe run as a process must have ended: wide, as the machine's scheduler can
# pause that process after its verdict too, before its end is taken; the stand-in that never answers, or answers a byte
# at a time, goes on past it, so a probe without its timer still ends after it, and fails. The exact times are tested
# on the test's own clock (below) (CodeRabbit #321).
WATCHDOG = 3.0
PLAN = {}      # what the stand-in does for the case running: mode, at (time.monotonic()), status


# The parent's look, once a case's probe has ended, at what the stand-in reached (run): answered once every connection
# the stand-in took before it has read its request, or ended without one (Server.settled)
SETTLED = "/settled"
# The route check_local.sh waits for, the one path the stand-ins answer as the service: any other is refused (404) and
# recorded here, so a probe that asked another route, /ready say, fails every case that needs an answer, and is named
# (paths_ok). Before, the stand-ins answered any path, and the cases passed without the route check_local.sh needs
# (CodeRabbit #321). /settled is the parent's own look, no route of the service.
HEALTH = "/health"
STRAY = []


def refuse_stray(handler):
    """A request of `handler` for another path than /health: answered 404, and recorded (STRAY)."""
    STRAY.append((type(handler).__name__, handler.path))
    handler.send_response(404)
    handler.send_header("Content-Length", "0")
    handler.end_headers()


def asked(port, path):
    """The status a stand-in on `port` answers GET `path` with, asked here directly (a control of paths_ok)."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request("GET", path)
        return conn.getresponse().status
    finally:
        conn.close()


class StandIn(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):   # quiet: the cases print what they find
        return

    def handle(self):
        try:
            super().handle()
        finally:   # a connection that sent no request, or whose request was answered: settled either way
            self.server.settle(self.request)

    def do_GET(self):
        if self.path == SETTLED:
            self.send_response(204 if self.server.settled(self.request) else 500)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path != HEALTH:
            refuse_stray(self)
            return
        if self.headers.get("X-Slow-Read"):   # a stand-in slow to take in the request, for the case that needs one
            time.sleep(0.5)
        mode, at, status = PLAN["mode"], PLAN.get("at"), PLAN.get("status", 200)
        if mode in ("hold", "late"):   # the probe's request came: the case runs the probe's timer on it, or a wait
            PLAN["reached"] = mode
        if mode != "trickle":   # a trickle's mark comes with its first byte, and it settles then (below)
            self.server.settle(self.request)   # its request read, and what it reached marked
        if mode == "hold":   # takes the request and never answers, until a second past the watchdog
            time.sleep(AHEAD + WATCHDOG + 1)
            return
        if mode == "late":   # the whole answer a wait and 0.1 s after the request came: past the deadline of a probe
            time.sleep(AHEAD + 0.1)   # whose wait began with its process, which sent the request after it began
            mode = "answer"
        if mode == "close":   # closes the connection with no answer
            self.close_connection = True
            return
        if mode == "trickle":   # an answer of 30 bytes, one every 0.2 s: whole after 6 s, past the watchdog
            self.send_response(200)
            self.send_header("Content-Length", "30")
            self.end_headers()
            for i in range(30):
                self.wfile.write(b"x")
                self.wfile.flush()
                if i == 0:
                    # its first byte sent: the probe is reading a slow answer, marked before the connection settles,
                    # so the look at what the probe reached (settled) waits for the mark: settled before it, the look
                    # could read none, the probe right (CodeRabbit #321). PLAN's "mark_after": seconds between the two,
                    # for the case that needs the look to wait; a first write that fails settles in handle(), unmarked
                    time.sleep(PLAN.get("mark_after", 0))
                    PLAN["reached"] = "trickle"
                    self.server.settle(self.request)
                time.sleep(0.2)
            return
        if at is not None:   # "at": the whole answer at that time; with none, at once
            time.sleep(max(0.0, at - time.monotonic()))
        body = b'{"ok": true}'
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


# The probe run as check_local.sh runs it, its end taken in its own process, on the deadline's clock, as its run ends:
# the time this process takes to learn of that end, which the machine's scheduler can stretch, is no time the probe
# took. The timeout stays, to stop a probe that hangs (CodeRabbit #321). A deadline given as a wait ("+1.5") is taken
# from the process's own start, once it runs: a case whose answer is sent at once then has its whole wait however
# late the machine starts the process (CodeRabbit #321). The process first sleeps the seconds it is given, a start the
# machine delays, for the cases that test one; the deadline it used is written with its end.
CHILD = ("import runpy, sys, time\n"
         "end = sys.argv.pop(1)\n"
         "time.sleep(float(sys.argv.pop(1)))\n"
         "sys.argv = sys.argv[1:]\n"
         "if sys.argv[1].startswith('+'):\n"
         "    sys.argv[1] = repr(time.monotonic() + float(sys.argv[1]))\n"
         "used = float(sys.argv[1])\n"
         "try:\n"
         "    runpy.run_path(sys.argv[0], run_name='__main__')\n"
         "finally:\n"
         "    with open(end, 'w', encoding='utf-8') as fh:\n"
         "        fh.write(f'{used!r} {time.monotonic()!r}')\n")


def settled(port):
    """Whether the stand-in on `port` has read the request of every connection it took before this look, or seen it end
    with none (StandIn, Server.settled): a look made once the probe has ended, so a request it sent before it ended
    is marked by then, however late the stand-in took it. Its own connection, made here, not through a proxy."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        conn.request("GET", SETTLED)
        return conn.getresponse().status == 204
    except OSError:
        return False
    finally:
        conn.close()


def run(port, plan, deadline_in=AHEAD, at_start=False, late=0.0, probe=None, settle=True):
    """(exit code, seconds the probe took past its deadline, by its own end, what the stand-in reached of its plan) for
    one case: `plan` for the stand-in, its "at" given in seconds after the deadline, or none for an answer at once. With
    at_start, the deadline is `deadline_in` after the probe's process starts, taken there, not here before it is
    launched: a process the machine starts late keeps its whole wait (CodeRabbit #321). `late`: seconds that process
    sleeps first, a delayed start. What the stand-in reached: "hold" once it holds the probe's request, "trickle" once
    it sent the first byte of its slow answer, None before either: a probe that gave up before it connected passes the
    cases of a service that never answers or answers slowly without the timer that ends them (CodeRabbit #321). It is
    read once the stand-in has read every request it took before the probe ended (settled): read as soon as the probe
    ended, a request the probe sent and gave up on at once, which the stand-in had not read yet, was no request, and a
    probe that reached the service passed for one that never did (CodeRabbit #321); "unsettled" when the look fails.
    `probe`: the code of a stand-in for the probe, run in its place; `settle`: False for a port no stand-in serves."""
    deadline = time.monotonic() + deadline_in
    PLAN.clear()
    PLAN.update(plan)
    if "at" in plan:
        PLAN["at"] = deadline + plan["at"]
    with tempfile.TemporaryDirectory() as d:
        end = os.path.join(d, "end")
        given = f"+{deadline_in!r}" if at_start else repr(deadline)
        script = PROBE
        if probe is not None:
            script = os.path.join(d, "probe.py")
            with open(script, "w", encoding="utf-8") as fh:
                fh.write(probe)
        rc = subprocess.run([sys.executable, "-I", "-c", CHILD, end, repr(late), script, given, str(port)],
                            timeout=30).returncode
        if os.path.exists(end):
            used, ended = (float(x) for x in open(end, encoding="utf-8").read().split())
        else:
            used, ended = deadline, math.inf
    reached = PLAN.get("reached") if not settle or settled(port) else "unsettled"
    return rc, ended - used, reached


class Server(http.server.ThreadingHTTPServer):
    """The stand-in's server: each connection it takes is marked settled once its request is read, or once it ended
    with none (StandIn), so the look at what a probe reached waits for every connection taken before it (settled)."""

    def __init__(self, *args):
        super().__init__(*args)
        self.lock = threading.Lock()
        self.order, self.marks = [], {}   # each connection's mark, in the order taken; the mark of each socket

    def process_request(self, request, client_address):   # in the server's own thread, as each connection is taken
        mark = threading.Event()
        with self.lock:
            self.order.append(mark)
            self.marks[request] = mark
        super().process_request(request, client_address)

    def settle(self, request):
        with self.lock:
            mark = self.marks.pop(request, None)
        if mark is not None:
            mark.set()

    def settled(self, request):
        """Whether every connection taken before the one of `request` has settled, waited for up to 10 s."""
        with self.lock:
            mark = self.marks.get(request)
            before = self.order[:self.order.index(mark)] if mark is not None else list(self.order)
        return all(m.wait(10) for m in before)

    def handle_error(self, request, client_address):   # an answer to a probe that gave up meets a closed socket
        return


server = Server(("127.0.0.1", 0), StandIn)
server.daemon_threads = True
threading.Thread(target=server.serve_forever, daemon=True).start()
port = server.server_address[1]
# A stand-in for a probe that sends its request and gives up at once, ending OUT_OF_TIME: what such a probe reached is
# read once the stand-in has taken that request in, however slow it is to (run, settled; X-Slow-Read, StandIn)
# (CodeRabbit #321)
GIVES_UP = ("import socket, sys\n"
            "s = socket.create_connection(('127.0.0.1', int(sys.argv[2])))\n"
            "s.sendall(b'GET /health HTTP/1.1\\r\\nHost: 127.0.0.1\\r\\nX-Slow-Read: 1\\r\\n\\r\\n')\n"
            "s.close()\n"
            f"sys.exit({OUT_OF_TIME})\n")
# The probe with each arming of its timer late by 0.25 s, a pause of its process as setitimer() runs: the timer fires
# that long past the cutoff (CodeRabbit #321, round 52)
PAUSED_ARMS = ("import runpy, signal, sys, time\n"
               "real = signal.setitimer\n"
               "def setitimer(which, seconds, *rest):\n"
               "    if seconds > 0:\n"
               "        time.sleep(0.25)\n"
               "    return real(which, seconds, *rest)\n"
               "signal.setitimer = setitimer\n"
               f"runpy.run_path({PROBE!r}, run_name='__main__')\n")
# Each case: what the stand-in does, then what the probe must give: its exit code and when it ended
cases = {
    # ... an answer a byte at a time, read after the timer was armed late, is given up at the cutoff itself, each read
    # given only the time left: the socket's timeout bounds each read alone, and the probe read on until the timer
    # fired, 0.25 s past it (CodeRabbit #321, round 52)
    "a service that answers a byte at a time is given up at the deadline, the timer armed late": (
        run(port, {"mode": "trickle"}, at_start=True, probe=PAUSED_ARMS),
        lambda rc, late, reached: rc == OUT_OF_TIME and 0 <= late < 0.2 and reached == "trickle"),
    "an answer sent at once counts": (
        run(port, {"mode": "answer"}, at_start=True), lambda rc, late, reached: rc == ANSWERED),
    # ... nor one 0.1 s or more after the deadline: the wait is taken at the probe's start and the answer timed from the
    # request's arrival, so the probe's own start, however late, leaves the answer after its deadline, and the case
    # passes only once the request reached the stand-in; before, a probe the machine started past a deadline taken here
    # gave up before it connected, and passed (CodeRabbit #321)
    "an answer 0.1 s after the deadline does not": (
        run(port, {"mode": "late"}, at_start=True),
        lambda rc, late, reached: rc in (LATE, OUT_OF_TIME) and 0 <= late < WATCHDOG and reached == "late"),
    "an error status sent at once is no answer, tried again": (
        run(port, {"mode": "answer", "status": 503}, at_start=True), lambda rc, late, reached: rc == AGAIN),
    # ... also from a probe the machine starts 1.6 s late, past a 1.5 s wait on this process's clock: its wait starts
    # with it. The same late start against a deadline taken here, as the cases on both sides of the deadline take it,
    # leaves it no time: the delay is real, and the wait taken at the start is what keeps the cases above from it
    # (CodeRabbit #321)
    "an answer sent at once counts from a probe started late, its wait from its start": (
        run(port, {"mode": "answer"}, at_start=True, late=AHEAD + 0.1), lambda rc, late, reached: rc == ANSWERED),
    "a probe started late, past a deadline taken before it started, has no time left": (
        run(port, {"mode": "answer"}, late=AHEAD + 0.1),
        lambda rc, late, reached: rc == OUT_OF_TIME and late < WATCHDOG),
    # The timer's cases take their wait at the probe's start too, and pass only once the stand-in held the probe's
    # request or sent it the first byte of its slow answer: a probe the machine started past a deadline taken here gave
    # up before it connected, and the cases passed without the timer that ends them (CodeRabbit #321). Each is run
    # from a probe started late as well, past a deadline that would have been taken here
    "a service that never answers is given up by the deadline": (
        run(port, {"mode": "hold"}, at_start=True),
        lambda rc, late, reached: rc == OUT_OF_TIME and 0 <= late < WATCHDOG and reached == "hold"),
    "a service that answers a byte at a time is given up by the deadline": (
        run(port, {"mode": "trickle"}, at_start=True),
        lambda rc, late, reached: rc == OUT_OF_TIME and 0 <= late < WATCHDOG and reached == "trickle"),
    "a service that never answers is given up by the deadline, from a probe started late": (
        run(port, {"mode": "hold"}, at_start=True, late=AHEAD + 0.1),
        lambda rc, late, reached: rc == OUT_OF_TIME and 0 <= late < WATCHDOG and reached == "hold"),
    "a service that answers a byte at a time is given up by the deadline, from a probe started late": (
        run(port, {"mode": "trickle"}, at_start=True, late=AHEAD + 0.1),
        lambda rc, late, reached: rc == OUT_OF_TIME and 0 <= late < WATCHDOG and reached == "trickle"),
    # ... and with the first byte's mark made after the probe ended: the look at what it reached waits for the mark, as
    # the connection settles only once it is made; settled before it, the look read none, the probe right
    # (CodeRabbit #321)
    "a slow answer whose first byte is marked after the probe ended is still seen": (
        run(port, {"mode": "trickle", "mark_after": AHEAD + 0.5}, at_start=True),
        lambda rc, late, reached: rc == OUT_OF_TIME and 0 <= late < WATCHDOG and reached == "trickle"),
    # ... the control: a probe started late against a deadline taken here never reaches a service that holds the
    # request, as such a case would not have, and gives up as well
    "a probe started past a deadline taken before it started never reaches the service": (
        run(port, {"mode": "hold"}, late=AHEAD + 0.1),
        lambda rc, late, reached: rc == OUT_OF_TIME and late < WATCHDOG and reached is None),
    # ... and the control's own check: a probe that sent its request and gave up at once, before the stand-in, slow to
    # take it in, marked it, did reach the service; read as soon as the probe ended, the stand-in had not marked it
    # yet, and such a probe passed the control above (CodeRabbit #321)
    "a request sent and given up on at once reached the service, however late the stand-in took it in": (
        run(port, {"mode": "hold"}, probe=GIVES_UP),
        lambda rc, late, reached: rc == OUT_OF_TIME and reached == "hold"),
    "a deadline already passed gives up at once": (
        run(port, {"mode": "answer", "at": 0}, deadline_in=-0.1),
        lambda rc, late, reached: rc == OUT_OF_TIME and late < WATCHDOG),
}


# A probe run here on a clock and a timer of the test's own, health_probe's time, signal and http stood in for: the
# clock moves only where a case moves it, so where each reading falls against the deadline is set here, whatever the
# machine's load, and no timer is armed. The cases with a real service and a real timer are the ones above
# (CodeRabbit #321).
class Clock:
    """time.monotonic(): `now`, standing still; `then`, where it moves right after the next reading."""

    def __init__(self, now, then=None):
        self.now, self.then = now, then

    def monotonic(self):
        t = self.now
        if self.then is not None:
            self.now, self.then = self.then, None
        return t


# Every request a controlled connection was asked to send, (method, path): each must be GET /health (paths_ok)
# (CodeRabbit #321)
CONTROLLED_ASKED = []
# The last controlled run's arms of the timer and connections opened, in their order: ("arm", delay) and ("open",
# connect timeout) (CodeRabbit #321, round 47)
CONTROLLED_STEPS = []


def controlled(start, deadline, jump=None, read_at=None, after_read=None, arm_to=None, path=None, close_at=None,
               cut_at=None, connect_to=None, rearm_to=None):
    """(exit code, the delays the timer was armed with, the connect timeouts of the connections opened, the socket
    timeouts set) of one probe run on a Clock at `start`: `jump`, where the clock moves right after the probe's first
    reading (a pause before the timer is armed); `read_at`, where it is when the answer's body is read whole;
    `after_read`, where it moves right after the reading that follows, the answer's time, as a verdict given late sees;
    `arm_to`, where it moves as the timer is armed (a pause as it is set, after the time left was taken for it); `path`,
    the route the probe is given, its own (/health) when None; `close_at`, where it is at least once the connection is
    closed (a pause as it closes), so an answer's time taken after the close, not right after the read, falls there;
    `cut_at`, where the timer's signal cuts the answer, stood in for by that step raising as the signal does: "status",
    as its status is read, or "body", right after its body is read; `connect_to`, where it moves as the connection is
    made (a pause as connect() returns); `rearm_to`, where it moves as the timer is armed again, its second arming or
    a later one (a pause as it is armed again). Each request is recorded (CONTROLLED_ASKED)."""
    clock = Clock(start, jump)
    armed, opened, timeouts = [], [], []
    CONTROLLED_STEPS.clear()

    class Response:
        @property
        def status(self):
            if cut_at == "status":
                raise health_probe._OutOfTime()
            return 200

        def read(self, *args):
            if read_at is not None:
                clock.now = read_at
            clock.then = after_read
            if cut_at == "body":
                raise health_probe._OutOfTime()
            return b'{"ok": true}'

    class Socket:
        def settimeout(self, seconds):
            timeouts.append(seconds)

    class Connection:
        def __init__(self, host, port, timeout):
            opened.append(timeout)
            CONTROLLED_STEPS.append(("open", round(timeout, 6)))
            self.sock = None

        def connect(self):
            self.sock = Socket()
            if connect_to is not None:
                clock.now = connect_to

        def request(self, method, path):
            CONTROLLED_ASKED.append((method, path))

        def getresponse(self):
            return Response()

        def close(self):
            if close_at is not None:
                clock.now = max(clock.now, close_at)

    def setitimer(which, seconds, *rest):
        if seconds > 0:
            armed.append(seconds)
            CONTROLLED_STEPS.append(("arm", round(seconds, 6)))
            if arm_to is not None:
                clock.now = arm_to
            if rearm_to is not None and len(armed) > 1:
                clock.now = rearm_to
        return (0.0, 0.0)

    fakes = {"time": types.SimpleNamespace(monotonic=clock.monotonic),
             "signal": types.SimpleNamespace(SIGALRM=signal.SIGALRM, ITIMER_REAL=signal.ITIMER_REAL,
                                             setitimer=setitimer, signal=lambda signum, handler: signal.SIG_DFL),
             "http": types.SimpleNamespace(client=types.SimpleNamespace(HTTPConnection=Connection,
                                                                        HTTPException=http.client.HTTPException))}
    saved = {name: getattr(health_probe, name) for name in fakes}
    for name, fake in fakes.items():
        setattr(health_probe, name, fake)
    try:
        rc = health_probe.probe(deadline, 1) if path is None else health_probe.probe(deadline, 1, path)
    finally:
        for name, real in saved.items():
            setattr(health_probe, name, real)
    return rc, armed, opened, timeouts


def about(xs, x):
    return len(xs) == 1 and abs(xs[0] - x) < 1e-6


# The timer's signal cutting a probe between the steps of an answer, stood in for by the step raising as the signal
# does (health_probe._OutOfTime): at the read of the status (which the probe takes first), and right after the body is
# read, before the answer's time is taken. Neither answer counts, and the probe gives its verdict, never a TypeError of
# an answer timed without its status (CodeRabbit #321). On the clock and timer of the test's own, the deadline ten
# seconds on: on the machine's, a test paused past AHEAD got OUT_OF_TIME before either cut came (CodeRabbit #321).
# Control: the same answer uncut counts
def cut(where):
    """(exit code, error) of one probe on a Clock, its answer cut `where` (controlled, cut_at)."""
    try:
        return controlled(1000.0, 1010.0, cut_at=where)[0], None
    except Exception as e:   # noqa: silent — the error is the result, printed below
        return None, repr(e)


cuts = {"at its status": cut("status"), "after its body, before its time": cut("body")}
cut_ok = all(rc == AGAIN and error is None for rc, error in cuts.values()) and cut(None) == (ANSWERED, None)
print(f"an answer the timer cuts {', or '.join(f'{k}: {v}' for k, v in cuts.items())}: {cut_ok}")


# An answer read whole 0.01 s before the deadline counts, also when the verdict is given a second after the deadline:
# the probe takes the answer's time as the body is read, not later (a time taken later would read 2 s past), also not
# once the connection is closed, here half a second past the deadline as it closes (CodeRabbit #321)
near_rc, near_armed, _, _ = controlled(1000.0, 1001.0, read_at=1000.99, after_read=1002.0, close_at=1001.5)
near_ok = near_rc == ANSWERED and about(near_armed, 1.0)
print(f"an answer read whole 0.01 s before the deadline, its verdict given a second after it, on a clock of the "
      f"test's own: exit {near_rc}: {near_ok}")
# A pause before the timer is armed is not time the request gets: 0.4 s of a 0.5 s wait gone, the timer, the connect
# timeout and the socket's are 0.1 s; past the deadline, no connection is opened and the probe gives up; past
# REQUEST_MAX with the deadline far, none either, tried again (CodeRabbit #321)
paused = controlled(1000.0, 1000.5, jump=1000.4)
past = controlled(1000.0, 1000.5, jump=1000.6)
past_max = controlled(1000.0, 1100.0, jump=1000.0 + health_probe.REQUEST_MAX + 0.1)
armed_ok = (paused[0] == ANSWERED and about(paused[1], 0.1) and about(paused[2], 0.1) and about(paused[3], 0.1)
            and past == (OUT_OF_TIME, [], [], []) and past_max == (AGAIN, [], [], []))
print(f"the timer armed with the time left as it is set, a pause before it taken off, no connection with none left "
      f"(exit {paused[0]}, {past[0]}, {past_max[0]}): {armed_ok}")
# ... and a pause as the timer is set, after the time left was taken for it, is no time the connection gets either:
# 0.4 s of a 0.5 s wait gone as the timer is armed (with the 0.5 s), the connect timeout and the socket's are 0.1 s;
# past the deadline, no connection is opened and the probe gives up; past REQUEST_MAX with the deadline far, none
# either, tried again (CodeRabbit #321)
set_paused = controlled(1000.0, 1000.5, arm_to=1000.4)
set_paused_steps = list(CONTROLLED_STEPS)
set_past = controlled(1000.0, 1000.5, arm_to=1000.6)
set_past_max = controlled(1000.0, 1100.0, arm_to=1000.0 + health_probe.REQUEST_MAX + 0.1)
# ... the timer armed again with the time left, 0.1 s, once the pause is seen, before the connection is opened: armed
# with the 0.5 s alone, it fired 0.4 s past the cutoff, and an answer read a byte at a time held the probe that long
# (CodeRabbit #321, round 47)
twice = lambda armed, first, then: (len(armed) == 2 and abs(armed[0] - first) < 1e-6  # noqa: E731
                                    and abs(armed[1] - then) < 1e-6)
set_ok = (set_paused[0] == ANSWERED and twice(set_paused[1], 0.5, 0.1) and about(set_paused[2], 0.1)
          and set_paused_steps == [("arm", 0.5), ("arm", 0.1), ("open", 0.1)]
          and about(set_paused[3], 0.1) and set_past[0] == OUT_OF_TIME and about(set_past[1], 0.5)
          and set_past[2:] == ([], []) and set_past_max[0] == AGAIN
          and about(set_past_max[1], health_probe.REQUEST_MAX) and set_past_max[2:] == ([], []))
print(f"the time left taken again once the timer is set, a pause as it is set taken off the connection, none opened "
      f"with none left (exit {set_paused[0]}, {set_past[0]}, {set_past_max[0]}): {set_ok}")
# ... and a pause as the connection is made: 0.4 s of a 0.5 s wait gone, the socket's timeout is 0.1 s and the answer
# counts; past the deadline, no GET is sent and the probe gives up; past REQUEST_MAX with the deadline far, none
# either, tried again. On c3217d6 a timeout of a millisecond sent it (CodeRabbit #321, round 43)
asked_before = len(CONTROLLED_ASKED)
connect_paused = controlled(1000.0, 1000.5, connect_to=1000.4)
asked_paused = len(CONTROLLED_ASKED)
connect_past = controlled(1000.0, 1000.5, connect_to=1000.6)
connect_past_max = controlled(1000.0, 1100.0, connect_to=1000.0 + health_probe.REQUEST_MAX + 0.1)
set_ok = (set_ok and connect_paused[0] == ANSWERED and about(connect_paused[2], 0.5) and about(connect_paused[3], 0.1)
          and twice(connect_paused[1], 0.5, 0.1)
          and asked_paused == asked_before + 1 and len(CONTROLLED_ASKED) == asked_paused
          and connect_past[0] == OUT_OF_TIME and about(connect_past[2], 0.5) and connect_past[3] == []
          and connect_past_max[0] == AGAIN and connect_past_max[3] == [])
print(f"the time left taken again once connected, no GET sent with none left (exit {connect_paused[0]}, "
      f"{connect_past[0]}, {connect_past_max[0]}): {set_ok}")
# ... and a pause as the timer is armed again, after either look: the time left taken once more, the connection not
# opened, or the GET not sent, with none left; the time taken before it gave the socket 0.1 s at 1000.6, and the GET
# went out past the cutoff (CodeRabbit #321, round 48). Control: a pause that leaves 0.05 s sends it, with that timeout
asked_before = len(CONTROLLED_ASKED)
rearm_open = controlled(1000.0, 1000.5, arm_to=1000.4, rearm_to=1000.6)
rearm_get = controlled(1000.0, 1000.5, connect_to=1000.4, rearm_to=1000.6)
asked_after = len(CONTROLLED_ASKED)
rearm_in_time = controlled(1000.0, 1000.5, connect_to=1000.4, rearm_to=1000.45)
rearm_ok = (rearm_open[0] == OUT_OF_TIME and rearm_open[2] == [] and rearm_get[0] == OUT_OF_TIME
            and about(rearm_get[2], 0.5) and rearm_get[3] == [] and asked_after == asked_before
            and rearm_in_time[0] == ANSWERED and about(rearm_in_time[3], 0.05)
            and len(CONTROLLED_ASKED) == asked_after + 1)
set_ok = set_ok and rearm_ok
print(f"the time left taken once more after the timer is armed again, nothing opened or sent with none left (exit "
      f"{rearm_open[0]}, {rearm_get[0]}, {rearm_in_time[0]}): {rearm_ok}")
# An answer read whole after the request's cutoff (REQUEST_MAX), the deadline far, its timer's signal not come (the
# test's timer never fires): tried again, as one the timer cut in time is; read by the cutoff, it counts (CodeRabbit
# #321)
past_cut = controlled(1000.0, 1100.0, read_at=1000.0 + health_probe.REQUEST_MAX + 0.5)
at_cut = controlled(1000.0, 1100.0, read_at=1000.0 + health_probe.REQUEST_MAX)
cutoff_ok = past_cut[0] == AGAIN and at_cut[0] == ANSWERED
print(f"an answer read whole after the request's cutoff, before the deadline, its timer's signal late: exit "
      f"{past_cut[0]}; by the cutoff: exit {at_cut[0]}: {cutoff_ok}")


# The timer's signal in the probe's own handling of the timer, stood in for by setitimer raising as the signal does,
# once, in a probe run here: right after the timer is set, before the request starts; and as it is stopped, after an
# answer read in time or after the connection closed with none. The probe gives its verdict, AGAIN, ANSWERED for the
# answer read, AGAIN for the closed connection, and puts the previous handler back; never the signal's exception, which
# check_local.sh would take for a failed probe (CodeRabbit #321).
def timer_cut(when, mode):
    """(exit code, error, the previous handler put back, whether the signal came) of one probe run here, the timer's
    signal coming `when`: "set" or "stopped". A probe that skipped the timer where the signal comes would give the same
    verdict without it: each case requires that it came (CodeRabbit #321). The probe runs on a clock of the test's own,
    standing still (Clock), its deadline AHEAD after it: the answer's time is never past it, so a machine that pauses
    the probe between the answer and its time gives the verdict the case asks for, not LATE; on the machine's clock,
    with a 1.5 s deadline, it could (CodeRabbit #321)."""
    real = signal.setitimer
    fired = []

    def setitimer(which, seconds, *rest):
        if not fired and (seconds > 0) == (when == "set"):
            fired.append(seconds)
            raise health_probe._OutOfTime()
        return (0.0, 0.0)

    def callers(signum, frame):   # the handler the probe finds, its own for no probe before it: it must be put back
        pass

    PLAN.clear()
    PLAN.update({"mode": mode, "at": time.monotonic()})
    before = signal.signal(signal.SIGALRM, callers)
    signal.setitimer = setitimer
    saved_time = health_probe.time
    health_probe.time = types.SimpleNamespace(monotonic=Clock(1000.0).monotonic)
    try:
        rc, error = health_probe.probe(1000.0 + AHEAD, port), None
    except Exception as e:   # noqa: silent — the error is the result, printed below
        rc, error = None, repr(e)
    finally:
        signal.setitimer = real
        health_probe.time = saved_time
    back = signal.getsignal(signal.SIGALRM) is callers
    signal.signal(signal.SIGALRM, before)
    return rc, error, back, bool(fired)


timer_cuts = {"as it is set": (timer_cut("set", "answer"), AGAIN),
              "as it is stopped after an answer": (timer_cut("stopped", "answer"), ANSWERED),
              "as it is stopped after a closed connection": (timer_cut("stopped", "close"), AGAIN)}
timer_ok = all(got == (want, None, True, True) for got, want in timer_cuts.values())
print(f"the timer's signal in the probe's handling of it {', '.join(f'{k}: {v[0]}' for k, v in timer_cuts.items())}: "
      f"{timer_ok}")
# HEALTH_WAIT, the wait for /health: a finite number of seconds above 0, fractions too (deadline_in). check_local.sh
# refuses any other before it starts anything: no service, no log (CodeRabbit #321).
with tempfile.TemporaryDirectory() as tmp:
    log = os.path.join(tmp, "scoring.log")

    def refused(wait):
        r = subprocess.run(["bash", os.path.join(HERE, "check_local.sh")], capture_output=True, text=True, timeout=30,
                           env=dict(os.environ, HEALTH_WAIT=wait, SCORING_LOG=log))
        return r.returncode == 1 and "HEALTH_WAIT must be" in r.stderr and not os.path.exists(log)

    def deadline_of(wait):
        # on a clock of the test's own, standing at 1,000 s: the deadline is the wait after it exactly, whatever the
        # machine's scheduler does between the readings (CodeRabbit #321)
        saved = health_probe.time
        health_probe.time = types.SimpleNamespace(monotonic=Clock(1000.0).monotonic)
        try:
            return health_probe.deadline_in(wait) - 1000.0
        except ValueError:
            return None
        finally:
            health_probe.time = saved

    # ... one set empty too: ${HEALTH_WAIT:-60} gave it the minute, and the service started (CodeRabbit #321).
    # Control: unset, it is the minute, and the run goes on to its check of Bun, here a stand-in's other version
    def unset_waited():
        with open(os.path.join(tmp, "bun"), "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\necho 0.0.0\n")
        os.chmod(os.path.join(tmp, "bun"), 0o755)
        env = {k: v for k, v in os.environ.items() if k != "HEALTH_WAIT"}
        env.update(PATH=tmp + os.pathsep + os.environ["PATH"], SCORING_LOG=log)
        r = subprocess.run(["bash", os.path.join(HERE, "check_local.sh")], capture_output=True, text=True, timeout=30,
                           env=env)
        return (r.returncode == 1 and "HEALTH_WAIT must be" not in r.stderr
                and "this check runs on Bun 0.0.0" in r.stderr and not os.path.exists(log))

    wait_ok = (all(refused(w) for w in ("inf", "-inf", "nan", "0", "-1", "a minute", ""))
               and all(deadline_of(w) is None for w in ("inf", "nan", "0", "-0.5", "1e400", ""))
               and deadline_of("0.5") == 0.5 and deadline_of("60") == 60.0 and unset_waited())
print(f"a wait for /health that is no finite number of seconds above 0 refused before the service starts: {wait_ok}")


# check_local.sh reads the port the service bound from the service's output in a file of the run's own: a SCORING_LOG
# another run writes to at the same time, here a thread writing that run's startup line into it every 10 ms, gives it
# no port. That line names a second stand-in /health that answers too and counts its own requests: the run asks it
# none, not even one before the right one (CodeRabbit #321). A stand-in for bun prints its own startup line half a
# second in, naming a stand-in /health that counts its requests: the run asks that one, and then runs the check against
# it, here a stand-in for check_service.py that records the address it is given and passes, so the run ends with exit 0
# (CodeRabbit #321).
class Counted(http.server.BaseHTTPRequestHandler):
    hits, answered = 0, 0   # requests taken, answers sent
    hold = None             # what an answer waits for, for the case running
    busy = 0                # connections taken whose handling is not done yet (CountedServer)
    # Notified as each connection is done. A run can end once the probe has read an answer whose count the handler has
    # not made yet: the counts are read once every connection taken is done (settled) (CodeRabbit #321). A connection
    # is counted as the server takes it, before its handler runs: counted in the handler, a request taken but not yet
    # handled was none, and settled() could return before it (CodeRabbit #321)
    done = threading.Condition()

    def log_message(self, *args):
        return

    def do_GET(self):
        own = type(self)
        if self.path != HEALTH:   # no request of the service's route: neither counted nor answered as one
            refuse_stray(self)
            return
        with own.done:
            own.hits += 1
        if own.hold is not None:
            own.hold()
        body = b'{"ok": true}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        with own.done:
            own.answered += 1

    @classmethod
    def settled(cls, timeout=10.0):
        """True once every connection taken is done and counted, waited for `timeout` seconds at most."""
        with cls.done:
            return cls.done.wait_for(lambda: cls.busy == 0, timeout)


class CountedServer(Server):
    """The server of a Counted stand-in: each connection counted busy as it is taken, in the server's own thread, and
    done once its handling has ended, however it ended (shutdown_request)."""

    def process_request(self, request, client_address):
        handler = self.RequestHandlerClass
        with handler.done:
            handler.busy += 1
        super().process_request(request, client_address)

    def shutdown_request(self, request):
        try:
            super().shutdown_request(request)
        finally:
            handler = self.RequestHandlerClass
            with handler.done:
                handler.busy -= 1
                handler.done.notify_all()


class Shared(Counted):
    """The stand-in /health the other run's startup line names, with counts of its own."""
    hits, answered, hold, busy = 0, 0, None, 0


def serve(handler):
    s = CountedServer(("127.0.0.1", 0), handler)
    s.daemon_threads = True
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s


counted, shared_server = serve(Counted), serve(Shared)
own_url = f"http://127.0.0.1:{counted.server_address[1]}"
with tempfile.TemporaryDirectory() as tmp:
    with open(os.path.join(HERE, "Dockerfile"), encoding="utf-8") as fh:
        pinned = re.search(r"^FROM oven/bun:([0-9][0-9.]*)$", fh.read(), re.M).group(1)
    fake = os.path.join(tmp, "bun")
    bound = os.path.join(tmp, "bound")
    with open(fake, "w", encoding="utf-8") as fh:
        fh.write("#!/bin/sh\n"
                 f'[ "$1" = "--version" ] && {{ echo {pinned}; exit 0; }}\n'
                 f'echo "${{GEN3_HOST-unset}}" > {shlex.quote(bound)}\n'
                 "sleep 0.5\n"
                 f'echo "gen3 scoring test on :{counted.server_address[1]}, models: none"\n'
                 "exec sleep 30\n")
    os.chmod(fake, 0o755)
    # python3 for the run: check_service.py stood in for (the address it is given recorded, a pass), Python itself for
    # the rest (the probes)
    checked = os.path.join(tmp, "checked")
    # ... and the port each probe is given (health_probe.py <deadline> <port>), recorded before the probe connects: a
    # request to the other run's port is seen even when it never reaches that stand-in's handler, which counts only
    # the requests it starts on (CodeRabbit #321)
    tried = os.path.join(tmp, "tried")
    with open(os.path.join(tmp, "python3"), "w", encoding="utf-8") as fh:
        fh.write("#!/bin/sh\n"
                 f'if [ "$1" = -I ] && [ "$2" = check_service.py ]; then echo "$3" > {shlex.quote(checked)}; exit 0; fi\n'
                 'if [ "$1" = -I ] && [ "$2" = health_probe.py ] && [ "$3" != --deadline ]; then '
                 f'echo "$4" >> {shlex.quote(tried)}; fi\n'
                 f'exec {shlex.quote(sys.executable)} "$@"\n')
    os.chmod(os.path.join(tmp, "python3"), 0o755)
    shared = os.path.join(tmp, "shared.log")
    stop = threading.Event()
    other_line = f"gen3 scoring other on :{shared_server.server_address[1]}, models: none\n"

    def other_run():
        while not stop.is_set():
            with open(shared, "a", encoding="utf-8") as fh:
                fh.write(other_line)
            time.sleep(0.01)

    # the other run's first line is in the shared log before this run starts, so the run meets it whatever the order
    # the two threads go in; the writer goes on adding lines during the run (CodeRabbit #321)
    with open(shared, "a", encoding="utf-8") as fh:
        fh.write(other_line)
    writer = threading.Thread(target=other_run, daemon=True)
    writer.start()
    try:
        own_run = subprocess.run(["bash", os.path.join(HERE, "check_local.sh")], capture_output=True, text=True,
                                 timeout=60, env=dict(os.environ, PATH=tmp + os.pathsep + os.environ["PATH"],
                                                      HEALTH_WAIT="5", SCORING_LOG=shared))
    finally:
        stop.set()
        writer.join()
    checked_url = open(checked, encoding="utf-8").read().strip() if os.path.exists(checked) else None
    ports_tried = open(tried, encoding="utf-8").read().split() if os.path.exists(tried) else []
    # the address the service was told to bind: loopback alone, for this launch (index.ts, GEN3_HOST) (CodeRabbit #321)
    bound_to = open(bound, encoding="utf-8").read().strip() if os.path.exists(bound) else None
own_settled = Counted.settled() and Shared.settled()
own_hits = Counted.answered
own_port_ok = (own_run.returncode == 0 and checked_url == own_url and own_hits > 0 and Shared.hits == 0 and own_settled
               and bound_to == "127.0.0.1" and ports_tried != []
               and set(ports_tried) == {str(counted.server_address[1])}
               and str(shared_server.server_address[1]) not in ports_tried)
# ... and an answer on that port counts only while the service that named it still runs: a stand-in for bun names the
# port of the stand-in /health above and exits once a probe has reached it; the stand-in answers that probe only once
# that service is gone (its process reaped), so its answer comes after the service exited, however the machine
# schedules the two (CodeRabbit #321). The run stops there, and never runs the check against that other server: the
# stand-in for check_service.py records no address; a service that runs on is checked, at its address, in the same
# setting (CodeRabbit #321). And the check's result counts only while the service runs until that result is in: one
# that exits during the check, stopped here by the stand-in for check_service.py, which then passes, fails the run, as
# another process could have answered in its place (CodeRabbit #321).
class StillThere(Exception):
    """The stand-in service still there when the stand-in /health would answer the probe: the case cannot show the order
    it claims, so no answer is sent, and the case fails as the fixture's (CodeRabbit #321)."""


still_there = []   # the stand-in services found still there, each a failure of the case that ran it


def gone_within(pid, seconds):
    """True once process `pid` is gone, polled every 10 ms; False when it is still there after `seconds`."""
    give_up = time.monotonic() + seconds
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:   # noqa: silent — gone is the answer
            return True
        if time.monotonic() >= give_up:
            return False
        time.sleep(0.01)


def state(pid):
    """The process state ps gives for `pid` ("T" stopped, "S" sleeping, "Z" a zombie, ...), "" when none."""
    return subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()


# A run whose stand-in service may be left behind runs under a launcher of this test's own (PIN), in a session and a
# process group of their own, which the run and its stand-in join. The launcher waits for the run, writes its exit
# status, and stays until this test closes its input: while it is there, its id names the group and no other group
# can take that id, so the stand-in is looked for in the group (in_group) and stopped through it (os.killpg), never
# by the id it wrote to a file, which names another process once it has gone and the system gave its id out again
# (CodeRabbit #321, round 42). The launcher needs no os.waitid, which macOS's Python had only from 3.13: on c3217d6 a
# run was waited for unreaped with it, and without it a stand-in left behind was reported, not stopped (CodeRabbit
# #321, round 43).
PIN = 'out=$1; shift; "$@" > "$out"; echo "$?"; read -r _ || true'


class Pinned:
    """A run (`argv`) under the launcher PIN: its output to the file `out`, its errors to `err`. `group` is the
    launcher's id, the id of the group the run is in; `status` the run's exit status once it ended, a signal as its
    negative, as Popen gives it, None until then."""

    def __init__(self, argv, env, err, out):
        self.proc = subprocess.Popen(["bash", "-c", PIN, "pin", out, *argv], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=err, text=True, env=env, start_new_session=True)
        self.group = self.proc.pid
        self.status = None

    def ended(self, limit=0.0):
        """Whether the run has ended, waited for `limit` seconds at most; its status read then."""
        if self.status is None and select.select([self.proc.stdout], [], [], limit)[0]:
            line = self.proc.stdout.readline().strip()
            if line.isdigit():
                self.status = -(int(line) - 128) if int(line) > 128 else int(line)
        return self.status is not None

    def release(self):
        """The launcher let go and reaped: the group's id is free from then on. The run's status, or the launcher's
        own when the run never ended (killed with its group)."""
        self.proc.stdin.close()
        self.proc.wait()
        self.proc.stdout.close()
        return self.status if self.status is not None else self.proc.returncode


def in_group(pid, group):
    """Whether process `pid` is in process group `group`, that of a run whose launcher is still there (Pinned), and
    not a zombie: a process given the stand-in's id after it went is in no such group, so it is never taken for the
    stand-in."""
    try:
        if os.getpgid(pid) != group:
            return False
    except ProcessLookupError:   # noqa: silent — gone is the answer
        return False
    return state(pid)[:1] not in ("", "Z")


def left_behind(pid, run):
    """Whether the stand-in that named itself `pid` is still there once the run (Pinned) has ended, its launcher not
    let go yet: in the run's group (in_group). One there is stopped through that group, whose id names no other group
    while the launcher is there (CodeRabbit #321, rounds 42 and 43)."""
    left = in_group(pid, run.group)
    if left:   # a run that left it running: stopped here, not left behind
        try:
            os.killpg(run.group, signal.SIGKILL)
        except ProcessLookupError:   # noqa: silent — the group has gone, the stand-in with it
            pass
    return left


def held_until_gone(held, seconds):
    """Whether the process that holds the pipe `held` (a FIFO it opened, and none else) has gone within `seconds`: the
    pipe reads as ended once its last holder has. A stand-in found so needs no id: one read from a file names another
    process once the stand-in has gone and the system gave its id out again (CodeRabbit #321, round 43)."""
    fd = os.open(held, os.O_RDONLY | os.O_NONBLOCK)
    try:
        give_up = time.monotonic() + seconds
        while True:
            # a read first, then a wait: a holder gone before this end was opened is no writer the pipe has had since,
            # and select() never says it ended (Linux keeps the hangup back until a writer opens); a read gives b"",
            # where the wait took its whole time and said the holder was still there (CodeRabbit #321, round 44)
            try:
                if os.read(fd, 1) == b"":
                    return True
            except BlockingIOError:   # noqa: silent — nothing to read yet: the holder is still there
                pass
            if time.monotonic() >= give_up:
                return False
            select.select([fd], [], [], max(0.0, give_up - time.monotonic()))
            time.sleep(0.01)
    finally:
        os.close(fd)


# ... and out of the process table, reaped by its parent: the pipe ends as the stand-in closes its files on its way
# out, before check_local.sh's shell reaps it, and a check let go then could find it still among the shell's running
# jobs (jobs -r) (CodeRabbit #321, round 46). The stand-in writes its id and its start time as it starts (ID_LINE), and
# the wait reads /proc for them: the id given out again since names another process, with another start time, and the
# stand-in is gone. No signal is sent. Where there is no /proc to read (macOS), the pipe's end alone tells.
ID_LINE = 'printf "%s %s\\n" "$$" "$(cut -d" " -f22 /proc/$$/stat 2>/dev/null || echo -)" > {}\n'


def reaped(idfile, give_up):
    """Whether the stand-in that wrote `idfile` (ID_LINE) is out of the process table by `give_up` (time.monotonic()):
    True at once where it found no /proc ("-"), False for no such file."""
    import time
    try:
        with open(idfile, encoding="utf-8") as fh:
            pid, start = fh.read().split()
    except (OSError, ValueError):   # noqa: silent — no id written: not known to be gone, the answer False
        return False
    while start != "-":
        try:
            with open(f"/proc/{pid}/stat", encoding="utf-8") as fh:
                if fh.read().rsplit(")", 1)[1].split()[19] != start:
                    return True
        except FileNotFoundError:   # noqa: silent — reaped: the answer True
            return True
        if time.monotonic() >= give_up:
            return False
        time.sleep(0.01)
    return True


HELD_GONE = ("import os, select, sys, time\n" + textwrap.dedent(inspect.getsource(reaped)) +
             "fd = os.open(sys.argv[1], os.O_RDONLY | os.O_NONBLOCK)\n"
             "give_up = time.monotonic() + float(sys.argv[2])\n"
             "while True:\n"
             "    try:\n"
             "        if os.read(fd, 1) == b'':\n"
             "            sys.exit(0 if len(sys.argv) < 4 or reaped(sys.argv[3], give_up) else 1)\n"
             "    except BlockingIOError:\n"
             "        pass\n"
             "    if time.monotonic() >= give_up:\n"
             "        sys.exit(1)\n"
             "    select.select([fd], [], [], max(0.0, give_up - time.monotonic()))\n"
             "    time.sleep(0.01)\n")   # held_until_gone() as a stand-in's command runs it, a read first too


def launched(service, check, version="stand-in"):
    """One run of check_local.sh with a stand-in for bun that names the port of a stand-in /health of the run's own, and
    a stand-in for check_service.py that records the address it is given: (the run, that address or None when no check
    ran, the stand-in's address, whether it answered once its connections were done). `service`: "exits" once a probe
    has reached the stand-in /health, which answers only once it is gone, "runs" on, or "stays", on past the check's
    asking it to end. `check`: "passes", or "ends the service": it stops the stand-in service and waits until it is gone
    (4 s at most) before it passes, and fails, no address recorded, when it is still there then. Each run has a
    stand-in /health of its own, its counts and what its answer waits for its own: on one shared by every run, a request
    of an earlier run handled late met the next run's wait, made that run's stand-in service exit before its own probe,
    and failed the run (CodeRabbit #321)."""
    case = type("Case", (Counted,), {"hits": 0, "answered": 0, "hold": None, "busy": 0})
    case_server = serve(case)
    case_url = f"http://127.0.0.1:{case_server.server_address[1]}"
    with tempfile.TemporaryDirectory() as tmp:
        held, stop, asked, checked, waited, idfile = (os.path.join(tmp, n) for n in ("held", "stop", "asked",
                                                                                      "checked", "waited", "id"))
        # the stand-in holds this pipe as long as it runs: its end, seen through it, needs no id of it (held_until_gone)
        os.mkfifo(held)
        # the stand-in that exits waits for a probe 20 s at most, and then exits with a failure of its own, its own
        # marker written: a run of check_local.sh stopped by the 60 s timeout leaves no stand-in polling a folder this
        # test removes (CodeRabbit #321)
        with open(os.path.join(tmp, "bun"), "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\n"
                     f'[ "$1" = "--version" ] && {{ echo {pinned}; exit 0; }}\n'
                     + ID_LINE.format(shlex.quote(idfile)) +
                     f"exec 9<>{shlex.quote(held)}\n"
                     f'echo "gen3 scoring {version} on :{case_server.server_address[1]}, models: none"\n'
                     + (f'i=0; while [ ! -e {shlex.quote(asked)} ] && [ "$i" -lt 400 ]; do sleep 0.05; i=$((i + 1)); done\n'
                        f"[ -e {shlex.quote(asked)} ] && exit 0\n"
                        f"echo waited > {shlex.quote(waited)}; exit 3\n" if service == "exits"
                        # runs on, 30 s at most, until the check ends it by the marker `stop`
                        else f'i=0; while [ ! -e {shlex.quote(stop)} ] && [ "$i" -lt 600 ]; do sleep 0.05; '
                        'i=$((i + 1)); done\nexit 0\n' if service == "runs"
                        # stays, 30 s at most, whatever the marker says
                        else 'i=0; while [ "$i" -lt 600 ]; do sleep 0.05; i=$((i + 1)); done\nexit 0\n'))
        os.chmod(os.path.join(tmp, "bun"), 0o755)
        # the check that ends the service asks it to end (the marker `stop`) and waits until it has gone, 4 s at most,
        # as the pipe it holds tells: no signal to an id read from a file, which could name another process by then
        # (CodeRabbit #321, round 43); still there then, the check fails, its address not recorded: it passed, and a
        # service that exited after it, before check_local.sh looked, passed the case (CodeRabbit #321, round 45)
        end_service = (f": > {shlex.quote(stop)}; {shlex.quote(sys.executable)} -I -c {shlex.quote(HELD_GONE)} "
                       f"{shlex.quote(held)} 4 {shlex.quote(idfile)} || exit 1; "
                       if check == "ends the service" else "")
        with open(os.path.join(tmp, "python3"), "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\n"
                     f'if [ "$1" = -I ] && [ "$2" = check_service.py ]; then {end_service}'
                     f'echo "$3" > {shlex.quote(checked)}; exit 0; fi\n'
                     f'exec {shlex.quote(sys.executable)} "$@"\n')
        os.chmod(os.path.join(tmp, "python3"), 0o755)

        def once_gone():
            """The probe's request has come: the stand-in service may go, and the answer waits until it has (4 s at
            most). Still there then, it is recorded as the case's failure and the request ends with no answer: one sent
            then would reach a probe whose service still runs, and pass or fail for another reason (CodeRabbit #321)."""
            open(asked, "w").close()
            give_up = time.monotonic() + 4.0
            if not (held_until_gone(held, 4.0) and reaped(idfile, give_up)):
                still_there.append(service)
                raise StillThere(service)

        env = {k: v for k, v in os.environ.items() if k != "SCORING_LOG"}
        env.update(PATH=tmp + os.pathsep + os.environ["PATH"], HEALTH_WAIT="10")
        case.hold = once_gone if service == "exits" else None
        try:
            r = subprocess.run(["bash", os.path.join(HERE, "check_local.sh")], capture_output=True, text=True,
                               timeout=60, env=env)
        finally:
            answered = case.settled() and case.answered > 0
            case.hold = None
            case_server.shutdown()
            case_server.server_close()
        if os.path.exists(waited):   # the stand-in's own failure: no probe reached /health in its 20 s
            r.stderr += "\nthe stand-in service waited 20 s and no probe reached /health\n"
        return r, (open(checked, encoding="utf-8").read().strip() if os.path.exists(checked) else None), case_url, \
            answered


gone, gone_checked, _, gone_answered = launched("exits", "passes")
live, live_checked, live_url, _ = launched("runs", "passes")
ended, ended_checked, ended_url, _ = launched("runs", "ends the service")
# ... and a service still there once the check has waited for it to end: the check fails, no address recorded, and so
# does the run (CodeRabbit #321, round 45)
stayed, stayed_checked, _, _ = launched("stays", "ends the service")
# ... and the port is the startup line's last " on :<port>, models:", not the first " on :" of it: a version with one
# in it named port 17, and the check waited for no /health there (CodeRabbit #321, round 41)
odd, odd_checked, odd_url, _ = launched("runs", "passes", version="v on :17, x")
# the answer read by the probe and then refused, its own message, apart from the one for a service gone with no
# answer: the check after the answer ran (CodeRabbit #321)
gone_ok = (gone.returncode == 1 and "/health answered, but the service that named the port has exited" in gone.stderr
           and "no probe reached /health" not in gone.stderr
           and "the service exited before it answered /health" not in gone.stderr and gone_answered
           and gone_checked is None and live.returncode == 0 and live_checked == live_url
           and ended.returncode == 1 and "the service exited during the check" in ended.stderr
           and ended_checked == ended_url and not still_there
           and stayed.returncode == 1 and stayed_checked is None
           and odd.returncode == 0 and odd_checked == odd_url)


# ... and the stand-in /health sends nothing once it finds the service still there: the wait both ways (a process that
# runs is still there when it ends, one reaped is gone), and a request whose wait finds it there ends with no answer,
# none counted as answered (CodeRabbit #321). The wait marks that it ran before it raises: a request that failed
# before the handler called it had no answer either, and passed (CodeRabbit #321, round 42)
reached = []


def found_there():
    reached.append("found there")
    raise StillThere("a stand-in service that stays")


sleeper = subprocess.Popen(["sleep", "30"])
stays = gone_within(sleeper.pid, 0.2)
sleeper.kill()
sleeper.wait()
went = gone_within(sleeper.pid, 0.2)
answered_then = Counted.answered
Counted.hold = found_there
conn = http.client.HTTPConnection("127.0.0.1", counted.server_address[1], timeout=10)
try:
    conn.request("GET", "/health")
    status_then = conn.getresponse().status
except (http.client.HTTPException, OSError):   # noqa: silent — no answer is the result, checked below
    status_then = None
finally:
    Counted.hold = None
    conn.close()
no_answer_ok = (stays is False and went is True and status_then is None and Counted.settled()
                and Counted.answered == answered_then and reached == ["found there"])
# ... every request so far asked for /health, and the counted stand-ins refuse another path, before they close: the
# controls of paths_ok, below (CodeRabbit #321)
strays_before = list(STRAY)
counted_controls = [asked(counted.server_address[1], "/ready"), asked(shared_server.server_address[1], "/health?x=1")]
for s in (counted, shared_server):
    s.shutdown()
    s.server_close()
print(f"the port read from the run's own output, not from a SCORING_LOG another run writes to (exit "
      f"{own_run.returncode}, checked {checked_url}; {own_hits} answers from the run's own service, {Shared.hits} "
      f"requests to the other run's; ports the probes were given: {sorted(set(ports_tried))}, the other run's "
      f"{shared_server.server_address[1]}): {own_port_ok}")
print(f"a port that answers after the service that named it exited: the run stops, the check not run (exit "
      f"{gone.returncode}, checked {gone_checked}); a service that runs on, checked (exit {live.returncode}); one that "
      f"exits during the check fails the run (exit {ended.returncode}); stand-in services still there when the "
      f"answer was due: {still_there}: {gone_ok}")
print(f"no answer from the stand-in /health while the service is still there (a running process still there after "
      f"the wait: {stays is False}, a reaped one gone: {went}, status {status_then}, the wait reached: {reached}): "
      f"{no_answer_ok}")
# The output of a service that never answered reaches the developer: on stderr with no SCORING_LOG, in SCORING_LOG when
# it can be written, and on stderr when it cannot (its folder missing), not lost with the run's own file. A stand-in
# for bun says why it stops, and exits (CodeRabbit #321). A SCORING_LOG that names a folder is a file that cannot be
# written: the output goes to stderr, and nothing into the folder, where cp put a file of its own name (CodeRabbit
# #321). Each run stops with the message of a service gone with no answer, apart from the one for an answer the probe
# read once it had gone (above) (CodeRabbit #321). A SCORING_LOG that is a named pipe, with no reader or with one, is
# no regular file: the run returns, its output on stderr with a line saying why, the pipe left a pipe and the reader
# given nothing; the redirection waited on the pipe for a reader, and the run never returned (CodeRabbit #321). Every
# SCORING_LOG here is in this test's own folder: a check that went wrong could remove the file it names, as one did
# /dev/null.
with tempfile.TemporaryDirectory() as tmp:
    fake = os.path.join(tmp, "bun")
    with open(fake, "w", encoding="utf-8") as fh:
        fh.write("#!/bin/sh\n"
                 f'[ "$1" = "--version" ] && {{ echo {pinned}; exit 0; }}\n'
                 'echo "the stand-in service stops: no model file"\n'
                 "exit 1\n")
    os.chmod(fake, 0o755)

    def failed_run(log):
        env = {k: v for k, v in os.environ.items() if k != "SCORING_LOG"}
        env.update(PATH=tmp + os.pathsep + os.environ["PATH"], HEALTH_WAIT="5")
        if log is not None:
            env["SCORING_LOG"] = log
        try:
            r = subprocess.run(["bash", os.path.join(HERE, "check_local.sh")], capture_output=True, text=True,
                               timeout=60, env=env)
        except subprocess.TimeoutExpired:
            return "no return in 60 s", False
        # ... in the run's own words, not the system's, which another locale gives in its language (CodeRabbit #321)
        why = ("not a regular file" if log == read_pipe else "a named pipe no one reads") in r.stderr
        return (r.returncode if "the service exited before it answered /health" in r.stderr
                and "/health answered, but" not in r.stderr else f"{r.returncode}, another message"), \
            "no model file" in r.stderr and (log is None or log in (written, unwritable, a_folder) or why)

    written, unwritable = os.path.join(tmp, "scoring.log"), os.path.join(tmp, "missing", "scoring.log")
    a_folder = os.path.join(tmp, "logs")
    os.mkdir(a_folder)
    a_pipe, read_pipe = os.path.join(tmp, "scoring.pipe"), os.path.join(tmp, "read.pipe")
    os.mkfifo(a_pipe)
    os.mkfifo(read_pipe)
    reader = os.open(read_pipe, os.O_RDONLY | os.O_NONBLOCK)   # a reader there, which takes nothing
    try:
        log_runs = {"no SCORING_LOG": failed_run(None), "one that can be written": failed_run(written),
                    "one that cannot": failed_run(unwritable), "a folder": failed_run(a_folder),
                    "a named pipe with no reader": failed_run(a_pipe),
                    "a named pipe with a reader": failed_run(read_pipe)}
        try:
            given = os.read(reader, 1 << 16)
        except BlockingIOError:   # noqa: silent — nothing written to the pipe: what the check wants
            given = b""
    finally:
        os.close(reader)
    with open(written, encoding="utf-8") as fh:
        copied = "no model file" in fh.read()
    folder_untouched = os.listdir(a_folder) == []
    still_a_pipe = all(stat.S_ISFIFO(os.lstat(p).st_mode) for p in (a_pipe, read_pipe)) and given == b""
    # ... and SCORING_LOG put in place whole, not written into: a reader of the file that was there keeps an older
    # run's longer log, the name holds this run's output alone, with the mode of the file it replaced, and no part file
    # is left beside it; written in place, a shorter log left the end of a longer one after it (CodeRabbit #321, round
    # 45)
    replaced = os.path.join(tmp, "replaced.log")
    OLDER = "an older run's longer log\n" * 200
    with open(replaced, "w", encoding="utf-8") as fh:
        fh.write(OLDER)
    os.chmod(replaced, 0o640)
    older = os.open(replaced, os.O_RDONLY)
    try:
        replaced_run = failed_run(replaced)
        kept_older = os.pread(older, 1 << 16, 0).decode() == OLDER
    finally:
        os.close(older)
    with open(replaced, encoding="utf-8") as fh:
        now_there = fh.read()
    replaced_ok = (replaced_run == (1, False) and kept_older and "no model file" in now_there
                   and "older run" not in now_there and stat.S_IMODE(os.stat(replaced).st_mode) == 0o640
                   and not [n for n in os.listdir(tmp) if n.endswith(".part")])
    # ... and, on Linux, the access list of the file it replaces, or none where that file had none, in a folder whose
    # default list names another user: the copy took the folder's list, and the old file's mode, 0640, opened its mask
    # to that user (CodeRabbit #321, round 46). Controls: a list the old file has is kept whole, and the file's mode
    # with it
    def acl(entries):
        """A POSIX access list as Linux keeps it (acl(5)): version 2, then each entry's tag, permissions and id."""
        return struct.pack("<I", 2) + b"".join(struct.pack("<HHI", tag, perm, who) for tag, perm, who in entries)

    OTHER_USER = 4242   # a named user's id, no account needed
    folder_list = acl([(0x01, 6, 0xFFFFFFFF), (0x02, 4, OTHER_USER), (0x04, 4, 0xFFFFFFFF), (0x10, 4, 0xFFFFFFFF),
                       (0x20, 0, 0xFFFFFFFF)])
    own_list = acl([(0x01, 6, 0xFFFFFFFF), (0x02, 6, OTHER_USER + 1), (0x04, 4, 0xFFFFFFFF), (0x10, 6, 0xFFFFFFFF),
                    (0x20, 0, 0xFFFFFFFF)])
    listed_folder = tempfile.mkdtemp(dir=tmp)
    try:
        os.setxattr(listed_folder, "system.posix_acl_default", folder_list)
        lists_here = True
    except (AttributeError, OSError):   # noqa: silent — no lists on this system or file system: nothing to keep
        lists_here = False
    lists_seen = {}
    if lists_here:
        for name, file_list in (("none", None), ("its own", own_list)):
            log = os.path.join(listed_folder, f"{name.replace(' ', '-')}.log")
            with open(log, "w", encoding="utf-8") as fh:
                fh.write("older\n")
            os.chmod(log, 0o640)
            if file_list is None:
                os.removexattr(log, "system.posix_acl_access")   # made here, it took the folder's list
            else:
                os.setxattr(log, "system.posix_acl_access", file_list)
            before = (os.getxattr(log, "system.posix_acl_access") if file_list else None,
                      stat.S_IMODE(os.stat(log).st_mode))
            run_ = failed_run(log)
            try:
                after_list = os.getxattr(log, "system.posix_acl_access")
            except OSError as e:
                after_list = None if e.errno == errno.ENODATA else e.errno
            with open(log, encoding="utf-8") as fh:
                lists_seen[name] = (run_, (after_list, stat.S_IMODE(os.stat(log).st_mode)) == before,
                                    "no model file" in fh.read())
    lists_ok = not lists_here or lists_seen == {"none": ((1, False), True, True), "its own": ((1, False), True, True)}
    replaced_ok = replaced_ok and lists_ok
    # ... and the owner and group of the file it replaces, whom its mode and list let in: a log 0640 of one group was
    # replaced by one 0640 of the group new files in the folder take (CodeRabbit #321, round 47). Where a group can be
    # given: as root, or a group of the user's own other than the one new files take. Control: a log of the run's own
    # group keeps it, no change asked
    other_groups = [g for g in ([1, 2] if os.geteuid() == 0 else os.getgroups()) if g != os.getegid()]
    owner_seen = {}
    if other_groups and hasattr(os, "fchown"):
        for name, gid in (("another group", other_groups[0]), ("its own", os.getegid())):
            log = os.path.join(tmp, f"owned-{name.replace(' ', '-')}.log")
            with open(log, "w", encoding="utf-8") as fh:
                fh.write("older\n")
            os.chown(log, -1, gid)
            os.chmod(log, 0o640)
            run_ = failed_run(log)
            after = os.stat(log)
            with open(log, encoding="utf-8") as fh:
                owner_seen[name] = (run_, after.st_gid == gid, stat.S_IMODE(after.st_mode) == 0o640,
                                    "no model file" in fh.read())
    owner_ok = all(v == ((1, False), True, True, True) for v in owner_seen.values())
    # ... and an owner and group that cannot be given leave the log as it was, said, no file left beside it: the copy
    # run with os.fchown refused, as for a user who cannot give them (a python3 put first on PATH puts the refusal
    # before the copy's code alone, which names fchown) (CodeRabbit #321, round 47)
    refused_seen = None
    if other_groups and hasattr(os, "fchown"):
        shim = tempfile.mkdtemp(dir=tmp)
        with open(os.path.join(shim, "python3"), "w", encoding="utf-8") as fh:
            fh.write("#!/bin/bash\n"
                     'if [ "$1" = -I ] && [ "$2" = -c ] && [[ "$3" == *fchown* ]]; then\n'
                     '  code="import os\n'
                     'def refused(*a, **k):\n'
                     "    raise PermissionError(1, 'Operation not permitted')\n"
                     'os.fchown = refused\n'
                     '$3"\n'
                     "  shift 3\n"
                     f'  exec {shlex.quote(sys.executable)} -I -c "$code" "$@"\n'
                     "fi\n"
                     f'exec {shlex.quote(sys.executable)} "$@"\n')
        os.chmod(os.path.join(shim, "python3"), 0o755)
        log = os.path.join(tmp, "owned-refused.log")
        with open(log, "w", encoding="utf-8") as fh:
            fh.write("older\n")
        os.chown(log, -1, other_groups[0])
        os.chmod(log, 0o640)
        env = {k: v for k, v in os.environ.items() if k != "SCORING_LOG"}
        env.update(PATH=os.pathsep.join([shim, tmp, os.environ["PATH"]]), HEALTH_WAIT="5", SCORING_LOG=log)
        r = subprocess.run(["bash", os.path.join(HERE, "check_local.sh")], capture_output=True, text=True, timeout=60,
                           env=env)
        after = os.stat(log)
        with open(log, encoding="utf-8") as fh:
            refused_seen = (r.returncode, "cannot be kept, which its mode and list let in" in r.stderr,
                            "no model file" in r.stderr, after.st_gid == other_groups[0],
                            stat.S_IMODE(after.st_mode) == 0o640, fh.read() == "older\n",
                            [n for n in os.listdir(tmp) if n.startswith(".owned-refused.log.")])
        owner_ok = owner_ok and refused_seen == (1, True, True, True, True, True, [])
    replaced_ok = replaced_ok and owner_ok
    # ... and a new log, none there, takes the mode and list a file made there by a redirection gets: in a folder whose
    # default list keeps others out (and names a user), under a umask of 022, the copy was set 0644 from the umask, its
    # mask and the others' bits opened (CodeRabbit #321, round 49). Expected: what an empty file made there with mode
    # 0666 has, read here. Control: in a folder with no default list, the umask's 0644, as before
    def new_log_access(folder_, name):
        """(the run, the new log's mode and list, those of a file made there with mode 0666, removed) under umask
        022."""
        made_ = os.path.join(folder_, f"{name}.made")
        log_ = os.path.join(folder_, f"{name}.log")
        umask_ = os.umask(0o022)
        try:
            os.close(os.open(made_, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666))
            run_ = failed_run(log_)
        finally:
            os.umask(umask_)

        def access(path):
            try:
                listed_ = os.getxattr(path, "system.posix_acl_access") if hasattr(os, "getxattr") else None
            except OSError as e:
                listed_ = None if e.errno in (errno.ENODATA, getattr(errno, "ENOTSUP", -1)) else e.errno
            return stat.S_IMODE(os.stat(path).st_mode), listed_

        seen_ = (run_, access(log_) if os.path.exists(log_) else None, access(made_))
        os.unlink(made_)
        return seen_

    plain_folder = tempfile.mkdtemp(dir=tmp)
    new_plain = new_log_access(plain_folder, "plain")
    new_ok = new_plain == ((1, False), (0o644, None), (0o644, None))
    if lists_here:
        new_listed = new_log_access(listed_folder, "new")
        new_ok = (new_ok and new_listed[0] == (1, False) and new_listed[1] == new_listed[2]
                  and new_listed[1][0] & 0o007 == 0)
    # ... and one run at a time looks at the log there and puts its copy in place, under a lock on its folder: a run
    # that found no log, then another run's log 0600 put there before its own, put its copy there 0644, from its own
    # umask (CodeRabbit #321, round 49). Here the lock is held while the run starts, and the other run's log is put
    # there meanwhile: the run, once it has the lock, finds that log, keeps its mode and puts its own output in place.
    # Control: the run waits while the lock is held
    with open(os.path.join(HERE, "check_local.sh"), encoding="utf-8") as fh:
        copier = fh.read().split("python3 -I -c '", 1)[1].split("' \"$LOG\" \"$SCORING_LOG\"", 1)[0]
    raced_folder = tempfile.mkdtemp(dir=tmp)
    raced, output = os.path.join(raced_folder, "raced.log"), os.path.join(tmp, "raced.out")
    with open(output, "w", encoding="utf-8") as fh:
        fh.write("this run's output\n")
    held_lock = os.open(raced_folder, os.O_RDONLY)
    fcntl.flock(held_lock, fcntl.LOCK_EX)
    # ... its mode and list each set while the copy is still empty, the log written only then, as the vocabulary's are
    # (gen3/build_vocab.py): each setting says how much of the copy was written by then (CodeRabbit #321, round 49)
    sized = ("import os, sys\n"
             "def sized(name, real):\n"
             "    def call(fd, *a, **k):\n"
             "        sys.stderr.write(f'{name} with {os.fstat(fd).st_size} bytes\\n')\n"
             "        return real(fd, *a, **k)\n"
             "    return call\n"
             "os.fchmod = sized('moded', os.fchmod)\n"
             "if hasattr(os, 'setxattr'):\n"
             "    os.setxattr = sized('listed', os.setxattr)\n"
             # ... and its first try for the lock marked, a file made, before it is made: the other run's log is put in
             # place only once the copier has tried for the lock, so one that read the log there before its lock is
             # caught; a copier not yet started when the lock was let go passed it (CodeRabbit #321, round 52)
             "import fcntl\n"
             "real_flock = fcntl.flock\n"
             "def flock(fd, op):\n"
             "    mark = os.environ.get('GEN3_LOCK_MARK')\n"
             "    if mark and not os.path.exists(mark):\n"
             "        open(mark, 'w').close()\n"
             "    return real_flock(fd, op)\n"
             "fcntl.flock = flock\n")
    lock_mark = os.path.join(tmp, "lock-tried")
    umask_raced = os.umask(0o022)
    try:
        # ... with a wait of its own, past the second the lock is held here: one a developer's shell gives (0.1 s, say)
        # failed the copy, and the check with it (CodeRabbit #321, round 51)
        racer = subprocess.Popen([sys.executable, "-I", "-c", sized + copier, output, raced], stderr=subprocess.PIPE,
                                 text=True, env=dict(os.environ, GEN3_LOG_LOCK_WAIT="30", GEN3_LOCK_MARK=lock_mark))
    finally:
        os.umask(umask_raced)
    tried_by = time.monotonic() + 20
    while not os.path.exists(lock_mark) and racer.poll() is None and time.monotonic() < tried_by:
        time.sleep(0.02)
    time.sleep(0.2)   # past its first try, waiting on the lock held here
    waited = os.path.exists(lock_mark) and racer.poll() is None
    other_fd, other_part = tempfile.mkstemp(dir=raced_folder)   # the other run's log, 0600, put in place
    os.write(other_fd, b"another run's output\n")
    os.close(other_fd)
    os.replace(other_part, raced)
    fcntl.flock(held_lock, fcntl.LOCK_UN)
    os.close(held_lock)
    try:
        _, racer_err = racer.communicate(timeout=30)
    except subprocess.TimeoutExpired:
        racer.kill()
        _, racer_err = racer.communicate()
    with open(raced, encoding="utf-8") as fh:
        raced_seen = (waited, racer.returncode, stat.S_IMODE(os.stat(raced).st_mode), fh.read(),
                      sorted(os.listdir(raced_folder)))
    set_sizes = re.findall(r"(?:moded|listed) with (\d+) bytes", racer_err or "")
    new_ok = (new_ok and raced_seen == (True, 0, 0o600, "this run's output\n", ["raced.log"])
              and "moded" in (racer_err or "") and set_sizes and set(set_sizes) == {"0"})
    # ... and the lock waited for a while only (GEN3_LOG_LOCK_WAIT): a lock held past it fails the copy, said, the log
    # not written, nothing left in the folder; another run that held it and stopped going on kept the copy waiting with
    # no end (CodeRabbit #321, round 50). The race above is the control: a lock let go within the wait is taken
    stuck_folder = tempfile.mkdtemp(dir=tmp)
    stuck = os.path.join(stuck_folder, "stuck.log")
    held_lock = os.open(stuck_folder, os.O_RDONLY)
    fcntl.flock(held_lock, fcntl.LOCK_EX)
    try:
        began = time.monotonic()
        stuck_run = subprocess.run([sys.executable, "-I", "-c", copier, output, stuck], capture_output=True, text=True,
                                   timeout=60, env=dict(os.environ, GEN3_LOG_LOCK_WAIT="1"))
        stuck_took = time.monotonic() - began
    finally:
        fcntl.flock(held_lock, fcntl.LOCK_UN)
        os.close(held_lock)
    new_ok = (new_ok and stuck_run.returncode == 1 and "held its folder for 1 s" in stuck_run.stderr
              and 1 <= stuck_took < 30 and os.listdir(stuck_folder) == [])
    # ... and a lock that cannot be taken for any reason but a file system with no such locks fails the copy, said,
    # nothing written: ENOLCK, no lock record to be had, was read as such a file system, and the run looked at the log
    # and replaced it while another run held the lock (CodeRabbit #321, round 52). Control: a file system with no such
    # locks (EOPNOTSUPP) copies the log, the runs not kept apart there
    def refused_lock(code):
        """(exit status, stderr, the folder's files) of the copier into a new folder, its flock() raising errno
        `code`."""
        folder = tempfile.mkdtemp(dir=tmp)
        refusing = ("import errno, fcntl\n"
                    "def flock(fd, op):\n"
                    f"    raise OSError({code}, 'refused')\n"
                    "fcntl.flock = flock\n")
        r = subprocess.run([sys.executable, "-I", "-c", refusing + copier, output, os.path.join(folder, "l.log")],
                           capture_output=True, text=True, timeout=60)
        return r.returncode, r.stderr, sorted(os.listdir(folder))

    no_record, no_locks = refused_lock(errno.ENOLCK), refused_lock(errno.EOPNOTSUPP)
    new_ok = (new_ok and no_record[0] == 1 and "its folder could not be locked (refused)" in no_record[1]
              and no_record[2] == [] and no_locks[0] == 0 and no_locks[2] == ["l.log"])
    # ... and a wait that is no number of seconds fails the copy so, at once, before any wait: inf or nan kept it
    # waiting with no end on a lock another run held (CodeRabbit #321, round 51). Control: a wait in fractions of a
    # second is waited, then fails as above
    held_lock = os.open(stuck_folder, os.O_RDONLY)
    fcntl.flock(held_lock, fcntl.LOCK_EX)
    waits = {}
    try:
        for given in ("inf", "nan", "-1", "soon", "0.5"):
            began = time.monotonic()
            tried = subprocess.run([sys.executable, "-I", "-c", copier, output, stuck], capture_output=True,
                                   text=True, timeout=60, env=dict(os.environ, GEN3_LOG_LOCK_WAIT=given))
            waits[given] = (tried.returncode, "is no number of seconds" in tried.stderr,
                            "held its folder for 0.5 s" in tried.stderr, time.monotonic() - began < 10)
    finally:
        fcntl.flock(held_lock, fcntl.LOCK_UN)
        os.close(held_lock)
    new_ok = (new_ok and all(waits[g] == (1, True, False, True) for g in ("inf", "nan", "-1", "soon"))
              and waits["0.5"] == (1, False, True, True) and os.listdir(stuck_folder) == [])
    replaced_ok = replaced_ok and new_ok
    # ... and a run whose caller closed stderr still removes its own file and ends with its own failure: the line its
    # cleanup could not write stopped the cleanup under set -e, its file left (CodeRabbit #321, round 45)
    own_tmp = tempfile.mkdtemp(dir=tmp)
    closed_env = {k: v for k, v in os.environ.items() if k != "SCORING_LOG"}
    closed_env.update(PATH=tmp + os.pathsep + os.environ["PATH"], HEALTH_WAIT="5", TMPDIR=own_tmp)
    closed = subprocess.run(["bash", "-c", 'exec 2>&-; exec bash "$1"', "closed", os.path.join(HERE, "check_local.sh")],
                            stdout=subprocess.DEVNULL, timeout=60, env=closed_env)
    closed_ok = closed.returncode == 1 and os.listdir(own_tmp) == []
log_ok = (log_runs["no SCORING_LOG"] == (1, True) and log_runs["one that cannot"] == (1, True)
          and log_runs["one that can be written"] == (1, False) and copied
          and log_runs["a folder"] == (1, True) and folder_untouched
          and log_runs["a named pipe with no reader"] == (1, True)
          and log_runs["a named pipe with a reader"] == (1, True)
          and still_a_pipe and replaced_ok and closed_ok)
print(f"the output of a service that never answered, on stderr or in SCORING_LOG "
      f"({', '.join(f'{k}: exit {v[0]}, on stderr {v[1]}' for k, v in log_runs.items())}; copied {copied}; put in "
      f"place whole {replaced_ok}; with stderr closed {closed_ok}): {log_ok}"
      + ("" if log_ok else f" (a new log: {new_plain}, {new_listed if lists_here else None}; raced: {raced_seen})"))
# A service still running when the run ends is stopped and reaped before its output is copied: one that takes half a
# second to stop after SIGTERM has the line it writes then in SCORING_LOG, and one suspended that ignores SIGTERM is
# killed 5 s on, gone when the run returns. Each run keeps its own status, no /health within 1 s (CodeRabbit #321).
# Each run has files of its own for its stand-in's id, its output and its kills, the run that checks the fallback below
# too, so a launch that wrote none is not read as another run's service, and the suspended one is seen stopped (ps, T)
# before the run's result is taken (CodeRabbit #321). The kills check_local.sh sends are logged by a kill of the run's
# own, put before it: SIGKILL goes only to the one still there after 5 s, named by its job (%1), never by an id that
# may name another process by then; one seen gone is reaped, never sent SIGKILL (CodeRabbit #321). The same function
# logs the service's state at each kill, as ps gives it then (T stopped): the run's first kill finds the suspended
# service stopped, whatever this test's own look at it caught. A test paused while the run woke it, killed it and
# reaped it saw it running or gone, never stopped, and failed a run that stopped its service right (CodeRabbit #321)
KILLS_LOGGED = ('kill() { echo "$*" >> "$KILL_LOG"; '
                'echo "$(ps -o stat= -p "$(jobs -p %1 2>/dev/null)" 2>/dev/null)" >> "$KILL_STATES"; '
                'builtin kill "$@"; }\n')
with tempfile.TemporaryDirectory() as tmp:
    with open(os.path.join(tmp, "bun"), "w", encoding="utf-8") as fh:
        fh.write("#!/bin/sh\n"
                 f'[ "$1" = "--version" ] && {{ echo {pinned}; exit 0; }}\n'
                 'echo $$ > "$PID_FILE"\n'
                 'if [ "$STAND_IN" = stubborn ]; then trap "" TERM; kill -STOP $$; exec sleep 30; fi\n'
                 "trap 'sleep 0.5; echo the stand-in service stopped; exit 0' TERM\n"
                 "while :; do sleep 0.1; done\n")
    os.chmod(os.path.join(tmp, "bun"), 0o755)

    def running_on(pid_file, group):
        """Whether the stand-in that wrote its id to `pid_file` still runs 2 s on, None when none was launched: in the
        run's `group`, its launcher not reaped yet (in_group). A zombie is not running: one whose shell was killed is
        left to init, which some containers never reap."""
        if not os.path.exists(pid_file):
            return None
        with open(pid_file, encoding="utf-8") as fh:
            text = fh.read().strip()
        give_up = time.monotonic() + 2.0
        while text.isdigit() and in_group(int(text), group):
            if time.monotonic() >= give_up:
                return True
            time.sleep(0.02)
        return False

    def stopped(kind, script=None, limit=60, files=None, look=True):
        """(exit code, its message, the service still there once the run returned, its last line copied, the service
        seen stopped while the run went on, the kills sent with SIGKILL) of a run whose stand-in service is `kind`:
        "slow" to stop after SIGTERM, or "stubborn": suspended, SIGTERM ignored. `script`: the check_local.sh the run
        is, the file's own when None; `files`: the name of the run's own files, `kind` when None. A run not over `limit`
        seconds on gives ("no end", its exit code, its stand-in still running, the stand-in seen stopped) instead. Seen
        stopped: by this test's look while the run goes on (`look`), or as the run's first kill found it (KILLS_LOGGED),
        so a look the machine delays past the run's cleanup misses nothing."""
        log, pid_file, kills, states, errors, out = (os.path.join(tmp, f"{files or kind}.{n}")
                                                     for n in ("log", "pid", "kills", "states", "err", "out"))
        env = {k: v for k, v in os.environ.items() if k != "SCORING_LOG"}
        env.update(PATH=tmp + os.pathsep + os.environ["PATH"], HEALTH_WAIT="1", SCORING_LOG=log, STAND_IN=kind,
                   PID_FILE=pid_file, KILL_LOG=kills, KILL_STATES=states)
        # in a process group of its own, under its launcher (Pinned), which the stand-in it starts joins: one that does
        # not end is killed whole, and a stand-in left behind is stopped through it (left_behind)
        with open(errors, "w", encoding="utf-8") as err_fh:
            run_ = Pinned(["bash", "-c", KILLS_LOGGED + (script or LOCAL_SCRIPT), os.path.join(HERE, "check_local.sh")],
                          env, err_fh, out)
        seen_stopped = False
        give_up = time.monotonic() + (5.0 if look else 0.0)
        while not run_.ended() and time.monotonic() < give_up and not seen_stopped:
            if os.path.exists(pid_file):
                with open(pid_file, encoding="utf-8") as fh:
                    text = fh.read().strip()
                seen_stopped = text.isdigit() and state(int(text)).startswith("T")
            time.sleep(0.02)
        if not run_.ended(limit):
            # a run that never ends, one that waits on its suspended service and never kills it, is killed here with
            # that service, the group of their own, and reaped: the test leaves neither behind, and the run fails, as
            # its result is no tuple the check below accepts (CodeRabbit #321). The service is looked at first, as it
            # is until that kill: a test paused past its own look above saw it stopped nowhere, and failed a cleanup
            # that worked (CodeRabbit #321)
            if os.path.exists(pid_file):
                with open(pid_file, encoding="utf-8") as fh:
                    text = fh.read().strip()
                seen_stopped = seen_stopped or (text.isdigit() and state(int(text)).startswith("T"))
            os.killpg(run_.group, signal.SIGKILL)
            still = running_on(pid_file, run_.group)   # the launcher not reaped yet: the group's id is its own
            return "no end", run_.release(), still, seen_stopped
        with open(errors, encoding="utf-8") as fh:
            err = fh.read()
        if os.path.exists(states):   # the service as the run's first kill found it
            with open(states, encoding="utf-8") as fh:
                seen_stopped = seen_stopped or (fh.read().splitlines() or [""])[0].startswith("T")
        if not os.path.exists(pid_file):   # no stand-in launched: nothing of another run's is read for it
            return run_.release(), "no stand-in launched", None, None, seen_stopped, None
        with open(pid_file, encoding="utf-8") as fh:
            pid = int(fh.read())
        left = left_behind(pid, run_)
        status = run_.release()
        with open(log, encoding="utf-8") as fh:
            copied_last = "the stand-in service stopped" in fh.read()
        with open(kills, encoding="utf-8") as fh:
            killed = [line.split() for line in fh.read().splitlines() if line.startswith(("-KILL", "-9"))]
        return (status, "no /health within 1 s" in err, left, copied_last, seen_stopped,
                [line[1:] for line in killed] == ([] if kind == "slow" else [["%1"]]))

    with open(os.path.join(HERE, "check_local.sh"), encoding="utf-8") as fh:
        LOCAL_SCRIPT = fh.read()
    stops = {"slow to stop": stopped("slow"), "suspended, ignoring SIGTERM": stopped("stubborn"),
             # ... the same with no look of this test's own while the run goes on, as a test the machine paused until
             # the run had ended: the suspended service is seen stopped all the same, as the run's first kill found it,
             # and the other one not (CodeRabbit #321)
             "slow, unlooked": stopped("slow", files="slow-unlooked", look=False),
             "suspended, unlooked": stopped("stubborn", files="stubborn-unlooked", look=False)}
    # ... and the fallback checked: a run that waits on its suspended service, with no SIGCONT and no SIGKILL, never
    # ends, and is ended here 3 s on, its service with it, the service of this run seen suspended first, in files of
    # this run's own (CodeRabbit #321). The run is a script of this test's own that hangs so, whatever check_local.sh's
    # stop looks like: one made from that file's text by cutting its escalation out failed on a blank line added inside
    # the loop, which changes nothing it does (CodeRabbit #321); check_local.sh's own stop is the one checked above
    HANGS = 'bun index.ts > "$SCORING_LOG" 2>&1 &\nwait\n'
    hung = stopped("stubborn", HANGS, limit=3, files="stubborn-hung")
    # ... and with no look of this test's own while the run goes on: the service is seen suspended all the same, as
    # it is when the run is ended (CodeRabbit #321)
    hung_unlooked = stopped("stubborn", HANGS, limit=3, files="stubborn-hung-unlooked", look=False)
reaped_ok = (stops["slow to stop"] == stops["slow, unlooked"] == (1, True, False, True, False, True)
             and stops["suspended, ignoring SIGTERM"] == stops["suspended, unlooked"]
             == (1, True, False, False, True, True)
             and hung == hung_unlooked == ("no end", -signal.SIGKILL, False, True))
print(f"a service still running at the end stopped and reaped before its output is copied (exit, message, left "
      f"running, last line copied, seen stopped, SIGKILL only to one still there: "
      f"{', '.join(f'{k}: {v}' for k, v in stops.items())}; a run that never ends killed with its service: "
      f"{hung}, unlooked {hung_unlooked}): {reaped_ok}")
# ... and the look and the stop through the run's group, by themselves: a run that ends at once and leaves a child of
# its own running, that child found in its group and stopped through it, gone within 2 s; a process of this test's own
# outside the group, at another id, is not taken for it and not signalled, as a process given the stand-in's id after
# it went would not be (CodeRabbit #321, round 42). On every POSIX system: the launcher needs no os.waitid (round 43)
with tempfile.TemporaryDirectory() as tmp:
    child_named = os.path.join(tmp, "child")
    outsider = subprocess.Popen(["sleep", "30"])
    with open(os.path.join(tmp, "err"), "w", encoding="utf-8") as err_fh:
        leaves = Pinned(["sh", "-c", f'sleep 30 & echo "$!" > {shlex.quote(child_named)}; exit 0'], dict(os.environ),
                        err_fh, os.path.join(tmp, "out"))
    try:
        leaves_ended = leaves.ended(10) and leaves.status == 0
        with open(child_named, encoding="utf-8") as fh:
            child = int(fh.read())
        outside = left_behind(outsider.pid, leaves)
        inside = left_behind(child, leaves)
        give_up = time.monotonic() + 2.0
        while in_group(child, leaves.group) and time.monotonic() < give_up:
            time.sleep(0.02)
        child_gone = not in_group(child, leaves.group)
        outsider_there = outsider.poll() is None
    finally:
        leaves.release()
        outsider.kill()
        outsider.wait()
# ... and the pipe a stand-in holds says when it has gone, with no id of it: open, the holder is there; closed by its
# end, it has gone; a holder that stays is still there at the end of the wait (CodeRabbit #321, round 43). Each holder
# says when it has opened the pipe, and ends when it is let go: one that ended on a timer of its own could be gone
# before the first look, if this test was held up, and fail a sound wait (CodeRabbit #321, round 44)
def pipe_holder(pipe):
    """A process that holds `pipe` from its first line on, until its stdin is closed: (it, whether it said so)."""
    holder = subprocess.Popen(["sh", "-c", f"exec 9<>{shlex.quote(pipe)}; echo opened; read _"],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    return holder, holder.stdout.readline() == "opened\n"


def let_go(holder):
    holder.stdin.close()
    holder.wait()
    holder.stdout.close()


def held_gone_run(pipe, seconds):   # HELD_GONE, as a stand-in's command runs it: its exit code
    return subprocess.run([sys.executable, "-I", "-c", HELD_GONE, pipe, str(seconds)], timeout=60).returncode


with tempfile.TemporaryDirectory() as tmp:
    pipe = os.path.join(tmp, "held")
    os.mkfifo(pipe)
    holder, opened = pipe_holder(pipe)
    held_then = opened and not held_until_gone(pipe, 0.05)
    threading.Timer(0.3, holder.stdin.close).start()   # let go while the wait goes on
    gone_then = held_until_gone(pipe, 5.0)
    let_go(holder)
    # ... and a holder gone before the wait opened the pipe: no writer since, so select() never said it ended, and on
    # 53719ef the wait took its whole time and said the holder was still there, a stand-in's cleanup that worked
    # reported as failed; in both waits, the helper and the stand-in's command (CodeRabbit #321, round 44)
    holder, opened = pipe_holder(pipe)
    let_go(holder)
    began = time.monotonic()
    gone_before = opened and held_until_gone(pipe, 5.0) and time.monotonic() - began < 2.0
    holder, opened = pipe_holder(pipe)
    let_go(holder)
    gone_before = gone_before and opened and held_gone_run(pipe, 5.0) == 0
    holder, opened = pipe_holder(pipe)
    threading.Timer(0.3, holder.stdin.close).start()
    gone_during = opened and held_gone_run(pipe, 5.0) == 0
    let_go(holder)
    stays, opened = pipe_holder(pipe)
    stays_held = opened and not held_until_gone(pipe, 0.2) and held_gone_run(pipe, 0.2) == 1
    let_go(stays)
# ... and a stand-in gone through its pipe is gone for its shell only once reaped (reaped): one that has exited and
# that its parent has not waited for yet, a zombie, is not; once waited for, it is; one running is not, and one that
# wrote no id is not known to be gone (CodeRabbit #321, round 46). Control: no /proc to read, "-", the pipe alone
with tempfile.TemporaryDirectory() as tmp:
    ids = os.path.join(tmp, "id")

    def stand_in(then):
        """A stand-in that writes its id (ID_LINE), then runs `then`, and its id written."""
        child = subprocess.Popen(["sh", "-c", ID_LINE.format(shlex.quote(ids)) + then])
        until = time.monotonic() + 10
        while time.monotonic() < until and not (os.path.exists(ids) and open(ids).read().endswith("\n")):
            time.sleep(0.01)
        return child

    reaping_ok = reaped(os.path.join(tmp, "none"), time.monotonic()) is False
    # the running, zombie and reaped cases read /proc; where there is none (macOS) the id file holds "-", reaped()
    # answers at once, and the pipe tells alone (the cases above, and the control below): run there, the running
    # case's answer was taken for a failure, and the zombie's wait opened a /proc file that is not there (CodeRabbit
    # #321, round 47)
    if os.path.isdir("/proc/self"):
        running_child = stand_in("sleep 5")
        still_running = reaped(ids, time.monotonic() + 0.2) is False
        running_child.kill()
        running_child.wait()
        os.unlink(ids)
        zombie = stand_in("exit 0")
        pid = open(ids).read().split()[0]
        until = time.monotonic() + 10
        while time.monotonic() < until and open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()[0] != "Z":
            time.sleep(0.01)
        unreaped = reaped(ids, time.monotonic() + 0.2) is False
        zombie.wait()
        reaping_ok = (reaping_ok and still_running and unreaped and reaped(ids, time.monotonic() + 2.0) is True)
    with open(ids, "w", encoding="utf-8") as fh:
        fh.write("123 -\n")
    reaping_ok = reaping_ok and reaped(ids, time.monotonic()) is True
group_ok = (leaves_ended and outside is False and inside is True and child_gone and outsider_there and held_then
            and gone_then and stays_held and gone_before and gone_during and reaping_ok)
print(f"a run's child left behind found in the run's group and stopped through it, a process outside the group "
      f"neither found nor signalled; a stand-in's end seen through the pipe it holds, and its reaping ({reaping_ok}): "
      f"{group_ok}")
# The cleanup is in place before the service starts. A SIGTERM that ends the run before the launch finds no service,
# nothing unset in its way, and removes the run's own file; one right after the launch, the handoff, stops the service
# by its job (%1); one the service sends as it starts is handled the same way. Each run is ended by the signal and
# leaves neither a service nor a file in its TMPDIR. The first two runs are check_local.sh with a `kill -TERM "$$"` put
# in at that point, as bash -c runs it with $0 its path; on b1d7739, the trap was set after the launch, and a run with
# the signal at the handoff left both the service and the file (CodeRabbit #321). The run signalled at the handoff
# writes the id of the child it started ($!) before the signal, and that child must be gone: read from the stand-in's
# own file alone, a child that had not run yet when the run ended wrote none, and the case passed with no service seen;
# only the run signalled before the launch names no child (CodeRabbit #321)
with open(os.path.join(HERE, "check_local.sh"), encoding="utf-8") as fh:
    LOCAL = fh.read()
LAUNCH, HANDOFF = "GEN3_HOST=127.0.0.1 PORT=0 bun index.ts", 'bun index.ts >&3 2>&1 &\n'
with tempfile.TemporaryDirectory() as tmp:
    pid_file, child_file = os.path.join(tmp, "pid"), os.path.join(tmp, "child")
    looks_file = os.path.join(tmp, "looks")
    with open(os.path.join(tmp, "bun"), "w", encoding="utf-8") as fh:
        fh.write("#!/bin/sh\n"
                 f'[ "$1" = "--version" ] && {{ echo {pinned}; exit 0; }}\n'
                 f"echo $$ > {shlex.quote(pid_file)}\n"
                 # where its output goes, the mode of the folder that holds it, and, once it wrote two bytes there,
                 # where the run's own fd 3 stands: the same open file, not the name opened again (Linux)
                 '[ "$STAND_IN" = looks ] && { out=$(readlink "/proc/$$/fd/1"); echo x; '
                 f'echo "$out" > {shlex.quote(looks_file)}; '
                 f'stat -c %a "$(dirname "$out")" >> {shlex.quote(looks_file)}; '
                 f'sed -n "s/^pos:[[:space:]]*//p" "/proc/$PPID/fdinfo/3" >> {shlex.quote(looks_file)}; '
                 'kill -TERM "$PPID"; }\n'
                 '[ "$STAND_IN" = signals ] && kill -TERM "$PPID"\n'
                 "exec sleep 30\n")
    os.chmod(os.path.join(tmp, "bun"), 0o755)

    def signalled(where):
        """(exit code, a service left running, the files left in the run's own TMPDIR, an unset variable reported, the
        run's child named) of a run that gets SIGTERM `where`: "before the launch", "at the handoff" or "as the service
        starts". The child is named by the run itself ($!) at the handoff, by the stand-in as it starts otherwise."""
        if where == "before the launch":
            script = LOCAL.replace(LAUNCH, 'kill -TERM "$$"\n' + LAUNCH) if LOCAL.count(LAUNCH) == 1 else None
        elif where in NAMED_MADE:   # the output file named and not made yet, or just made
            line = NAMED_MADE[where]
            script = LOCAL.replace(line, line + 'kill -TERM "$$"\n') if LOCAL.count(line) == 1 else None
        elif where == "at the handoff":
            script = (LOCAL.replace(HANDOFF, HANDOFF + f'echo "$!" > {shlex.quote(child_file)}\nkill -TERM "$$"\n')
                      if LOCAL.count(HANDOFF) == 1 else None)
        else:
            script = LOCAL
        if script is None:
            return f"no single point to put the signal in, {where}"
        own_tmp = tempfile.mkdtemp(dir=tmp)
        for named_before in (pid_file, child_file):
            if os.path.exists(named_before):
                os.unlink(named_before)
        env = {k: v for k, v in os.environ.items() if k != "SCORING_LOG"}
        env.update(PATH=tmp + os.pathsep + os.environ["PATH"], HEALTH_WAIT="10", TMPDIR=own_tmp,
                   STAND_IN={"as the service starts": "signals", "as the service writes": "looks"}.get(where, ""))
        # in a group of its own, under its launcher (Pinned), so a service left behind is stopped through that group,
        # not by the id it wrote (left_behind); a run not over 60 s on is killed with its group (CodeRabbit #321,
        # rounds 42 and 43)
        errors = own_tmp + ".err"   # beside the run's own TMPDIR, which must be left empty
        with open(errors, "w", encoding="utf-8") as err_fh:
            run_ = Pinned(["bash", "-c", script, os.path.join(HERE, "check_local.sh")], env, err_fh, own_tmp + ".out")
        if not run_.ended(60):
            os.killpg(run_.group, signal.SIGKILL)
        named = child_file if where == "at the handoff" else pid_file
        give_up = time.monotonic() + 1.0   # a service left running names itself at once
        while not os.path.exists(named) and time.monotonic() < give_up:
            time.sleep(0.01)
        left = False
        if os.path.exists(named):
            time.sleep(0.05)   # the line, written in full
            with open(named, encoding="utf-8") as fh:
                pid = int(fh.read())
            left = left_behind(pid, run_)
        status = run_.release()
        with open(errors, encoding="utf-8") as fh:
            unbound = "unbound variable" in fh.read()
        return status, left, os.listdir(own_tmp), unbound, os.path.exists(named)

    # ... and one once the cleanup is set, as the run's own folder is made, as its output file is named in it, and as
    # that file is made: no file nor folder left in the run's own TMPDIR; a mktemp before the trap left one there on a
    # SIGTERM between the two (CodeRabbit #321, round 44), and the interval from the trap to the file made is each of
    # these (CodeRabbit #321, round 46)
    NAMED_MADE = {"as the cleanup is set": '  if [ -n "$LOGDIR" ]; then rmdir -- "$LOGDIR" 2>/dev/null || true; fi\' '
                                           "EXIT\n",
                  "as the folder is made": "LOGDIR=$(mktemp -d)\n",
                  "as the output is named": 'LOG="$LOGDIR/service.log"\n',
                  "as the output is made": 'set +C\numask "$umask_was"\n'}
    ends = {w: signalled(w) for w in ("before the launch", "at the handoff", "as the service starts", *NAMED_MADE)}
    # ... and the service writes through the file this run made and holds (fd 3), in a folder of the run's own, its
    # owner's alone: a file at a name in the shared folder could be a named pipe another process put there, whose open
    # waited for a reader (CodeRabbit #321, round 46). Linux, where the stand-in reads where its output goes
    looks = None
    if os.path.isdir("/proc/self/fd"):
        looks_run = signalled("as the service writes")
        with open(looks_file, encoding="utf-8") as fh:
            out_path, folder_mode, fd3_at = (fh.read().split("\n") + ["", "", ""])[:3]
        looks = (looks_run[0] == -signal.SIGTERM and looks_run[2] == [] and os.path.basename(out_path) == "service.log"
                 and os.path.dirname(os.path.dirname(out_path)).startswith(tmp) and folder_mode == "700"
                 and fd3_at == "2")
    # ... and the file made with no one else's file in its way: a folder mktemp names (a stand-in here) holding a file
    # at the name stops the run, and that file and folder are left
    taken_tmp = tempfile.mkdtemp(dir=tmp)
    taken_dir = os.path.join(taken_tmp, "taken")
    os.mkdir(taken_dir)
    taken = os.path.join(taken_dir, "service.log")
    with open(taken, "w", encoding="utf-8") as fh:
        fh.write("another's")
    stand_in_mktemp = os.path.join(taken_tmp, "bin")
    os.mkdir(stand_in_mktemp)
    with open(os.path.join(stand_in_mktemp, "mktemp"), "w", encoding="utf-8") as fh:
        fh.write(f"#!/bin/sh\necho {shlex.quote(taken_dir)}\n")
    os.chmod(os.path.join(stand_in_mktemp, "mktemp"), 0o755)
    # each with a wait of its own (HEALTH_WAIT): one the developer's shell set empty, or to no number, stopped both
    # runs at its own check, before the file at the name or the SIGTERM, and the case failed for that (CodeRabbit #321,
    # round 49)
    taken_run = subprocess.run(["bash", os.path.join(HERE, "check_local.sh")], cwd=HERE, capture_output=True,
                               text=True, timeout=60,
                               env=dict({k: v for k, v in os.environ.items() if k != "SCORING_LOG"},
                                        PATH=stand_in_mktemp + os.pathsep + tmp + os.pathsep + os.environ["PATH"],
                                        HEALTH_WAIT="5"))
    with open(taken, encoding="utf-8") as fh:
        taken_kept = fh.read() == "another's"
    # ... and a SIGTERM once the name is chosen, another process holding a file there: its file is left, the cleanup
    # reading and removing only the file this run made and holds (fd 3), and the folder only when empty; the trap
    # removed whatever was at the name (CodeRabbit #321, round 44)
    named_line = 'LOG="$LOGDIR/service.log"\n'
    term_taken = (subprocess.run(["bash", "-c", LOCAL.replace(named_line, named_line + 'kill -TERM "$$"\n'),
                                  os.path.join(HERE, "check_local.sh")], cwd=HERE, capture_output=True, text=True,
                                 timeout=60,
                                 env=dict({k: v for k, v in os.environ.items() if k != "SCORING_LOG"},
                                          PATH=stand_in_mktemp + os.pathsep + tmp + os.pathsep + os.environ["PATH"],
                                          HEALTH_WAIT="5"))
                  if LOCAL.count(named_line) == 1 else None)
    with open(taken, encoding="utf-8") as fh:
        taken_kept = (taken_kept and term_taken is not None and term_taken.returncode == -signal.SIGTERM
                      and fh.read() == "another's" and os.listdir(taken_dir) == ["service.log"])
ends_ok = (looks in (None, True)
           and ends["before the launch"] == (-signal.SIGTERM, False, [], False, False)
           and all(ends[w] == (-signal.SIGTERM, False, [], False, False) for w in NAMED_MADE)
           and taken_run.returncode == 1 and "could not be made" in taken_run.stderr and taken_kept
           and all(ends[w] == (-signal.SIGTERM, False, [], False, True)
                   for w in ("at the handoff", "as the service starts")))
print(f"a SIGTERM before the launch, right after it and as the service starts (exit, a service left running, files "
      f"left, an unset variable, the child named: {', '.join(f'{k}: {v}' for k, v in ends.items())}): {ends_ok}")
# The Bun the image pins (Dockerfile) is the one CI checks the service on (bun-version in .github/workflows/tests.yml),
# as check_local.sh holds its result for the Bun it runs on: the two pins change together, and one changed alone fails
# here, as a control does (CodeRabbit #321). The pin is the gen3 job's, read from its setup-bun step, the step found by
# its uses: wherever that key stands among the step's own, and the input among the keys of the step's own with:
# mapping, in either form YAML gives one, a block or a flow mapping, its key quoted or not: a pin another job adds, a
# name: that holds "bun-version: <the pin>", or a value of another input that does, is no pin (CodeRabbit #321). It is
# read with a YAML parser (PyYAML's composer; CI's gen3 job installs it), as the whole scalar YAML gives the input,
# the one GitHub passes to the step: a plain value with a space in it, on its line or continued on a line further in
# ("1.4.5\n  invalid" is "1.4.5 invalid"), is that, where the search this test made of the text read 1.4.5, and the
# check passed while the job was given another input (CodeRabbit #321). A workflow the parser cannot read gives no
# pin, so the check fails, never passes. Each pin keeps where its scalar stands in the text, quotes and all, which the
# controls rewrite (repinned).
try:
    import yaml
except ImportError:   # noqa: silent — reported as the check's failure below, with what to install
    yaml = None
# ... installed for the interpreter that runs this test, isolated (-I): in a virtual environment of its own, PyYAML put
# there by that environment's own Python, which then runs the test; a pip that installs into the user's site put it
# where `python -I` never looks, and the test still found none (CodeRabbit #321)
PYYAML_HINT = ("python3 -m venv /tmp/gen3-venv && /tmp/gen3-venv/bin/python -m pip install pyyaml==6.0.3 && "
               "/tmp/gen3-venv/bin/python -I gen3/scoring/test_health_probe.py")


def mapping_value(node, key):
    """The value node of `key` in the mapping `node`, its first entry of that key; None for no such entry, or for a
    node that is no mapping."""
    if yaml is not None and isinstance(node, yaml.MappingNode):
        for k, v in node.value:
            if isinstance(k, yaml.ScalarNode) and k.value == key:
                return v
    return None


def bun_pins(workflow):
    """The gen3 job's setup-bun pins (with: bun-version), in order: each the scalar YAML reads, the input GitHub gets,
    and where it stands in `workflow`, quotes and all (start, end); [] without one, or for a workflow the parser cannot
    read (YAMLError), or without the parser."""
    if yaml is None:
        return []
    try:
        root = yaml.compose(workflow, Loader=yaml.SafeLoader)
    except yaml.YAMLError:   # noqa: silent — no pin read: the check fails, as for a workflow without one
        return []
    steps = mapping_value(mapping_value(mapping_value(root, "jobs"), "gen3"), "steps")
    pins = []
    for step in steps.value if isinstance(steps, yaml.SequenceNode) else []:
        uses = mapping_value(step, "uses")
        if isinstance(uses, yaml.ScalarNode) and uses.value.startswith("oven-sh/setup-bun@"):
            pin = mapping_value(mapping_value(step, "with"), "bun-version")
            if isinstance(pin, yaml.ScalarNode):
                pins.append((pin.value, pin.start_mark.index, pin.end_mark.index))
    return pins


def ci_bun(workflow):
    """The Bun versions the gen3 job's setup-bun steps pin, in order; [] without one."""
    return [version for version, _, _ in bun_pins(workflow)]


def repinned(workflow, value):
    """The workflow with each pin ci_bun reads written as `value`, quotes and all, whatever quoting it had: a control
    changes the pin at the step the check reads, not one quoting of it (CodeRabbit #321)."""
    for _, start, end in reversed(bun_pins(workflow)):
        workflow = workflow[:start] + value + workflow[end:]
    return workflow


with open(os.path.join(HERE, "..", "..", ".github", "workflows", "tests.yml"), encoding="utf-8") as fh:
    WORKFLOW = fh.read()
# A pin another job adds is no gen3 pin: a workflow of its own here, two jobs each with a setup-bun step, so no rename
# in tests.yml makes the control pass on a workflow it left unchanged (CodeRabbit #321)
SETUP_BUN = "oven-sh/setup-bun@0c5077e51419868618aeaa5fe8019c62421857d6"
TWO_JOBS = ("jobs:\n"
            "  gen3:\n    runs-on: ubuntu-latest\n    steps:\n      - uses: actions/checkout@v4\n"
            f"      - uses: {SETUP_BUN}\n        with:\n          bun-version: '{pinned}'\n"
            "  other:\n    runs-on: ubuntu-latest\n    steps:\n"
            f"      - uses: {SETUP_BUN}\n        with:\n          bun-version: '9.9.9'\n")
# ... and the pin as a flow mapping, alone or beside another input, read as the block's (CodeRabbit #321)
FLOW = TWO_JOBS.replace(f"        with:\n          bun-version: '{pinned}'\n",
                        f"        with: {{bun-version: '{pinned}'}}\n", 1)
FLOW_BESIDE = TWO_JOBS.replace(f"        with:\n          bun-version: '{pinned}'\n",
                               f"        with: {{no-cache: true, bun-version: {pinned}}}\n", 1)
# ... the input's key quoted, in a block or a flow mapping, read as the pin, and a name over several lines that holds
# the image's pin not read: the input's 0.0.0 beside it is read alone, a mismatch (CodeRabbit #321)
QUOTED_KEYS = [TWO_JOBS.replace(f"          bun-version: '{pinned}'\n", f"          {q}bun-version{q}: '{pinned}'\n", 1)
               for q in ("'", '"')]
QUOTED_KEYS.append(TWO_JOBS.replace(f"        with:\n          bun-version: '{pinned}'\n",
                                    f"        with: {{\"bun-version\": '{pinned}'}}\n", 1))
NAME_HOLDS_PIN = TWO_JOBS.replace(f"      - uses: {SETUP_BUN}\n        with:\n          bun-version: '{pinned}'\n",
                                  f"      - name: |\n          Set up Bun\n          bun-version: {pinned}\n"
                                  f"        uses: {SETUP_BUN}\n        with:\n          \"bun-version\": '0.0.0'\n", 1)
# ... nor a line further in than the input's keys, part of another input's value (CodeRabbit #321)
NESTED_VALUE = TWO_JOBS.replace(f"          bun-version: '{pinned}'\n",
                                f"          bun-version: '{pinned}'\n          note: |\n            bun-version: 0.0.0\n", 1)
# ... and a flow mapping read entry by entry: a comma inside a quoted value is the value's, and that value's text
# pins nothing, also when the search could not read the entry before it; a quoted key with no space after its colon
# is read, in the compact form and beside the spaced one (CodeRabbit #321)
IN_QUOTES = [TWO_JOBS.replace(f"        with:\n          bun-version: '{pinned}'\n", f"        with: {flow}\n", 1)
             for flow in ('{bun-version-file: "fixtures, bun-version: 1.4.5, .bun-version"}',
                          '{"bun-version-file":"fixtures, bun-version: 1.4.5"}',
                          "{bun-version-file: 'it''s, bun-version: 1.4.5'}",
                          # ... and a quoted value that begins on the line below its key, a scalar as well: its
                          # comma was read as the mapping's, and the text after it as a pin (CodeRabbit #321)
                          '{bun-version-file:\n            "fixtures, bun-version: 1.4.5"}')]
COMPACT = [TWO_JOBS.replace(f"        with:\n          bun-version: '{pinned}'\n", f"        with: {flow}\n", 1)
           for flow in (f'{{"bun-version":"{pinned}"}}', f"{{'bun-version':'{pinned}'}}",
                        f'{{no-cache: true,"bun-version":{pinned}}}', f'{{"bun-version": "{pinned}"}}')]
# ... and a flow mapping over several lines, its brace alone on the with: line, read to its closing brace, the pin on
# a line of its own or beside another input; the other job's pin after it stays its own (CodeRabbit #321)
MULTILINE = [TWO_JOBS.replace(f"        with:\n          bun-version: '{pinned}'\n", f"        with: {flow}\n", 1)
             for flow in (f"{{\n          bun-version: '{pinned}'\n        }}",
                          f"{{\n          no-cache: true,\n          bun-version: {pinned}}}",
                          f'{{ "bun-version":\n            "{pinned}" }}',
                          # ... and a plain key whose value begins on the line below, as a quoted key's does: its pin
                          # was read as none (CodeRabbit #321)
                          f"{{ bun-version:\n            '{pinned}' }}",
                          # ... and a quote inside a plain value before the pin, a character of the value, not the
                          # start of a quoted one: the comma after it was read as inside the value, and the pin as
                          # none (CodeRabbit #321)
                          f"{{bun-version-file: team's.txt, bun-version: '{pinned}'}}",
                          f'{{bun-version-file: the "x" file, bun-version: {pinned}}}',
                          # ... and a plain key with its value below, the lines ended by "\r\n", as a checkout with
                          # core.autocrlf has them (CodeRabbit #321)
                          f"{{ bun-version:\r\n            '{pinned}' }}")]
# ... and a comment in a flow mapping, after its brace or after an entry, read as YAML reads it, as none: the pin below
# it read, the image's and, changed, a mismatch; a pin the comment names read in neither, a quote in it neither
# (CodeRabbit #321)
COMMENTED = [TWO_JOBS.replace(f"        with:\n          bun-version: '{pinned}'\n", f"        with: {flow}\n", 1)
             for flow in (f"{{ # Keep in sync with the image, bun-version: 0.0.0\n          bun-version: '{pinned}'\n"
                          "        }",
                          f"{{\n          no-cache: true,  # it's off\n          bun-version: {pinned} # the image's\n"
                          "        }",
                          # ... and a quote inside a plain value before a comment, a character of the value: read as
                          # an opening quote, it hid the comment, whose words were then read as the key below it
                          # (CodeRabbit #321)
                          f"{{bun-version-file: team's.txt,  # the image's pin below\n"
                          f"          bun-version: '{pinned}'}}")]
# Each quoting, single, double or none, read as the pin, and the control, the same step's pin changed to 0.0.0 in that
# quoting, read as a mismatch (CodeRabbit #321). A name: put first in the gen3 job's setup-bun step leaves the pin read:
# the step the check reads, here and in a workflow whose other job's setup-bun step comes first (OTHER_FIRST), where a
# name put in the first setup-bun step of the file went into that other job's, and the check went on reading the gen3
# step unchanged (CodeRabbit #321). These controls rewrite workflows of this test's own, never tests.yml, whose pin is
# compared with the image's as the parser reads it: there a rewrite depended on its layout, so a step that had a name
# already, or the job's key in quotes, the same job to YAML, left the control unmade or stopped the test, and a pin
# written once (an anchor) and named again by an alias is one node to the parser, whose place a rewrite replaced, the
# anchor with it, leaving the alias naming nothing (CodeRabbit #321)
NAMED = TWO_JOBS.replace(f"      - uses: {SETUP_BUN}\n        with:\n          bun-version: '{pinned}'\n",
                         f"      - name: Set up Bun\n        uses: {SETUP_BUN}\n        with:\n"
                         f"          bun-version: '{pinned}'\n", 1)
# ... and the job's header with a comment after it, or its key in quotes, either kind, the same job to YAML: its pin
# read, and a changed pin read as one, the other job's left as it is (CodeRabbit #321)
HEADER_COMMENTED = [TWO_JOBS.replace("  gen3:\n", header, 1)
                    for header in ("  gen3: # scoring parity\n", '  "gen3":\n', "  'gen3': # scoring parity\n")]
# ... and the pin written once in another job, its anchor, and named in the gen3 job by an alias: read as the anchor's
# value, the one GitHub passes to both steps, and changed there, read as changed (CodeRabbit #321)
ANCHORED = ("jobs:\n"
            "  other:\n    runs-on: ubuntu-latest\n    steps:\n"
            f"      - uses: {SETUP_BUN}\n        with:\n          bun-version: &bun '{pinned}'\n"
            "  gen3:\n    runs-on: ubuntu-latest\n    steps:\n"
            f"      - uses: {SETUP_BUN}\n        with:\n          bun-version: *bun\n")
ANCHOR_CHANGED = ANCHORED.replace(f"&bun '{pinned}'", "&bun '0.0.0'")
# ... and a workflow the parser cannot read, here a tab before the header's comment, which PyYAML refuses: no pin, so
# the check fails, never passes
UNREAD = TWO_JOBS.replace("  gen3:\n", "  gen3:\t#\n", 1)
# ... and the whole scalar YAML gives the input, the one GitHub passes: a plain value continued on a line further in,
# or with a space on its line, and a quoted one over two lines, each read whole and none the image's pin; the value on
# its line alone is the pin (CodeRabbit #321)
CONTINUED = [TWO_JOBS.replace(f"          bun-version: '{pinned}'\n", f"          bun-version: {value}\n", 1)
             for value in (f"{pinned}\n            invalid", f"{pinned} invalid", f"'{pinned}\n            x'")]
OTHER_FIRST = ("jobs:\n"
               "  other:\n    runs-on: ubuntu-latest\n    steps:\n"
               f"      - uses: {SETUP_BUN}\n        with:\n          bun-version: '9.9.9'\n"
               "  gen3:\n    runs-on: ubuntu-latest\n    steps:\n      - uses: actions/checkout@v4\n"
               f"      - name: Set up Bun\n        uses: {SETUP_BUN}\n        with:\n          bun-version: '{pinned}'\n")
quotings = {q or "none": (ci_bun(repinned(TWO_JOBS, f"{q}{pinned}{q}")), ci_bun(repinned(TWO_JOBS, f"{q}0.0.0{q}")))
            for q in ("'", '"', "")}


# The pin above is the workflow's word for the Bun of the gen3 job, checked for drift, and no proof of it: the Bun the
# check runs on is compared with the image's by check_local.sh itself, which stops on another (the stand-in Bun 0.0.0
# of the HEALTH_WAIT checks). So the gen3 job runs check_local.sh, from gen3/scoring, in a step of its own with no
# condition: a step that could be skipped proves nothing (CodeRabbit #321). Controls: the step gone, or under an `if:`
# a line of a step's `run` that runs the check: `bash check_local.sh`, after the variables set for it alone, as the
# command, not in a comment nor as another command's words (CodeRabbit #321)
LOCAL_CHECK_RUN = "bash check_local.sh"
# ... run by a shell that runs the step's script: the runner's default, bash or sh, or such a shell given the script's
# path ({0}) with options alone. "shell: echo {0}" printed the script's path, ran no check and succeeded, on the step,
# or as the job's or the workflow's default (CodeRabbit #321, round 46). The options those of the runner's own lines
# (bash --noprofile --norc -eo pipefail {0}, sh -e {0}) and of their kind alone: -e, -u, -x, and -o with errexit,
# nounset, xtrace or pipefail. Any option passed: "bash -n {0}" and "bash -o noexec {0}" read the script and ran none
# of it, and the step succeeded (CodeRabbit #321, round 48)
_SHELL_FLAGS = r"-[eux]+"
_SHELL_SET_O = r"-[eux]*o\s+(?:errexit|nounset|xtrace|pipefail)"
SCRIPT_SHELL_RE = re.compile(rf"(?:bash|sh)(?:\s+(?:{_SHELL_SET_O}|{_SHELL_FLAGS}|--noprofile|--norc))*\s+\{{0\}}")


def runs_script(shell):
    """Whether a step's effective `shell` (None for none given) runs its `run` as a script of shell commands."""
    return shell is None or shell in ("bash", "sh") or (isinstance(shell, str)
                                                        and SCRIPT_SHELL_RE.fullmatch(shell.strip()) is not None)


def shell_of(workflow, job, step):
    """The shell a step runs in: its own, else its job's default (defaults.run.shell), else the workflow's; None for
    none."""
    for where in (step, (job.get("defaults") or {}).get("run") or {},
                  (workflow.get("defaults") or {}).get("run") or {}):
        if isinstance(where, dict) and "shell" in where:
            return where["shell"]
    return None


def runs_local_check(workflow):
    """Whether the gen3 job of `workflow` runs check_local.sh from gen3/scoring in a step of its own with no `if:`: its
    whole `run` is that command (LOCAL_CHECK_RUN), and the log is named under its `env` (SCORING_LOG). A step whose
    `run` held the words in a comment passed (CodeRabbit #321), and so did one with the command inside a shell
    `if false; then ... fi`, which runs no check and succeeds: any line was read (CodeRabbit #321, round 42). Nor may
    the step, or the job, go on past a failure (`continue-on-error`, unless false): the step's failure then left the
    job, or the run, a success (CodeRabbit #321, round 45). Nor may it run in a shell that does not run its script
    (runs_script, shell_of) (CodeRabbit #321, round 46). Nor may the job have an `if:` of its own: GitHub skips a job
    whose condition is false, and its step, unchanged, ran no check (CodeRabbit #321, round 50)."""
    if yaml is None:
        return False
    try:
        whole = yaml.safe_load(workflow) or {}
    except yaml.YAMLError:   # noqa: silent — no step read: the check fails
        return False
    jobs = whole.get("jobs") or {}
    job = jobs.get("gen3") or {}
    if not isinstance(job, dict) or job.get("continue-on-error", False) is not False or "if" in job:
        return False
    steps = job.get("steps") or []
    return any(isinstance(step, dict) and "if" not in step and step.get("working-directory") == "gen3/scoring"
               and step.get("continue-on-error", False) is False
               and isinstance(step.get("run"), str) and step["run"].strip() == LOCAL_CHECK_RUN
               and isinstance(step.get("env"), dict) and isinstance(step["env"].get("SCORING_LOG"), str)
               and step["env"]["SCORING_LOG"].strip() != "" and runs_script(shell_of(whole, job, step))
               for step in steps)


# The live workflow runs it; the controls change a workflow of the test's own, whatever the live step is named: a
# renamed step failed the check, which looked for its name (CodeRabbit #321, round 41). A step skipped (`if: false`),
# the command in a comment with its words kept, the words as another command's, no command, the command inside a shell
# `if false; then ... fi` (CodeRabbit #321, round 42), beside another command, or with the log named on its line and
# none under env, runs no check or not as the step's whole work; the step renamed, or its `run` a block holding the
# command alone, runs it
LOCAL_RUN = "        run: bash check_local.sh\n"
OWN_STEP = ("jobs:\n  gen3:\n    runs-on: ubuntu-latest\n    steps:\n"
            "      - name: Packages\n        working-directory: gen3/scoring\n"
            "        run: bun install --frozen-lockfile --production\n"
            "      - name: Check\n        working-directory: gen3/scoring\n"
            "        env:\n          SCORING_LOG: ${{ runner.temp }}/scoring.log\n" + LOCAL_RUN)
block_run = lambda *lines: "        run: |\n" + "".join(f"          {line}\n" for line in lines)   # noqa: E731
NO_ENV = OWN_STEP.replace("        env:\n          SCORING_LOG: ${{ runner.temp }}/scoring.log\n", "")
local_check_ok = (runs_local_check(WORKFLOW) and runs_local_check(OWN_STEP)
                  and runs_local_check(OWN_STEP.replace("- name: Check", "- name: Another name"))
                  and runs_local_check(OWN_STEP.replace(LOCAL_RUN, block_run("bash check_local.sh")))
                  and not runs_local_check(OWN_STEP.replace("- name: Check\n", "- name: Check\n        if: false\n"))
                  and not runs_local_check(OWN_STEP.replace(LOCAL_RUN, block_run("# bash check_local.sh", "true")))
                  and not runs_local_check(OWN_STEP.replace(LOCAL_RUN, "        run: echo bash check_local.sh\n"))
                  and not runs_local_check(OWN_STEP.replace(LOCAL_RUN, "        run: 'true'\n"))
                  and not runs_local_check(OWN_STEP.replace(LOCAL_RUN, block_run("if false; then",
                                                                                  "  bash check_local.sh", "fi")))
                  and not runs_local_check(OWN_STEP.replace(LOCAL_RUN, block_run(
                      "bun install --frozen-lockfile --production", "bash check_local.sh")))
                  and not runs_local_check(NO_ENV) and NO_ENV != OWN_STEP
                  and not runs_local_check(NO_ENV.replace(LOCAL_RUN, block_run(
                      'SCORING_LOG="$RUNNER_TEMP/scoring.log" bash check_local.sh')))
                  # ... and a step, or a job, that goes on past the check's failure, its command, folder and log as
                  # the step's above (CodeRabbit #321, round 45); control: one that says it does not, false
                  and not runs_local_check(OWN_STEP + "        continue-on-error: true\n")
                  # ... and a job with a condition of its own, false or any, which GitHub can skip whole (CodeRabbit
                  # #321, round 50)
                  and not runs_local_check(OWN_STEP.replace("    runs-on: ubuntu-latest\n",
                                                            "    if: false\n    runs-on: ubuntu-latest\n"))
                  and not runs_local_check(OWN_STEP.replace("    runs-on: ubuntu-latest\n",
                                                            "    if: ${{ github.event_name == 'push' }}\n"
                                                            "    runs-on: ubuntu-latest\n"))
                  and not runs_local_check(OWN_STEP + "        continue-on-error: ${{ always() }}\n")
                  and not runs_local_check(OWN_STEP.replace(
                      "    runs-on: ubuntu-latest\n", "    runs-on: ubuntu-latest\n    continue-on-error: true\n"))
                  and runs_local_check(OWN_STEP + "        continue-on-error: false\n")
                  # ... and a step run by a shell that does not run its script, its own or a default of its job or of
                  # the workflow (CodeRabbit #321, round 46); controls: bash, sh, the runner's own bash line, and the
                  # step's bash over a default that does not run it
                  and not any(runs_local_check(OWN_STEP + f"        shell: {sh}\n")
                              for sh in ("echo {0}", "python", "pwsh", "cat {0}", "bash -c true {0}",
                                         # ... and one that reads the script and runs none of it (CodeRabbit #321,
                                         # round 48)
                                         "bash -n {0}", "bash -o noexec {0}", "sh -n {0}", "bash -en {0}",
                                         "bash -eo noexec {0}", "bash -e -n {0}", "bash -eno pipefail {0}"))
                  and not runs_local_check(OWN_STEP.replace(
                      "    runs-on: ubuntu-latest\n", "    runs-on: ubuntu-latest\n    defaults:\n      run:\n"
                      "        shell: echo {0}\n"))
                  and not runs_local_check("defaults:\n  run:\n    shell: echo {0}\n" + OWN_STEP)
                  and all(runs_local_check(OWN_STEP + f"        shell: {sh}\n")
                          for sh in ("bash", "sh", "bash --noprofile --norc -eo pipefail {0}", "bash -e {0}",
                                     "sh -e {0}", "bash -eux -o pipefail {0}"))
                  and runs_local_check("defaults:\n  run:\n    shell: echo {0}\n" + OWN_STEP + "        shell: bash\n")
                  and runs_local_check(OWN_STEP.replace("    runs-on: ubuntu-latest\n",
                                                        "    runs-on: ubuntu-latest\n    continue-on-error: false\n")))
print(f"the Bun the gen3 job checks the service on compared with the image's by check_local.sh, which the job runs "
      f"in a step that cannot be skipped: {local_check_ok}")
pins_ok = (yaml is not None and ci_bun(WORKFLOW) == [pinned]
           and [ci_bun(c) for c in CONTINUED] == [[f"{pinned} invalid"], [f"{pinned} invalid"], [f"{pinned} x"]]
           and all(c != TWO_JOBS for c in CONTINUED) and UNREAD != TWO_JOBS and ci_bun(UNREAD) == []
           and all(v == ([pinned], ["0.0.0"]) for v in quotings.values())
           and len({repinned(TWO_JOBS, f"{q}0.0.0{q}") for q in ("'", '"', "")} - {TWO_JOBS}) == 3
           and ci_bun(TWO_JOBS) == [pinned] and ci_bun(repinned(TWO_JOBS, "'0.0.0'")) == ["0.0.0"]
           and "bun-version: '9.9.9'" in repinned(TWO_JOBS, "'0.0.0'")
           and FLOW != TWO_JOBS and ci_bun(FLOW) == [pinned] and ci_bun(repinned(FLOW, "'0.0.0'")) == ["0.0.0"]
           and FLOW_BESIDE != TWO_JOBS and ci_bun(FLOW_BESIDE) == [pinned]
           and ci_bun(repinned(FLOW_BESIDE, "0.0.0")) == ["0.0.0"]
           and NAMED != TWO_JOBS and ci_bun(NAMED) == [pinned] and ci_bun(repinned(NAMED, "0.0.0")) == ["0.0.0"]
           and "bun-version: '9.9.9'" in repinned(NAMED, "0.0.0")
           and all(h != TWO_JOBS and ci_bun(h) == [pinned] and ci_bun(repinned(h, "0.0.0")) == ["0.0.0"]
                   and "bun-version: '9.9.9'" in repinned(h, "0.0.0") for h in HEADER_COMMENTED)
           and ci_bun(ANCHORED) == [pinned] and ANCHOR_CHANGED != ANCHORED and ci_bun(ANCHOR_CHANGED) == ["0.0.0"]
           and ci_bun(OTHER_FIRST) == [pinned] and ci_bun(repinned(OTHER_FIRST, "0.0.0")) == ["0.0.0"]
           and "bun-version: '9.9.9'" in repinned(OTHER_FIRST, "0.0.0")
           and all(q != TWO_JOBS and ci_bun(q) == [] and repinned(q, "0.0.0") == q for q in IN_QUOTES)
           and all(c != TWO_JOBS and ci_bun(c) == [pinned] and ci_bun(repinned(c, "0.0.0")) == ["0.0.0"]
                   for c in COMPACT)
           and all(m != TWO_JOBS and ci_bun(m) == [pinned] and ci_bun(repinned(m, "0.0.0")) == ["0.0.0"]
                   and "bun-version: '9.9.9'" in repinned(m, "0.0.0") for m in MULTILINE)
           and all(q != TWO_JOBS and ci_bun(q) == [pinned] and ci_bun(repinned(q, "'0.0.0'")) == ["0.0.0"]
                   for q in QUOTED_KEYS)
           and all(c != TWO_JOBS and ci_bun(c) == [pinned] and ci_bun(repinned(c, "0.0.0")) == ["0.0.0"]
                   and "bun-version: '9.9.9'" in repinned(c, "0.0.0") for c in COMMENTED)
           and NAME_HOLDS_PIN != TWO_JOBS and ci_bun(NAME_HOLDS_PIN) == ["0.0.0"]
           and NESTED_VALUE != TWO_JOBS and ci_bun(NESTED_VALUE) == [pinned])
print(f"the image's Bun, {pinned}, the one the gen3 job pins ({', '.join(ci_bun(WORKFLOW))}), "
      f"whatever another job pins, the order of the step's keys, the form of its input, its key's quoting or a step "
      f"name that holds the pin ({ci_bun(NAME_HOLDS_PIN)} read beside one), a flow mapping read entry by entry "
      f"({[ci_bun(q) for q in IN_QUOTES]} from quoted values, {[ci_bun(c) for c in COMPACT]} from compact keys, "
      f"{[ci_bun(m) for m in MULTILINE]} over several lines, {[ci_bun(c) for c in COMMENTED]} beside comments), "
      f"the job's header with a comment or its key in quotes ({[ci_bun(h) for h in HEADER_COMMENTED]}), a pin "
      f"named by an alias ({ci_bun(ANCHORED)}, its anchor changed {ci_bun(ANCHOR_CHANGED)}), the whole scalar of a "
      f"value continued or with a space ({[ci_bun(c) for c in CONTINUED]}), none from a workflow the parser cannot "
      f"read ({ci_bun(UNREAD)}), and a pin changed to 0.0.0 read as one in each quoting ({quotings}): {pins_ok}"
      + ("" if yaml is not None else f" (PyYAML is not installed for {sys.executable}: {PYYAML_HINT})"))
# The verdict itself, on given times: an answer read whole after the deadline does not count, also one read before
# the timer cut the request (its signal a moment late), which no stand-in can time; one read by it counts, an error
# status is tried again, and no answer is tried again before the deadline and given up after it (CodeRabbit #321)
D = 1000.0
verdicts = {(D + 0.1, 200, D + 0.1): LATE, (D, 200, D): ANSWERED, (D - 0.1, 204, D): ANSWERED,
            (D - 0.1, 503, D): AGAIN, (None, None, D - 1): AGAIN, (None, None, D): OUT_OF_TIME}
verdict_ok = all(health_probe.verdict(done, status, D, now) == want for (done, status, now), want in verdicts.items())
# ... and against the request's cutoff, before the deadline: an answer recorded after it is tried again, one by it
# counts, and one after the deadline is late whatever the cutoff (CodeRabbit #321)
E = D - 1.0
cutoffs = {(E + 0.5, 200, E + 0.5): AGAIN, (E, 200, E): ANSWERED, (E - 0.1, 200, E): ANSWERED,
           (D + 0.1, 200, D + 0.1): LATE}
verdict_ok = verdict_ok and all(health_probe.verdict(done, status, D, now, E) == want
                                for (done, status, now), want in cutoffs.items())
print(f"the verdict on given times: {verdict_ok}")


# Every request of the cases asked for /health, the probe's own and check_local.sh's: no stand-in met another path,
# and every controlled connection was asked GET /health. Controls: each stand-in refuses another path (404) and names
# it, and a controlled probe given /ready is seen asking for it (CodeRabbit #321)
strays_later, controlled_asked = STRAY[len(strays_before) + len(counted_controls):], list(CONTROLLED_ASKED)
standin_control = asked(server.server_address[1], "/ready")
controlled(1000.0, 1001.0, path="/ready")
paths_ok = (strays_before == [] and strays_later == [] and len(controlled_asked) > 0
            and set(controlled_asked) == {("GET", HEALTH)} and counted_controls + [standin_control] == [404, 404, 404]
            and STRAY == [("Counted", "/ready"), ("Shared", "/health?x=1"), ("StandIn", "/ready")]
            and CONTROLLED_ASKED[len(controlled_asked):] == [("GET", "/ready")])
print(f"every request a stand-in or a controlled connection took was GET /health ({len(controlled_asked)} controlled), "
      f"another path refused and named: {paths_ok}")
server.shutdown()
server.server_close()
# A refused connection is tried again, well before the deadline: the port is one this test holds, bound with nothing
# listening, until the probe has ended, so no other process can take it meanwhile, as the stand-in's could once it was
# closed; and the wait is taken at the probe's start, so a probe the machine starts late still connects (CodeRabbit #321)
held = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
try:
    held.bind(("127.0.0.1", 0))
    cases["a refused connection is tried again"] = (run(held.getsockname()[1], {"mode": "answer"}, at_start=True,
                                                        settle=False),
                                                    lambda rc, late, reached: rc == AGAIN and late < 0)
finally:
    held.close()
# check_service.py's /health read takes the service's own answer: a redirect is refused with its status, not followed
# to the page it names, and a 2xx answer is read; on 9798d57 a /health that sent the check to /ready passed with that
# page's answer (CodeRabbit #321, round 41). Its call() and opener, taken from the file, run against a stand-in
class Redirecting(http.server.BaseHTTPRequestHandler):
    asked = []

    def log_message(self, *args):
        return

    def do_GET(self):
        type(self).asked.append(self.path)
        if self.path == "/health":
            self.send_response(302)
            self.send_header("Location", "/ready")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = b'{"ok": true, "from": "' + self.path.encode() + b'"}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@contextlib.contextmanager
def loopback_direct():
    """no_proxy (and NO_PROXY) with 127.0.0.1 and localhost in it for the block, as it was after: an opener of
    check_service.py built and used in the block sends a request for a stand-in on this machine to it, not to an
    http_proxy the developer set without that exemption (CodeRabbit #321, round 44). check_service.py run on its own,
    against the service, reads the environment as it is."""
    saved = {k: os.environ.get(k) for k in ("no_proxy", "NO_PROXY")}
    for k, v in saved.items():
        os.environ[k] = ",".join(x for x in (v, "127.0.0.1", "localhost") if x)
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def check_call(direct=True):
    """check_service.py's NoRedirect, OPENER and call(), run from its source against a stand-in that sends /health to
    /ready, the loopback off any proxy (loopback_direct) unless `direct` is false: (what call("/health") gives or the
    HTTP status it raises, the paths it asked, what call("/ready") gives, the parts taken from the file)."""
    import ast
    import json
    import urllib.error
    import urllib.request
    with open(os.path.join(HERE, "check_service.py"), encoding="utf-8") as fh:
        tree = ast.parse(fh.read())
    wanted = [n for n in tree.body
              if (isinstance(n, (ast.ClassDef, ast.FunctionDef)) and n.name in ("NoRedirect", "call"))
              or (isinstance(n, ast.Assign) and [t.id for t in n.targets if isinstance(t, ast.Name)] == ["OPENER"])]
    Redirecting.asked = []
    stand_in = Server(("127.0.0.1", 0), Redirecting)
    threading.Thread(target=stand_in.serve_forever, daemon=True).start()
    scope = {"json": json, "urllib": urllib, "URL": f"http://127.0.0.1:{stand_in.server_address[1]}"}
    try:
        with loopback_direct() if direct else contextlib.nullcontext():
            exec(compile(ast.Module(body=wanted, type_ignores=[]), "check_service.py", "exec"), scope)
            try:
                got = scope["call"]("/health")
            except urllib.error.HTTPError as e:
                got = e.code
            return got, list(Redirecting.asked), scope["call"]("/ready"), len(wanted)
    finally:
        stand_in.shutdown()
        stand_in.server_close()


redirect_got, redirect_asked, ready_got, taken = check_call()
redirect_ok = (redirect_got == 302 and redirect_asked == ["/health"]
               and ready_got == {"ok": True, "from": "/ready"} and taken == 3)
print(f"check_service.py's /health read refuses a redirect, and reads a 200: {redirect_ok}")


# ... and its POSTs to /score take the service's own status too: a 303 to a page that scores is that 303, not the
# page's 200; on c3217d6 answered(), status() and replied() followed it (CodeRabbit #321, round 43). Controls: a 200
# and a 400 of /score itself are read as before
class Posted(http.server.BaseHTTPRequestHandler):
    asked = []

    def log_message(self, *args):
        return

    def answer(self, code, body, **headers):
        self.send_response(code)
        for k, v in dict(headers, **{"Content-Length": str(len(body))}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        type(self).asked.append(("GET", self.path))
        self.answer(200, b'{"eligible": true, "from": "' + self.path.encode() + b'"}')

    def do_POST(self):
        sent = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        type(self).asked.append(("POST", self.path))
        if b"away" in sent:
            self.answer(303, b"", Location="/scored")
        elif b"empty" in sent:   # a 2xx with no body (CodeRabbit #321, round 48)
            self.send_response(204)
            self.end_headers()
        elif b"bad" in sent:
            self.answer(400, b'{"error": "bad seq"}')
        else:
            self.answer(200, b'{"eligible": true}')


def parts_of_check(names, scope):
    """The functions, classes and assignments of check_service.py named `names`, run from its source in `scope`: how
    many were taken."""
    import ast
    with open(os.path.join(HERE, "check_service.py"), encoding="utf-8") as fh:
        tree = ast.parse(fh.read())
    def named(n):
        if isinstance(n, (ast.ClassDef, ast.FunctionDef)):
            return [n.name]
        return [t.id for t in n.targets if isinstance(t, ast.Name)] if isinstance(n, ast.Assign) else []

    wanted = [n for n in tree.body if any(x in names for x in named(n))]
    exec(compile(ast.Module(body=wanted, type_ignores=[]), "check_service.py", "exec"), scope)
    return len(wanted)


def check_posts():
    """check_service.py's answered(), status() and replied() against a stand-in whose /score sends a body naming "away"
    to /scored with a 303, the loopback off any proxy (loopback_direct): (what each gives for that body, for a body of
    a 200 and of a 400, and of a 204 with no body, the requests made). The 204's answer is None, its status said: its
    empty body read as JSON stopped check_service.py on a JSONDecodeError before its report (CodeRabbit #321, round
    48)."""
    import json
    import urllib.error
    import urllib.request
    Posted.asked = []
    stand_in = Server(("127.0.0.1", 0), Posted)
    threading.Thread(target=stand_in.serve_forever, daemon=True).start()
    scope = {"json": json, "urllib": urllib, "URL": f"http://127.0.0.1:{stand_in.server_address[1]}"}
    try:
        with loopback_direct():
            taken = parts_of_check(("NoRedirect", "OPENER", "CLOSED", "body_bytes", "answer_of", "answered", "status",
                                    "replied"), scope)
            got = [(scope["answered"](body), scope["status"](json.dumps(body).encode()),
                    scope["replied"](json.dumps(body).encode()))
                   for body in ({"go": "away"}, {}, {"bad": 1}, {"empty": 1})]
        return got, list(Posted.asked), taken
    finally:
        stand_in.shutdown()
        stand_in.server_close()


posts_got, posts_asked, posts_taken = check_posts()
posts_ok = (posts_got == [((303, None), 303, (303, None)),
                          ((200, {"eligible": True}), 200, (200, {"eligible": True})),
                          ((400, None), 400, (400, None)),
                          ((204, None), 204, (204, None))]
            and posts_asked == [("POST", "/score")] * 12 and posts_taken == 8)
print(f"check_service.py's POSTs to /score refuse a redirect, and read a 200, a 400 and a 204 with no body: {posts_ok}")



# ... and its check of a chunked body that never ends (stalled_status): a service that answers 413 as the 20,001st byte
# is read gives 413, and one that reads to the body's end first, as the service did on 2a16ea4 (req.arrayBuffer()),
# gives no answer within the wait, None (CodeRabbit #321, round 49)
class Chunked(http.server.BaseHTTPRequestHandler):
    """A stand-in /score that reads a chunked body: answering 413 once more than 20,000 bytes are read (`early`), or
    reading to the body's end first, which never comes, then nothing. Served at `route` alone: any other path gets 404
    at once. `late`: the 413's status line at once, then each header 0.6 s after the one before, the answer whole past
    a wait of 1 s (CodeRabbit #321, round 51). A CONNECT, as a proxy gets one, is noted in `tunnels`, then refused, and
    the Proxy-Authorization of each POST in `logins`."""
    early = True
    late = False
    route = "/score"
    tunnels = []
    logins = []
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        return

    def do_CONNECT(self):
        type(self).tunnels.append(self.path)
        self.send_response(502)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()

    def do_POST(self):
        type(self).logins.append(self.headers.get("Proxy-Authorization"))
        if self.path != type(self).route:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            return
        size = 0
        while True:
            line = self.rfile.readline()
            if not line:   # the client went, the body never ended: no answer
                return
            n = int(line.strip() or b"0", 16)
            if n == 0:
                break
            size += len(self.rfile.read(n))
            self.rfile.readline()
            if type(self).early and size > 20_000:
                break
        body = b'{"error": "body too large"}'
        if type(self).late:
            for piece in (b"HTTP/1.1 413 Payload Too Large\r\n", b"Content-Type: application/json\r\n",
                          b"Content-Length: %d\r\n" % len(body), b"Connection: close\r\n", b"\r\n" + body):
                self.wfile.write(piece)
                self.wfile.flush()
                time.sleep(0.6)
            return
        self.send_response(413)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)


def stalled_against(early, base="", late=False, url=None, proxies=None, took=None):
    """check_service.py's stalled_status(20,001), its wait 1 s, against a Chunked stand-in served under `base`, the
    service's URL ending there (or `url`, the stand-in then the proxy that `proxies`, {"http_proxy": "{stand_in}"} and
    the like, names): (what it gave, how many of its parts were taken). The seconds it took are added to `took`."""
    import base64
    import io
    import socket
    import urllib.parse
    import urllib.request
    Chunked.early, Chunked.late, Chunked.route = early, late, base + "/score"
    stand_in = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Chunked)
    threading.Thread(target=stand_in.serve_forever, daemon=True).start()
    at = f"127.0.0.1:{stand_in.server_address[1]}"
    scope = {"http": http, "urllib": urllib, "base64": base64, "time": time, "io": io, "socket": socket,
             "CLOSED": "closed", "URL": url or f"http://{at}{base}"}
    if url:
        Chunked.route = url + "/score"   # a proxy is asked for the whole URL
    names = ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "no_proxy", "NO_PROXY")
    saved = {k: os.environ.pop(k, None) for k in names}
    os.environ.update({k: v.format(stand_in=at) for k, v in (proxies or {}).items()})
    try:
        taken = parts_of_check(("stalled_connection", "_Until", "stalled_status"), scope)
        started = time.monotonic()
        try:
            return scope["stalled_status"](20_001, wait=1), taken
        except OSError as e:   # noqa: silent — a tunnel the stand-in refused: what it gave, for the check to read
            return type(e).__name__, taken
        finally:
            if took is not None:
                took.append(time.monotonic() - started)
    finally:
        for k in names:
            os.environ.pop(k, None)
        os.environ.update({k: v for k, v in saved.items() if v is not None})
        stand_in.shutdown()
        stand_in.server_close()


import urllib   # noqa: E402   the package, its parse module imported where it is used
# ... sent under the service's own path, as the other checks send theirs (URL + "/score"): a service behind
# "/gen3" got it at "/score" (CodeRabbit #321, round 50)
late_took = []
stalled_seen = {"early": stalled_against(True), "waits": stalled_against(False),
                "under a path": stalled_against(True, "/gen3"),
                # ... an answer past the wait is none, its headers come in pieces closer than the wait or not: each
                # read within the socket's timeout, the 413 1.8 s late passed (CodeRabbit #321, round 51)
                "late": stalled_against(True, late=True, took=late_took),
                # ... and sent through the proxy every other check takes (OPENER): an HTTP service's whole URL asked of
                # the proxy (here the stand-in), an HTTPS one reached through the tunnel the proxy opens, a user and
                # password in the proxy's URL sent; a service the proxy rules leave out (no_proxy) asked directly.
                # Sent straight to the service, one behind HTTPS_PROXY alone failed this check (CodeRabbit #321, round
                # 51)
                "proxied": stalled_against(True, url="http://service.invalid/gen3",
                                           proxies={"http_proxy": "http://user:secret@{stand_in}"}),
                "bypassed": stalled_against(True, proxies={"http_proxy": "http://proxy.invalid:9",
                                                           "no_proxy": "127.0.0.1"}),
                # ... the proxy's rules read for the host and its port, as urllib reads them: a NO_PROXY entry of
                # host:port sent this check through the proxy, where it takes every other check straight to the
                # service (CodeRabbit #321, round 52)
                "bypassed by port": stalled_against(True, proxies={"http_proxy": "http://proxy.invalid:9",
                                                                   "no_proxy": "{stand_in}"})}
Chunked.tunnels.clear()
tunneled = stalled_against(True, url="https://service.invalid/gen3", proxies={"https_proxy": "http://{stand_in}"})
# ... and the late answer refused at the wait's end, not once all of it has come: its headers 0.6 s apart, the last of
# them 2.4 s in, each read within the socket's timeout (CodeRabbit #321, round 52)
posts_ok = posts_ok and stalled_seen == {"early": (413, 3), "waits": (None, 3), "under a path": (413, 3),
                                         "late": (None, 3), "proxied": (413, 3), "bypassed": (413, 3),
                                         "bypassed by port": (413, 3)} and late_took and late_took[0] < 1.8
posts_ok = (posts_ok and tunneled == ("OSError", 3) and Chunked.tunnels == ["service.invalid:443"]
            and Chunked.logins.count("Basic dXNlcjpzZWNyZXQ=") == 1 and Chunked.logins.count(None) == 6)


# ... and the answer read through _Until to its end once the connection is closed: its reader holds the socket open, as
# socket.makefile() counts its readers. Uncounted, the close() that http.client makes once the headers say "close"
# closed the socket under the reader, and the body that came after the headers was not read (EBADF). Control: a reader
# that does not count the socket loses that body (CodeRabbit #321, round 52)
class ClosingAnswer(http.server.BaseHTTPRequestHandler):
    """An answer that closes its connection, its body sent 0.1 s after its headers."""

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", "9")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.flush()
        time.sleep(0.1)
        self.wfile.write(b"whole-ans")

    def log_message(self, *args):
        pass


def read_through(wrap):
    """The body of ClosingAnswer's answer read through the socket wrapper `wrap`(sock, until), or the error's name."""
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ClosingAnswer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
    try:
        conn.connect()
        conn.sock = wrap(conn.sock, time.monotonic() + 5)
        conn.request("GET", "/")
        return conn.getresponse().read()
    except OSError as e:   # noqa: silent — the read that failed is what this case reports
        return type(e).__name__
    finally:
        conn.close()
        server.shutdown()
        server.server_close()


def reader_scope():
    """check_service.py's _Until, taken from its source, and how many parts were taken."""
    import io
    import socket
    scope = {"io": io, "socket": socket, "time": time}
    return scope, parts_of_check(("_Until",), scope)


until_scope, until_taken = reader_scope()


class Uncounted(until_scope["_Until"]):
    def makefile(self, mode="rb", *args, **kwargs):
        import io
        import socket
        return io.BufferedReader(socket.SocketIO(self, "rb"))


read_whole = {"counted": read_through(until_scope["_Until"]), "uncounted": read_through(Uncounted)}
posts_ok = posts_ok and until_taken == 1 and read_whole == {"counted": b"whole-ans", "uncounted": "OSError"}
print(f"check_service.py's stalled check reads an answer to its end once its connection is closed, its reader holding "
      f"the socket open: {read_whole}")


# ... and what the check says of it: 413 counted once is sound; a connection closed is no 413 there, the client
# waiting for the answer, and a service that counted the body and closed passed (CodeRabbit #321, round 50)
def stalled_said():
    """check_service.py's stalled_failure() of 413 counted once, of a connection closed counted once, and of 413 not
    counted: None, or whether it says what it got."""
    scope = {"CLOSED": "closed"}
    parts_of_check(("COUNTS", "only_moved", "stalled_failure"), scope)
    counted, uncounted = scope["only_moved"](bad_request=1), scope["only_moved"]()
    said = [scope["stalled_failure"](s, m) for s, m in ((413, counted), ("closed", counted), (413, uncounted))]
    return [x if x is None else "got closed" in x or "got 413" in x for x in said]


posts_ok = posts_ok and stalled_said() == [None, True, True]
print(f"check_service.py's check of a chunked body that never ends reads a 413 sent as its 20,001st byte is read, and "
      f"no answer from a service that waits for its end: {stalled_seen}")


# ... and a connection closed while the body is still sent, or before the answer: status() and replied() both give
# CLOSED. The service stops reading a chunked body at its 20,001st byte, so a client still sending the rest may meet
# its closed connection, not its 413: a run on a busy machine got [413, 'closed'] for a sound service, and replied(),
# which the bodies at the limit use, raised for the same race on 2a16ea4 (round 49)
class Closing(http.server.BaseHTTPRequestHandler):
    """A stand-in /score that resets the connection (SO_LINGER 0) and answers nothing: as soon as the request's head
    is read, the body still being sent, or once the whole body is read (`drains`), as the answer is waited for."""
    drains = False
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        return

    def do_POST(self):
        if type(self).drains and self.headers.get("transfer-encoding", "").lower() == "chunked":
            while (n := int(self.rfile.readline().strip() or b"0", 16)) > 0:
                self.rfile.read(n)
                self.rfile.readline()
            self.rfile.readline()
        elif type(self).drains:
            self.rfile.read(int(self.headers.get("content-length") or 0))
        self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        self.close_connection = True   # closed as the handler finishes: a reset


def closing_against(drains, size):
    """check_service.py's status() and replied() against a Closing stand-in, a body of `size` bytes sent chunked and
    then with its length: (what each gave, or the name of what it raised, in that order; how many parts were taken)."""
    import urllib.error
    import urllib.request
    Closing.drains = drains
    stand_in = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Closing)
    threading.Thread(target=stand_in.serve_forever, daemon=True).start()
    scope = {"json": json, "urllib": urllib, "URL": f"http://127.0.0.1:{stand_in.server_address[1]}"}
    try:
        with loopback_direct():
            taken = parts_of_check(("NoRedirect", "OPENER", "CLOSED", "body_bytes", "answer_of", "answered", "status",
                                    "replied"), scope)
            got = []
            for data in (lambda: iter([b"x" * 4096] * (size // 4096)), lambda: b"x" * size):
                for call in ("status", "replied"):
                    try:
                        got.append(scope[call](data()))
                    except OSError as e:   # what replied() raised on 2a16ea4 (a URLError is an OSError), named
                        got.append(type(e).__name__)
        return got, taken
    finally:
        stand_in.shutdown()
        stand_in.server_close()


# 16 MiB, more than the loopback's buffers hold, so the reset comes while the body is sent; 200 KiB read whole first,
# so it comes while the answer is read
closing_seen = {"sending": closing_against(False, 16 << 20), "answering": closing_against(True, 200 << 10)}
closing_ok = all(got == ["closed", ("closed", None)] * 2 and taken == 8 for got, taken in closing_seen.values())
posts_ok = posts_ok and closing_ok
print(f"check_service.py's POSTs give a connection closed while the body is sent, or before the answer, as closed: "
      f"{ {k: got for k, (got, _) in closing_seen.items()} }")


@contextlib.contextmanager
def proxied():
    """http_proxy (and HTTP_PROXY) a port of this machine that refuses connections, and no no_proxy, for the block, as
    they were after: a developer's proxy without the loopback exemption, as a request for a stand-in would meet it."""
    keys = ("http_proxy", "HTTP_PROXY", "no_proxy", "NO_PROXY")
    saved = {k: os.environ.get(k) for k in keys}
    with socket.socket() as dead:   # bound, never listening: a connection to it is refused
        dead.bind(("127.0.0.1", 0))
        for k in keys[2:]:
            os.environ.pop(k, None)
        os.environ["http_proxy"] = os.environ["HTTP_PROXY"] = f"http://127.0.0.1:{dead.getsockname()[1]}"
        try:
            yield
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


# ... and the two read the stand-ins directly with an http_proxy set and no exemption for the loopback, as a
# developer's environment can have it, and leave the environment as it was; on 53719ef the opener sent their requests
# to the proxy (CodeRabbit #321, round 44). Control: the opener built and used there without the exemption meets the
# proxy, which refuses it
import urllib.error  # noqa: E402
before_env = {k: os.environ.get(k) for k in ("http_proxy", "HTTP_PROXY", "no_proxy", "NO_PROXY")}
with proxied():
    proxied_call, proxied_posts = check_call(), check_posts()
    try:
        undirected = check_call(direct=False)
    except urllib.error.URLError as e:   # noqa: silent — the refusal is what the control reads
        undirected = type(e).__name__
proxy_ok = (proxied_call == (redirect_got, redirect_asked, ready_got, taken)
            and proxied_posts == (posts_got, posts_asked, posts_taken) and undirected == "URLError"
            and before_env == {k: os.environ.get(k) for k in before_env})
print(f"check_service.py's reads of the stand-ins reach them past an http_proxy with no loopback exemption: "
      f"{proxy_ok}")


# ... and its checks of its own comparisons and counts run on made-up manifests and counts, whatever the service's:
# with "models": {} its first model raised IndexError, and an errors count of "0" a TypeError, before the failures
# they come from were said (CodeRabbit #321, round 43). Controls: a comparison that takes false for 0, and a count
# check that passes anything, are caught
def own_checks(**stand_ins):
    """check_service.py's comparison_problems() and counts_check_problems(), run from its source with nothing of the
    service's to read, the parts of `stand_ins` put in place of its own: what each gives."""
    scope = {}
    parts_of_check(("SHARED", "SHARED_MODEL", "json_type", "model_map", "same_json", "manifest_differences",
                    "comparison_problems", "COUNTS", "counted", "counts_wrong", "counts_check_problems"), scope)
    scope.update(stand_ins)
    return scope["comparison_problems"](), scope["counts_check_problems"]()


own_ok = (own_checks() == ([], [])
          and any("takes a Boolean" in x for x in own_checks(same_json=lambda a, b: a == b)[0])
          and own_checks(counts_wrong=lambda *a: False)[1] != [])
# ... and its read of /health: a list of models with an item that is no name, None say, is a wrong answer, where
# sorted() stopped the check on a TypeError; an answer without the four counts is wrong too, and its counts read as
# none, said once however often read, where indexing it by "counts" stopped the check on a KeyError before it said
# anything (CodeRabbit #321, round 44). Controls: the answer the README promises passes, its counts read as they are
def health_checks(answer):
    scope = {"MOMENTS": (0, 15, 30, 60, 120), "repo": {"version": "v"}, "failed": [], "call": lambda path: answer}
    parts_of_check(("COUNTS", "counted", "health_wrong", "NO_COUNTS", "counts_now", "health_problems", "is_probability",
                    "py_scored"), scope)
    return scope


FIVE = [f"live_safe_t{t}" for t in (0, 15, 30, 60, 120)]
GOOD_HEALTH = {"ok": True, "version": "v", "models": FIVE,
               "counts": {"scored": 3, "not_eligible": 1, "bad_request": 0, "errors": 0}}
good_health = health_checks(GOOD_HEALTH)
no_counts = health_checks({k: v for k, v in GOOD_HEALTH.items() if k != "counts"})
no_counts_reads = [no_counts["counts_now"]() for _ in range(3)]
health_ok = (good_health["health_wrong"](GOOD_HEALTH) is False
             and good_health["counts_now"]() == GOOD_HEALTH["counts"] and good_health["failed"] == []
             and all(good_health["health_wrong"](dict(GOOD_HEALTH, models=m))
                     for m in ([*FIVE[:4], None], [*FIVE, None], [None] * 5, FIVE[:4], [*FIVE, FIVE[0]], [1, "a"]))
             and good_health["health_wrong"]({k: v for k, v in GOOD_HEALTH.items() if k != "counts"})
             and good_health["health_wrong"](dict(GOOD_HEALTH, counts=dict(GOOD_HEALTH["counts"], errors="0")))
             and good_health["health_wrong"](["not", "an", "answer"])
             and no_counts_reads == [None] * 3 and len(no_counts["failed"]) == 1
             and no_counts["failed"][0].startswith("/health gave no counts of scored, not_eligible, bad_request, "
                                                   "errors"))
# ... and the whole first read of /health (health_problems) says an answer with an object among its models, or one of
# any shape, where the check's own answers made from it raised a TypeError before the summary (CodeRabbit #321, round
# 44). Controls: the promised answer gives nothing to say, and a health_wrong that passes everything is caught by the
# check's own answers
with_object = dict(GOOD_HEALTH, models=["live_safe_t0", {}])
said = {name: good_health["health_problems"](answer) for name, answer in
        (("good", GOOD_HEALTH), ("object", with_object), ("no dict", ["not", "an", "answer"]),
         ("models a number", dict(GOOD_HEALTH, models=5)), ("null", None))}
lax, strict = health_checks(GOOD_HEALTH), health_checks(GOOD_HEALTH)
lax["health_wrong"] = lambda h: False
strict["health_wrong"] = lambda h: True
health_ok = (health_ok and said["good"] == [] and said["object"] == [f"/health: {with_object}"]
             and all(len(said[k]) == 1 and said[k][0].startswith("/health: ")
                     for k in ("no dict", "models a number", "null"))
             and any("passes the check" in x for x in lax["health_problems"](GOOD_HEALTH))
             and any("passes the check" in x for x in strict["health_problems"](GOOD_HEALTH)))
# ... and a count below 0 is no count, its moves right or not; 0 is one. A probability of a whole number of 401 digits,
# either sign, is none, said without an OverflowError; 0 and 1 are ones. The Python reference's answer is an eligible
# score with a probability before its p is compared, a p of None or a hair below 0 not (CodeRabbit #321, round 45)
probability, py_scored = good_health["is_probability"], good_health["py_scored"]
negative = dict(GOOD_HEALTH, counts=dict(GOOD_HEALTH["counts"], errors=-1))
health_ok = (health_ok and good_health["health_wrong"](negative) is True
             and good_health["counted"](dict.fromkeys(("scored", "not_eligible", "bad_request", "errors"), 0))
             and not good_health["counted"](dict(GOOD_HEALTH["counts"], scored=-1))
             and all(probability(p) for p in (0, 1, 0.5)) and not any(probability(p) for p in (10 ** 400, -10 ** 400))
             and py_scored({"eligible": True, "p": 0.25}) and py_scored({"eligible": True, "p": 0})
             and not any(py_scored(x) for x in ({"eligible": True, "p": None}, {"eligible": True, "p": -1e-7},
                                                {"eligible": False, "p": None}, None)))
# ... and the targeted checks of check_service.py (the widths, the starts before 1970, the 200th code), run on answers
# of their own: a reference score whose p is a hair below 0 beside the service's 0, or None, fails before the numbers
# are compared, no TypeError, and the same answers with a p of 0 pass. The text "all(map(py_scored, wide_py))" was
# looked for instead, and passed a comparison that no longer called it, the text left in a comment (CodeRabbit #321,
# round 46)
def targeted(p_py):
    """What check_service.py's wide_holds, early_holds and cut_holds give for a service that scores 0 and a reference
    that gives `p_py`, or the error one raised."""
    scope = {"math": math, "repo": {"version": "v"}}
    parts_of_check(("is_probability", "py_scored", "is_score", "is_not_eligible", "wide_holds", "early_holds",
                    "cut_holds"), scope)
    def scored(t):
        return 200, {"eligible": True, "p": 0.0, "model": f"live_safe_t{t}", "version": "v"}
    ref = {"eligible": True, "p": p_py}
    try:
        return (scope["wide_holds"]([scored(15)] * 3, [ref] * 3, [math.nan, math.nan, 390.0], 0),
                scope["early_holds"]([scored(15)] * 4, [ref] * 4),
                scope["cut_holds"]([scored(0), scored(0), (200, {"eligible": False, "p": None, "model": "live_safe_t0",
                                                                 "version": "v"})],
                                   [ref, ref, {"eligible": False, "p": None}]))
    except Exception as e:   # noqa: silent — the error a comparison raised is the answer the check reads
        return repr(e)


health_ok = (health_ok and targeted(0.0) == (True, True, True) and targeted(-1e-9) == (False, False, False)
             and targeted(None) == (False, False, False))
own_ok = own_ok and health_ok
print(f"check_service.py checks its comparison of the manifests and of the counts on its own, with nothing of the "
      f"service's, and reads a /health answer with a model that is no name, or without counts, as wrong: {own_ok}")
# ... and its reads of the two manifests: a models.json without models, with models of another type, with a model
# that is none, or that is no object at all, is said as a failure, where service["models"] stopped the check on a
# KeyError before any failure was said; gen3/onnx/models.json the same (CodeRabbit #321, round 46). Control: the
# repository's two manifests give no failure, the five model files compared
def manifest_part(service, repo=None):
    """check_service.py's statements after its read of the two manifests, through its own check of their comparison,
    run from its source on `service` and `repo` (the repository's own manifests when None), each file comparison
    recorded: (the failures said, the service's files compared), or the exception raised."""
    import ast
    import json
    with open(os.path.join(HERE, "check_service.py"), encoding="utf-8") as fh:
        tree = ast.parse(fh.read())
    loads = [i for i, n in enumerate(tree.body) if isinstance(n, ast.Assign)
             and [t.id for t in n.targets if isinstance(t, ast.Name)] in (["repo"], ["service"])]
    end = [i for i, n in enumerate(tree.body)
           if isinstance(n, ast.AugAssign) and ast.unparse(n) == "failed += comparison_problems()"]
    gen3 = os.path.dirname(HERE)
    with open(os.path.join(gen3, "onnx", "models.json"), encoding="utf-8") as fh:
        own_repo = json.load(fh)
    with open(os.path.join(HERE, "models", "models.json"), encoding="utf-8") as fh:
        own_service = json.load(fh)
    compared = []
    scope = {"os": os, "json": json, "GEN3": gen3, "SCORING": HERE, "MOMENTS": (0, 15, 30, 60, 120), "failed": [],
             "repo": own_repo if repo is None else repo, "service": own_service if service is None else service,
             "same_bytes": lambda a, b: compared.append(os.path.relpath(b, HERE))}
    if len(loads) != 2 or len(end) != 1:
        return f"the reads of the manifests ({len(loads)}) or the end of their checks ({len(end)}) not found"
    try:
        exec(compile(ast.Module(body=tree.body[max(loads) + 1:end[0] + 1], type_ignores=[]), "check_service.py",
                     "exec"), scope)
    except Exception as e:  # noqa: silent — the exception is the answer: the test reads it as a failure of the check
        return repr(e)
    return scope["failed"], compared


FIVE_FILES = sorted(f"models/{n}.onnx" for n in FIVE)
manifest_got = {
    "own": manifest_part(None),
    "no models": manifest_part({"version": "v"}),
    "models null": manifest_part({"models": None}),
    "models a list": manifest_part({"models": FIVE}),
    "a model none": manifest_part({"models": {n: None for n in FIVE}}),
    "an array": manifest_part([]),
    "repo without models": manifest_part(None, {"version": "v"}),
}
# ... and a repository manifest without its version, or with a model that names no file, is said, the file comparisons
# of the others made, where it stopped the check on a KeyError (CodeRabbit #321, round 47)
with open(os.path.join(os.path.dirname(HERE), "onnx", "models.json"), encoding="utf-8") as fh:
    _own_repo = json.load(fh)
_no_file = json.loads(json.dumps(_own_repo))
_no_file["models"]["live_safe_t15"].pop("file", None)
manifest_got["repo without version"] = manifest_part(None, {k: v for k, v in _own_repo.items() if k != "version"})
manifest_got["repo model without file"] = manifest_part(None, _no_file)
said_of = {k: v[0] if isinstance(v, tuple) else v for k, v in manifest_got.items()}
own_got = manifest_got["own"]
manifest_ok = (isinstance(own_got, tuple) and (own_got[0], sorted(own_got[1])) == ([], FIVE_FILES)
               and all(isinstance(v, tuple) and v[1] == [] for k, v in manifest_got.items()
                       if k not in ("own", "repo without models", "repo without version", "repo model without file"))
               and isinstance(manifest_got["repo without version"], tuple)
               and "gen3/onnx/models.json: its version is None, not text" in " ".join(said_of["repo without version"])
               and sorted(manifest_got["repo without version"][1]) == FIVE_FILES
               and isinstance(manifest_got["repo model without file"], tuple)
               and "live_safe_t15's file is None" in " ".join(said_of["repo model without file"])
               and sorted(manifest_got["repo model without file"][1]) == [f for f in FIVE_FILES if "t15" not in f]
               and "models.json: it has no models" in said_of["no models"]
               and "models.json: its models are null, not an object of models" in said_of["models null"]
               and "models.json: its models are array, not an object of models" in said_of["models a list"]
               and f"models.json: its models {sorted(FIVE)} are no objects" in said_of["a model none"]
               and "models.json: it is array, not an object" in said_of["an array"]
               and isinstance(manifest_got["repo without models"], tuple)
               and "gen3/onnx/models.json: it has no models" in said_of["repo without models"]
               and not any(x.startswith("models.json: the check") for v in said_of.values() for x in v))
print(f"check_service.py says a manifest without an object of models, or one that is no object, instead of stopping "
      f"on it; the repository's two pass: {manifest_ok}" + ("" if manifest_ok else f" ({manifest_got})"))


# ... and without the repository manifest's version, or a model's file, the check stops before it asks the service
# anything, every failure said: every comparison of an answer reads them (CodeRabbit #321, round 47). Control: the
# repository's own manifest goes on to /health
def asked_with(repo, same_bytes=None, unread=None):
    """(exit status, or None when it went on, the FAILED lines said, the paths it asked the service) of
    check_service.py's statements after its read of the two manifests, through its first request, run from its source
    on `repo`, the service's own manifest beside it: each request recorded, and the run stopped at the first. Its file
    comparisons are `same_bytes` (none made when None), which records a file it cannot read in `unread`."""
    import ast
    import io
    import urllib.error
    import urllib.request
    with open(os.path.join(HERE, "check_service.py"), encoding="utf-8") as fh:
        tree = ast.parse(fh.read())
    loads = [i for i, n in enumerate(tree.body) if isinstance(n, ast.Assign)
             and [t.id for t in n.targets if isinstance(t, ast.Name)] in (["repo"], ["service"])]
    first = [i for i, n in enumerate(tree.body) if isinstance(n, ast.Try) and "call('/health')" in ast.unparse(n)]
    if len(loads) != 2 or len(first) != 1:
        return f"the reads of the manifests ({len(loads)}) or the first request ({len(first)}) not found"
    asked = []

    class Asked(Exception):
        """The first request, stood in for: recorded, and the run stopped there."""

    def call(path, body=None):
        asked.append(path)
        raise Asked()

    with open(os.path.join(HERE, "models", "models.json"), encoding="utf-8") as fh:
        own_service = json.load(fh)
    body = [n for n in tree.body[max(loads) + 1:first[0] + 1]
            if not (isinstance(n, ast.FunctionDef) and n.name == "call")]
    scope = {"os": os, "json": json, "math": math, "sys": sys, "urllib": urllib, "GEN3": os.path.dirname(HERE),
             "SCORING": HERE, "MOMENTS": (0, 15, 30, 60, 120), "URL": "http://127.0.0.1:9", "failed": [],
             "repo": repo, "service": own_service, "same_bytes": same_bytes or (lambda a, b: None), "call": call,
             "unread": unread if unread is not None else []}
    out = io.StringIO()
    status = None
    with contextlib.redirect_stdout(out):
        try:
            exec(compile(ast.Module(body=body, type_ignores=[]), "check_service.py", "exec"), scope)
        except SystemExit as e:
            status = e.code
        except Asked:   # noqa: silent — the first request, recorded: the run went on to the service
            pass
    return status, [ln for ln in out.getvalue().splitlines() if ln.startswith("FAILED:")], asked


asked_seen = {"own": asked_with(_own_repo),
              "without version": asked_with({k: v for k, v in _own_repo.items() if k != "version"}),
              "a model without file": asked_with(_no_file)}
# ... nor with no reference model for one of the five site models, or none at all: the check went on to /health and to
# the scores with no model to check them by (CodeRabbit #321, round 49). The bundle's five offline models beside them
# stay its own (the own manifest, above)
_no_t15 = json.loads(json.dumps(_own_repo))
_no_t15["models"].pop("live_safe_t15")
asked_seen["no reference models"] = asked_with(dict(_own_repo, models={}))
asked_seen["no live_safe_t15"] = asked_with(_no_t15)
# ... nor with a copied model that cannot be read: check_service.py's own same_bytes says it, recorded, where it
# stopped the check on a FileNotFoundError (CodeRabbit #321, round 49). Controls: copies of the same bytes say nothing,
# and copies that differ are said and compared, the check going on
copies = tempfile.mkdtemp(prefix="gen3-copies-")
compare_scope = {"os": os, "GEN3": os.path.dirname(HERE), "failed": [], "unread": []}
try:
    compare_taken = parts_of_check(("same_bytes",), compare_scope)
    same_bytes_of = compare_scope["same_bytes"]
    for name, data in (("a", b"model"), ("same", b"model"), ("other", b"other")):
        with open(os.path.join(copies, name), "wb") as fh:
            fh.write(data)
    same_bytes_of(os.path.join(copies, "a"), os.path.join(copies, "same"))
    alike_said = list(compare_scope["failed"])
    same_bytes_of(os.path.join(copies, "a"), os.path.join(copies, "other"))
    same_bytes_of(os.path.join(copies, "a"), os.path.join(copies, "gone"))
    copies_ok = (compare_taken == 1 and alike_said == [] and len(compare_scope["failed"]) == 2
                 and "is not" in compare_scope["failed"][0] and "could not be read" in compare_scope["failed"][1]
                 and compare_scope["unread"] == [os.path.join(copies, "gone")])
except OSError as e:   # noqa: silent — the comparison stopped on the file it could not read: the case fails
    copies_ok = False
    print(f"check_service.py's same_bytes stopped on a file it could not read: {e!r}")
finally:
    shutil.rmtree(copies)
gone = []
asked_seen["a copy not read"] = asked_with(_own_repo, same_bytes=lambda a, b: gone.append(b), unread=gone)
asked_ok = (asked_seen["own"] == (None, [], ["/health"]) and copies_ok
            and all(isinstance(v, tuple) and v[0] == 1 and v[2] == [] for k, v in asked_seen.items() if k != "own")
            and any("its version is None, not text" in x for x in asked_seen["without version"][1])
            and any("live_safe_t15's file is None" in x for x in asked_seen["a model without file"][1])
            and any("it has no ['live_safe_t0', 'live_safe_t120', 'live_safe_t15', 'live_safe_t30', 'live_safe_t60']"
                    in x for x in asked_seen["no reference models"][1])
            and any("it has no ['live_safe_t15']" in x for x in asked_seen["no live_safe_t15"][1]))
manifest_ok = manifest_ok and asked_ok
print(f"check_service.py asks the service nothing without the manifest's version and each model's file, and says why: "
      f"{asked_ok}" + ("" if asked_ok else f" ({asked_seen})"))
ok = True
for name, ((rc, late, reached), good) in cases.items():
    passed = good(rc, late, reached)
    ok = ok and passed
    print(f"{name}: exit {rc}, {late:+.2f} s against the deadline{f', the service {reached}' if reached else ''}: "
          f"{passed}")
sys.exit(0 if ok and verdict_ok and cut_ok and near_ok and armed_ok and set_ok and cutoff_ok and timer_ok and wait_ok
         and own_port_ok and log_ok and gone_ok and no_answer_ok and reaped_ok and ends_ok and pins_ok and paths_ok
         and local_check_ok and redirect_ok and group_ok and posts_ok and own_ok and proxy_ok and manifest_ok
         else 1)
