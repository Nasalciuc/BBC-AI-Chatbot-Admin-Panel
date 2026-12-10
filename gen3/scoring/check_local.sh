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
for _ in $(seq 1 60); do
  kill -0 "$PID" 2>/dev/null || { echo "the service exited before it answered /health" >&2; exit 1; }
  curl -sf --noproxy '*' "http://127.0.0.1:$PORT/health" > /dev/null && break
  sleep 1
done
curl -sf --noproxy '*' "http://127.0.0.1:$PORT/health" > /dev/null || { echo "no /health after a minute" >&2; exit 1; }
python3 -I check_service.py "http://127.0.0.1:$PORT"
