#!/usr/bin/env bash
# Convenience: set up (once) and activate the local dev virtualenv.
#   source activate.sh
set -e
cd "$(dirname "${BASH_SOURCE[0]}")"
if [ ! -d .venv ]; then
  echo "creating .venv…"
  python3 -m venv .venv
  ./.venv/bin/pip install -q --upgrade pip
  ./.venv/bin/pip install -q -r requirements-dev.txt
  ./.venv/bin/pip install -q -e .
fi
# shellcheck disable=SC1091
source .venv/bin/activate
echo "understudy dev env active. try:  understudy doctor   |   pytest"
