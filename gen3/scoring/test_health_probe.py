"""health_probe.py, the readiness probe of check_local.sh, on both sides of its deadline, against a stand-in /health
served here on a port the system picks. Usage: python -I gen3/scoring/test_health_probe.py

Each case runs the probe as check_local.sh does, in a process of its own, with a deadline 1.5 s ahead on the clock the
probe keeps it on (time.monotonic, one clock for the machine). The stand-in sends its whole answer at a set time on the
same clock, so where an answer falls against the deadline is known here, whatever the probe's start-up takes: an
answer 0.1 s before the deadline counts, one 0.1 s after it does not, and the probe gives up by the deadline when no
answer comes, also from a service that sends one byte at a time (CodeRabbit #321)."""
import http.client
import http.server
import os
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PROBE = os.path.join(HERE, "health_probe.py")
sys.path.insert(0, HERE)
import health_probe  # noqa: E402
from health_probe import AGAIN, ANSWERED, LATE, OUT_OF_TIME  # noqa: E402   the exit codes
AHEAD = 1.5    # seconds from a case's start to its deadline
SLACK = 0.5    # seconds past the deadline the probe may take to give up and exit
PLAN = {}      # what the stand-in does for the case running: mode, at (time.monotonic()), status


class StandIn(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):   # quiet: the cases print what they find
        return

    def do_GET(self):
        mode, at, status = PLAN["mode"], PLAN.get("at"), PLAN.get("status", 200)
        if mode == "hold":   # takes the request and never answers
            time.sleep(AHEAD + 2 * SLACK)
            return
        if mode == "trickle":   # an answer of 20 bytes, one every 0.2 s: whole after 4 s
            self.send_response(200)
            self.send_header("Content-Length", "20")
            self.end_headers()
            for _ in range(20):
                self.wfile.write(b"x")
                self.wfile.flush()
                time.sleep(0.2)
            return
        time.sleep(max(0.0, at - time.monotonic()))   # "at": the whole answer at that time
        body = b'{"ok": true}'
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def run(port, plan, deadline_in=AHEAD):
    """(exit code, seconds the probe took past its deadline) for one case: `plan` for the stand-in, its "at" given in
    seconds after the deadline."""
    deadline = time.monotonic() + deadline_in
    PLAN.clear()
    PLAN.update(plan)
    if "at" in plan:
        PLAN["at"] = deadline + plan["at"]
    rc = subprocess.run([sys.executable, "-I", PROBE, repr(deadline), str(port)], timeout=30).returncode
    return rc, time.monotonic() - deadline


class Server(http.server.ThreadingHTTPServer):
    def handle_error(self, request, client_address):   # an answer to a probe that gave up meets a closed socket
        return


server = Server(("127.0.0.1", 0), StandIn)
server.daemon_threads = True
threading.Thread(target=server.serve_forever, daemon=True).start()
port = server.server_address[1]
# Each case: what the stand-in does, then what the probe must give: its exit code and when it ended
cases = {
    "an answer 0.1 s before the deadline counts": (
        run(port, {"mode": "answer", "at": -0.1}), lambda rc, late: rc == ANSWERED),
    "an answer 0.1 s after the deadline does not": (
        run(port, {"mode": "answer", "at": 0.1}), lambda rc, late: rc in (LATE, OUT_OF_TIME) and late < SLACK),
    "an error status in time is no answer, tried again": (
        run(port, {"mode": "answer", "at": -0.5, "status": 503}), lambda rc, late: rc == AGAIN),
    "a service that never answers is given up by the deadline": (
        run(port, {"mode": "hold"}), lambda rc, late: rc == OUT_OF_TIME and 0 <= late < SLACK),
    "a service that answers a byte at a time is given up by the deadline": (
        run(port, {"mode": "trickle"}), lambda rc, late: rc == OUT_OF_TIME and 0 <= late < SLACK),
    "a deadline already passed gives up at once": (
        run(port, {"mode": "answer", "at": 0}, deadline_in=-0.1), lambda rc, late: rc == OUT_OF_TIME and late < SLACK),
}


# The timer's signal cutting a probe between the steps of an answer, stood in for by the step raising as the signal
# does (health_probe._OutOfTime), in a probe run here: at the read of the status (which the probe takes first), and
# right after the body is read, before the answer's time is taken. Neither answer counts, and the probe gives its
# verdict, never a TypeError of an answer timed without its status (CodeRabbit #321).
class StatusCut(http.client.HTTPResponse):
    @property
    def status(self):
        raise health_probe._OutOfTime()

    @status.setter
    def status(self, value):
        self.__dict__["_status"] = value


class BodyCut(http.client.HTTPResponse):
    def read(self, *args):
        super().read(*args)
        raise health_probe._OutOfTime()


def cut(response_class):
    """(exit code, error) of one probe run here, its answer sent at once and cut as response_class cuts it."""
    PLAN.clear()
    PLAN.update({"mode": "answer", "at": time.monotonic()})
    saved = http.client.HTTPConnection.response_class
    http.client.HTTPConnection.response_class = response_class
    try:
        return health_probe.probe(time.monotonic() + AHEAD, port), None
    except Exception as e:   # noqa: silent — the error is the result, printed below
        return None, repr(e)
    finally:
        http.client.HTTPConnection.response_class = saved


cuts = {"at its status": cut(StatusCut), "after its body, before its time": cut(BodyCut)}
cut_ok = all(rc == AGAIN and error is None for rc, error in cuts.values())
print(f"an answer the timer cuts {', or '.join(f'{k}: {v}' for k, v in cuts.items())}: {cut_ok}")
# The verdict itself, on given times: an answer read whole after the deadline does not count, also one read before
# the timer cut the request (its signal a moment late), which no stand-in can time; one read by it counts, an error
# status is tried again, and no answer is tried again before the deadline and given up after it (CodeRabbit #321)
D = 1000.0
verdicts = {(D + 0.1, 200, D + 0.1): LATE, (D, 200, D): ANSWERED, (D - 0.1, 204, D): ANSWERED,
            (D - 0.1, 503, D): AGAIN, (None, None, D - 1): AGAIN, (None, None, D): OUT_OF_TIME}
verdict_ok = all(health_probe.verdict(done, status, D, now) == want for (done, status, now), want in verdicts.items())
print(f"the verdict on given times: {verdict_ok}")
server.shutdown()
server.server_close()
# with nothing listening on the port any more, a refused connection is tried again, well before the deadline
cases["a refused connection is tried again"] = (run(port, {"mode": "answer", "at": 0}),
                                                lambda rc, late: rc == AGAIN and late < 0)
ok = True
for name, ((rc, late), good) in cases.items():
    passed = good(rc, late)
    ok = ok and passed
    print(f"{name}: exit {rc}, {late:+.2f} s against the deadline: {passed}")
sys.exit(0 if ok and verdict_ok and cut_ok else 1)
