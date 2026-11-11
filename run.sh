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

# ---- keep the machine awake while the server runs (macOS) ----
# APScheduler cannot fire while the Mac sleeps: on 2026-11-11 an overnight
# sleep (23:00-09:26 CET) swallowed every 09:20-13:50 IST snapshot tick and the
# dashboard showed the previous session until a manual refresh.  caffeinate -i
# blocks idle sleep and -s keeps the system awake on AC power for as long as
# the uvicorn process (the --reload parent, so for the whole run) lives.  It
# does not stop a lid-close or a manual/scheduled sleep (that needs pmset,
# outside this repo); those cases are covered by the scheduler's misfire
# handling and catch_up job.  On systems without caffeinate this is a no-op.
CAFFEINATE=()
if command -v caffeinate >/dev/null 2>&1; then
    CAFFEINATE=(caffeinate -i -s)
fi

# "${arr[@]+"${arr[@]}"}" expands an empty array safely under `set -u` on the
# bash 3.2 that ships with macOS.
exec "${CAFFEINATE[@]+"${CAFFEINATE[@]}"}" "$PYTHON" -m uvicorn backend.main:app \
    --host 127.0.0.1 \
    --port "$PORT" \
    --reload \
    --reload-dir backend \
    --log-level info
