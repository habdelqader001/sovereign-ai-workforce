#!/usr/bin/env bash
# Stop services. Nothing is deleted: images, weights, data and the database stay.
#   scripts/stop.sh            stop the API
#   scripts/stop.sh --model    stop the inference container (frees its memory)
#   scripts/stop.sh --all      stop both, plus any leftover sandbox containers
set -uo pipefail
cd "$(dirname "$0")/.."
MODE="${1:-api}"

stop_api() {
  PIDS=""
  if [ -f var/api.pid ] && kill -0 "$(cat var/api.pid)" 2>/dev/null; then PIDS="$(cat var/api.pid)"; fi
  if [ -z "$PIDS" ]; then                       # no pid file: only an API that runs from this folder, never another installation's
    for P in $(pgrep -f 'ai-workforce system serve-api' || true); do
      [ "$(readlink "/proc/$P/cwd" 2>/dev/null)" = "$(pwd -P)" ] && PIDS="$PIDS $P"
    done
    PIDS="${PIDS# }"
  fi
  rm -f var/api.pid
  if [ -z "$PIDS" ]; then echo "API was not running"; return 0; fi
  kill $PIDS 2>/dev/null
  for _ in $(seq 1 20); do                      # wait until it has really exited, so a start right after is clean
    ALIVE=""
    for P in $PIDS; do kill -0 "$P" 2>/dev/null && ALIVE=1; done
    [ -z "$ALIVE" ] && break
    sleep 0.5
  done
  [ -n "$ALIVE" ] && kill -9 $PIDS 2>/dev/null
  echo "API stopped (pid $PIDS)"
}

stop_model() {
  if docker ps -a --filter label=asaw.managed=true --format '{{.Names}}' | grep -q .; then
    BEFORE=$(awk '/MemAvailable/ {printf "%.1f", $2/1048576}' /proc/meminfo)
    if [ -x .venv/bin/ai-workforce ]; then
      .venv/bin/ai-workforce models stop >/dev/null 2>&1 || true
    fi
    docker ps -aq --filter label=asaw.managed=true | xargs -r docker rm -f >/dev/null 2>&1 || true
    sleep 3
    AFTER=$(awk '/MemAvailable/ {printf "%.1f", $2/1048576}' /proc/meminfo)
    echo "inference container stopped; available memory ${BEFORE} -> ${AFTER} GiB"
  else
    echo "no inference container to stop"
  fi
}

case "$MODE" in
  api|"") stop_api ;;
  --model) stop_model ;;
  --all)
    stop_api
    stop_model
    docker ps -aq --filter label=asaw.sandbox=true | xargs -r docker rm -f >/dev/null 2>&1 || true
    docker ps -aq --filter label=asaw.ingest=true | xargs -r docker rm -f >/dev/null 2>&1 || true     # the document parsers' sandboxes
    docker ps -q --filter label=asaw.run | xargs -r docker stop -t 1 >/dev/null 2>&1 || true                  # tools a run wrote stay with the run
    echo "sandbox containers cleared"
    ;;
  *) echo "usage: scripts/stop.sh [--model|--all]"; exit 2 ;;
esac
