# 任务：核验思考过程改为流式推送（SSE）

> 执行者：程序员 AI。**前后端都要改。**
> 前置条件：`docs/TASK_按需核验与说法全景枢纽.md` 已完成（按需核验 + 诊断报告子页面已就位）。
> 目标：把已有的 `trace` 从「核验结束后一次性返回」改为「发生一件推一件」，
> 让用户在等待的 7–11 秒里看到 AI 真实的工作过程。

---

## 〇、动手前必读

1. **先 `git status`**。本仓库多 AI 并行。
   - **不执行任何 git 写操作**（commit / checkout / stash / reset）
   - **不要删 `frontend/.next`、不要杀 3000 端口的 node**（共用构建产物，强杀会写坏 webpack 缓存）
2. `backend/main.py` 启动**必须带 `--reload`**（`.claude/launch.json` 已配好，别用裸 uvicorn 命令，这个坑踩过三次）
3. 改完跑 `python -c "import main"`、`python -m unittest discover backend`、`npx tsc --noEmit`
4. **截图工具在本项目稳定 30s 超时**，验收用 `javascript_tool` 读 DOM，不要用截图
5. **验证点击类交互时**：必须先用 `document.elementFromPoint(x, y)` 确认该坐标的最顶层元素
   确实在目标按钮内再点击。结果页会同时渲染前景卡和背后的预渲染卡（`behindCard`），
   两者绝对定位重叠，靠几何位置推断必然点错（上一个任务已因此误报过阻断项）
6. **要数网络请求**，用猴补丁，不要指望 DevTools：
   ```js
   window.__c = 0; const _f = window.fetch;
   window.fetch = (...a) => { if (String(a[0]).includes('verify_claim')) window.__c++; return _f(...a); };
   ```

---

## 一、为什么做（先理解意图）

产品的核心叙事是「把 AI 关在人工核录的权威证据笼子里说话」。
现在核验要等 7–11 秒，这段时间界面只有一个「正在检索证据库…」的转圈——**最能体现专业性的几秒，是空白的**。

后端 `verify_single_claim` 已经把每一步真实事件都记进 `trace` 了
（检索耗时、命中条数、库规模、模型调用、降级事件），
**本任务不新增任何"过程"，只是把已有事件从"最后一起给"改成"发生一件给一件"。**

等待时间一秒不变，但用户感知从「卡住了」变成「它真的在干活」。

---

## 二、⚠️ 关键技术决策：做「阶段级」流式，不做「逐字级」

**必须做阶段级**（检索完成 → 推一条；模型开始 → 推一条；出结论 → 推一条）。

**明确禁止**接 DeepSeek 的流式 token 输出、把推理模型的思维链逐字吐给用户。原因：

1. 推理模型的思维链里**极可能出现编造的文献名、年份、研究名称**。直接展示 = 违反铁律 2
   （不编造权威来源），这是整个产品最致命的红线
2. 阶段事件是我们自己构造的，内容完全可控、全部可核对
3. 成本：阶段级半天，逐字级 1–2 天且不可控

---

## 三、后端改造

### 3.1 新增流式接口，不改动现有接口

**新增** `POST /api/verify_claim/stream`，返回 `text/event-stream`。

**现有 `POST /api/verify_claim` 必须原样保留**，原因：
- 预置/样例路径、以及流式失败时的降级回退都要用它
- 保留它才能做 A/B 对照，证明流式版本的最终结果与非流式**完全一致**

### 3.2 事件格式

用标准 SSE（`data: {json}\n\n`）。每个事件是一个 JSON：

```json
{ "type": "step", "step": "retrieve_conclusion_topic", "label": "检索话题内结论库",
  "hit_count": 5, "ms": 27.4, "tone": "ok" }
```

事件类型只有三种：

| type | 何时发 | 说明 |
|---|---|---|
| `step` | 每个真实步骤**完成后** | 字段与现有 trace 元素完全一致 |
| `result` | 全部完成 | 携带完整的核验结果 JSON，**与非流式接口返回结构完全相同** |
| `error` | 出错 | 带可读的错误信息 |

**唯一允许在"进行中"发出的事件**是模型调用：因为调用确实已经开始，可以发
`{"type":"step","step":"reasoning_model_start","label":"调用推理模型：<真实模型名>","tone":"ok"}`，
完成后再发一条带真实 `ms` 的 `reasoning_model`。
**除此之外，任何步骤都必须等它真正完成后才推送。**

### 3.3 实现要点

- 检索和模型调用都是**同步阻塞**代码。用 `async def` 生成器 + `asyncio.to_thread`
  包住每一段阻塞调用，**在两段之间 yield 事件**
- **禁止**为了流式而重构 `search_evidence_for_claim` / `verify_single_claim` 的检索顺序或短路逻辑。
  最省事的做法：把现有函数拆出可分步调用的内部版本，或让它接受一个 `on_event` 回调，
  **检索结果和最终判定必须与改造前逐字节一致**
- **心跳**：模型调用可能持续 10 秒以上，每 15 秒发一个 SSE 注释行（`: keepalive\n\n`）防止代理断流
- **客户端断开**要能中止：用户退出诊断页时前端会 abort，服务端要捕获
  `asyncio.CancelledError` / 连接断开并停止后续工作，不要留孤儿任务
- 响应头加 `Cache-Control: no-cache`、`X-Accel-Buffering: no`（防反向代理缓冲）

---

## 四、前端改造

### 4.1 用 fetch + ReadableStream，不要用 EventSource

`EventSource` **只支持 GET**，而核验要 POST 传 `claim` / `video_refs` / `topic`。
用 `fetch` + `response.body.getReader()` 手动解析 SSE 分帧。

注意：一次 read 可能拿到**半个事件或多个事件**，必须做缓冲区按 `\n\n` 切分，
不能假设一次 read 一个事件。

### 4.2 接入现有组件，不要新建

- 步骤逐条追加进已有的 `frontend/components/verify/ReasoningTrace.tsx`
  （props 已设计为 `steps: {label, detail?, tone?}[]`，直接往数组里 push）
- **流式期间 `ReasoningTrace` 默认展开**（这段时间它是主角）；
  收到 `result` 后**自动收起**，回到「检索证据库 · 结论级命中 N 条」的一行摘要
- 收到 `result` 后按现有逻辑渲染诊断报告，与非流式路径共用同一套渲染代码

### 4.3 必须有的降级与中止

- **降级**：流式接口失败（404 / 网络错误 / 解析失败）时，**自动回退**到现有
  `POST /api/verify_claim`，用户无感知。演示环境不可控，这条是保命的
- **中止**：用户返回说法全景时 `AbortController.abort()`，避免后台继续接收
- **样例数据路径不走流式**（它是预置结果，本来就不发请求）。
  但为了演示效果一致，样例可以用**极短的本地延时**把预置的 trace 逐条显示出来——
  ⚠️ 如果这样做，**必须在代码注释里写明这是预置数据的回放，不是真实检索**，
  且不得在界面上宣称耗时

---

## 五、绝对不能做的事

1. **不得伪造步骤**。每一个 `step` 事件必须对应一次真实发生的操作
2. **不得伪造耗时**。`ms` 一律 `time.perf_counter()` 实测
3. **不得为了"看起来在思考"而人为加延时**（真实接口路径上）
4. **不得把推理模型的思维链原文吐给用户**（见第二节）
5. **不得改变最终核验结果**。流式版与非流式版对同一条说法必须给出完全相同的
   `verdict` / `risk_level` / `strength` / `evidence`

---

## 六、验收标准（逐条自查并附实际证据）

1. `python -c "import main"` 通过；`python -m unittest discover backend` 全绿
2. `npx tsc --noEmit` 退出码 0
3. **流式是真流式的证据（本任务最关键的一条）**：
   用 `urllib.request` 或脚本消费 `/api/verify_claim/stream`，
   **记录每个事件到达的客户端时间戳**并贴出来。要求：
   - 检索类事件必须**明显早于** `result` 事件到达（差值应接近模型耗时，7 秒量级）
   - 如果所有事件几乎同时到达，说明是「先算完再一次性吐」的假流式，**不算通过**
4. **结果一致性**：同一条说法分别调用 `/api/verify_claim` 和 `/api/verify_claim/stream`，
   贴出两边的 `verdict` / `risk_level` / `strength` / `evidence` 的 id 列表，
   证明**完全一致**
5. 未命中的说法：流式路径下能收到 `downgrade_common_sense` 事件
6. **降级回退**：把流式接口地址临时改错（模拟 404），确认前端自动回退到非流式接口
   且用户仍能正常看到结果。贴出验证方式
7. **中止**：核验进行中返回说法全景，确认请求被 abort（贴出验证方式）
8. 浏览器 DOM 实证：流式期间 `ReasoningTrace` 展开并逐条增加；
   收到结果后自动收起为一行摘要
9. 控制台错误为 `[]`
10. 用样例数据仍能正常显示预置结果

**不要口头回报「已完成」**，请务必附上第 3 条的**事件到达时间戳序列**——
这是区分真流式和假流式的唯一证据。
