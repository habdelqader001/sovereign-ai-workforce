#!/usr/bin/env bash
# Idempotent project setup. User-space only: no sudo, no system packages, no
# Docker daemon changes. Large downloads are NOT performed here unless you pass
# --approve-baseline-download, because they need an explicit operator decision.
set -euo pipefail
cd "$(dirname "$0")/.."
APPROVE_DOWNLOAD=0
[ "${1:-}" = "--approve-baseline-download" ] && APPROVE_DOWNLOAD=1

VLLM_IMAGE="nvcr.io/nvidia/vllm:26.10.pre1-py3"
VLLM_DIGEST="sha256:cb38bbefdbc3e9fe045f931dd72cbd58cd48985c7e09916bcc6c15c10f39b929"
BASELINE="nvidia/Qwen3.8-27B-NVFP4"
BASELINE_REV="482ca0f3832238542f8f5295dde86b5f22711d80"
DRAFT="z-lab/Qwen3.8-27B-DFlash2"
DRAFT_REV="50307d4c4cde6860d4eee73e2547cd786fe8e8a4"

echo "[1/7] Python environment"
[ -x .venv/bin/python ] || python3 -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.lock          # the versions this version of the app was tested with
.venv/bin/pip install -q --no-deps -e .
echo "      $(wc -l < requirements.lock) packages installed, as pinned in requirements.lock"

echo "[2/7] Local secrets (.env)"
if [ ! -f .env ]; then
  umask 077
  .venv/bin/python - > .env <<'PY'
import secrets
for name in ("ASAW_API_TOKEN", "ASAW_APPROVER_TOKEN", "ASAW_VLLM_API_KEY"):
    print(f"{name}={secrets.token_urlsafe(32)}")
print("HF_TOKEN=")
PY
  echo "      generated .env (mode 600); it is ignored by git"
else
  chmod 600 .env
  echo "      .env already present; left unchanged"
fi

echo "[3/7] Folders, database and synthetic data"
mkdir -p var logs reports/generated
[ -d data/synthetic/vendor_review ] || .venv/bin/python -m asaw.evaluation.synthetic data/synthetic >/dev/null
.venv/bin/python -c "from asaw import db; db.connect().close(); print('      database ready at', db.settings().db_path)"

echo "[4/7] Sandbox image (small, official Docker library image)"
if ! docker image inspect python:3.12-slim >/dev/null 2>&1; then
  docker pull -q python:3.12-slim >/dev/null
fi
SBX="$(docker image inspect python:3.12-slim --format '{{index .RepoDigests 0}}' | cut -d@ -f2)"
printf '{"image": "python:3.12-slim", "digest": "%s"}\n' "$SBX" > var/sandbox_image.json
echo "      pinned python:3.12-slim@${SBX:0:19}..."
.venv/bin/python -m asaw.abilities.setup 2>/dev/null || true                  # a run asks for them later when this did not work

echo "[5/7] Baseline inference artifacts"
NEED=0
docker image inspect "$VLLM_IMAGE" >/dev/null 2>&1 || NEED=1
[ -f "$HOME/.cache/huggingface/hub/models--nvidia--Qwen3.8-27B-NVFP4/refs/main" ] || NEED=1
[ -f "$HOME/.cache/huggingface/hub/models--z-lab--Qwen3.8-27B-DFlash2/refs/main" ] || NEED=1
if [ "$NEED" = "0" ]; then
  HAVE="$(docker image inspect "$VLLM_IMAGE" --format '{{index .RepoDigests 0}}' | cut -d@ -f2)"
  [ "$HAVE" = "$VLLM_DIGEST" ] && echo "      image digest matches the pinned recipe" || echo "      WARNING: image digest $HAVE differs from pinned $VLLM_DIGEST"
  echo "      model caches present"
elif [ "$APPROVE_DOWNLOAD" = "1" ]; then
  echo "      downloading (operator approved): image ~11 GB, weights ~22 GB, draft model ~4 GB"
  docker pull "$VLLM_IMAGE"
  HF_HUB_DISABLE_XET=1 HF_HUB_DISABLE_TELEMETRY=1 .venv/bin/hf download "$BASELINE" --revision "$BASELINE_REV" >/dev/null
  HF_HUB_DISABLE_XET=1 HF_HUB_DISABLE_TELEMETRY=1 .venv/bin/hf download "$DRAFT" --revision "$DRAFT_REV" >/dev/null
  mkdir -p "$HOME/.cache/huggingface/hub/models--nvidia--Qwen3.8-27B-NVFP4/refs" "$HOME/.cache/huggingface/hub/models--z-lab--Qwen3.8-27B-DFlash2/refs"
  printf '%s' "$BASELINE_REV" > "$HOME/.cache/huggingface/hub/models--nvidia--Qwen3.8-27B-NVFP4/refs/main"
  printf '%s' "$DRAFT_REV" > "$HOME/.cache/huggingface/hub/models--z-lab--Qwen3.8-27B-DFlash2/refs/main"
else
  cat <<EOF
      NOT downloaded. These need an explicit operator decision (about 37 GB):
        docker pull $VLLM_IMAGE        # expect digest $VLLM_DIGEST
        hf download $BASELINE --revision $BASELINE_REV
        hf download $DRAFT --revision $DRAFT_REV
      Re-run with:  scripts/bootstrap.sh --approve-baseline-download
EOF
fi

echo "[6/7] Registry"
.venv/bin/ai-workforce cookbooks inspect "$BASELINE" --json 2>/dev/null | .venv/bin/python -c "
import json, sys
d = json.load(sys.stdin)
print('      baseline documented: profile v%s (%s), %s sources' % (d.get('profile_version'), d.get('profile_status'), d.get('sources')))" \
  || echo "      could not reach the documentation sources now; run later: ai-workforce cookbooks inspect $BASELINE"
.venv/bin/ai-workforce models check "$BASELINE" >/dev/null 2>&1 || true

echo "[7/7] Desktop shortcut"
scripts/desktop_shortcut.sh

echo
echo "Bootstrap complete. Next: scripts/doctor.sh, then scripts/start.sh"
