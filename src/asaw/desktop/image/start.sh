#!/bin/bash
# Starts the desktop and stays in front: when this ends, everything in the container ends.
set -euo pipefail
export HOME=/home/agent DISPLAY=:1 XAUTHORITY=/tmp/.Xauthority XDG_SESSION_TYPE=x11 XDG_RUNTIME_DIR=/tmp/runtime
export NO_AT_BRIDGE=0 GTK_MODULES=gail:atk-bridge ACCESSIBILITY_ENABLED=1 GNOME_ACCESSIBILITY=1 SAL_USE_VCLPLUGIN=gtk3 GTK_A11Y=atspi
export ANONYMIZED_TELEMETRY=false BROWSER_USE_CLOUD_SYNC=false BROWSER_USE_VERSION_CHECK=false DO_NOT_TRACK=1
export NOCA_SERVICE_TLS_CERT_FILE=/run/desktop/cert.pem NOCA_SERVICE_TLS_KEY_FILE=/run/desktop/key.pem
export NOCA_SERVICE_AUTH_PUBLIC_DOCS=false COMPUTER_INTERACTION_HOST=127.0.0.1 COMPUTER_INTERACTION_PORT=8000
# an observation stays valid while a model thinks about it (NOCA's own limit is 30 s)
export SEMANTIC_STATE_TTL_MS=300000 VISUAL_STATE_TTL_MS=300000 NATIVE_LOOK_TTL_MS=300000
export NOCA_BROWSER_ROOT=/home/agent/.browser NOCA_LOG_DIR=/tmp/logs BROWSER_CDP_URL=http://127.0.0.1:9222 BROWSER_EXECUTABLE_PATH=/usr/bin/chromium
export PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/opt/noca/controllers
if [ "${1:-}" = session ]; then
  printf %s "$DBUS_SESSION_BUS_ADDRESS" > /tmp/session-bus
  openbox >/tmp/logs/openbox.log 2>&1 &
  /usr/libexec/at-spi-bus-launcher --launch-immediately >/tmp/logs/atspi.log 2>&1 &
  proxy=(--proxy-server=http://127.0.0.1:9)                       # nothing listens there: no way out unless one was given
  [ -S /run/desktop/egress.sock ] && proxy=(--proxy-server=http://127.0.0.1:3128)
  chromium --no-sandbox --disable-gpu --disable-dev-shm-usage --no-first-run --no-default-browser-check --password-store=basic \
    --force-renderer-accessibility --disable-background-networking --disable-component-update --disable-sync --disable-domain-reliability \
    --disable-breakpad --disable-features=Translate,OptimizationHints,MediaRouter,AutofillServerCommunication --metrics-recording-only \
    --proxy-bypass-list='<-loopback>' "${proxy[@]}" --user-data-dir=/home/agent/.browser/profile \
    --remote-debugging-address=127.0.0.1 --remote-debugging-port=9222 --window-position=0,0 --window-size=1280,800 \
    about:blank >/tmp/logs/chromium.log 2>&1 &
  cd /tmp                                                         # the controllers write their logs beside where they start
  NOCA_SERVICE_AUTH_TOKEN_FILE=/run/desktop/computer.token /opt/noca/venv/bin/python -m computer_controller.run_server >/tmp/logs/computer.log 2>&1 &
  (export NOCA_SERVICE_AUTH_TOKEN_FILE=/run/desktop/browser.token; exec /opt/noca/venv/bin/python /opt/noca/controllers/browser_controller/launcher.py) >/tmp/logs/browser.log 2>&1 &
  python3 /opt/desktop/relay.py /run/desktop /run/desktop-io >/tmp/logs/relay.log 2>&1 &
  wait -n                                                         # any of them ending ends the desktop
  exit 1
fi
mkdir -p "$XDG_RUNTIME_DIR" /tmp/logs /tmp/.X11-unix "$HOME/Documents"; chmod 700 "$XDG_RUNTIME_DIR"
[ -d /data ] && cp -r /data/. "$HOME/Documents/" 2>/dev/null || true
chmod -R u+w "$HOME/Documents"
touch "$XAUTHORITY"; xauth -q add :1 . "$(openssl rand -hex 16)"
Xvfb :1 -screen 0 "${DESKTOP_SIZE:-1280x800}x24" -nolisten tcp -auth "$XAUTHORITY" >/tmp/logs/xvfb.log 2>&1 &
for _ in $(seq 100); do xdpyinfo >/dev/null 2>&1 && break; sleep 0.05; done
exec dbus-run-session -- "$0" session
