#!/usr/bin/env bash
# Start the service from this folder on a port the system picks (PORT=0), read the port it bound from its own startup
# line, wait until it answers /health there, run check_service.py against it, and stop it whatever happens. Stops at
# once if the service exits or never becomes healthy; the port is the one this process holds, so the check can never
# run against another server (CodeRabbit #321). The service's output goes to a file of this run's own, which the port
# is read from; SCORING_LOG, when set, names a file that gets a copy of that output when the run ends, and is never
# read here: a SCORING_LOG two runs share could give one run the other's port (CodeRabbit #321).
# Usage: bash gen3/scoring/check_local.sh      (bun install first)
set -euo pipefail
cd "$(dirname "$0")"
# The wait for /health, HEALTH_WAIT seconds (a minute when unset): a finite number above 0, fractions too, checked
# before anything starts. "inf" or "nan" would give a deadline the loop below never reaches (CodeRabbit #321). One set
# empty is checked too, and refused: ":-" gave it the minute (CodeRabbit #321)
WAIT=${HEALTH_WAIT-60}
python3 -I health_probe.py --deadline "$WAIT" > /dev/null
# the check holds for the Bun it runs on, so that must be the one the image pins (CodeRabbit #321)
IMAGE_BUN=$(sed -n 's/^FROM oven\/bun:\([0-9][0-9.]*\)$/\1/p' Dockerfile)
if [ "$IMAGE_BUN" != "$(bun --version)" ]; then
  echo "the image pins Bun ${IMAGE_BUN:-(no exact version)}, this check runs on Bun $(bun --version)" >&2
  exit 1
fi
# When the run ends, its output is copied to SCORING_LOG if one is named, whatever the result; with none, a failed
# check puts the end of it on stderr, the only record of why the service did not start (a missing node_modules or
# model file), and a passing one stays quiet. A SCORING_LOG that cannot be written (its folder missing) puts the end of
# the output on stderr as well, whatever the result, before the run's own file is removed either way (CodeRabbit #321).
# SCORING_LOG names a file: the output is written to that path alone, as a redirection writes it, which a folder of that
# name refuses, as it does a missing folder, where cp would put a file of its own name inside the folder (CodeRabbit
# #321).
# The service is stopped and reaped first: SIGTERM, and SIGCONT for one that is suspended, which only then acts on it;
# up to 5 s for it to exit, then SIGKILL, which ends a suspended one too; and wait, so its output is copied or removed
# only once the process that writes it is gone, and none is left running past the run. The run's status stays its own
# (CodeRabbit #321). All of this is in place before the service starts: a signal that ends the run as Bun starts stops
# the service too, and one before the launch finds none, and stops nothing (CodeRabbit #321). The service is named by
# its job, %1, the one job this run starts, never by its id: bash knows whether that child of its own still runs, and
# signals it only while it does. An id alone named no child: once the service had exited and bash had reaped it, the
# system could give its id to another process, which kill -0 then found running, and the stop sent it SIGTERM, then
# SIGKILL (CodeRabbit #321). A service seen gone is reaped and left there; SIGKILL is only for one still there after
# the 5 s (CodeRabbit #321). Whether it runs is bash's own record of its running jobs (jobs -r), the one job this run
# starts or none: kill -0 %1 says yes for a job that has exited, as kill skips a job's processes that are gone
running() { [ -n "$(jobs -rp)" ]; }   # whether the service, this run's one job, still runs (or is suspended)
stop_service() {
  kill %1 2>/dev/null || return 0   # no service started; one gone already is sent nothing, and found gone below
  kill -CONT %1 2>/dev/null || true
  for _ in $(seq 50); do
    if ! running; then wait 2>/dev/null || true; return 0; fi
    sleep 0.1
  done
  kill -KILL %1 2>/dev/null || true
  wait 2>/dev/null || true
}
# The copy to SCORING_LOG is opened without waiting and written only to a regular file, made or emptied as a redirection
# makes it: a named pipe with no reader held the redirection open, and the run with it, the service stopped, its status
# never returned, nothing on stderr and its own file never removed; a pipe with a reader took the copy. Anything that is
# no regular file once open, a pipe or a device, is refused with a line saying so, and the output goes to stderr as for
# a file that cannot be written (CodeRabbit #321). What is there is looked at, not written: the copy is written whole
# to a file of its own beside it and put in its place in one step (os.replace), with the mode of the file it replaces
# (or of a new file), so two runs given one SCORING_LOG leave one run's output whole; written in place, each emptied it
# and wrote from its start, and a shorter log left the end of a longer one after it (CodeRabbit #321, round 45). On
# Linux the copy keeps the access list of the file it replaces (acl(5)), or none where that file had none: the file
# made beside it took the folder's default list, and its mode, set from the old file's, opened that list's mask to a
# named user the old file kept out. A list that cannot be read or set leaves the file there as it was (CodeRabbit
# #321, round 46). Its owner and group are kept too, whom its mode and list let in: a log 0640 of one group was
# replaced by one 0640 of the group new files in the folder take; ones that cannot be kept leave the file there as it
# was (CodeRabbit #321, round 47). A new file takes the mode and list one made there by a redirection gets, read from an
# empty file made beside it so, then removed: under the folder's default list a new file takes that list and not the
# umask, and a mode set from the umask let other users read a log the list kept to its owner (CodeRabbit #321, round
# 49). Its access is all set before a byte of the log is written, as the vocabulary's is (gen3/build_vocab.py). And one
# run at a time looks at the file there and puts its copy in place, under a lock on the folder (flock): two runs that
# both found no file each set their own mode, and a run under a umask of 022 put a log 0644 in place of the 0600 one
# a run under 077 had just put there (CodeRabbit #321, round 49). The lock is waited for GEN3_LOG_LOCK_WAIT seconds
# (30 when unset), then the copy fails, said, and the run's output is shown as for any copy that fails: another run
# that held it and stopped going on kept this one waiting with no end, its status and output never given (CodeRabbit
# #321, round 50). A wait that is no finite number of seconds (inf, nan) fails the copy so, before any wait (CodeRabbit
# #321, round 51)
copy_log() {
  python3 -I -c 'import errno, math, os, stat, sys, tempfile, time
try:
    import fcntl
except ImportError:   # no such locks on this system: the runs are not kept apart
    fcntl = None
src, dst = sys.argv[1], sys.argv[2]
ACCESS = "system.posix_acl_access"
NO_LIST = {getattr(errno, n) for n in ("ENODATA", "ENOTSUP", "EOPNOTSUPP") if hasattr(errno, n)}
NO_LOCKS = {getattr(errno, n) for n in ("ENOTSUP", "EOPNOTSUPP", "ENOSYS") if hasattr(errno, n)}   # no such locks
lists, listed = hasattr(os, "getxattr"), None   # Linux alone keeps these lists
target = os.path.realpath(dst)   # a link named: its file replaced, as a redirection writes it
folder = os.path.dirname(target)
try:
    lock = os.open(folder, os.O_RDONLY)
except OSError as e:
    sys.exit(f"SCORING_LOG {dst}: {e.strerror}")
try:
    if fcntl is not None:
        # a wait that is no number of seconds (inf, nan, a word) refused, as a copy that fails: an infinite one kept
        # the run waiting on a lock another run held, with no end (CodeRabbit #321, round 51)
        given = os.environ.get("GEN3_LOG_LOCK_WAIT") or "30"
        try:
            wait = float(given)
        except ValueError:   # no number: refused below, as inf and nan are
            wait = math.nan
        if not math.isfinite(wait) or wait < 0:
            sys.exit(f"SCORING_LOG {dst}: GEN3_LOG_LOCK_WAIT={given} is no number of seconds; the log was not copied")
        give_up = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)   # held to the end: the look and the replacement
                break
            except BlockingIOError:   # another run holds it: waited for, up to the wait
                if time.monotonic() >= give_up:
                    sys.exit(f"SCORING_LOG {dst}: another run held its folder for {wait:g} s; the log was not copied")
                time.sleep(0.05)
            except OSError as e:
                # a file system with no such locks: the runs are not kept apart there. Any other failure fails the copy,
                # said: ENOLCK, no lock record to be had, was read as such a file system, and the run looked at the
                # log and replaced it while another run held the lock (CodeRabbit #321, round 52)
                if e.errno in NO_LOCKS:
                    break
                sys.exit(f"SCORING_LOG {dst}: its folder could not be locked ({e.strerror}); the log was not copied")
    try:
        fd = os.open(dst, os.O_WRONLY | os.O_NONBLOCK | os.O_NOCTTY)
    except FileNotFoundError:   # none there: a new file, the mode and list a redirection gives one there
        replacing = False
        try:
            for _ in range(100):
                probe = os.path.join(folder, "." + os.path.basename(target) + "." + os.urandom(4).hex() + ".probe")
                try:
                    pfd = os.open(probe, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o666)
                    break
                except FileExistsError:   # another name is tried
                    continue
            else:
                sys.exit(f"SCORING_LOG {dst}: no file could be made beside it to read the access a new one gets")
        except OSError as e:
            sys.exit(f"SCORING_LOG {dst}: {e.strerror}")
        try:
            mode = stat.S_IMODE(os.fstat(pfd).st_mode)
            if lists:
                try:
                    listed = os.getxattr(pfd, ACCESS)
                except OSError as e:
                    if e.errno not in NO_LIST:
                        sys.exit(f"SCORING_LOG {dst}: a new file there has an access list that cannot be read "
                                 f"({e.strerror})")
        finally:
            os.close(pfd)
            os.unlink(probe)
    except OSError as e:   # a named pipe no one reads refuses a write that does not wait (ENXIO): said in its own words
        sys.exit(f"SCORING_LOG {dst}: " + ("a named pipe no one reads" if e.errno == errno.ENXIO else e.strerror))
    else:
        try:
            there = os.fstat(fd)
            if lists and stat.S_ISREG(there.st_mode):
                try:
                    listed = os.getxattr(fd, ACCESS)
                except OSError as e:
                    if e.errno not in NO_LIST:
                        sys.exit(f"SCORING_LOG {dst}: its access list cannot be read ({e.strerror})")
        finally:
            os.close(fd)
        if not stat.S_ISREG(there.st_mode):
            sys.exit(f"SCORING_LOG {dst}: not a regular file")
        mode, replacing = stat.S_IMODE(there.st_mode), True
    try:
        tfd, part = tempfile.mkstemp(dir=folder, prefix="." + os.path.basename(target) + ".", suffix=".part")
    except OSError as e:
        sys.exit(f"SCORING_LOG {dst}: {e.strerror}")
    try:
        if replacing and hasattr(os, "fchown"):   # its owner and group first, whose users its mode and list let in
            made = os.fstat(tfd)
            if (made.st_uid, made.st_gid) != (there.st_uid, there.st_gid):
                try:
                    os.fchown(tfd, there.st_uid if made.st_uid != there.st_uid else -1,
                              there.st_gid if made.st_gid != there.st_gid else -1)
                    made = os.fstat(tfd)
                except OSError:   # noqa: silent — said below, the file there left as it was
                    pass
                if (made.st_uid, made.st_gid) != (there.st_uid, there.st_gid):
                    sys.exit(f"SCORING_LOG {dst}: its owner and group (user {there.st_uid}, group {there.st_gid}) "
                             "cannot be kept, which its mode and list let in; it is left as it was")
        if listed:   # the list of the file it replaces, or of a new file there, whole
            os.setxattr(tfd, ACCESS, listed)
        elif replacing and lists:   # none there: none on the copy, whatever the folder passed on to it
            try:
                os.removexattr(tfd, ACCESS)
            except OSError as e:
                if e.errno not in NO_LIST:
                    raise
        os.fchmod(tfd, mode)
        with open(src, "rb") as fh:   # the log, once its access is the one it keeps
            rest = memoryview(fh.read())
        while rest:
            rest = rest[os.write(tfd, rest):]
        os.close(tfd)
        tfd = None
        os.replace(part, target)
    except OSError as e:
        sys.exit(f"SCORING_LOG {dst}: {e.strerror}")
    finally:
        if tfd is not None:
            os.close(tfd)
        if os.path.lexists(part):
            os.unlink(part)
finally:
    os.close(lock)' "$LOG" "$SCORING_LOG"
}
# The service's output, this run's own (above): the cleanup set first, then a folder of this run's own made (mktemp -d,
# its owner's alone), then the file made in it where no file is (noclobber) and held open by this shell (fd 3), which
# the service writes to (>&3), never opening the name again. A file named in a shared folder could be another's by
# then: a named pipe put at the name passed noclobber, which refuses regular files alone, and its open waited for a
# reader before the service started (CodeRabbit #321, round 46); a mktemp that made the file before the trap was set
# left it behind on a SIGTERM between the two (CodeRabbit #321, round 44). The cleanup reads and removes the file only
# while it is the one fd 3 holds, and the folder only once it is empty (rmdir): whatever else is there is left, as a
# name another process took was (CodeRabbit #321, round 44). What the cleanup says is said if stderr takes it: a stderr
# closed by the caller failed the line, and under set -e the cleanup stopped there, its own file left (CodeRabbit
# #321, round 45)
LOGDIR=""
LOG=""
trap 'rc=$?; stop_service
  if [ -n "$LOG" ] && [ "$LOG" -ef /dev/fd/3 ]; then
    if [ -n "${SCORING_LOG:-}" ]; then
      copy_log || { echo "--- service output (SCORING_LOG could not be written) ---" >&2; tail -n 40 "$LOG" >&2; } \
        || true
    elif [ "$rc" -ne 0 ]; then { echo "--- service output ---" >&2; tail -n 40 "$LOG" >&2; } || true; fi
    rm -f -- "$LOG"
  fi
  if [ -n "$LOGDIR" ]; then rmdir -- "$LOGDIR" 2>/dev/null || true; fi' EXIT
umask_was=$(umask)
umask 077
LOGDIR=$(mktemp -d)
LOG="$LOGDIR/service.log"
set -C
if ! { exec 3>"$LOG"; } 2>/dev/null; then
  set +C
  echo "the service's output file $LOG could not be made: the name is taken, or the folder cannot be written" >&2
  exit 1
fi
set +C
umask "$umask_was"
# bound to loopback alone, for this launch only: the check reaches it there, and no other host can; the deployed
# service binds as it always has, with no GEN3_HOST (index.ts) (CodeRabbit #321)
GEN3_HOST=127.0.0.1 PORT=0 bun index.ts >&3 2>&1 &
# The wait for /health is bounded as a whole, a minute (HEALTH_WAIT seconds), and each request and pause within it is cut
# to the time left: a service that takes the connection and never answers cannot hold the loop, and an answer that
# comes after the deadline does not count (CodeRabbit #321). The deadline is kept on a monotonic clock with fractions of
# a second (Python's time.monotonic, one clock for the machine on Linux and macOS): bash's SECONDS counts whole seconds,
# and would take an answer at 60.4 s for one at 60 (CodeRabbit #321). Each probe is made and timed by one process,
# health_probe.py: the time its answer was read in full is recorded there, on that clock, and compared with the
# deadline there, so an answer recorded at 59.9 s counts however long a later process would take to start (CodeRabbit
# #321). The recorded time is the boundary: an answer whose read the timer cuts off before its time is recorded counts
# as none, however close to the deadline its last byte came (CodeRabbit #321).
deadline=$(python3 -I health_probe.py --deadline "$WAIT")
# the time left before the deadline, at most $1 seconds and at least a millisecond, for a pause
budget() {
  python3 -I -c 'import sys, time
left = float(sys.argv[1]) - time.monotonic()
print(f"{max(0.001, min(left, float(sys.argv[2]))):.3f}")' "$deadline" "$1"
}
# whether the deadline has passed, before a probe or a pause: an answer is judged by the probe itself
passed() { python3 -I -c 'import sys, time; sys.exit(0 if time.monotonic() >= float(sys.argv[1]) else 1)' "$deadline"; }
PORT=""
while :; do
  ! passed || { echo "no /health within ${WAIT} s" >&2; exit 1; }
  # the port this service bound, from its startup line "gen3 scoring <version> on :<port>, models: ..." (index.ts): the
  # last " on :<port>, models:" of it, so a version with " on :" in it is not read as the port (CodeRabbit #321)
  [ -n "$PORT" ] || PORT=$(sed -n '/^gen3 scoring /{s/^gen3 scoring .* on :\([0-9][0-9]*\), models:.*$/\1/p;q;}' "$LOG")
  case "$PORT" in ''|*[!0-9]*|0) PORT="" ;; esac
  if [ -n "$PORT" ]; then
    # 0: answered in time; 10: none yet, try again; 11: answered after the deadline; 12: none by it; any other: the
    # probe itself failed (health_probe.py)
    rc=0
    python3 -I health_probe.py "$deadline" "$PORT" || rc=$?
    case "$rc" in
      # an answer counts only while the service that named the port still runs: one that exited after its startup
      # line leaves the port to whatever binds it next, which may answer /health too; while it runs, it holds the
      # port, and the answer was its own (CodeRabbit #321). Its message is its own, apart from the one below for a
      # service gone with no answer, so a run shows which of the two stopped it (CodeRabbit #321)
      0) running || {
           echo "/health answered, but the service that named the port has exited: the answer may be another's" >&2
           exit 1
         }
         break ;;
      10) ;;
      11) echo "/health answered after ${WAIT} s" >&2; exit 1 ;;
      12) echo "no /health within ${WAIT} s" >&2; exit 1 ;;
      *) echo "the readiness probe failed (exit $rc)" >&2; exit 1 ;;
    esac
  fi
  running || { echo "the service exited before it answered /health" >&2; exit 1; }
  ! passed || { echo "no /health within ${WAIT} s" >&2; exit 1; }
  sleep "$(budget 1)"
done
# the service is on this machine: no proxy for it, whatever http_proxy says (urllib reads no_proxy) (CodeRabbit #321).
# The check's result is the service's own only if the service ran from the check's first request to its result: one
# that exits during the check leaves the port to whatever binds it next, which may answer in its place. A service that
# still runs once the result is in held its port the whole time, so every answer was its own; one that does not fails
# the run, whatever the check found (CodeRabbit #321)
checked=0
NO_PROXY=127.0.0.1 no_proxy=127.0.0.1 python3 -I check_service.py "http://127.0.0.1:$PORT" || checked=$?
running || { echo "the service exited during the check: its result is not the service's own" >&2; exit 1; }
exit "$checked"
