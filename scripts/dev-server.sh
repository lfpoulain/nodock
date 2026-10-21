#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV_DIR="${NODOCK_DEV_VENV:-$ROOT/.venv}"
PYTHON_BIN="${PYTHON:-python3}"

export NODOCK_HOME="${NODOCK_HOME:-$ROOT/.nodock-dev}"
export NODOCK_ADMIN_USER="${NODOCK_ADMIN_USER:-admin}"
export NODOCK_ADMIN_PASSWORD="${NODOCK_ADMIN_PASSWORD:-admin}"
export NODOCK_HOST="${NODOCK_HOST:-0.0.0.0}"
export NODOCK_PORT="${NODOCK_PORT:-8080}"

if [[ ! -x "$VENV_DIR/bin/python" ]]; then
  "$PYTHON_BIN" -m venv "$VENV_DIR"
fi

VENV_PYTHON="$VENV_DIR/bin/python"

if [[ "${NODOCK_SKIP_INSTALL:-0}" != "1" ]]; then
  "$VENV_PYTHON" -m pip install --upgrade pip
  "$VENV_PYTHON" -m pip install -c "$ROOT/requirements.lock" -e "${ROOT}[dev]"
fi

mkdir -p "$NODOCK_HOME"

echo "Nodock dev server"
echo "  code: $ROOT"
echo "  venv: $VENV_DIR"
echo "  data: $NODOCK_HOME"
echo "  bind: $NODOCK_HOST:$NODOCK_PORT"
echo "  url:  http://127.0.0.1:$NODOCK_PORT"
if [[ "$NODOCK_HOST" == "0.0.0.0" ]]; then
  echo "  lan:  http://<ip-de-cette-machine>:$NODOCK_PORT"
fi
echo "  user: $NODOCK_ADMIN_USER"
echo

cd "$ROOT"
exec "$VENV_PYTHON" -m uvicorn nodock.main:app --reload --reload-dir "$ROOT/nodock" --host "$NODOCK_HOST" --port "$NODOCK_PORT"
