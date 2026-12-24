# FitProof · 健康短视频说法核验工具

> 让 AI 替你多看一步。粘贴一条抖音健康视频链接（或上传视频），AI 拆出视频里可查证的说法，点哪条就拿哪条去对照权威证据库（膳食指南、诊疗指南、WHO 等真实原文），给出带出处的诊断报告。

---

## 给组员：怎么把项目跑起来

### 你需要准备
- **Node.js 18.18+**（跑前端）
- **Python 3.10+**（跑后端；本机开发用 3.13 也可）
- **ffmpeg**（后端语音转写要用，建议 `conda install -c conda-forge ffmpeg`）
- **自己的 API Key**：DeepSeek（必填，用于分析/答疑）、TikHub（选填，用于真实链接分析）
  - 没有 key 也能看前端 UI，用「用样例数据」走完整流程，只是不能跑真实链接分析。

### 前端（只想看 UI / 改界面的组员，跑这个就够）
```bash
cd frontend
npm install
npm run dev
# 打开 http://localhost:3000
```
> 不设 `NEXT_PUBLIC_API_URL` 时，点「用样例数据」即可浏览完整流程（不需要后端）。

### 后端（要跑真实链接分析的组员）
```bash
cd backend
pip install -r requirements.txt
# 想用本机 Whisper 做语音转写再加：pip install -r requirements-local-asr.txt（否则 .env 设 ASR_PROVIDER=dashscope）
# 复制 .env.example 为 .env，填入自己的密钥；本地开发建议加 RATE_LIMIT_ENABLED=0
copy .env.example .env    # Windows
python -m uvicorn main:app --port 8000
```
然后在 `frontend/.env.local` 里加一行，让前端连本地后端：
```
NEXT_PUBLIC_API_URL=http://localhost:8000
```
再 `npm run dev`，即可体验含真实抖音链接分析的完整版。

### 文献原件和全文（可选，只给参与开发的人）
这些材料有版权，放在单独的私有仓库。有权限的人在仓库根目录运行：
```bash
git clone https://github.com/chenyufengedu-dev/fitproof-evidence.git backend/evidence/private
```
以后更新两个仓库：`bash scripts/sync.sh`。没有这份材料也能运行，只是结论库查不到时不会再到原文里补查。

### 在 Mac 上开发
1. 在 Windows 上打包本地文件（密钥、向量缓存、检索模型）：在仓库根目录的 PowerShell 运行 `.\scripts\pack-for-mac.ps1`，把生成的 `fitproof-local-files.tgz` 传到 Mac 的「下载」或「桌面」。**包里含密钥，别发到公开的地方。**
2. Mac 终端运行（没有 Homebrew 时脚本会提示先装）：
   ```bash
   curl -fsSL https://raw.githubusercontent.com/chenyufengedu-dev/fitproof/feat/claim-icons/scripts/setup-mac.sh | bash
   ```
3. 以后每次开发：`cd ~/Projects/PointMap && ./dev.sh`，打开 http://localhost:3000。

---

## 目录速览
```
frontend/    Next.js 15 + TS + Tailwind，界面全在这
backend/     FastAPI：main.py（视频处理/核验/生成）+ evidence_store.py（证据检索）
CONTEXT_FOR_NEW_AI.md   ← 最重要！项目设计决策、踩坑记录、开发约定，改代码前先读
DEPLOY.md    单台云服务器部署手册（nginx + Next + FastAPI）
```

> **改代码前请先读 [`CONTEXT_FOR_NEW_AI.md`](CONTEXT_FOR_NEW_AI.md)**，里面写清了：为什么某些代码要这么写（比如为什么核验必须按需触发、DeepSeek 的 max_tokens 必须≥8192、结果页拖拽为什么用命令式 DOM 等）。遇到看着奇怪的代码，大概率是有意为之。

---

## 协作方式（重要）
1. **不要直接改 main**。各自建分支：`git checkout -b 你的名字/想做的功能`，改完 `git push -u origin 你的名字/xxx`。
2. 在 GitHub 上发起 **Pull Request**，由项目负责人 review 后择优合并。
3. **绝不提交密钥**：`.env` 已被 `.gitignore` 忽略，填 key 请只改本地 `.env`，不要改 `.env.example`。
4. 有好想法/好效果，PR 里描述清楚 + 截图，方便统一评估合并。

---

## 技术栈
前端 Next.js 15 / TypeScript / Tailwind；后端 Python + FastAPI；大模型 DeepSeek（OpenAI 兼容）；视频信息 TikHub；语音转写 阿里云 Paraformer（或本地 Whisper）；画面理解 通义千问 VL；证据检索 bge-small-zh 向量 + 关键词混合。

---

## 资料来源与版权
FitProof 是个人非商用项目，用于学习和健康科普，不构成医疗建议。

- **来源**：证据库的结论整理自 WHO、中国和美国的政府机构、Cochrane、国内外医学会等公开发布的资料。每条都标明机构和文献，多数标有年份；完整清单和原文链接见 [`backend/evidence/registry.csv`](backend/evidence/registry.csv)。
- **整理方式**：结论由 AI 从原文提取，多数是概括或翻译，也有少量直接摘录。如与原文不一致，以原文为准。
- **版权**：原文版权归各发布机构所有，本仓库不提供文献全文。使用这些内容前，请先查看原机构的授权规定。
- **WHO 资料**：多数按 [CC BY-NC-SA 3.0 IGO](https://creativecommons.org/licenses/by-nc-sa/3.0/igo/) 授权，相关结论沿用同一许可，仅限非商用。这些概括和翻译不是 WHO 制作的，WHO 不对其内容和准确性负责。
- **无背书关系**：以上机构均未参与、审核或认可本项目。
- **权利人联系**：如认为有内容不宜在此使用，请[提交 Issue](https://github.com/chenyufengedu-dev/Fitproof/issues)，核实后会尽快修改或删除。
