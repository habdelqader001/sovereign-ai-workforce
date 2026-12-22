#!/usr/bin/env bash
# Start the local API + dashboard, and optionally the production model.
#   scripts/start.sh            API only
#   scripts/start.sh --model    API, then load the active (approved) model
# Everything binds to 127.0.0.1. Idempotent: a running service is left alone.
set -euo pipefail
cd "$(dirname "$0")/.."
[ -x .venv/bin/ai-workforce ] || { echo "run scripts/bootstrap.sh first"; exit 1; }
mkdir -p var logs
scripts/desktop_shortcut.sh --once >/dev/null 2>&1 || true   # a Spark set up before it existed gets "Disconnect VPN" once
API_PORT="$(awk '/^api:/{f=1} f && /port:/{print $2; exit}' config/settings.yaml)"

if curl -s -o /dev/null -m 2 "http://127.0.0.1:${API_PORT}/healthz"; then
  echo "API already running on 127.0.0.1:${API_PORT}"
else
  nohup .venv/bin/ai-workforce system serve-api >> logs/api.log 2>&1 &
  echo $! > var/api.pid
  for _ in $(seq 1 30); do
    curl -s -o /dev/null -m 2 "http://127.0.0.1:${API_PORT}/healthz" && break
    sleep 1
  done
  curl -s -o /dev/null -m 2 "http://127.0.0.1:${API_PORT}/healthz" \
    && echo "API started on 127.0.0.1:${API_PORT} (pid $(cat var/api.pid))" \
    || { echo "API failed to start; see logs/api.log"; exit 1; }
fi

if [ "${1:-}" = "--model" ]; then
  ACTIVE="$(.venv/bin/python -c "from asaw.model_registry import registry; print(registry.active_model() or '')" 2>/dev/null)"
  if [ -z "$ACTIVE" ]; then
    echo "No active model yet. An operator must approve and activate one (see docs/models.md, 'Lifecycle and approvals')."
  else
    echo "Loading $ACTIVE (first start can take several minutes)..."
    .venv/bin/ai-workforce models serve "$ACTIVE" --purpose production 2>/dev/null | .venv/bin/python -c "
import json, sys
d = json.load(sys.stdin)
print('model ready' if d.get('ready') or d.get('already_running') else d)
print('load seconds:', d.get('load_seconds', 'already running'))"
  fi
fi

HOST="$(hostname)"
cat <<EOF

Dashboard:  http://127.0.0.1:${API_PORT}/   (on this machine)
From a laptop:  ssh -N -L ${API_PORT}:127.0.0.1:${API_PORT} <user>@${HOST}.local   then open http://localhost:${API_PORT}/
API token:  grep ASAW_API_TOKEN .env
EOF
