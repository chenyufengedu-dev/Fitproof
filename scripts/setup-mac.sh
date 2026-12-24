#!/usr/bin/env bash
# FitProof · Mac 一键搭建开发环境
#
# 用法（Mac 终端里粘贴这一行）：
#   curl -fsSL https://raw.githubusercontent.com/chenyufengedu-dev/fitproof/feat/claim-icons/scripts/setup-mac.sh | bash
# 或者已经有代码时，在仓库里运行：  bash scripts/setup-mac.sh
#
# 它会：安装 git/Node/Python/ffmpeg → 拉代码 → 放回 Windows 打包带来的本地文件
#       → 装后端/前端依赖 → 改好本地开发配置。可以重复运行，已完成的步骤会跳过。
#
# 可选环境变量：
#   FITPROOF_DIR      代码放在哪，默认 ~/Projects/PointMap
#   FITPROOF_BRANCH   拉哪个分支，默认 feat/claim-icons
#   FITPROOF_BUNDLE   打包文件路径，默认在 下载/桌面/代码目录 里找 fitproof-local-files.tgz

set -euo pipefail

REPO_URL="https://github.com/chenyufengedu-dev/fitproof.git"
BRANCH="${FITPROOF_BRANCH:-feat/claim-icons}"
BUNDLE_NAME="fitproof-local-files.tgz"

say()  { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }
ok()   { printf '    \033[32m✓\033[0m %s\n' "$*"; }
warn() { printf '    \033[33m!\033[0m %s\n' "$*"; }
die()  { printf '\n\033[31m✗ %s\033[0m\n' "$*" >&2; exit 1; }

# 已经在仓库里运行时，就用当前仓库
if [ -z "${FITPROOF_DIR:-}" ] && [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
  candidate="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
  [ -f "$candidate/backend/main.py" ] && FITPROOF_DIR="$candidate"
fi
TARGET="${FITPROOF_DIR:-$HOME/Projects/PointMap}"

# ---------------------------------------------------------------- 1. 系统工具
say "1/6 检查 Homebrew"
if ! command -v brew >/dev/null 2>&1; then
  for prefix in /opt/homebrew /usr/local; do
    [ -x "$prefix/bin/brew" ] && eval "$("$prefix/bin/brew" shellenv)"
  done
fi
command -v brew >/dev/null 2>&1 || die "没有 Homebrew。先在终端运行下面这行装好它，再重新运行本脚本：
  /bin/bash -c \"\$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)\""
ok "Homebrew $(brew --version 2>/dev/null | sed -n '1s/^Homebrew //p')"

say "2/6 安装 git / Node / Python 3.12 / ffmpeg（已装的会跳过）"
for pkg in git node python@3.12 ffmpeg; do
  if brew list --formula "$pkg" >/dev/null 2>&1; then
    ok "$pkg 已安装"
  else
    brew install "$pkg"
    ok "$pkg 安装完成"
  fi
done
PYTHON="$(brew --prefix python@3.12)/bin/python3.12"
[ -x "$PYTHON" ] || die "找不到 python3.12（$PYTHON）"

# ---------------------------------------------------------------- 2. 代码
say "3/6 获取代码 → $TARGET"
if [ -d "$TARGET/.git" ]; then
  cd "$TARGET"
  if [ -n "$(git status --porcelain)" ]; then
    warn "代码目录里有未提交的改动，跳过 git pull（不会动你的改动）"
  else
    git fetch origin "$BRANCH" && git checkout "$BRANCH" && git pull --ff-only origin "$BRANCH" || warn "git pull 没成功，继续用现有代码"
  fi
  ok "代码已就绪（分支 $(git rev-parse --abbrev-ref HEAD)）"
else
  mkdir -p "$(dirname "$TARGET")"
  git clone --branch "$BRANCH" "$REPO_URL" "$TARGET"
  cd "$TARGET"
  ok "克隆完成"
fi

EVIDENCE_DIR="$TARGET/backend/evidence/private"
if [ -d "$EVIDENCE_DIR/.git" ]; then
  ok "文献资料已就绪"
elif GIT_TERMINAL_PROMPT=0 git clone https://github.com/chenyufengedu-dev/fitproof-evidence.git "$EVIDENCE_DIR"; then
  ok "文献资料下载完成"
else
  warn "没有下载文献资料（需要私有仓库权限）。不影响运行，只是查不到结论时不会到原文里补查"
fi

# ---------------------------------------------------------------- 3. 本地文件包
say "4/6 放回从 Windows 带来的本地文件（密钥、向量缓存、模型）"
BUNDLE="${FITPROOF_BUNDLE:-}"
if [ -z "$BUNDLE" ]; then
  for dir in "$HOME/Downloads" "$HOME/Desktop" "$TARGET"; do
    if [ -f "$dir/$BUNDLE_NAME" ]; then BUNDLE="$dir/$BUNDLE_NAME"; break; fi
  done
fi
if [ -n "$BUNDLE" ] && [ -f "$BUNDLE" ]; then
  tmp="$(mktemp -d)"
  tar -xzf "$BUNDLE" -C "$tmp" || die "解压 $BUNDLE 失败，文件可能没传完整，重新传一次再运行本脚本"
  if [ -d "$tmp/repo" ]; then
    # -n：Mac 上已有的同名文件不覆盖（比如你已经在 Mac 上改过 .env）
    (cd "$tmp/repo" && find . -type f | while read -r f; do
      dest="$TARGET/${f#./}"
      if [ -e "$dest" ]; then continue; fi
      mkdir -p "$(dirname "$dest")" && cp "$f" "$dest"
    done)
    ok "已放回 .env / 向量缓存 等文件（已存在的没有覆盖）"
  fi
  if [ -d "$tmp/hf" ]; then
    mkdir -p "$HOME/.cache/huggingface/hub"
    cp -Rn "$tmp/hf/"* "$HOME/.cache/huggingface/hub/" 2>/dev/null || true
    ok "已放好 embedding 模型"
  fi
  rm -rf "$tmp"
  warn "打包文件里含 API 密钥，确认没问题后可以删掉它：$BUNDLE"
else
  warn "没找到 $BUNDLE_NAME（找过 下载、桌面、代码目录）。可以先继续，之后放好再重新运行本脚本。"
fi

# ---------------------------------------------------------------- 4. 后端
say "5/6 后端依赖（Python 虚拟环境 backend/.venv）"
cd "$TARGET/backend"
[ -x .venv/bin/python ] || "$PYTHON" -m venv .venv
.venv/bin/python -m pip install --upgrade pip -q
.venv/bin/python -m pip install -r requirements.txt -q
ok "后端依赖安装完成"

ENV_FILE="$TARGET/backend/.env"
if [ ! -f "$ENV_FILE" ]; then
  cp .env.example "$ENV_FILE"
  warn "还没有 backend/.env，已从模板生成。需要打开它填上 DEEPSEEK_API_KEY 等密钥"
fi
# Windows 带来的文件是 CRLF 换行，统一成 Mac 的 LF，免得后面的判断被行尾 \r 干扰
sed -i '' $'s/\r$//' "$ENV_FILE"
# 文件末尾没有换行时先补一个，避免追加的配置粘到最后一行上
[ -z "$(tail -c1 "$ENV_FILE")" ] || echo >> "$ENV_FILE"
set_env() {  # set_env KEY VALUE：没有这一项才追加，已有的不改
  grep -q "^$1=" "$ENV_FILE" || printf '%s=%s\n' "$1" "$2" >> "$ENV_FILE"
}
# Mac 上没装 Whisper：有阿里云密钥就把语音转写切到云端
if grep -q '^ASR_PROVIDER=local' "$ENV_FILE" && grep -Eq '^DASHSCOPE_API_KEY=.+' "$ENV_FILE"; then
  sed -i '' 's/^ASR_PROVIDER=local/ASR_PROVIDER=dashscope/' "$ENV_FILE"
  ok "语音转写改用阿里云（ASR_PROVIDER=dashscope）"
elif grep -q '^ASR_PROVIDER=local' "$ENV_FILE"; then
  warn "ASR_PROVIDER=local 需要 Whisper：要么在 .env 填 DASHSCOPE_API_KEY 并改成 dashscope，要么运行 backend/.venv/bin/pip install -r backend/requirements-local-asr.txt"
fi
set_env RATE_LIMIT_ENABLED 0                    # 本地开发不限流
set_env HF_ENDPOINT https://hf-mirror.com       # 万一要下载模型，国内走镜像
ok "backend/.env 已检查"

# ---------------------------------------------------------------- 5. 前端
say "6/6 前端依赖"
cd "$TARGET/frontend"
npm ci --no-audit --no-fund
if [ -f .env.local ]; then
  sed -i '' $'s/\r$//' .env.local
else
  echo "NEXT_PUBLIC_API_URL=http://localhost:8000" > .env.local
fi
ok "前端依赖安装完成"
if [ ! -d "/Applications/Google Chrome.app" ]; then
  # 分享长图要用浏览器截图；没装 Chrome 就装 Playwright 自带的 Chromium
  npx playwright install chromium && ok "已安装分享图用的 Chromium" || warn "Chromium 安装失败，只影响「分享长图」功能"
fi

chmod +x "$TARGET/dev.sh" 2>/dev/null || true
say "全部完成 🎉"
cat <<EOF

以后每次开发，只需要：
  cd "$TARGET" && ./dev.sh

然后打开 http://localhost:3000
（第一次启动后端约需 20–30 秒预热证据库，终端出现「预热完成」再开始核验。）
EOF
