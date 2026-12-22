#!/bin/bash
# Builds the picture of the desktop on this machine (about 2.7 GB). It fetches NVIDIA NOCA at one reviewed commit and takes only its
# computer and browser controllers; the rest comes from Debian and PyPI. The image is for this machine: it holds GPL-licensed
# packages, so do not publish it.
set -euo pipefail
NOCA=ae9ed5d148dfca28a785139aa37b3e50e23b9c1e
IMAGE=${1:-asaw-desktop:1}
here=$(cd "$(dirname "$0")" && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
git init -q "$work/noca"
git -C "$work/noca" fetch -q --depth 1 https://github.com/NVIDIA/NOCA.git "$NOCA"
[ "$(git -C "$work/noca" rev-parse FETCH_HEAD)" = "$NOCA" ] || { echo "That is not the reviewed version of NOCA." >&2; exit 1; }
mkdir "$work/image"
git -C "$work/noca" archive "$NOCA" controllers/computer_controller controllers/browser_controller controllers/http_auth controllers/service_transport.py \
  controllers/service_child_env.py controllers/requirements.txt controllers/LICENSE controllers/NOTICE controllers/THIRD_PARTY_NOTICES.md | tar -x -C "$work/image"
rm -rf "$work/image/controllers/computer_controller/tests" "$work/image/controllers/computer_controller/legacy"
cp "$here/Dockerfile" "$here/start.sh" "$here/screen.sh" "$here/relay.py" "$here/adapt.py" "$work/image/"
docker build -t "$IMAGE" "$work/image"
