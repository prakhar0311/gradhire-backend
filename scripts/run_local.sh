#!/usr/bin/env bash
# Runs the backend on this Mac (not Render), with .env keys like production.
#   scripts/run_local.sh                           # models by plan, as on Render
#   REWRITE_MODEL=gpt-4o-mini scripts/run_local.sh  # one rewrite model for everyone
# Models and limits: app/services/ai_config.py. The iOS Simulator reaches
# this server at http://127.0.0.1:8000.
set -euo pipefail
cd "$(dirname "$0")/.."
echo "Rewrite model: ${REWRITE_MODEL:-by plan (free: ${FREE_REWRITE_MODEL:-gpt-4o-mini}, premium: ${PREMIUM_REWRITE_MODEL:-gpt-4o})}"
echo "Backend: http://127.0.0.1:8000 (Ctrl+C to stop)"
exec venv/bin/uvicorn app.main:app --host 127.0.0.1 --port "${PORT:-8000}"
