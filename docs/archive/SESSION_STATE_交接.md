# FitProof 会话交接 · 核验体验精修 + 部署阶段（2026-07-22 更新）

> 给接手的新窗口 AI。**先读 `docs/HANDOFF_主AI交接.md`(角色/方法/踩坑史)，再读本文件(当前进度)。**
> 你是「总工程师」：出方案+任务提示词给程序员AI，**亲自跑终端/浏览器验收，不信报告**。
> 比赛在武汉，用户是非程序员产品负责人。当前分支 `feat/claim-icons`。

---

## 一、⚠️ 最紧急：今天要部署拿到一个可提交的网址

用户正在阿里云买服务器，**目标是今天提交一个能点开、能演示的网址**（不用完整项目，先挂前端样例演示即可），之后往同一台机器重部，IP 不变。

**已确定的服务器配置**（用户正在下单/已下单）：
- 阿里云 ECS **华东1(杭州)**、**2核4G(ecs.e-c1m2.large)**、Ubuntu 22.04、40G ESSD、固定带宽 3Mbps
- 安全组已放行：**Web HTTP(80)**、SSH(22)、WorkBench、ping
- **无备案**：大陆服务器用纯 IP 访问 80 端口是灰色地带，通常能用但阿里云可能限制。**兜底方案：网站跑在 :8080，提交 `http://IP:8080`**（安全组需再加 8080 规则）。

**部署待办（用户开机后会发公网 IP）**：
1. **先修 build**：`public/fitproof-brand-intro-handoff/` 里有一批野 `.tsx` 源文件（组员交接的标题动画副本），它们 import 不存在的组件，导致**全项目 `next build` 退出码 2**。部署前必须删掉或在 tsconfig `exclude` 掉这个目录。⚠️ 删前确认接标题动画的 AI 已把组件接入 `components/brand/`（已接入，`public/` 里的是废弃副本，可删）。
2. 前端 `NEXT_PUBLIC_API_URL` 是 build 时写死的，部署前要设对（指向服务器后端地址）。今天若只挂样例演示可不接后端。
3. 后端要传 `.env`（TIKHUB/DEEPSEEK/DASHSCOPE 密钥）+ gitignore 的证据/向量缓存数据。
4. 保活用 pm2/systemd + nginx 反代（SSE 要配 `X-Accel-Buffering: no`，后端已发这个头）。
5. **最快路径**：今天先只部前端（`npm run build && npm start` 或静态导出 + nginx），样例数据"用样例数据"路径**不需要后端**就能完整演示核心流程。

---

## 二、本会话做了什么（核验体验大幅精修）

这是一次很长的迭代，核心是把「单视频核验」流程从粗糙做到接近成品。关键改动：

### 基建
- **字阶**：`globals.css` 定义 `.t-display/.t-verdict/.t-body/.t-label/.t-meta/.t-micro` 六档，全项目统一。
- **引证字体**：自托管 **Source Serif 4**（`public/fonts/`，OFL-1.1）+ `.font-cite`/`.font-cite-num`，只用在文献名/编号/页码；中文自动落黑体。**不用 Times New Roman**（Word味/小字糊/跨端不一致）。

### 交互模型重构（核心）
- **按需核验**：删掉"进结果页自动全核验"的队列。改成**在「说法全景」点某条才验该条**，模型调用从 5 次降到用户实际点几次。样例数据走预置结果不发请求。
- **主翻页固定 5 张**：视频档案 → 说法全景 → 避坑总结 → 行动建议 → AI答疑（拖拽命令式交互是铁律6保护的，不要破坏）。
- **诊断报告是 z-[55] 全屏子页面**（不是主翻页卡），从说法全景点开、返回保留滚动位置。照抄 KnowledgeTab 文献详情模式。

### 各卡片
- **卡1 视频档案(ProfileCard)**：大标题 + 封面(丝绸渐变兜底) + 成分条(signal 分布) + 固定三行核心看点(实心圆角方块图标：引号/感叹/盾牌，teal/blue/靛蓝，无绿无紫)。
- **卡2 说法全景(OverviewCard)**：独立卡片 + 左侧 signal 色条 + 彩色序号块；空筛选隐藏；点击行开诊断。**⚠️ 有 AI 正在精修这张卡。**
- **诊断报告(AuthorityDiagnosisCard, SingleResultPage.tsx)**：诊断结论 → 证据强度 → 依据出处 → 说法溯源 → 更准确的说法(收尾)。
- **证据强度指数(EvidenceStrength.tsx)**：方案B **分档点阵(●●●○○)**，**不用百分比圆环**（百分比谎称精度、违反铁律5）。算法=tier+strength 纯函数，可点开看四级检索阶梯 + 规则。用户/别的AI 加了 `embedded` 参数。
- **说法溯源(ClaimOrigin.tsx)**：谬误溯源，标注「AI 常识推断，非权威依据」。
- **流式思考过程(ReasoningTrace.tsx)**：SSE 阶段级推送，时间线单节点，命中文献做成**胶囊**(圆角矩形块+换行+竖排)。
- **揭示动画**：诊断的 verdict/correction 打字机式逐字揭示(48ms/字) + verdict后停450ms + correction后停550ms → 盖章。用**滚动监听+getBoundingClientRect**触发(IO 在 fixed 覆盖层不触发)。

### 后端 (main.py)
- **SSE 流式核验** `/api/verify_claim/stream`（阶段级，非逐字；逐字会暴露思维链编造文献名，禁止）。保留非流式 `/api/verify_claim` 作降级回退。
- **trace 真实事件**：四级检索(结论→原文→AI常识)逐级 label + 命中即停提示 + 真实耗时 + `evidence_summary` 带真实文献名 `sources` 数组。label 用「检索到 N 篇相关文献」(不用"命中"，避免与"证据不足"矛盾)。
- **说法溯源** `generate_claim_origin`（枚举成因，禁年份/研究名/机构名/数字）。
- **冷启动预热**：startup 事件预热 embedding（否则首次核验 28 秒，评委会走）。
- 测试：`test_verify_trace.py`(trace)、`test_claim_origin.py`。

### 删除/砍除
- **社区功能彻底删除**（导师说分散评委注意力+是假功能）：CommunityTab/community-samples.json/communityShares.ts 已删，底部导航 3 Tab(核验/知识库/我的)。
- **双视频入口砍掉**（导师说没人存两个视频来对比），ResultPage.tsx 保留但入口断开。

### 数据飞轮
- `backend/contrib.py`（用户贡献→pending_review→专家复核）提交端已做；复核后台/入库未做（赛前不碰向量缓存链路）。

---

## 三、并行 AI 与冲突警告（很重要）

**此刻有多个 AI 同时在动 `SingleResultPage.tsx`**，本会话已发生过**两次撞车**(编译到一半的语法/类型错误让整个前端崩)。纪律：

- **同一时间只让一个 AI 碰 `SingleResultPage.tsx`**（1200+行大文件）。
- 当前分工：一个 AI 做**封面标题动画**(components/brand/, InputPage)、一个做**说法全景精修**(OverviewCard)。诊断卡部分是主AI在改。
- **谁都不许 git 写操作**(commit/checkout/stash/reset)、不许删 `.next`/杀 3000 端口 node。
- 派活务必带："只改 XX 文件，不动其他；做完附 tsc 输出+DOM证据，不接受口头已完成"。

---

## 四、已知 blocker / 坑

1. **`public/fitproof-brand-intro-handoff/` 破坏 `next build`**（tsc 退出码2，import 不存在组件）。部署前必删/排除。
2. **`single-sample.json` 是改动前的旧格式预烤 trace**（没有 sources、旧 label）→ **离线样例演示看不到新胶囊/新label/未命中列文献**。真实链接才看得到。要让离线也显示，需重新生成 single-sample.json（跑一条真实核验存进去）。
3. **浏览器自动化面板节流定时器**：IntersectionObserver 不触发、揭示动画在 JS 轮询下龟速——**时序动画在这个环境验不了**，只能真机眼校。已改用滚动监听规避 IO。
4. 冷启动 28 秒问题已用 startup 预热修复，但**运行中的 8000 后端若没带 `--reload` 重启，新路由会 404，前端静默降级看不出**——验证前先确认后端重启过。

---

## 五、环境 / 命令 / 验证的坑

- Windows，PowerShell + Bash 工具各自语法。
- 后端：`cd backend && python -m uvicorn main:app --reload --port 8000`（**必须 --reload**，这个坑踩过4次）。
- 前端：port 3000，`npm run dev`（用户/别的AI 常停它，别反复重启撞车）。
- **验后端不碰用户的 8000**：起临时实例到别的端口(如 8027)测完 `taskkill /PID /F` 杀掉。预热需等 ~24s startup complete。
- tsc：`cd frontend && npx tsc --noEmit`，忽略 `FitProof-thinking` + `fitproof-brand-intro-handoff` 两批已知无关报错。
- 后端测试：`cd D:/PointMap && python -m unittest discover backend -p "test_xxx.py"`（从仓库根，import 用 `from backend import main`）。
- **截图工具稳定 30s 超时**——用 `javascript_tool` 读 DOM + `get_page_text`。点击要用 `document.elementFromPoint(x,y)` 确认顶层元素（前景卡+背后预渲染卡重叠，直接选 rows[0] 会点到背后那张）。
- 不要用 `curl | python`（Windows GBK 管道 UnicodeError），用 `urllib.request`。

---

## 六、立即下一步

1. **等用户发服务器公网 IP** → 给"从零挂前端样例演示到可访问网址"的步骤（先修 build → 传前端 → nginx/宝塔挂上 → 放行端口 → 提交 `http://IP` 或 `http://IP:8080`）。
2. 用户还在真机验证上一批诊断卡改动（胶囊换行/检索到N篇/未命中列文献/揭示节奏）——若有问题会截图反馈。
3. 剩余可选精修：单视频其余卡片、single-sample.json 重生成、飞轮复核页、「我的」页画像。

**接手后先跟用户确认从哪继续，别默认埋头做。当前重心是"今天部署拿网址"。**
