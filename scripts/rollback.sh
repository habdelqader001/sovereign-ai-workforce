#!/usr/bin/env bash
# Rollback and restore.
#   scripts/rollback.sh --model [reason] take the active model out of production (its approval is withdrawn)
#                                        and return to the previous production model, if one is still approved
#   scripts/rollback.sh --stop-all       stop API, inference and sandbox containers; delete nothing
#   scripts/rollback.sh --uninstall      show exactly what a full removal would delete
#   scripts/rollback.sh --uninstall --yes [--remove-images] [--remove-models]
# This project never changed drivers, firmware, the firewall, the Docker daemon
# configuration or any pre-existing service, so restoring the host means removing
# only what is listed by --uninstall.
set -uo pipefail
cd "$(dirname "$0")/.."
ROOT="$(pwd)"
MODE="${1:-}"
shift || true

VLLM_IMAGE="nvcr.io/nvidia/vllm:26.10.pre1-py3"
CACHE="$HOME/.cache/huggingface/hub"
MODEL_DIRS=("$CACHE/models--nvidia--Qwen3.8-27B-NVFP4" "$CACHE/models--z-lab--Qwen3.8-27B-DFlash2")

case "$MODE" in
  --model)
    set -a; [ -f .env ] && . ./.env; set +a
    : "${ASAW_APPROVER_TOKEN:?approver token not found in .env}"
    echo "Registry rollback (human action, recorded in the audit trail):"
    # The token is handed over by environment variable so it never shows up in a process list.
    if ! ASAW_APPROVER_TOKEN_INPUT="$ASAW_APPROVER_TOKEN" .venv/bin/ai-workforce models rollback \
         --approver "${ASAW_OPERATOR:-operator}" --reason "${1:-operator rollback via rollback.sh}"; then
      echo "Rollback refused; the registry and the running model were left as they were."
      exit 1
    fi
    TARGET="$(.venv/bin/python -c "from asaw.model_registry import registry; print(registry.active_model() or '')" 2>/dev/null)"
    if [ -n "$TARGET" ]; then
      echo "Loading rollback target $TARGET ..."
      .venv/bin/ai-workforce models serve "$TARGET" --purpose production >/dev/null 2>&1 && echo "serving $TARGET"
    else
      echo "No previous production model to return to: unloading the rolled-back model."
      echo "Production jobs are refused until an operator approves and activates a model."
      scripts/stop.sh --model
    fi
    ;;
  --stop-all)
    scripts/stop.sh --all
    ;;
  --uninstall)
    YES=0; RMI=0; RMM=0
    for a in "$@"; do
      case "$a" in --yes) YES=1 ;; --remove-images) RMI=1 ;; --remove-models) RMM=1 ;; esac
    done
    echo "A full removal would delete:"
    echo "  - containers labelled asaw.managed / asaw.sandbox / asaw.ingest / asaw.run, the sandbox images with added tools, any Docker network this project created,"
    echo "    and the Docker volumes asaw-engine-cache and asaw-engine-home (engine caches)"
    echo "  - $ROOT/.venv, $ROOT/var, $ROOT/logs  ($(du -sh .venv var logs 2>/dev/null | awk '{s=s" "$1} END{print s}'))"
    [ "$RMI" = "1" ] && echo "  - Docker images: $VLLM_IMAGE, python:3.12-slim"
    [ "$RMM" = "1" ] && for d in "${MODEL_DIRS[@]}"; do [ -d "$d" ] && echo "  - $d ($(du -sh "$d" | cut -f1))"; done
    echo "It would keep: source code, config, reports, data, .env"
    [ "$RMI" = "0" ] && echo "               Docker images (add --remove-images)"
    [ "$RMM" = "0" ] && echo "               model weights in the Hugging Face cache (add --remove-models)"
    if [ "$YES" != "1" ]; then
      echo; echo "Nothing was removed. Re-run with --yes to proceed."
      exit 0
    fi
    scripts/stop.sh --all
    docker ps -aq --filter label=asaw.run | xargs -r docker rm -f -v >/dev/null 2>&1 || true
    docker images -q --filter label=asaw.abilities=true | sort -u | xargs -r docker rmi -f >/dev/null 2>&1 || true
    docker network ls -q --filter label=asaw.managed=true | xargs -r docker network rm >/dev/null 2>&1 || true
    docker volume rm asaw-engine-cache >/dev/null 2>&1 || true
    docker volume ls -q --filter label=asaw.managed=true | xargs -r docker volume rm >/dev/null 2>&1 || true
    rm -rf .venv var logs
    [ "$RMI" = "1" ] && docker rmi "$VLLM_IMAGE" python:3.12-slim >/dev/null 2>&1
    if [ "$RMM" = "1" ]; then for d in "${MODEL_DIRS[@]}"; do rm -rf "$d"; done; fi
    echo "Removed. To finish, delete the project folder itself: rm -rf $ROOT"
    ;;
  *)
    sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'
    exit 2
    ;;
esac
