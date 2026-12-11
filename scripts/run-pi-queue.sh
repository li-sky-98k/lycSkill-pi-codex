#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
QUEUE_PY="$SCRIPT_DIR/run-pi-queue.py"

if [[ ! -f "$QUEUE_PY" ]]; then
  echo "[run-pi-queue.sh] ERROR: Missing run-pi-queue.py at: $QUEUE_PY" >&2
  exit 1
fi

PYTHON_BIN="${PYTHON_BIN:-$(command -v python3 || true)}"
if [[ -z "$PYTHON_BIN" ]]; then
  for candidate in "/usr/local/bin/python3" "/opt/homebrew/bin/python3" "/usr/bin/python3"; do
    if [[ -x "$candidate" ]]; then
      PYTHON_BIN="$candidate"
      break
    fi
  done
fi

if [[ -z "$PYTHON_BIN" || ! -x "$PYTHON_BIN" ]]; then
  echo "[run-pi-queue.sh] ERROR: Could not locate executable 'python3' (or set PYTHON_BIN)" >&2
  exit 1
fi

exec "$PYTHON_BIN" -B "$QUEUE_PY" "$@"
