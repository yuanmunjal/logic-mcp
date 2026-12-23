#!/bin/bash
# Rebuild the privileged helper and verify the Python environment.
set -euo pipefail
cd "$(dirname "$0")"

echo "==> building bin/logicctl"
mkdir -p bin
swiftc -swift-version 5 -O -o bin/logicctl src/logicctl.swift \
  -framework ApplicationServices -framework CoreMIDI \
  -framework CoreGraphics -framework AppKit

echo "==> checking python env"
if [ ! -x .venv/bin/python ]; then
  echo "creating venv (needs python3.10+)"
  "$(command -v python3.12 || command -v python3)" -m venv .venv
  ./.venv/bin/pip install --quiet --upgrade pip
  ./.venv/bin/pip install --quiet -r requirements.txt
fi
./.venv/bin/python -c "import mcp; print('    mcp OK')"

echo "==> smoke test"
printf '%s\n' '{"cmd":"ping","id":1}' '{"cmd":"midi.list","id":2}' '{"cmd":"quit"}' | ./bin/logicctl
echo "==> done"
