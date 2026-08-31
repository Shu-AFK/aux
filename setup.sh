#!/usr/bin/env bash
# Create the virtualenv and install dependencies.
set -euo pipefail
cd "$(dirname "$0")"
python3 -m venv .venv
./.venv/bin/python -m pip install --upgrade pip
./.venv/bin/pip install -r requirements.txt
echo
echo "Done. Start it with:  ./aux"
echo "Audio sources:        ./aux --list-audio"
