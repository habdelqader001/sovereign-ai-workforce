#!/bin/bash
# NOCA's computer controller for a screen of the machine itself (the AI System Assistant's screen, see src/asaw/desktop/screen.py).
# The screen is either one a person is logged in to, handed in by its socket, or one that is made here (SCREEN_MADE=1). The programs on it
# run on the machine, not in here: this container has no network and holds only the controller.
set -euo pipefail
export HOME=/tmp/home XDG_SESSION_TYPE=x11 XDG_RUNTIME_DIR=/tmp/runtime XAUTHORITY=/run/desktop/xauth
export NOCA_SERVICE_TLS_CERT_FILE=/run/desktop/cert.pem NOCA_SERVICE_TLS_KEY_FILE=/run/desktop/key.pem NOCA_SERVICE_AUTH_TOKEN_FILE=/run/desktop/computer.token
export NOCA_SERVICE_AUTH_PUBLIC_DOCS=false COMPUTER_INTERACTION_HOST=127.0.0.1 COMPUTER_INTERACTION_PORT=8000
export SEMANTIC_STATE_TTL_MS=300000 VISUAL_STATE_TTL_MS=300000 NATIVE_LOOK_TTL_MS=300000
export PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/opt/noca/controllers DO_NOT_TRACK=1
mkdir -p "$HOME" "$XDG_RUNTIME_DIR" /tmp/logs; chmod 700 "$XDG_RUNTIME_DIR"; cd /tmp
if [ "${SCREEN_MADE:-}" = 1 ]; then
  Xvfb "$DISPLAY" -screen 0 "${DESKTOP_SIZE:-1440x900}x24" -nolisten tcp -auth "$XAUTHORITY" >/tmp/logs/xvfb.log 2>&1 &
  for _ in $(seq 100); do xdpyinfo >/dev/null 2>&1 && break; sleep 0.05; done
  openbox >/tmp/logs/openbox.log 2>&1 &
fi
/opt/noca/venv/bin/python -m computer_controller.run_server >/tmp/logs/computer.log 2>&1 &
python3 /opt/desktop/relay.py /run/desktop /run/desktop-io >/tmp/logs/relay.log 2>&1 &
wait -n
exit 1
