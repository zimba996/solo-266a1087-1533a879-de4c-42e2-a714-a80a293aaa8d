#!/usr/bin/env bash
# 不使用 Docker 时的本地启动脚本（需要 Python 3.10+ 与 pip/venv）。
set -euo pipefail
cd "$(dirname "$0")/.."

if [ ! -d .venv ]; then
  python3 -m venv .venv
  .venv/bin/python -m pip install --upgrade pip
  .venv/bin/python -m pip install -r requirements.txt
fi

export PORT="${PORT:-8000}"
exec .venv/bin/python -m waitress --host=0.0.0.0 --port="${PORT}" app.server:app
