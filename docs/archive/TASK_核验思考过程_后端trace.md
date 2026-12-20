# 任务：核验思考过程（后端 trace）

> 执行者：程序员 AI。**主要改后端 `backend/main.py`，前端只接数据源。**
> 目标：把「AI 检索了什么、命中了什么、为什么降级」变成**真实可见**的过程，
> 而不是一段预设动画。

---

## 〇、动手前必读

1. **先 `git status`**，本仓库多 AI 并行。
   - **不要动** `SingleResultPage.tsx`（另一个 AI 正在改造对质卡）
   - **不要动** `ResultPage.tsx`（双视频，另一人占用）
   - **不要动** `backend/contrib.py`、`ProfileTab.tsx`、`KnowledgeTab.tsx`（飞轮任务正在做）
   - 本任务改 `backend/main.py`，**只在指定函数内新增，不重构已有逻辑**
2. **不执行任何 git 写操作**（commit / checkout / stash / reset）。
3. **不要重启或杀掉别人的 dev server**（3000 端口）。
4. `main.py` 启动**必须带 `--reload`**（`.claude/launch.json` 已配好，别用裸 uvicorn 命令，这个坑踩过三次）。
5. 改完跑 `python -c "import main"` 和 `python -m unittest discover backend`。
6. **仓库是 PUBLIC**，密钥只能走 `backend/.env`。

---

## 一、为什么做这个（先理解意图）

FitProof 的核心叙事是「**把 AI 关在人工核录的权威证据笼子里说话，每条判定可点开原文验证**」。

但现在用户只看到**结论**，看不到**过程**——看不到它真的去查了 353 篇文献、真的三级检索、真的在查不到时诚实降级。

**展示检索过程 = 把可追责性演出来。** 这是别的"问答 AI"做不出来的东西。

### ⚠️ 唯一的红线：只显示真实发生的事

**绝对禁止**前端编造"正在阅读第 90 页…""耗时 1.2s"这类预设动画。
一旦评委追问"这个进度是真的吗"，整个信任叙事会当场崩掉——**这比伪造结论更伤**。

好消息是：**后端本来就有真数据，不需要编。** 见下节。

### 顺带要修的一个隐患

`frontend/components/LoadingPage.tsx` 现有的五步进度条（提取观点 / 交叉验证 / 验证证据 / 总结共识 / 生成建议）
**疑似是按时间推进的定时器动画，不是真实事件驱动**。
请先确认：如果确实是纯定时器，**本任务顺带把它改成真实事件驱动**，或至少去掉具体的步骤断言。
（这和已修复的「宣判卡盖 AI 没做过的判定」是同一类问题：界面在声称系统没做过的事。）

---

## 二、后端现状（已确认，直接用，不要另起炉灶）

核心函数在 `backend/main.py`：

**`search_evidence_for_claim(claim, topic, top_k)` → `(hits, status, tier)`**（约 `main.py:1439`）

它内部**已经是四次真实检索尝试**，天然就是四个可上报的事件：

| 顺序 | 动作 | 返回 tier |
|---|---|---|
| 1 | `evidence_store.search(claim, topic=topic)` 话题内结论库 | `结论` |
| 2 | `evidence_store.search(claim, topic="")` 全库结论 | `结论` |
| 3 | `evidence_store.search_fulltext(claim, topic=topic)` 话题内全文块 | `全文` |
| 4 | `evidence_store.search_fulltext(claim, topic="")` 全库全文块 | `全文` |
| — | 全部落空 | `无`，status=`not_found` |

**`verify_single_claim(...)`**（约 `main.py:1531`）已经把 `evidence_status` / `evidence_tier` / `evidence` 放进返回值。

降级逻辑也是现成的（`main.py:1541-1545`）：
- `not_found` → `strength` 强制为「低」，清空 `cited_evidence_ids`
- `全文` 级且模型给了「高」→ 压到「中」

**这些都是真实事件，全部可以直接上报。**

---

## 三、要做的改动

### 3.1 在 `search_evidence_for_claim` 中收集 trace

改成额外返回一个 `trace` 列表（**保持原有三个返回值不变，加第四个**，避免破坏其他调用方；
或改为返回 dict——**但必须先全局搜索所有调用点并同步更新**）。

每一步记录一个事件：

```python
{
  "step": "retrieve_conclusion_topic",   # 机器可读的标识
  "label": "检索话题内结论库",            # 给人看的中文
  "hit_count": 0,                        # 真实命中条数
  "ms": 42,                              # 真实耗时，time.perf_counter() 测
  "tone": "miss"                         # ok / miss / warn
}
```

**必须真实测量**：`hit_count` 来自实际返回的 list 长度，`ms` 用 `time.perf_counter()` 实测。
**不允许写死或估算。**

### 3.2 在 `verify_single_claim` 中补充汇总事件

在 trace 末尾追加：

- **证据库规模**：真实读取当前库的条目数和文献数（`evidence_store` 里有现成计数，
  **没有就去数，不要硬编 353**——数字会随组员拆条变化）
- **命中汇总**：命中 N 条依据、涉及 M 篇文献、K 家机构（对 `evidence` 按 `source_doc` / `org` 去重计数）
- **推理模型调用**：模型名用 `DEEPSEEK_REASONING_MODEL` 常量的真实值，耗时实测
- **降级事件**（若发生）：
  - `not_found` → `{"step":"downgrade_common_sense", "label":"库中未收录相关权威依据，转为 AI 常识判断", "tone":"warn"}`
  - `全文` 压级 → `{"step":"downgrade_tier", "label":"仅命中原文段落，依据强度由高降为中", "tone":"warn"}`

**降级事件是最有说服力的一条，务必显著上报，不要藏。**

### 3.3 放进 API 返回

`verify_single_claim` 返回的 dict 里加一个 `trace` 字段（数组）。
`/api/verify_claim` 自然就带出去了，**不需要改接口签名**。

### 3.4 前端接入

前端已有（或即将有）组件 `frontend/components/verify/ReasoningTrace.tsx`，
由「对质卡改造」任务创建，props 设计为：

```ts
steps: { label: string; detail?: string; tone?: 'ok' | 'warn' }[]
```

本任务只需：**把后端 `result.trace` 映射成这个数组传进去**。

- 如果该组件还不存在（对质卡任务未完成），**本任务不要自己造一个**，
  先把后端做完并用接口返回证明数据正确，前端接入留到组件就位后。
- 展示规则：**默认收起**，收起态只显示一行结果性事实
  （如 `检索证据库 · 结论级命中 2 条`），点击才展开完整轨迹。
  不要让卡片变成一屏日志。

### 3.5 类型定义

`frontend/types.ts` 里给 `VerifyResult` 加上 `trace?: TraceStep[]`，
**用可选字段**，这样后端没返回时前端不崩（老的缓存结果、预置数据都可能没有这个字段）。

---

## 四、性能约束

- trace 收集**不得引入额外的检索或模型调用**，只记录已经发生的事。
- 整体耗时增加应 **< 5ms**。做完请实测对比并回报数字。
- 不要为了 trace 改变原有的检索短路逻辑（命中即返回），**顺序和结果必须与改造前完全一致**。

---

## 五、验收标准（逐条自查并附证据回报）

1. `python -c "import main"` 通过；`python -m unittest discover backend` 全绿
2. `npx tsc --noEmit` 通过（忽略 `public/FitProof-thinking/` 报错）
3. **直接调接口**验证（用 `urllib.request`，**不要用 `curl | python`**，Windows GBK 管道会 UnicodeEncodeError）：
   - 取一条**能命中**的说法 → `trace` 中有 `hit_count > 0` 的检索步骤，且 tier 正确
   - 取一条**命中不到**的说法 → `trace` 中出现 `downgrade_common_sense`，且 `strength` 为「低」
4. `trace` 里所有 `hit_count` 与 `evidence` 数组实际长度一致（**不能对不上**）
5. `ms` 字段为实测值（多次调用数值应有波动，全部相同说明是写死的）
6. 证据库规模数字与 `/api/knowledge` 返回的统计一致（**不能硬编 353**）
7. 改造前后，同一条说法的 `evidence` / `verdict` / `strength` **完全一致**（trace 不得影响结果）
8. 实测耗时增加 < 5ms

**不要口头回报「已完成」**，请附上：
- 实际的接口 JSON 返回（含命中和未命中两种情况）
- 单元测试输出
- 耗时对比数字

---

## 六、环境注意

- 后端：`cd backend && python -m uvicorn main:app --reload --port 8000`（真实分析需 `ASR_PROVIDER=dashscope`）
- Windows 控制台是 GBK，Python 打印中文前先 `sys.stdout.reconfigure(encoding="utf-8")`
- PowerShell 里 `python -c "..."` 含引号嵌套易碎，复杂脚本写到临时文件再执行
- 验收前端不要用 screenshot（本项目稳定 30s 超时），改用 `javascript_tool` 读 DOM + `get_page_text`
