#!/usr/bin/env bash
# Start the service from this folder on a free port, wait until that process answers /health, run check_service.py
# against it, and stop it whatever happens. Stops at once if the service exits or never becomes healthy, so the check
# can never run against another server left on a port. SCORING_LOG names a file for the service's output.
# Usage: bash gen3/scoring/check_local.sh      (bun install first)
set -euo pipefail
cd "$(dirname "$0")"
# the check holds for the Bun it runs on, so that must be the one the image pins (CodeRabbit #321)
IMAGE_BUN=$(sed -n 's/^FROM oven\/bun:\([0-9][0-9.]*\)$/\1/p' Dockerfile)
if [ "$IMAGE_BUN" != "$(bun --version)" ]; then
  echo "the image pins Bun ${IMAGE_BUN:-(no exact version)}, this check runs on Bun $(bun --version)" >&2
  exit 1
fi
PORT=$(python3 -I -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1]); s.close()')
PORT=$PORT bun index.ts > "${SCORING_LOG:-/dev/null}" 2>&1 &
PID=$!
trap 'kill "$PID" 2>/dev/null || true' EXIT
# The wait for /health is bounded as a whole, a minute (HEALTH_WAIT seconds), and each request and pause within it is cut
# to the time left: a service that takes the connection and never answers cannot hold the loop, and an answer that
# comes after the deadline does not count (CodeRabbit #321)
WAIT=${HEALTH_WAIT:-60}
deadline=$((SECONDS + WAIT))
while :; do
  left=$((deadline - SECONDS))
  [ "$left" -gt 0 ] || { echo "no /health within ${WAIT} s" >&2; exit 1; }
  if curl -sf --noproxy '*' --connect-timeout "$((left < 2 ? left : 2))" --max-time "$((left < 5 ? left : 5))" \
      "http://127.0.0.1:$PORT/health" > /dev/null; then
    [ "$SECONDS" -le "$deadline" ] || { echo "/health answered after ${WAIT} s" >&2; exit 1; }
    break
  fi
  kill -0 "$PID" 2>/dev/null || { echo "the service exited before it answered /health" >&2; exit 1; }
  left=$((deadline - SECONDS))
  [ "$left" -gt 0 ] || { echo "no /health within ${WAIT} s" >&2; exit 1; }
  sleep 1   # 1 <= left
done
python3 -I check_service.py "http://127.0.0.1:$PORT"
