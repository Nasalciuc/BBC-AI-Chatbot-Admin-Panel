#!/usr/bin/env bash
# Start the service from this folder on a port the system picks (PORT=0), read the port it bound from its own startup
# line, wait until it answers /health there, run check_service.py against it, and stop it whatever happens. Stops at
# once if the service exits or never becomes healthy; the port is the one this process holds, so the check can never
# run against another server (CodeRabbit #321). SCORING_LOG names a file for the service's output.
# Usage: bash gen3/scoring/check_local.sh      (bun install first)
set -euo pipefail
cd "$(dirname "$0")"
# the check holds for the Bun it runs on, so that must be the one the image pins (CodeRabbit #321)
IMAGE_BUN=$(sed -n 's/^FROM oven\/bun:\([0-9][0-9.]*\)$/\1/p' Dockerfile)
if [ "$IMAGE_BUN" != "$(bun --version)" ]; then
  echo "the image pins Bun ${IMAGE_BUN:-(no exact version)}, this check runs on Bun $(bun --version)" >&2
  exit 1
fi
OWN_LOG=""
[ -n "${SCORING_LOG:-}" ] || OWN_LOG=$(mktemp)
LOG=${SCORING_LOG:-$OWN_LOG}
: > "$LOG"
PORT=0 bun index.ts > "$LOG" 2>&1 &
PID=$!
# On a failed check, the end of the service's output goes to stderr before the log this script made is removed: it is
# the only record of why the service did not start (a missing node_modules or model file). A passing check stays quiet,
# and a log named by SCORING_LOG is kept as it is (CodeRabbit #321)
trap 'rc=$?; kill "$PID" 2>/dev/null || true
  if [ "$rc" -ne 0 ] && [ -n "$OWN_LOG" ]; then echo "--- service output ---" >&2; tail -n 40 "$LOG" >&2; fi
  [ -z "$OWN_LOG" ] || rm -f "$OWN_LOG"' EXIT
# The wait for /health is bounded as a whole, a minute (HEALTH_WAIT seconds), and each request and pause within it is cut
# to the time left: a service that takes the connection and never answers cannot hold the loop, and an answer that
# comes after the deadline does not count (CodeRabbit #321)
WAIT=${HEALTH_WAIT:-60}
deadline=$((SECONDS + WAIT))
PORT=""
while :; do
  left=$((deadline - SECONDS))
  [ "$left" -gt 0 ] || { echo "no /health within ${WAIT} s" >&2; exit 1; }
  # the port this service bound, from its startup line "gen3 scoring <version> on :<port>, models: ..." (index.ts)
  [ -n "$PORT" ] || PORT=$(awk -F ' on :' '/^gen3 scoring /{ split($2, p, ","); print p[1]; exit }' "$LOG")
  case "$PORT" in ''|*[!0-9]*|0) PORT="" ;; esac
  if [ -n "$PORT" ] && curl -sf --noproxy '*' --connect-timeout "$((left < 2 ? left : 2))" \
      --max-time "$((left < 5 ? left : 5))" "http://127.0.0.1:$PORT/health" > /dev/null; then
    [ "$SECONDS" -le "$deadline" ] || { echo "/health answered after ${WAIT} s" >&2; exit 1; }
    break
  fi
  kill -0 "$PID" 2>/dev/null || { echo "the service exited before it answered /health" >&2; exit 1; }
  left=$((deadline - SECONDS))
  [ "$left" -gt 0 ] || { echo "no /health within ${WAIT} s" >&2; exit 1; }
  sleep 1   # 1 <= left
done
# the service is on this machine: no proxy for it, whatever http_proxy says (urllib reads no_proxy) (CodeRabbit #321)
NO_PROXY=127.0.0.1 no_proxy=127.0.0.1 python3 -I check_service.py "http://127.0.0.1:$PORT"
