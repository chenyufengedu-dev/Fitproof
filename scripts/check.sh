#!/usr/bin/env bash
# 全量检查：前端测试、后端测试、正式构建（构建时会一并查代码规范和类型）。三项同时跑，约 20 秒。
# 推送前钩子和 GitHub 自动检查都用这一条。单独运行：bash scripts/check.sh
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

PY="$ROOT/backend/.venv/bin/python"
[ -x "$PY" ] || PY=python3

frontend_tests() { cd "$ROOT/frontend" && npm test; }

# 密钥用假值盖住 backend/.env 里的真值，测试万一漏了模拟也不会花钱
backend_tests() {
  cd "$ROOT" && DEEPSEEK_API_KEY=placeholder TIKHUB_TOKEN=placeholder DASHSCOPE_API_KEY=placeholder \
    HF_HUB_OFFLINE=1 "$PY" -m unittest discover backend -p "test_*.py"
}

# 在临时副本里构建：直接构建会写坏正在运行的 npm run dev 的 .next 缓存
build() {
  mkdir "$WORK/frontend" &&
    rsync -a --exclude node_modules --exclude .next --exclude '.env*' "$ROOT/frontend/" "$WORK/frontend/" &&
    { cp -cR "$ROOT/frontend/node_modules" "$WORK/frontend/" 2>/dev/null ||
      cp -R "$ROOT/frontend/node_modules" "$WORK/frontend/"; } &&
    cd "$WORK/frontend" && NEXT_TELEMETRY_DISABLED=1 npm run build
}

names=(前端测试 后端测试 正式构建)
pids=()
(frontend_tests) >"$WORK/0.log" 2>&1 & pids+=($!)
(backend_tests) >"$WORK/1.log" 2>&1 & pids+=($!)
(build) >"$WORK/2.log" 2>&1 & pids+=($!)

failed=0
for i in 0 1 2; do
  if wait "${pids[$i]}"; then
    echo "✓ ${names[$i]}"
  else
    failed=1
    echo "✗ ${names[$i]}没通过，最后的输出："
    tail -n 60 "$WORK/$i.log"
  fi
done
exit $failed
