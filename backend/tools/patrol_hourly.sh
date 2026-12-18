#!/bin/sh
set -u
cd /opt/ai-football/backend || exit 1
export APP_ENV=master
export PYTHONUNBUFFERED=1
exec .venv/bin/python tools/patrol_hourly.py "$@"
