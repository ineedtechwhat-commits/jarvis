#!/usr/bin/env bash
# Start JARVIS. Creates the venv on first run.
set -euo pipefail
cd "$(dirname "$0")"

PY=${PYTHON:-python3.11}
command -v "$PY" >/dev/null 2>&1 || PY=python3
VENV=.venv

if [ ! -d "$VENV" ]; then
  echo "[jarvis] creating venv with $PY"
  "$PY" -m venv "$VENV"
  "$VENV/bin/pip" install -q --upgrade pip
  "$VENV/bin/pip" install -q -r backend/requirements.txt
fi

[ -f .env ] || { cp .env.example .env; echo "[jarvis] created .env — add an LLM_API_KEY there for full conversation."; }

export JARVIS_HOST="${JARVIS_HOST:-127.0.0.1}"
export JARVIS_PORT="${JARVIS_PORT:-8000}"

echo "[jarvis] http://${JARVIS_HOST}:${JARVIS_PORT}"
exec "$VENV/bin/python" -m uvicorn backend.main:app --host "$JARVIS_HOST" --port "$JARVIS_PORT" "$@"
