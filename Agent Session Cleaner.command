#!/bin/zsh
set -eu
cd -- "${0:A:h}"
if [[ -x .venv/bin/asc ]]; then
    exec .venv/bin/asc ui --port 0
fi
exec uv run asc ui --port 0
