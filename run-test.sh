#!/usr/bin/env bash
# Run the test suite in the local venv (creates it if missing).
set -e
cd "$(dirname "${BASH_SOURCE[0]}")"
if [ ! -d .venv ]; then
  python3 -m venv .venv
  ./.venv/bin/pip install -q --upgrade pip
  ./.venv/bin/pip install -q -r requirements-dev.txt
fi
exec ./.venv/bin/python -m pytest "$@"
