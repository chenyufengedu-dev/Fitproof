# 任务：数据飞轮（用户贡献 → 专家复核 → 入库）

> 执行者：程序员 AI。涉及前后端。
> **本任务只做"看得见的一环"：提交端 + 状态可视化。不做完整入库/重嵌入/检索接入。**
> 距提交 3 天，范围收得住比做得全重要。

---

## 〇、动手前必读

1. **先 `git status`**，本仓库多 AI 并行。本任务主要新建文件，天然低冲突。
   - **不要动** `SingleResultPage.tsx`（另一个 AI 正在改造对质卡）
   - **不要动** `ResultPage.tsx`（双视频，另一人占用）
   - **可以动**：`ProfileTab.tsx`、`KnowledgeTab.tsx`、`backend/` 新文件
2. **不执行任何 git 写操作**（commit / checkout / stash / reset）。
3. **不要重启或杀掉别人的 dev server**（3000 端口）。后端起在 8000。
4. 改前端跑 `npx tsc --noEmit`（忽略 `public/FitProof-thinking/` 历史报错）；改后端跑 `python -c "import main"`。
5. **仓库是 PUBLIC**，任何密钥只能走 `backend/.env`，绝不写进被 git 跟踪的文件。

---

## 一、这个功能是什么（先理解，别只照抄）

FitProof 的证据库现在是**人工核录**的 353 份权威文献。飞轮是让它**会长大**：

```
用户完成一次核验 → 主动勾选「贡献给证据库」→ 落 pending_review 表
   → 专家复核（通过/修改/驳回）→ 通过的升级为「专家复核级」证据
```

**这是从"工具"到"会进化的系统"的分界线，是项目最有战略价值的一点。**

### ⚠️ 三条红线（违反即返工）

**红线 1：等级绝对不能混。**
用户贡献的核验记录，和 WHO 指南原文，**不是同一级证据**。
知识库 Tab 首屏写着「全部由人工收录、逐条拆解，**不由 FitProof 自行推导**」——一旦用户数据混进权威库，这句话就变成假的。
要求：**独立一级**，命名为「**专家复核**」级，与「指南级」在界面上**明确区分**，检索时**排在权威指南之后**。

**红线 2：分享 ≠ 授权入库。**
不允许把"用户点了分享"当作"同意上传数据"。健康数据尤其敏感。
必须是**独立的、默认不勾选的**明确勾选项，并写清楚贡献什么、是否含个人信息。

**红线 3：不编造数字。**
所有计数（已贡献 N 条、已入库 M 条）必须是真实 count。
**如果是 0 就诚实显示 0**——「机制已就绪，等待第一条」比编一个 128 更有说服力，也和产品的诚实叙事一致。
参考 `ProfileTab.tsx:666` 现有注释：「绝不用假数据占坑」——沿用这个标准。

---

## 二、后端（新建 `backend/contrib.py`，不要改 `main.py` 逻辑）

仿照 `backend/knowledge.py` 的做法：**独立成一个模块，`main.py` 只加 2–3 行挂载**，避开其他人对 `main.py` 的改动。

### 2.1 存储

用 SQLite，文件放 `backend/data/contributions.db`（**加进 `.gitignore`**）。
不要引入新的重型依赖，Python 标准库 `sqlite3` 即可。

表 `pending_review`：

| 字段 | 类型 | 说明 |
|---|---|---|
| `id` | TEXT PK | uuid4 |
| `created_at` | TEXT | ISO8601 |
| `topic` | TEXT | 话题 |
| `claim` | TEXT | 被核验的原说法 |
| `verdict` | TEXT | 模型判定 |
| `risk_level` | TEXT | 风险等级 |
| `correction` | TEXT | 更准确的说法 |
| `evidence_ids` | TEXT | JSON 数组，引用到的真实证据 id |
| `source_url` | TEXT | 视频链接 |
| `status` | TEXT | `pending` / `approved` / `rejected` |
| `reviewer_note` | TEXT | 复核意见，可空 |
| `client_id` | TEXT | 浏览器本地生成的匿名 id，**不是用户身份** |

**不得存储**：用户昵称、IP、设备指纹、任何可定位到个人的信息。

### 2.2 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/contrib` | 提交一条贡献。请求体含上表字段（不含 status）。返回 `{id, status:'pending'}` |
| GET | `/api/contrib?client_id=xxx` | 查询该 client 提交的记录及状态（供「我的贡献」页用） |
| GET | `/api/contrib/stats` | 返回 `{pending: N, approved: M}`，供知识库页显示 |
| POST | `/api/contrib/{id}/review` | 复核。body `{action:'approve'|'reject', note?}` |

**防滥用**（必须做，成本很低）：
- 同一 `client_id` 每分钟最多 5 次提交
- `claim` 长度上限 500 字符，超出直接 400
- 所有写接口对入参做长度和类型校验，不要直接落库

### 2.3 复核页

**极简即可**，`/api/contrib/review-page` 返回一个自包含 HTML（不做 React 页面，不进前端路由）：
待审列表 + 每条两个按钮（通过 / 驳回）+ 一个意见输入框。
**这是演示时展示"有人在把关"的道具，不需要好看，需要能跑。**

⚠️ **本阶段到此为止**：通过后**只标记 `status='approved'`**，
**不要**真的写入 `evidence/registry.csv`、不要重新生成向量缓存。
（原因：改 org/证据会导致 `evidence/cache/*.npz` 失效——`_entry_text` 把 org 喂进 embedding 但 `_fingerprint` 不含 org，这是已知技术债。赛前不要碰这条链路。）

---

## 三、前端

### 3.1 提交入口（核验完成后的分享环节）

在分享按钮旁边加一个**独立勾选框，默认不勾选**：

```
☐ 同意将这条核验（不含任何个人信息）提交至证据库审核
   通过专家复核后，它会成为 FitProof 的新知识，帮到下一个搜同样问题的人。
```

- 勾选文案用 `.t-meta`，灰色，不要做成醒目的营销 banner。
- 只有勾选并点击提交，才调 `POST /api/contrib`。
- `client_id` 用 `crypto.randomUUID()` 生成一次，存 localStorage 复用。
- 提交成功后给一个轻量反馈（「已提交，等待专家复核」），**不要弹窗打断**。

### 3.2 「我的贡献」（收益最高的一处）

`ProfileTab.tsx:666` **已经留好了「我的分享」占位卡**，注释写明「等分享功能落地后把 records 换成真实分享数据即可，绝不用假数据占坑」。

要求：
- 标题从「我的分享」改为「**我的贡献**」
- 拉 `GET /api/contrib?client_id=`，列出每条真实记录
- 每条显示：说法摘要（截断）+ 提交时间 + **状态徽章**
  - `审核中`（灰）/ `已入库`（主色 `#20CDB6`）/ `未通过`（灰，不要用刺眼的红）
- **空态保留**：没有记录时显示「还没有贡献过」，不要塞假数据

**用户看到自己的一条变成「已入库」，飞轮才算被感知到。这比任何文案都有效。**

### 3.3 知识库 Tab 首屏

现在显示「353 份文献 · 70 家机构 · 13 个领域」。
下面加一行，数据来自 `GET /api/contrib/stats`：

```
其中 N 条来自用户贡献并经专家复核
```

**N 为 0 时照实显示 0**，并可加一句「机制已就绪，等待第一条」。

---

## 四、视觉规范（与全项目统一，不要自创）

- **字阶只能用** `.t-display` / `.t-verdict` / `.t-body` / `.t-label` / `.t-meta` / `.t-micro`（定义在 `app/globals.css`）。禁止再写 `text-[13px]`、`text-xs` 这类零散字号。
- **引用文献**的标题/编号/页码用 `.font-cite`（已自托管 Source Serif 4）。
- **一屏只允许一个饱和色块**；状态徽章之外全部灰阶。
- 圆角分层：外容器 16 / 卡片 10 / 标签 6 / 徽章全圆。

---

## 五、验收标准（逐条自查并附证据回报）

1. `npx tsc --noEmit` 通过；`python -c "import contrib"` 通过
2. 浏览器控制台无 error
3. 勾选框**默认不勾选**，不勾选时不发任何请求（用 Network 面板证明）
4. 提交后 `GET /api/contrib?client_id=` 能查到该条，状态为 `pending`
5. 复核页点「通过」后，「我的贡献」里该条状态变为 `已入库`
6. 知识库首屏的 N 与 `/api/contrib/stats` 返回值一致
7. 数据库里**没有**任何个人身份字段
8. 限流生效：连续提交第 6 次被拒
9. `contributions.db` 已进 `.gitignore`

**不要口头回报「已完成」**，请附上实际的接口返回和 DOM 证据。

---

## 六、注意：截图工具在本项目稳定超时

验收前端**不要用 screenshot**，改用 `javascript_tool` 读 DOM / 计算样式 + `get_page_text`。
Windows 控制台是 GBK，Python 打印中文前先 `sys.stdout.reconfigure(encoding="utf-8")`。
