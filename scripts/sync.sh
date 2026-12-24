#!/usr/bin/env bash
# 一次更新代码仓库和私有的文献资料仓库。只下载新内容；本机有冲突的改动时会停下，不会覆盖。
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
EVIDENCE="$ROOT/backend/evidence/private"
status=0

echo "==> 更新代码"
git -C "$ROOT" pull --ff-only || status=1

echo "==> 更新文献资料"
if [ -d "$EVIDENCE/.git" ]; then
  git -C "$EVIDENCE" pull --ff-only || status=1
else
  git clone https://github.com/chenyufengedu-dev/fitproof-evidence.git "$EVIDENCE" || status=1
fi

for repo in "$ROOT" "$EVIDENCE"; do
  [ -d "$repo/.git" ] && [ -n "$(git -C "$repo" status --porcelain)" ] && echo "! 这里有还没提交的改动：$repo"
done
[ "$status" = 0 ] && echo "两边都是最新的了" || echo "有一边没更新成功，看上面的提示"
exit "$status"
