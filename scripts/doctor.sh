#!/usr/bin/env bash
# Read-only host and deployment check. Changes nothing unless --sandbox is given
# (which runs one throwaway, network-less container to prove the isolation holds).
# Exit code 0 = ready, 1 = something required is missing.
set -u
cd "$(dirname "$0")/.."
ROOT="$(pwd)"
FAIL=0
ok()   { printf '  [ok]   %s\n' "$*"; }
warn() { printf '  [warn] %s\n' "$*"; }
bad()  { printf '  [FAIL] %s\n' "$*"; FAIL=1; }
have() { command -v "$1" >/dev/null 2>&1; }

echo "== Host"
ARCH="$(uname -m)"
[ "$ARCH" = "aarch64" ] && ok "architecture $ARCH" || warn "architecture is $ARCH (this project targets the ARM64 DGX Spark)"
[ -f /etc/dgx-release ] && ok "$(grep -E 'DGX_PRETTY_NAME|DGX_SWBUILD_VERSION' /etc/dgx-release | tr '\n' ' ')" || warn "no /etc/dgx-release (not DGX OS?)"
ok "kernel $(uname -r)"
if have nvidia-smi; then
  ok "GPU $(nvidia-smi --query-gpu=name,driver_version --format=csv,noheader 2>/dev/null | head -1)"
else
  bad "nvidia-smi not found"
fi
TOTAL=$(awk '/MemTotal/ {printf "%.1f", $2/1048576}' /proc/meminfo)
AVAIL=$(awk '/MemAvailable/ {printf "%.1f", $2/1048576}' /proc/meminfo)
ok "unified memory ${TOTAL} GiB total, ${AVAIL} GiB available"
ok "disk free $(df -h --output=avail "$ROOT" | tail -1 | tr -d ' ')"

echo "== Tooling"
if have python3; then
  PYV="$(python3 -c 'import sys; print("%d.%d.%d" % sys.version_info[:3])')"
  python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)' && ok "python $PYV" || bad "python $PYV (need 3.12+)"
else
  bad "python3 not found"
fi
if have docker && docker info >/dev/null 2>&1; then
  ok "docker $(docker version --format '{{.Server.Version}}' 2>/dev/null), usable by $(id -un)"
else
  bad "docker is not usable by this user"
fi
have nvidia-ctk && ok "$(nvidia-ctk --version 2>/dev/null | head -1)" || warn "nvidia-ctk not found"

echo "== Project"
[ -x .venv/bin/ai-workforce ] && ok "virtualenv and CLI installed" || bad "run scripts/bootstrap.sh"
if [ -f .env ]; then
  PERM="$(stat -c %a .env 2>/dev/null || echo '?')"
  [ "$PERM" = "600" ] && ok ".env present (mode 600)" || warn ".env mode is $PERM; run: chmod 600 .env"
else
  bad ".env missing; run scripts/bootstrap.sh"
fi
[ -d data/synthetic/vendor_review ] && ok "synthetic document pack present" || warn "synthetic data missing"

echo "== Artifacts"
VLLM_IMG="$(grep -h -o 'nvcr.io/nvidia/vllm:[A-Za-z0-9._-]*' reports/cookbooks/*.md 2>/dev/null | head -1)"
VLLM_IMG="${VLLM_IMG:-nvcr.io/nvidia/vllm:26.10.pre1-py3}"
if docker image inspect "$VLLM_IMG" >/dev/null 2>&1; then
  ok "inference image $VLLM_IMG $(docker image inspect "$VLLM_IMG" --format '{{index .RepoDigests 0}}' | cut -d@ -f2 | cut -c1-19)..."
else
  warn "inference image $VLLM_IMG not pulled (a large download; needs operator approval)"
fi
for REPO in models--nvidia--Qwen3.8-27B-NVFP4 models--z-lab--Qwen3.8-27B-DFlash2; do
  REF="$HOME/.cache/huggingface/hub/$REPO/refs/main"
  [ -f "$REF" ] && ok "$REPO at $(cut -c1-12 "$REF")" || warn "$REPO not cached (download needs operator approval)"
done
if docker image inspect python:3.12-slim >/dev/null 2>&1; then ok "sandbox image python:3.12-slim present"; else warn "sandbox image missing; scripts/bootstrap.sh pulls it (about 45 MB)"; fi

echo "== Services"
cfg() { awk -v sec="$1" -v key="$2" '$0 ~ "^"sec":" {f=1; next} /^[^ #]/ {f=0} f && $1 == key":" {print $2; exit}' config/settings.yaml; }
ME="$(id -un)"
API_PORT="$(cfg api port)"
INF_PORT="$(cfg inference port)"
INF_HOST="$(cfg inference host)"
INF_NET="$(cfg inference network)"
INF_NAME="$(cfg inference container_name)"; INF_NAME="${INF_NAME:-asaw-vllm}"
INF_IPC="$(cfg inference ipc)"
INF_USER="$(cfg inference user)"
INF_SOCK="$(cfg inference socket)"; INF_SOCK="${INF_SOCK:-var/run/vllm.sock}"
case "$INF_SOCK" in /*) ;; "~/"*) INF_SOCK="$HOME/${INF_SOCK#\~/}" ;; *) INF_SOCK="$ROOT/$INF_SOCK" ;; esac
L="$(ss -ltnH 2>/dev/null | awk '{print $4}' | grep -E ":$API_PORT\$" | head -1)"
if [ -z "$L" ]; then ok "API port $API_PORT not listening"
elif echo "$L" | grep -q '^127\.0\.0\.1:'; then ok "API port $API_PORT listening on loopback only"
else bad "API port $API_PORT is listening on a non-loopback address ($L)"; fi
RUNNING="$(docker ps --filter "name=^${INF_NAME}\$" --format '{{.Names}}' 2>/dev/null)"

if [ "$INF_NET" = "none" ]; then
  # No network at all: the model container has only its own loopback, and the API is a Unix socket.
  SOCK_DIR="$(dirname "$INF_SOCK")"
  if [ -d "$SOCK_DIR" ]; then
    PERM="$(stat -c '%U %a' "$SOCK_DIR" 2>/dev/null)"
    [ "$PERM" = "$ME 700" ] && ok "socket directory is private to $ME (mode 700)" \
      || bad "socket directory $SOCK_DIR is '$PERM'; it must belong to $ME with mode 700"
    EXTRA="$(ls -A "$SOCK_DIR" 2>/dev/null | grep -v -x "$(basename "$INF_SOCK")" | tr '\n' ' ')"
    [ -z "$EXTRA" ] || warn "unexpected files in the socket directory: $EXTRA"
  else
    ok "socket directory not created yet (it is made when the model first starts)"
  fi
  if [ -n "$RUNNING" ]; then
    MODE="$(docker inspect "$INF_NAME" --format '{{.HostConfig.NetworkMode}}' 2>/dev/null)"
    IFACES="$(docker exec "$INF_NAME" ls /sys/class/net 2>/dev/null | tr '\n' ' ' | sed 's/ *$//')"
    PORTS="$(docker port "$INF_NAME" 2>/dev/null)"
    if [ "$MODE" = "none" ] && [ "$IFACES" = "lo" ] && [ -z "$PORTS" ]; then
      ok "model container has no network: its only interface is its own loopback, and nothing is published"
    else
      bad "model container runs with network '$MODE' (interfaces: ${IFACES:-unknown}) but settings.yaml asks for none; restart it: scripts/stop.sh --model && scripts/start.sh --model"
    fi
    ok "inference container $(docker ps --filter "name=^${INF_NAME}\$" --format '{{.Names}}: {{.Status}}' 2>/dev/null)"
    if [ -S "$INF_SOCK" ]; then
      PERM="$(stat -c '%U %a' "$INF_SOCK" 2>/dev/null)"
      [ "$PERM" = "$ME 600" ] && ok "API socket belongs to $ME (mode 600)" \
        || warn "API socket is '$PERM', expected '$ME 600' (it is handed over while the model starts)"
    fi
    curl -s -o /dev/null -m 3 -w '%{http_code}' --unix-socket "$INF_SOCK" http://asaw-vllm/health 2>/dev/null | grep -q 200 \
      && ok "inference endpoint healthy on its Unix socket (only $ME on this machine can open it)" \
      || warn "inference endpoint not answering (still loading, or stopped)"
  else
    warn "inference endpoint not running"
  fi
  for NET in $(docker network ls --filter label=asaw.managed=true --format '{{.Name}}' 2>/dev/null); do
    [ -z "$(docker network inspect "$NET" --format '{{range .Containers}}{{.Name}} {{end}}' 2>/dev/null)" ] \
      && warn "Docker network $NET is left over from the internal-network mode and unused; remove it with: docker network rm $NET"
  done
else
  # Internal Docker network: no route to the LAN or the internet, API at INF_HOST:INF_PORT from this machine.
  L="$(ss -ltnH 2>/dev/null | awk '{print $4}' | grep -E ":$INF_PORT\$" | head -1)"
  [ -z "$L" ] && ok "inference port $INF_PORT is not exposed on any host interface" || bad "inference port $INF_PORT is listening on the host ($L); it should only exist inside $INF_NET"
  if docker network inspect "$INF_NET" >/dev/null 2>&1; then
    [ "$(docker network inspect "$INF_NET" --format '{{.Internal}}')" = "true" ] && ok "data-plane network $INF_NET is internal (no route to the LAN or the internet)" || bad "network $INF_NET is not internal"
    # An internal network still lets its containers talk to this machine through the bridge address,
    # so anything listening on all interfaces (or on that address) is reachable from the model container.
    GW="$(docker network inspect "$INF_NET" --format '{{(index .IPAM.Config 0).Gateway}}' 2>/dev/null)"
    OPEN="$(ss -ltnpH 2>/dev/null | awk -v gw="$GW" '{
        n = split($4, a, ":"); port = a[n]; addr = substr($4, 1, length($4) - length(port) - 1)
        if (addr == "0.0.0.0" || addr == "*" || addr == gw) {            # the IPv4 paths the container has
          name = ""; if (match($0, /\(\("[^"]+"/)) name = substr($0, RSTART + 3, RLENGTH - 4)
          printf "%s%s ", port, (name != "" ? "(" name ")" : "")
        }}' | tr ' ' '\n' | sort -u | tr '\n' ' ')"
    if [ -n "$OPEN" ]; then
      warn "services on this machine reachable from the model container via $GW: $OPEN(set 'network: none' in config/settings.yaml to close this)"
    else
      ok "no service on this machine listens where the model container could reach it"
    fi
  fi
  [ -n "$RUNNING" ] && ok "inference container $(docker ps --filter "name=^${INF_NAME}\$" --format '{{.Names}}: {{.Status}}' 2>/dev/null)"
  curl -s -o /dev/null -m 3 -w '%{http_code}' "http://${INF_HOST}:${INF_PORT}/health" 2>/dev/null | grep -q 200 && ok "inference endpoint healthy at ${INF_HOST}:${INF_PORT} (reachable from this machine only)" || warn "inference endpoint not running"
fi
if [ -n "$RUNNING" ]; then
  IPC_MODE="$(docker inspect "$INF_NAME" --format '{{.HostConfig.IpcMode}}' 2>/dev/null)"
  if [ "$IPC_MODE" = "private" ]; then
    ok "model container has its own IPC namespace and /dev/shm"
  elif [ "$INF_IPC" = "private" ]; then
    bad "model container runs with ipc '$IPC_MODE' but settings.yaml asks for private; restart it: scripts/stop.sh --model && scripts/start.sh --model"
  else
    warn "model container shares this machine's IPC namespace and /dev/shm (ipc '$IPC_MODE', as in NVIDIA's recipe); set 'ipc: private' in config/settings.yaml to separate them"
  fi
  RUN_UID="$(docker exec "$INF_NAME" id -u 2>/dev/null)"
  PRIV="$(docker exec "$INF_NAME" sh -c "awk '/^(NoNewPrivs|CapEff|CapBnd):/ {printf \"%s=%s \", \$1, \$2}' /proc/1/status" 2>/dev/null)"
  if [ -n "$RUN_UID" ] && [ "$RUN_UID" != "0" ]; then
    if echo "$PRIV" | grep -q 'CapEff:=0000000000000000' && echo "$PRIV" | grep -q 'CapBnd:=0000000000000000' && echo "$PRIV" | grep -q 'NoNewPrivs:=1'; then
      ok "model runs as uid $RUN_UID inside its container, not root, with no capabilities and no way to regain privileges"
    else
      warn "model runs as uid $RUN_UID inside its container, but privileges are not fully dropped ($PRIV)"
    fi
  elif [ -n "$INF_USER" ]; then
    bad "model runs as root inside its container but settings.yaml asks for user '$INF_USER'; restart it: scripts/stop.sh --model && scripts/start.sh --model"
  else
    warn "model runs as root inside its container (as in NVIDIA's recipe); set 'user: operator' in config/settings.yaml to change that"
  fi
fi
curl -s -o /dev/null -m 3 -w '%{http_code}' "http://127.0.0.1:${API_PORT}/healthz" 2>/dev/null | grep -q 200 && ok "API healthy" || warn "API not running"
OTHER="$(docker ps --format '{{.Names}}' 2>/dev/null | grep -v -E '^asaw-' | tr '\n' ' ')"
[ -n "$OTHER" ] && ok "other containers left untouched: $OTHER" || ok "no other containers running"

if [ "${1:-}" = "--sandbox" ] && [ -x .venv/bin/python ]; then
  echo "== Sandbox isolation probe"
  .venv/bin/python - <<'PY' 2>/dev/null
import json, tempfile, pathlib
from asaw.sandbox.runner import SandboxRunner
ws, data = pathlib.Path(tempfile.mkdtemp()), pathlib.Path(tempfile.mkdtemp())
(data / "doc.txt").write_text("x")
p = SandboxRunner().probe(ws, data).get("probe") or {}
for k, v in p.items():
    bad = v in ("REACHABLE", "WRITABLE") or (k in ("/root/.ssh", "/etc/shadow", "/var/run/docker.sock") and not str(v).startswith("denied"))
    print(f"  [{'FAIL' if bad else 'ok'}]   {k}: {v}")
PY
fi

echo
[ "$FAIL" = "0" ] && echo "doctor: ready" || echo "doctor: problems found (see FAIL lines)"
exit "$FAIL"
