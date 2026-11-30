#!/usr/bin/env bash
set -eu
cd "$(dirname "$0")"
PYTHON_BIN=".venv/bin/python3"
if [ ! -x "${PYTHON_BIN}" ]; then
    echo "Creating virtual environment (.venv)..."
    python3 -m venv .venv
fi
"${PYTHON_BIN}" -m pip install --upgrade pip
"${PYTHON_BIN}" -m pip install -r torf requests pyimgbox flask
exec "${PYTHON_BIN}" -m webui "$@"
