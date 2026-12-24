# FitProof

健康短视频说法核验工具。用户粘贴一条抖音链接（或上传视频），AI 拆出视频里可查证的健康说法，用户点选后对照权威证据库（膳食指南、诊疗指南、WHO 等真实原文）逐条核验，给出诊断报告。核心表达：让 AI 替你多看一步。

## 协作方式

项目负责人不是程序员，几乎不手写代码——代码质量、架构一致性和风险由你把控，方向和产品判断由他定。

直接说根因，再给清楚的操作步骤（做什么 / 为什么 / 怎么验证）。术语顺带用人话解释一句。节奏是：解释原因 → 给方案 → 动手 → 自查 → 再回报，不要改完就让他去测。部署、删除、覆盖、push 这类操作先确认。

## 命令

前端（`frontend/`，Next.js 15 + TypeScript + Tailwind）：

| 用途 | 命令 |
|---|---|
| 开发 | `npm run dev` |
| 构建 | `npm run build` |
| Lint | `npm run lint` |
| 测试 | `npm test` |
| 类型检查 | `npx tsc --noEmit` |
| 移动端布局检查 | `npm run test:mobile-layout` |

后端（`backend/`，FastAPI）：

```bash
cd backend && python -m uvicorn main:app --reload --port 8000
# 测试从仓库根目录跑
python -m unittest discover backend -p "test_*.py"
```

全量检查（前后端测试 + 正式构建，约 20 秒，不影响正在运行的开发服务）：`bash scripts/check.sh`

前端连本地后端需要在 `frontend/.env.local` 设 `NEXT_PUBLIC_API_URL=http://localhost:8000`；不设时只有「用样例数据」可用。

## 护栏

- 提交前自动查密钥，推送前自动跑全量检查，GitHub 对每个 PR 再跑一遍。没通过就修好再来，不用 `--no-verify` 跳过；确定是误报时问负责人。
- 新电脑在 `frontend/` 装依赖时会自动启用钩子，也可以手动执行 `git config core.hooksPath .githooks`。
- 改 `.githooks/`、`.github/workflows/`、`scripts/check.sh`、`.claude/settings.json` 之前，先征得负责人同意。
- 改动走 PR，由负责人在网页上合并。合并前先确认 GitHub 的 `check` 已通过。
- 代码仓库是公开的：密钥只放 `backend/.env`，不写进代码和文档。

## 视觉约束

主色 `#20CDB6`（医疗青绿），深青文字 `#0B6E63`，浅青卡片底 `#f3fbf9`。当前全站风格是柔和渐变背景 + 立体卡片 + 玻璃质感（backdrop-blur）+ 较大阴影；早期「禁止渐变/玻璃拟态」的规则已作废。仍然不用紫色、不用 Inter 字体。字号用 `globals.css` 里的六档字阶类。

## 关键文件

- `frontend/types.ts` — 全部类型定义。改数据结构先看它。
- `frontend/components/SingleResultPage.tsx` — 结果页外壳（翻卡手势、按需核验、行动建议、分享），各张卡在 `components/single/`。
- `frontend/lib/api.ts` — 所有后端调用和 SSE 解析。
- `backend/main.py` — 视频处理、核验、生成；检索在 `evidence_store.py`。

## 遇到看起来奇怪的代码

先查 `CONTEXT_FOR_NEW_AI.md` 第五节——那里记录了「为什么这么写」（比如按需核验不能改回自动全核验、`renderCard` 不是组件、`max_tokens` 写 8192）。大概率是有意为之，不要直接改。比赛期间的历史任务单在 `docs/archive/`。
