# FitProof 项目交接 · 给新接手的 AI

> 改代码前读完。这里记录的是「现在的产品长什么样」和「为什么某些代码要这么写」。
> 历史过程文档（比赛期间的任务单、会话交接）在 `docs/archive/`，只在追查来龙去脉时看。
> 最后更新：2026-12。

## 一、产品是什么

**FitProof —— 健康短视频说法核验工具。** 用户粘贴**一条**抖音链接（或上传视频文件），AI 拆出视频里可查证的健康说法；用户点哪条，就把这条说法拿去和**权威证据库**（中国居民膳食指南、各类诊疗/食养指南、WHO、Cochrane 等的真实原文）比对，给出诊断报告。核心表达：**让 AI 替你多看一步**。

- 面向所有对健康较真的人（孕产、慢病、减脂、育儿……），不只健身人群。
- 2026 年 7 月比赛（抖音精选「内容重构」赛道）期间从「多视频观点对比」改成了现在的「单视频 vs 证据」。旧的双视频页面和接口已删除。
- 用户是非程序员产品负责人，代码质量和架构由 AI 把控（见 `CLAUDE.md` 协作方式）。

## 二、用户流程

1. **输入页**（`InputPage`）：粘贴链接 / 上传视频 / 「用样例数据」。
2. **加载页**（`LoadingPage`）：后端取视频 → 云端语音转写 → 关键帧画面理解 → 先判断「是不是健康说法视频」（不是就弹 `ContentRejectionModal`）→ 拆出说法清单。
3. **结果页**（`SingleResultPage`）：横向单卡滑动，固定 5 张：
   视频档案 → 说法全景 → 避坑总结 → 行动建议 → AI 答疑。
4. 在「说法全景」点某条 → 全屏**诊断报告**（`ConfrontationCard` + `AuthorityDiagnosisCard`）：
   实时显示检索/推理过程（SSE）→ 诊断结论逐字揭示 → 证据强度 → 依据出处 → 说法溯源 → 更准确的说法。
5. 底部 3 个 Tab：核验 / 知识库（证据库浏览）/ 我的（本机核验历史 + 贡献记录）。

## 三、目录

```
frontend/                Next.js 15 App Router + TypeScript + Tailwind
  app/page.tsx           顶层状态机（input / loading / singleClaims）+ Tab 切换
  app/api/share-poster/  唯一的 Next 服务端接口：生成 9:16 分享长图
  server/share-poster/   分享图渲染器（Playwright 截图）。放 server/ 而不是 public/：public 里的文件谁都能下载
  components/SingleResultPage.tsx   结果页外壳：翻卡手势、核验状态、行动建议、分享
  components/single/*    结果页各张卡
  components/verify/*    诊断报告里的检索过程、证据强度、说法溯源
  lib/api.ts             所有调后端的函数（含 SSE 解析）
  data/single-sample.json  「用样例数据」用的预置结果（离线可演示）
  types.ts               全部类型
backend/
  main.py                FastAPI：取视频、转写、抽帧、内容路由、拆说法、核验、行动建议、答疑
  evidence_store.py      证据库检索（向量 + 关键词混合）
  knowledge.py           知识库目录接口；contrib.py 用户贡献 → 专家复核
  rate_limit.py          接口限流；ttl_cache.py 核验结果缓存
  content_router.py      判断视频是否属于健康核验范围
  evidence/entries/      结构化证据条目（进 git）；evidence/cache/ 向量缓存（不进 git，部署时单独传）
  evidence/private/      私有仓库 fitproof-evidence：raw/ 原始 PDF、fulltext/ 全文。有版权，绝不能提交进本仓库；没有它也能运行，只是不补查原文
  ingest_evidence.py 等  证据入库工具链，见 docs/EVIDENCE_*.md
```

## 四、后端接口

| 接口 | 用途 |
|---|---|
| `POST /api/analyze_single` / `analyze_single_upload` | 链接或上传文件 → 说法清单（或「不在核验范围」） |
| `POST /api/verify_claim/stream` | 核验一条说法，SSE 推送阶段事件；`/api/verify_claim` 是非流式备用 |
| `POST /api/build_single_actions` | 基于已核验说法生成行动建议 |
| `POST /api/followup_single(_stream)` | AI 答疑 |
| `GET /api/knowledge*` | 知识库浏览 |
| `POST /api/contrib`、`GET /api/contrib/review-page?token=…` | 用户贡献；专家复核（需 `CONTRIB_ADMIN_TOKEN`，未配置则关闭） |
| `GET /api/img_proxy` | 代拉抖音封面（只允许抖音/字节 CDN 域名） |

**核验的检索顺序**：全库结论 → 全库原文块 → 都没有则降级为「AI 常识判断」并把强度压到「低」。命中即停。每一级先取 10 条候选，再由快模型判断「是不是在讲同一件事」（`filter_relevant_evidence`），通过的才算命中；判断失败时保留全部候选。不按话题圈定范围：真实视频的话题是固定文案，按它过滤会挡掉绝大多数条目。

**两条降级规则**：检索到了但结论一条都没引用，按「未命中」处理；引用的全是期刊单篇研究或科普资料（分级见 `backend/evidence/source_levels.json`），依据强度封顶为「低」。

## 五、必须知道的设计决策（看着奇怪但是有意为之）

1. **按需核验**：进结果页不自动核验任何说法；用户点开哪条才验哪条，或在行动建议卡点「一键核验全部」。同一条说法进行中的请求会被复用（`runPromisesRef`）。后端对同一句说法缓存 24 小时（`VERIFY_CACHE`）。**不要恢复「进页面全部后台核验」**——那会让每条说法被调用两次模型。
2. **样例数据不发请求**：`handleVerifySingleClaim` 遇到样例直接返回预置结果，也不写进「我的」历史。只部署前端时样例也能完整演示。
3. **流式失败才退回非流式**：只有流根本没建立（`StreamUnavailableError`）才调非流式接口；流已经开始后出错就是核验失败，不重试，避免重复付费。
4. **SSE 只推阶段事件，不推逐字思维链**：逐字会把模型推理里编造的文献名暴露出来。
5. **结果页拖拽用命令式 DOM**（直接改 `style.transform`，松手才 `setState`）：每帧 setState 会卡。`useLayoutEffect` 在换卡时复位 transform，防止飞出的卡残留。
6. **卡片用 `renderCard()` 普通函数渲染，不是 `<Card/>` 组件**：写成组件会在父组件每次重渲染时被当成新组件卸载重建，答疑输入框打一个字就失焦。
7. **诊断报告是 z-[55] 全屏层**，不是第 6 张卡；揭示动画用滚动监听 + `getBoundingClientRect` 触发（IntersectionObserver 在 fixed 覆盖层里不触发）。
8. **证据强度用分档点阵（●●●○○）不用百分比**：百分比假装有精度。
9. **模型调用 `max_tokens` 一律 ≥ 8192**：`deepseek-v4-pro` 是推理模型，先花 token 在隐藏推理上，给少了 `content` 会是空字符串。
10. **绝不编造来源**：核验时模型只许引用检索注入的条目 id，后端会过滤掉不在注入列表里的引用。「说法溯源」明确标注为 AI 常识推断，prompt 禁止出现年份/机构/研究名。
11. **证据库只收真实原件**：深度搜索类 AI 生成的报告只能当找源头的线索（`deepresearch/`），绝不入库。
12. **数据驱动**：所有卡片内容从数据渲染，绝不为某个话题写死文案。
13. **检索是向量 + 关键词混合**：向量分是主依据；关键词（二字词，按稀有度加权）只在分数接近时调整顺序，并补收「向量分略低于阈值但关键词高度重合」的条目。调参前先用真实说法对比新旧结果（`KEYWORD_WEIGHT` 0.15 时会把最相关条目挤下去，现在是 0.04）。
14. **抖音的 `music` 不一定是视频的声音**：没配乐时它是原声，配了歌它就是那首歌。`music_is_video_voice` 核对原声标记、作者和时长，不符就直接转写视频本身。不要改回「一律用 `music.play_url`」，否则会转写到歌词，说法全靠标题猜。
15. **配乐视频、几乎没口播的视频一定先读画面字幕**：这类视频的说法只写在字幕里。口播正常的视频不额外读画面，免得多花钱。
16. **云端转写提交后断网，只重试查询，不重新提交**：提交时就已计费。读画面的模型名在 `DASHSCOPE_VL_MODEL`，阿里云会下线旧模型（`qwen3-vl-flash` 已返回 404），日志出现「全部 N 帧都解读失败」时先查它。
17. **取消分析后不再发起新的付费调用**：前端取消会断开请求，后端 `run_until_disconnect` 收到后竖起标记，每个付费调用前的 `stop_if_cancelled()` 负责停下。新增付费调用时也要加这一句；新开线程要用 `copy_context().run` 把标记带过去。不要改成轮询 `request.is_disconnected()`，隔着限流中间件它永远返回 False。**核验不做取消**：让它跑完存进缓存，用户回来再点就不用重新付费。
18. **一条结论算「能信 / 要留意 / 别照做」只有一份规则**：`frontend/server/share-poster/verdict-tone.js`，印章、总结卡、「我的」统计和分享图都用它。看的是核验结论和风险等级，不看拆条时的初步归类（`signal`）。绿色只留给能信的，「不建议采纳」「证据不足」风险再低也不是绿色。
19. **样例的行动建议写在 `single-sample.json` 的 `sample_actions`**，和核验结果一样不请求后端。
20. **`next.config.js` 关掉了图片优化接口**：页面不用 `next/image`，而 Next 的多个严重漏洞都在那里。已升到 15.5.31，但没用到就继续关着。
21. **拆条失败不等于没有结论**：`ingest_evidence.py` 把失败的窗口记在 `failed_windows`，不标完成，重跑同一条命令只补这些窗口。
22. **同一条抖音视频一天内只分析一次**：`analyze_link` 按视频编号缓存结果，重启后端即清空。只存完整成功的；「不在核验范围」和没读到画面的不存，好让用户重试。上传的视频不缓存。
23. **分享图的结论放不下时，先保留用药提醒**：`shortenConclusion` 先留第一句，再留含「不可、不能、医生」等字的句子，最后才放其他句子。不能改回从后面直接截断，「不可自行停药」常写在最后。图片会随内容变高，不强求 9:16。

## 六、视觉

主色 `#20CDB6`（医疗青绿），深青文字 `#0B6E63`，浅青卡片底 `#f3fbf9`。
比赛后期视觉标准改过一次：**现在全站使用柔和渐变背景、立体卡片、玻璃质感（backdrop-blur）和较大的阴影**，早期「禁止渐变/玻璃拟态」的规则已作废，别把页面改回素白。仍然不用紫色、不用 Inter 字体。字号走 `globals.css` 里的 `.t-display / .t-verdict / .t-body / .t-label / .t-meta / .t-micro` 六档；文献名/编号用 `.font-cite`（Source Serif 4）。

## 七、命令与验证

```bash
# 前端（frontend/）
npm run dev                 # http://localhost:3000
npm run build
npm run lint                # ESLint（next/core-web-vitals）
npm test                    # node:test 前端测试
npx tsc --noEmit

# 后端（仓库根目录运行测试）
cd backend && python -m uvicorn main:app --reload --port 8000
python -m unittest discover backend -p "test_*.py"
```

- 本地连后端：`frontend/.env.local` 写 `NEXT_PUBLIC_API_URL=http://localhost:8000`。
- 本地开发建议在 `backend/.env` 里设 `RATE_LIMIT_ENABLED=0`，调 prompt 时设 `VERIFY_CACHE_TTL=0`。
- 后端没带 `--reload` 时，新加的路由会 404，而前端会静默降级，看起来像「功能没生效」——先确认后端重启过。
- **别在 dev server 运行时跑 `next build`**（会写坏 `.next` 缓存；坏了就停 dev、删 `.next`、重启）。
- 前端测试大多是「检查源码里有没有某段实现」的文本断言，重构时若只是换了写法导致失败，按新实现更新断言即可；新写的测试尽量测行为。

## 八、Windows 环境

- 终端默认 GBK：Python 打印中文前 `sys.stdout.reconfigure(encoding="utf-8")`；不要用 `curl | python`。
- ffmpeg 必须在 PATH（`conda install -c conda-forge ffmpeg`）。
- 抖音 CDN 偶发 SSL EOF / 限流短响应，下载逻辑里的重试 + 浏览器 UA + 最小字节校验别删。

## 九、部署

见 `DEPLOY.md`（单台云服务器：nginx + Next + FastAPI）。
