#!/usr/bin/env bash
# One command to start the GUI: sets up .venv on first run, then opens
# http://localhost:8765. Extra args go to the server, e.g. ./run-gui.sh --port 9000
set -euo pipefail
cd "$(dirname "$0")"

PY=.venv/bin/python
if [ ! -x "$PY" ]; then
  echo "Creating .venv (first run only)..."
  if command -v uv >/dev/null; then
    uv venv --python 3.11 .venv
  else
    BASE=""
    for p in python3.12 python3.11 python3.10; do command -v "$p" >/dev/null && { BASE=$p; break; }; done
    [ -n "$BASE" ] || { echo "Need Python 3.10-3.12 (cadquery doesn't support 3.13+), or install uv: https://docs.astral.sh/uv/"; exit 1; }
    "$BASE" -m venv .venv
  fi
fi

STAMP=.venv/.gui-deps
if [ ! -f "$STAMP" ] || [ requirements-gui.txt -nt "$STAMP" ] || [ requirements.txt -nt "$STAMP" ]; then
  echo "Installing dependencies (first run takes a few minutes for cadquery)..."
  if command -v uv >/dev/null; then
    uv pip install --python "$PY" -r requirements-gui.txt
  else
    "$PY" -m pip install -r requirements-gui.txt
  fi
  touch "$STAMP"
fi

exec "$PY" -m link_gen.cli gui "$@"
