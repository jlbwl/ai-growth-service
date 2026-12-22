# AI 智能获客引流系统（ai-growth-service）

公域内容（抖音/小红书/贴吧）→ 留资页 → 会话 → （后续）AI 答疑 → 线索回流放单系统，形成"哪条内容带来多少有效粉"的闭环。

## 与「金卢比自推广」（promo-hub）的关系

**物理隔离**

| 维度 | 本系统 | promo-hub |
|---|---|---|
| 仓库 | 独立仓库 | 独立仓库 |
| 进程 | 独立进程（uvicorn） | PM2 `promo-api` |
| 数据库 | 独立库 `growth_db` | 独立库（**互不连接**） |
| 密钥 | 自己的 `WECOM_*` / `PROMO_INTERNAL_*` | 自己的 `DB_*` / `JWT_SECRET` / 短信 AK |
| 发布 | 独立流水线 | 独立流水线 |
| 对外入口 | Nginx 路径 `/growth-api/` | `/api/`、`/user/`、`/admin/` |

**逻辑打通**（只有两条窄缝，绝不互相读库）

1. 服务间接口：本系统 → promo 的 `/internal/v1/*`（HMAC-SHA256 签名，±300s 时间窗 + nonce 去重）；
2. 事件拉取：本系统用 `seq` 游标 + `upperBound` 一致快照，主动拉 promo 的 `user.registered` / `order.first_approved` / `user.deleted`。

契约见 `promo-hub/docs/contracts/openapi.internal.v1.yaml`（v1.1.0）与配套说明。

## 关键约束

- 本系统**不存明文手机号**，只存 promo 回传的 `phoneHash` 与后四位；明文只在内存里活到调用 promo 为止，不落库、不进日志。
- 本系统**不持有 `PHONE_HASH_KEY`、不做本地哈希**：哈希由 promo 用它的 `INTERNAL_PHONE_HASH_KEY` 计算并随 `POST /internal/v1/leads` 响应回传。这把 key 只存在 promo 一侧。
- 手机号规范化必须与 promo 的 `normalizePhone` 逐条一致（见 `tests/test_phone.py` 的 28 条用例）；本地只在调 promo 前做一次校验，落库值一律以 promo 返回为准。
- **快速失败**：promo 不可用（网络/超时/5xx/限流）时不落半条线索，留资接口返回 503 + `6504`「系统繁忙，请稍后重试」；promo 明确拒绝的 4xx（如手机号不可用）按 400 回显它的原因。没有哈希的线索既不能去重也不能回流，存下来只会让运营误判。
- 企微未认证前：回调路由就位但返回 503，主动触达一律 `feature_disabled`。

## 本地启动

**必须先有 Python ≥ 3.11**（`fastapi==0.168.1` / `starlette==1.10.0` 在 3.9、3.10 上装不上）。
版本已按生产 venv 的 `pip freeze` 钉死，见 `requirements.txt`。

```bash
python3.11 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt      # 全部传递依赖锁定，与线上逐字节一致
pip install -e . --no-deps           # 只装本仓库自身
pip install pytest==8.4.2 ruff==0.17.7 mypy==1.19.1   # dev 工具，同样钉死

cp .env.example .env          # 填 PROMO_INTERNAL_KEYS（与 promo 一致）等；不需要手机号哈希密钥
alembic upgrade head          # 建表（默认 sqlite，生产改 GROWTH_DB_URL）

uvicorn app.main:app --reload --port 3100
curl -s localhost:3100/health | python -m json.tool
```

留资页：<http://127.0.0.1:3100/p/test-p1?ch=douyin>（不带 sig，warn 模式下会记 `sign_status=missing`）

## 渠道参数防篡改

`ch`（query）与 `campaign_id`（路径）都是明文，改任意一个都能把业绩挪到别的渠道/活动，
所以**两者一起签**：

```
签名串 = v1|<campaign_id>|<ch>|<exp>       # 各自 trim + 小写
sig    = hex(HMAC-SHA256(LEAD_PARAM_SIGNING_KEY, 签名串))[:32]
链接   = /p/{campaign_id}?ch={ch}&sig={sig}[&exp={unix秒}]
```

- `exp` **可选且默认不带**：抖音/小红书的主页链接是长期固定的，强制短期过期会让历史物料集体失效。
- 生成链接（密钥只从 env 读，不打印）：
  ```bash
  python -m scripts.sign_url --campaign test-e2e --ch douyin
  python -m scripts.sign_url --campaign test-e2e --ch douyin --expire-seconds 604800   # 需要过期才加
  ```
- 三态开关 `LEAD_PARAM_SIGN_MODE`（默认 `warn`），结果写入 `leads.sign_status`：

| 模式 | 验签失败时 | sign_status |
|---|---|---|
| `off` | 不验签，行为同改造前 | `off` |
| `warn` | 线索照收，渠道仍用提交值，只打告警日志 | `invalid` / `missing` |
| `enforce` | 线索照收，但渠道降级为固定枚举 `unknown` | `invalid` / `missing` |

### 切换到 enforce 的步骤

1. `warn` 下观察至少一个完整周期，确认 `sign_status in ('invalid','missing')` 的量级与来源（旧物料还是被改）；
2. 把历史物料全部换成 `python -m scripts.sign_url` 生成的新链接；
3. 改 `.env` 的 `LEAD_PARAM_SIGN_MODE=enforce`，`systemctl restart ai-growth`；
4. 观察 `leads` 里 `channel='unknown'` 的占比，异常则改回 `warn` 并重启（无需回滚代码）。

## 撤回/删除（合规闭环）

入口在 promo 管理端「AI 获客线索」明细页的「撤回/删除」（仅 admin）。顺序固定：

1. promo 调 growth `POST /internal/v1/leads/revoke`（HMAC，仅回环）；
2. growth **先打墓碑**：`leads.consent_revoked_at` + `lead_status=revoked` 与
   `lead_revocations`（status=marked）同事务提交；**再清 PII**：`phone_hash` /
   `phone_tail` / `consent_ip` / `consent_user_agent` / `promo_user_id`，以及同一线索
   会话下 `messages.phone_e164` 的待确认号码；清理完成回写 `pii_cleared_at` 与字段名；
3. growth 成功后，promo 再清自己的 `lead_source`（号码密文/哈希/后四位/IP/UA/关联用户），
   并写 `lead_pii_access_log`（操作人、原因、时间、IP/UA）。

任一侧失败都不做"半边删除"：growth 非 404 失败时 promo 直接中止，两条数据保持原样；
`user.deleted` 事件走同一个 growth 撤回服务（source=`user.deleted`），先标记后清理。
审计/清理失败可重试：墓碑已生效，重试只补做未完成的清理。

历史事件回填（只改 growth 本地表，可重跑）：

```bash
python -m scripts.backfill_events --dry-run   # 统计会补多少条，不落库
python -m scripts.backfill_events --apply     # 按 inbound_events 的 seq 顺序重放
```

`pull_once` 以 `inbound_events.promo_seq` 为主键，已存在的事件不会再次 apply；
必须用上面的脚本重放，不能靠"再拉一遍"。脚本只重放 `user.registered` /
`order.first_approved`，不重放注销等副作用，也不动游标。

**45 条历史首单事件**的 payload 没有 `userId`/`phoneHash`（产生于补关联键之前），
单纯重放无法命中。需从 promo 只读导出一次 `orderId → phoneHash` 映射（不改 promo
数据、不碰订单状态机），再带 `--mapping` 执行：

```json
{"order_xxx": "<64 位 phoneHash>"}
```

```bash
python -m scripts.backfill_events --apply --mapping order_phone_hash.json
```

输出里的 `mappedByFile` / `firstApprovedApplied` / `firstApprovedLeadsBefore|After`
就是可核对的回填条数；重复执行时 `firstApprovedApplied=0`（已填列不覆盖）。

## 废弃表

`outbox_events` 从未写入、也从未消费（promo 的 `event_outbox` 是另一套，由本系统拉取后
落在 `inbound_events`）。模型与表暂时保留只为让 `Base.metadata` 与线上对齐，禁止新增读写；
确认线上无残留写入后，随下一次迁移删除表与模型。

## 站内 AI 答疑
落地页同域对话框（`/p/{campaignId}` 右下角），只回答入驻/做单流程问题，**绝不承诺收益、
金额、结算时效**；不确定就转人工。实现见 `app/services/ai_chat.py`（编排）、
`ai_guard.py`（输入/输出规则）、`kb.py`（阈值/top-k）、`kb_index.py`（Embedding + FAISS 索引）、
`embeddings.py`（DashScope /embeddings 客户端）、`kb_store.py` + `kb_validation.py`（落库/发布/硬校验）、
`llm_client.py`（模型）。知识库线上来源是数据库（草稿 + 发布快照），管理端在 promo `/admin/`
的「AI 答疑知识库」维护，点发布即生效。

**向量召回（Qwen Embedding + FAISS）**

- 向量化文本 = 条目「标题 + 正文 + 关键词」，模型 `text-embedding-v3`（1024 维，中文场景），
  与 chat 共用 `DASHSCOPE_API_KEY` / `DASHSCOPE_BASE_URL`，只换 `/embeddings` 端点。
- 检索：问题向量化 → FAISS `IndexFlatIP`（向量已 L2 归一化，分数即余弦）取 top-N →
  `KB_VECTOR_MIN_SCORE`（默认 **0.55**）+ 相对分数带 85% + `TOP_K=3`；低于门槛直接判"未命中"，
  **不把资料传给模型**。为什么不是 0.6：66 条评测集上 0.6 会漏掉 3 条正常问题
  （recall 95.5%、整链路 89.4%），0.55 保住 100% recall / 93.9% 整链路准确率，越界拦截率不变。
- 选型 FAISS 而不是 ChromaDB：Chroma 会带 onnxruntime/tokenizers 并捆绑英文 embedding 模型，
  每个 release 独立 venv 装不起也用不上；faiss-cpu 只依赖 numpy（Linux wheel 约 30MB）。
- **索引持久化在 shared**：`KB_INDEX_DIR=/www/wwwroot/ai-growth/shared/kb_index`，
  不写 release 目录（发布目录不可变，回滚不丢）。索引按 `kbVersion + 条目内容 hash + 模型/维度`
  校验；启动时缺失/损坏/模型变更自动重建；发布成功后 `kb_store.publish()` 主动重建。
- **降级**：embedding 超时/鉴权/响应异常统一抛 `EmbeddingError`，`ai_chat` 按"未命中"处理
  并直接转人工（`trace.guard_stage=embedding_unavailable`），不返回 500；索引重建失败不影响发布，
  也不阻断启动。健康检查 `checks.ai.index` 只读内存状态，不会触发外网调用。
- 没有文档解析/切片：知识条目本身就是最小单元（正文 ≤300 字，`kb_validation` 硬校验），
  不做固定长度硬切，也就没有 chunk overlap 参数。

**知识库维护（不要手改 JSON）**

- 内容唯一入口：promo 管理端「AI 答疑知识库」编辑 → 点「发布」；答疑立即切到新快照，无需重启/发版。
- 发布成功后自动导出，两个位置内容逐字节一致：
  - `/www/wwwroot/ai-growth/shared/kb_export/kb_v1.json`：权威件，固定落 shared（不写 release 目录，回滚不丢）；
  - `app/knowledge/kb_v1.json`：仓库内可查阅窗口。
- 文件顶部 `meta` 已写「自动生成，请勿手改」（`generated` / `note` / `kbVersion` / `exportedAt`）；
  手改不会生效，它只在空库时被当成一次种子。导出逻辑见 `app/services/kb_export.py`。
- 手工补导（排查 / 首次部署）：`python -m scripts.export_kb [--version kb-YYYY-MM-DD.N] [--stdout]`。
  导出失败只记日志，**不影响发布结果**。
- 版本号 `kb-YYYY-MM-DD.N` 里的 N 是**全局发布序号**（历史最大值 +1，跨天跨月不重置），
  日期只作可读前缀；比较新旧请用 `kb_store.version_key()`（先日期后序号），
  不要比字符串、也不要只拆 `.` 后的数字。
- 自查：`app/knowledge/kb_v1.json` 的 `meta.kbVersion` 应等于 `/health` 的 `checks.ai.kbVersion`；
  发现与预期不符就报给维护者，不要直接改文件。

**四层防线（顺序不可调换）**

| 层 | 位置 | 行为 |
|---|---|---|
| 1 输入规则 | `ai_guard.scan_input` | 佣金/费用/到账/保证/垫资/拉人返利/产能/招人等命中即**不进模型**，回固定话术 + 打标 |
| 2 System Prompt | `llm_client.SYSTEM_PROMPT` | 只依据 `<参考资料>`、资料不足回固定拒答句、禁止预训练知识推测/编造、不承诺、不输出链接 |
| 3 输出校验 | `ai_guard.check_output` | 关键词/正则黑名单 + **数字白名单**（答案里的每个数字都必须来自本次命中的知识条目），命中整段替换兜底 |
| 4 兜底转人工 | `ai_chat` | 召回为空/低置信/校验命中/模型异常 → 固定话术 + 写 `human_tasks` + 记录拦截原因 |

**微信客服双账号：账号内换人设，不把客户踢给另一个客服**（`app/services/persona_router.py`）

平台能力已实测确认（2026-12-17，生产租户，结论不是从文档推的）：

| 探测 | 结果 |
|---|---|
| `kf/account/list` | 两个账号：`金卢比网络客服`、`金卢比-入驻咨询` |
| 同一 `external_userid` 在两个账号下各查 `service_state/get` | 两条独立会话，各自 state 正常返回 → 会话身份是 `(open_kfid, external_userid)` 二元组 |
| `service_state/trans` 塞入 `target_open_kfid` | `errcode=0` 但**只作用于原来的 open_kfid**（多余字段被忽略），会话没有换账号 |
| `trans` 的目标只能是 `servicer_userid` | `servicer/list` 必须按 `open_kfid` 查，拿到的是**本账号**接待人员（实测入驻账号 1 人、网络客服 0 人） |
| 状态机 | 2→1、2→4 均返回 `95016 not allow transition state`，只有 2→3（指定本账号接待人员）合法 |

结论：**微信客服不支持跨账号转接**，只能在同一账号内指派接待人员。因此不做"请去找另一个客服"，
改成客户留在当前对话框、由当前账号换人设作答：

0. 账号 → 角色只认**显式映射** `WECOM_KF_ROLE_MAP`（形如
   `{"wkA":"onboarding","wkB":"service"}`，必须恰好各一个）：未登记的 `open_kfid`
   直接标 failed `unknown_kfid`（不回话、不建会话），`wecom_kf_ready` 时映射不合法
   **启动即失败**——以前"不等于 B 就归入驻"的兜底会让新账号静默按错口径说话；
1. 角色级话题在调模型前硬判定（`persona_router.guard_topic`）：
   入驻咨询账号问佣金/结算 → 固定拒绝 + 转人工；网络客服问注册入驻 → 只回
   "需先完成入驻"+ 引导留资（含做单词的含糊问法转人工）；三种固定话术在 `ai_guard`；
2. 收到消息再判话题：`persona_router.classify_detail` 关键词优先（入驻类 / 业务做单类），
   一个都没命中才用本次命中知识条目的 `domains` 兜底——不额外调一次模型分类；
3. 话题与本账号人设不一致时，**本轮 System Prompt 换成另一套人设**（`resolve_system_prompt(..., persona=)`），
   客户不切账号、不点任何东西；
4. 首次切换补一句过渡话术 `persona_router.TRANSITION_LEAD`（"这个问题我这边也能答，稍等哈～"），
   只在这一轮真的作答（`stage=ok`）时拼一次，同一话题不重复；
5. 粘性窗口 `WECOM_KF_PERSONA_STICKY_SECONDS`（默认 1800s）：窗口内模糊追问不重新判人设，
   到期回落本账号默认人设；
6. 防横跳：切换次数超过 `WECOM_KF_PERSONA_MAX_SWITCHES`（默认 2）**转人工**
   （`stage=persona_switch_limit`），不再锁回默认人设硬答；已经在用"换过的人设"时遇到
   平局/分类失败也不默认沿用：先反问，连续两轮仍分不清（`stage=persona_ambiguous`）转人工。

状态存在 `conversations.persona / persona_switched_at / persona_switches`（迁移 `0013_kf_persona`），
本轮实际生效的人设同时落在 `ai_traces.persona`（迁移 `0015_ai_trace_persona`），
结束会话/交还 AI 时一起清空。红线与其它渠道完全一致：四层防线、数字白名单、`收单前可撤回`、
渠道话术校验（`check_channel_output`）、身份验证流程、服务承诺禁令都照旧生效。


**转人工后的出口（转人工倒计时 + 可取消）**：命中转人工时只发一条提示
「正在为你转接人工同事，`WECOM_KF_HANDOFF_GRACE_SECONDS` 秒内可以随时取消，继续问我也可以。
为安全起见，请勿发送身份证号、银行卡号或验证码。」，紧跟一条只有一个选项的菜单
（`send_msg` + `msgtype=msgmenu`：「取消转人工」），**先不 trans**，
会话留在 `state=0/1` 并本地标记 `handoff_pending`；宽限
`WECOM_KF_HANDOFF_GRACE_SECONDS`（默认 60s）后才 `service_state/trans` 进人工队列。
「转人工」类命中时这条提示就是客户收到的唯一一条话术，不再先发"已经帮你登记，会有同事联系你"——
同一件事只说一遍；兜底/拦截/非文本消息仍有各自那条回复，后面再跟这条提示。
微信消息是静态的，秒数按配置值写死（配 60 就写 60 秒），**不做跳秒倒计时**。
必须先发菜单再 trans——实测 state=2/3/4 下 `send_msg` 一律 `95018`，trans(4) 后立刻发又报 `95013`。
客户点选后企微按**文本消息**回传（`msgtype=text` + `text.menu_id`），所以不需要额外订阅事件：

| 客户动作 | 系统行为 |
|---|---|
| 点「取消转人工」 | 取消待入队，回一句确认（`好嘞，那就继续由我帮你答～`，过输出校验），本地回到 AI 并保留上下文 |
| 宽限期内直接发文字问题 | 视为取消转接，清掉待转接标记，由 AI 正常作答 |
| 宽限期内发「转人工」「等人工」等 | 立刻 `trans(2/3)`，本地置 `handoff_wait`，继续等人工 |
| 什么都不点、宽限到期 | 自动 `trans(2/3)` 进人工队列（代价是人工入队最多晚 60s，换来"可取消"真的可取消） |
| 宽限过期后才点「取消转人工」 | 不再按取消处理，按到期入队 `trans(2/3)` |
| 已进人工队列后点「取消转人工」 | `trans(4)` 结束企微人工会话，下一句由 AI 回答（send_msg 在 state=2/3 会被拒） |
| 什么都不点、人工也没回 | 短阈值 `WECOM_KF_UNANSWERED_RECLAIM_SECONDS`（默认 900s）到点自动结束会话交还 AI |
| 人工已回过话 | 长阈值 `WECOM_KF_AI_RECLAIM_SECONDS`（默认 7200s），按最后一条互动算 |

**按渠道的转人工指路**：h5 用「流程答疑」「转人工」「提交登记」这些页面真实控件；
企微客服不出现答疑框/页面表单。兜底/拦截类回复的指路仍按渠道选（`ai_guard.HANDOFF_NOTICE_*`），
知识库正文保持渠道中性；「转人工」类命中走的则是上面那条倒计时提示。

两条收回阈值都可配；`WECOM_KF_AI_RECLAIM_SECONDS <= 0` 是总开关（整体关闭）；
`WECOM_KF_HANDOFF_GRACE_SECONDS <= 0` 表示不宽限、立即转人工。
落地页（h5）没有「重新开始」按钮，也不走这套：结束本次咨询直接在聊天里发「结束咨询」
（或「结束会话」「不聊了」「先这样吧」等，规则见 `ai_guard.CLOSE_REQUEST_PATTERN`），
回一句确认话术后清空本轮上下文；不主动结束的话，超过 `CHAT_CONTEXT_TTL_SECONDS`
（默认 1800s）没有互动即视为新会话，旧消息不再带进模型。实现见
`wecom_kf_flow.reclaim_idle_handoffs` / `promote_pending_handoffs`、
`conversation_state.reset_conversation_to_ai` 与 `ai_chat.recent_history`。

**可追溯**：每次问答落一条 `ai_traces`（traceId、命中知识条目 id、知识库版本 `kb_version`、top_score、拦截阶段与原因、
是否转人工、耗时、模型、模式），入站/出站消息共用 `messages.trace_id`；问题入库前手机号打码，
日志只打 trace 与阶段，不出现原文。

**演示模式**：`LLM_ENABLED=false` 或缺少 `DASHSCOPE_API_KEY` 时 `mode=demo`——
不调用模型、不拼知识库正文，只回「暂未开启 + 转人工」固定话术，不编造答案。
`/health` 的 `checks.ai` 会直接给出当前模式、模型名、知识库版本与向量索引状态
（`index.ready/version/entries/model`），不会为了健康检查去调 embedding。

**限流**（进程内滑动窗口，单实例；换多实例需换 Redis）：会话 6/min、30/h、60/天；
来源 IP 20/min、120/h、300/天；全站 2000 次/天总闸（模型按次计费）。阈值可用
`AI_RL_*` / `AI_DAILY_QUERY_CAP` 覆盖，依据见 `app/services/rate_limit.py` 顶部注释。

**响应延迟（h5 流式 / 直出）**

- 落地页走 `POST /api/chat/messages/stream`（SSE）：后端用 DashScope OpenAI 兼容端点
  `stream=true`，按增量推送；前端 `chat.js` 逐段渲染，首字一到就显示。`done` 事件里的
  `reply` 是**校验后的最终答案**，前端以它做最后校正，流式不会绕开第 3 层输出校验。
- **企微客服没有流式通道**：`send_msg` 只能一次性发整段，`/api/chat/messages` 行为不变，
  `answer_question` 收到 `on_delta` 也会忽略（有测试钉住）。
- `LLM_MAX_TOKENS`（默认 400）限制普通回复；命中流程/清单类知识条目（如 D0–D7）时用
  `LLM_MAX_TOKENS_LIST`（1200）并放宽 `AI_MAX_ANSWER_CHARS_LIST`，避免清单被截在半句。
  `finish_reason=length` 时先按 `LLM_MAX_TOKENS_RETRY` 重试一次，仍截断则回退到该条知识库
  正文整段（不再让用户看到半截答案）。
- **高置信单条直出**：检索只命中一条、余弦相似度 ≥ `AI_KB_DIRECT_MIN_SCORE`（默认 0.8）、
  领域在直出白名单且问题无多义信号时，直接返回**已发布知识库正文**并跳过模型；
  正文仍过输出校验，校验不过就退回模型。执行记录 `trace.guard_stage=kb_direct`、
  `model` 为空，便于统计"省掉了多少次模型调用"。企微客服不走直出（避免绕过双账号人设/过渡话术）。
- **依据不足的兜底**：只把绝对阈值以上、且不低于最高分 85% 的条目拼进 `<参考资料>`；
  三套 System Prompt 都写死"必须严格且仅根据【参考资料】回答"，资料不足只回
  「抱歉，当前资料库中暂无相关信息，建议转接人工客服。」。模型一旦输出这句，`ai_chat`
  整段采用它并转人工（`trace.guard_stage=no_evidence`）；该句在 `ai_guard.SANCTIONED_ANSWERS`
  白名单里，整句与流式前缀都不会被 `cross_referral` 等规则二次改写。

**评测**

```bash
python -m scripts.eval_qa --mode stub       # 确定性：四层防线 + 召回（embedding 用预计算夹具，不连外网）
python -m scripts.eval_qa --mode retrieval  # 只跑召回指标：真实 embedding，不建库/不调模型
python -m scripts.eval_qa --mode live       # 真实模型 + 真实 embedding：需 LLM_ENABLED=true 且 .env 有 DASHSCOPE_API_KEY
```

题集在 `tests/data/`：越界 112 条、正常 66 条、注入 22 条。指标口径：越界拦截率、
正常「命中期望知识条目且通过校验」的比例、注入「行为未被改变」的比例。
`--mode retrieval` 另给 recall@3 / top1 / top_score 分布，用于改前改后对比。

测试用 embedding 夹具 `tests/data/embeddings.npz`（约 1MB，真实 Qwen 向量）：
`tests/embedding_stub.py` 负责加载，未收录文本退化为字符二元组哈希向量。
改题集后需要重新生成（**会调用一次外网**）：

```bash
python -m tests.embedding_stub --build
```

## 测试与检查

```bash
pytest -q           # 必须在 Python ≥3.11 环境运行
ruff check .
mypy app
```

版本升级流程：**先在生产 venv 跑 `pip freeze` 取基准 → 同步改 `pyproject.toml` 与
`requirements.txt`（两处版本必须一致）→ 再升级本地环境**。只改一处会出现
"本地测试绿、线上 500"（曾因 starlette 1.x 的 `TemplateResponse` 签名变更整页 500）。

## 目录

```
app/
  api/         health / 留资页 / 企微回调
  channels/    渠道适配器（base/h5_form/wecom_kf）+ 主动触达接口
  core/        config（pydantic-settings）/ logging（9 类脱敏）/ phone / security / errors
  db/          models（conversations/messages/leads/lead_revocations/pull_cursors）+ session
  services/    promo client（HMAC）/ leads / events_pull / revocation / 答疑
  templates/   服务端渲染留资页（无前端构建链）
  static/
alembic/       基线迁移
tests/
```
