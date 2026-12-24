#!/usr/bin/env bash
# 一条命令同时启动后端（:8000）和前端（:3000）。按 Ctrl+C 两个一起停。
# 首次使用先运行 scripts/setup-mac.sh 装好环境。
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"

[ -x "$ROOT/backend/.venv/bin/python" ] || { echo "还没装后端环境，先运行：bash scripts/setup-mac.sh"; exit 1; }
[ -d "$ROOT/frontend/node_modules" ] || { echo "还没装前端依赖，先运行：bash scripts/setup-mac.sh"; exit 1; }

cleanup() {
  trap - INT TERM EXIT
  echo; echo "正在停止…"
  kill 0 2>/dev/null || true
}
trap cleanup INT TERM EXIT

# PYTHONUNBUFFERED：经过管道时 Python 默认攒一批才输出，日志会看起来卡住
(cd "$ROOT/backend" && PYTHONUNBUFFERED=1 exec .venv/bin/python -m uvicorn main:app --reload --port 8000 2>&1 | sed 's/^/[后端] /') &
(cd "$ROOT/frontend" && exec npm run dev 2>&1 | sed 's/^/[前端] /') &

echo "后端 http://localhost:8000 · 前端 http://localhost:3000 （Ctrl+C 停止）"
wait
