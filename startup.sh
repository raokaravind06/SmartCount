#!/usr/bin/env sh
set -eu
# Shared volatile reservations require exactly one worker and instance.
exec python -m uvicorn main:app --host 0.0.0.0 --port "${PORT:-8000}" --workers 1 --no-access-log
