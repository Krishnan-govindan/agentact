#!/bin/sh
# Container entrypoint: synthetic data on first boot, memory once per volume, then the server.
cd /app 2>/dev/null || cd "$(dirname "$0")/.."
mkdir -p .cognee data

# A lock left on the volume by the previous container would point at a reused PID.
rm -f .cognee/server.lock

if [ ! -f data/agentact.duckdb ]; then
  echo "start: seeding SYNTHETIC campaign data"
  python -m agentact.cli reset || echo "start: reset failed"
fi

if [ ! -f .cognee/.loaded ]; then
  echo "start: loading memory into Cognee (first boot on this volume)"
  if python -m agentact.cli load-memory; then
    touch .cognee/.loaded
  else
    echo "start: load-memory failed (is LLM_API_KEY set?); the server starts anyway"
  fi
fi

echo "start: server on ${HOST:-0.0.0.0}:${PORT:-8080}"
export HOST="${HOST:-0.0.0.0}"
export PORT="${PORT:-8080}"
exec python -m agentact.server
