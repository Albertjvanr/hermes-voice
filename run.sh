#!/bin/sh
set -eu
umask 077
cd "$(dirname "$0")"
PY=${VOICE_HERMES_PYTHON:-.venv/bin/python}
if ! command -v "$PY" >/dev/null; then
    printf '%s\n' 'Set VOICE_HERMES_PYTHON or create .venv as described in README.md.' >&2
    exit 1
fi
if [ "$#" -eq 0 ]; then set -- serve; fi
exec "$PY" -m voice_hermes "$@"
