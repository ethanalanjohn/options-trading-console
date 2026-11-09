#!/usr/bin/env bash
# run.sh — start IronDesk API server (dev mode)
#
# Usage:
#   ./run.sh          # start API on :8420
#   ./run.sh --prod   # build frontend and serve static from FastAPI

set -euo pipefail
cd "$(dirname "$0")"

PYTHON="${PYTHON:-python3}"
PORT="${IRONDESK_PORT:-8420}"

# ---- dependency check ----
if ! "$PYTHON" -c "import fastapi" 2>/dev/null; then
    echo "[irondesk] Installing Python dependencies..."
    "$PYTHON" -m pip install -q -r requirements.txt
fi

# ---- create data dir ----
mkdir -p data

echo "[irondesk] Starting IronDesk API on http://localhost:${PORT}"
echo "[irondesk] Feed source: $(grep 'primary' config.toml | head -1)"
echo "[irondesk] Paper mode: $(grep 'paper_mode' config.toml | head -1)"
echo ""
echo "[irondesk] Press Ctrl+C to stop."
echo ""

exec "$PYTHON" -m uvicorn backend.main:app \
    --host 127.0.0.1 \
    --port "$PORT" \
    --reload \
    --reload-dir backend \
    --log-level info
