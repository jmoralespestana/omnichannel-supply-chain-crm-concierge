#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_DIR"

PORT="${APP_PORT:-8095}"
HOST="${APP_HOST:-127.0.0.1}"

if [[ "${1:-}" == "--stop" ]]; then
  fuser -k "${PORT}/tcp" >/dev/null 2>&1 || true
  echo "🛑 Stopped server on port ${PORT}."
  exit 0
fi

if [[ ! -x "$PROJECT_DIR/.venv/bin/python" ]]; then
  uv sync --all-groups
fi
test -f "$PROJECT_DIR/.env" || cp "$PROJECT_DIR/.env.example" "$PROJECT_DIR/.env"
mkdir -p "$PROJECT_DIR/data"

exec env PYTHONPATH="$PROJECT_DIR" "$PROJECT_DIR/.venv/bin/python" -m uvicorn app.main:app \
  --host "$HOST" --port "$PORT" --reload
