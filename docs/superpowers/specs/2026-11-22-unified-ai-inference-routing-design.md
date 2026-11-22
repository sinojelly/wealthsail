# WealthSail 统一 AI 推理路由设计

设计日期 2026-11-22

## 1. 目标与架构选择

用户在「设置 → AI 推理」中选择 Codex CLI 或 API Key。Codex CLI 沿用部署侧现有认证、本地进程或 NAS Runner。API Key 方式由用户选择服务商、填写密钥并配置模型参数，由服务端调用相应 API。设置保存后，下一次适用的请求由服务端按生效配置分流。每次有实际派发的调用可追溯到所选方式、服务商、模型和配置版本。

统一层覆盖配置、模型能力、非流式推理、流式问答、结构化研究、用量和账户观测。每种服务商按自己的协议实现能力。配置、账户查询与模型执行各有独立状态。账户余额或额度读取失败时，推理仍依据所选配置及其可用性执行。

| 方案 | 与现有链路的关系 | 取舍 |
| --- | --- | --- |
| 各业务分别接入服务商 | 在问答、报告和研究各自增加分支 | 改动起步快。三处各自处理权限、配置刷新及重试，难以验证用户选项与实际执行一致 |
| API 与 Worker 共用进程内路由及适配器 | 复用现有 Python 模块、PostgreSQL 和 Codex Runner | **本设计采用。** 可逐个替换调用点，前后端共享同一配置合同。API 与 Worker 分别承担各自工作负载的凭据访问和出站控制 |
| 新建独立推理服务 | API、Worker 再经内部网络调用新服务 | 便于集中凭据和限流。会增加部署、内网鉴权、流式转发和研究生命周期联调成本，可随部署边界演进 |

本文提出的首期选型为 Codex CLI、OpenAI Responses API 和 DeepSeek Chat Completions API。先以 Codex 兼容迁移和 OpenAI 问答打通主链，再用 DeepSeek 验证协议和账户能力的差异。模型目录按部署维护允许范围。用户在目录或准入范围内选模型。普通用户配置使用服务商官方端点。个人设置作用域为当前租户中的当前用户。

## 2. 现状与迁移落点

| 当前入口 | 已有行为 | 迁移后 |
| --- | --- | --- |
| [问答 API](../../../backend/chat/api.py)、[问答服务](../../../backend/chat/service.py) | `POST /v1/chat/stream` 读取租户语境，调用 `codex_client.stream_chat`，传出 `delta/done`。模型仅允许当前 Codex 配置 | API 解析生效路由，业务继续构造语境，调用统一 `stream`，由 HTTP 层转换为应用 SSE |
| [报告服务](../../../backend/reports/service.py)、[报告模型网关](../../../backend/integrations/model_gateway.py)、[作业执行器](../../../backend/jobs/runner.py) | `generate_report` 的 `PERSONALIZED` 分支经 `chat_completion` 调 Codex，失败可出确定性报告。共享简报、盘前及其他确定性分支已有自己的生成路径 | 仅有实际模型调用的分支接入 `complete`，保持现有业务校验和确定性降级，报告标注模型调用失败或未调用 |
| [每日研究](../../../backend/jobs/daily_research.py)、[研究退出恢复](../../../backend/jobs/research_exit_recovery.py) | 公共研究在 Worker 编排，按部署直接选择远端 Runner 或本地 CLI。研究依赖冻结输入、模型槽、回执、退出确认及后续验证 | 研究以平台路由执行 `research`，Codex 适配器接管本地与远端实现。退出恢复按原派发路由和调用身份查询 |
| [用量跟踪](../../../backend/ai_usage/tracker.py)、[运维 API](../../../backend/operations/api.py) | 跟踪直接采集 Codex 额度，运维单独查询共享 Codex 账户 | 调用边界统一采集。账户查询按配置解析适配器，分开返回状态、可见用量和供应商账户数据 |
| [用户设置](../../../frontend/src/features/settings/SettingsPage.tsx)、[问答抽屉](../../../frontend/src/features/chat/ChatDrawer.tsx)、[AI 用量页](../../../frontend/src/features/operations/components/AiUsagePanel.tsx) | 设置按卡片组织，问答抽屉直接读取 SSE，运维账户卡按 Codex 展示 | 新增 AI 推理卡、请求路由标识和流终态，按能力渲染账户与额度 |

## 3. 路由作用域与生效规则

| 业务 | 路由绑定 | 何时锁定 |
| --- | --- | --- |
| 私有投研问答，包括热点入口发起的提问 | 当前 `tenantId + userId` 的个人默认配置 | 服务端接受提问并通过版本校验时 |
| 用户主动生成且进入模型分支的个性化报告 | 报告接入 API 前使用预置 CLI。接入后使用同一用户的个人默认配置 | 确认进入模型分支后、检查近期报告复用之前 |
| 租户计划任务的模型分支 | 租户的报告任务配置。由该租户 OWNER/ADMIN 管理 | 新作业执行取得任务所有权时。已持久化的执行重入读取原快照 |
| 自动公共研究、手动刷新公共研究、发布链路上的研究调试 | 平台的公共研究配置。由平台管理员管理 | 定时任务在取得执行所有权时锁定。排队的显式请求在接受入队时锁定 |
| 确定性报告、报告预览、历史恢复与已完成请求重放 | 无新推理路由 | 无新模型派发。重放展示原执行记录 |

- 新安装或尚未设置的作用域使用预置 Codex CLI 配置。该配置按用途解析部署侧 CLI 模型、研究模型及超时。旧 `MODEL_BASE_URL`、`MODEL_API_KEY`、`MODEL_NAME` 仅保留现有兼容语义，迁移程序不从这些字段建立 API 路由。
- 在已接入个人选择的用途，绑定存在时必须使用该绑定。密钥缺失或撤销、目标不可用、模型/参数越界、租户禁止数据外发时，返回明确错误并停止派发。用户可保存只支持文本问答的模型，设置页清楚提示个性化报告的能力状态。该模型用于报告时给出能力错误，报告可继续走现有本地确定性降级并标注原因。用户可主动切回 Codex CLI。两种方式之间的自动回退次数为零。
- 平台可限制某租户和某用途可用的方式及外发数据范围。共享 CLI 是运维管理的能力，用户选择 CLI 不获得认证账号、邮箱、路径或 Runner 令牌。租户任务只能绑定租户自有配置或受准入的预置 CLI。公共研究只能绑定平台自有配置或受准入的预置 CLI。
- 服务端以 `TenantContext` 和业务入口决定作用域。写请求从会话取身份，从数据库复核现时权限。客户端可提交预期路由版本，执行方自行解析实际绑定。请求体仅表达业务输入和对已读配置的确认。

### 3.1 一次请求如何确定唯一执行方式

1. 新请求在短事务中读取绑定、配置版本、服务商目录和准入策略，校验用途、归属、模型和参数。计算不含秘密的 `routeVersion`，涵盖绑定修订号、配置版本、凭据版本、端点、目录及租户外发策略版本，以及预置 CLI 的部署修订号。问答或模型报告携带 `expectedRouteVersion` 与当前值不一致时，返回 `409 AI_ROUTE_CHANGED`，不创建新推理。兼容客户端省略该字段时使用接纳时的服务端当前配置。
2. 生成只读 `ResolvedRoute`。它包含作用域与用途、`mode`、`providerCode`、`adapterKey`、`endpointId/revision`、`profileId/revision`、`routeVersion`、`credentialId/version`、请求模型、归一化参数、预计能力和超时预算。记录安全路由信息并释放 SQL 连接，再构造语境、取密钥和调用网络。执行时从预注册的 `adapterKey` 取得唯一实现，业务代码不重新选路。
3. 问答和用户直发报告以 `tenant + user + operation + clientRequestId` 原子占用接纳记录。接纳事务先按该键检查已有请求，新请求才执行第 1–2 步并写记录。相同 ID 和同一业务输入摘要查现有状态，摘要冲突返回 `409 AI_REQUEST_CONFLICT`。匹配重放即使配置已变也查询原执行。相同问答仍在运行时返回 `409 AI_REQUEST_IN_PROGRESS`，结束后返回 `409 AI_REQUEST_ALREADY_FINISHED`，两者均提供原执行 ID 和可见状态。首期只保存键控摘要和终态，实时流可见的正文在浏览器内存中。新一问使用新的 ID。报告可重读原报告。队列沿用现有命令幂等键、执行所有权和租约，在队列或执行记录上持久化同一路由快照。
4. 派发前复核权限、凭据是否撤销、服务商是否仍获准、敏感数据策略，以及快照指向的执行端标识。常规配置保存产生新版本，新请求立即采用新版本。正在执行或已排队的请求继续使用已锁定版本。凭据替换时旧版本仅在在途引用保留期内可用。明确撤销即时阻止还未派发的任务，对已发出的任务尽力取消，最终事实以确认信息为准。快照对应的 Runner/端点已经下线或改变部署代际时，待派发请求显式失败，用户或作业可按新配置重新提交。
5. 记账和响应使用快照的 `providerCode`、`profileRevision` 与 `requestedModel`。响应中能确认的模型单独记 `observedModel`。已知服务商替换模型时按平台注册的别名规则核对，未获准的替代记录 `AI_MODEL_MISMATCH`，保留用量与结果状态。CLI 没有精确模型回执时标注实际模型未上报。

例如，路由版本 7 指向 Codex CLI。在该版本上开始的提问保持 Codex CLI。保存 OpenAI 后得到版本 8，下一问持版本 8 经 OpenAI 适配器派发。另一浏览器仍提交版本 7 时收到 409，并需更新设置后重新发送。OpenAI 返回 401 或 429 时，记录该次 OpenAI 尝试并显示相应状态。

## 4. 后端统一接口与适配

建议新增 `backend/inference/`，包含公开的路由服务、配置仓储、凭据解析、能力目录、领域类型和各适配器。将 [现有报告模型网关](../../../backend/integrations/model_gateway.py) 作为兼容门面迁入路由层，业务调用点最终只依赖以下公共接口。

```text
Chat API / Report service / Worker
       │  Principal + Purpose + BusinessInput
       ▼
InferenceRouter ── RouteResolver ── ScopeBinding / ProfileRevision / Catalog
       │  ResolvedRoute
       ├── UsageRecorder ── research.ai_usage_tasks / research.ai_usage_calls
       └── ProviderAdapter ── AuthorizedCredentialResolver
               ├── CodexCliAdapter ── local CLI / internal Codex Runner
               ├── OpenAIResponsesAdapter ── OpenAI API
               └── DeepSeekChatAdapter ── DeepSeek API
```

| 接口 | 输入和产出 | 关键语义 |
| --- | --- | --- |
| `resolve(principal, purpose, expectedRevision)` | 返回 `ResolvedRoute` 或 `RouteError` | 唯一执行计划。按照服务端模型能力与用途检查参数 |
| `complete(route, input, context)` | `InferenceResult` 含文本或结构化对象、停止原因、实际模型和可用用量 | 区分请求成功、模型输出完整、下游业务接受。格式校验前保留模型回执和遥测 |
| `stream(route, input, context)` | 可关闭的异步事件流，含开始、文本增量和供应商终结结果 | 增量只输出可展示正文。供应商原始事件、思维链和密钥只在适配层处理，应用终态由服务层生成 |
| `research(route, input, schema, context)` | `InferenceResult`、可选回执与执行进度 | 按用途要求判断结构化输出、工具证据、执行确认能力。报告字段校验、外链核验和发布留在研究业务 |
| `probe(route)`、`models(route)` | 连通性、鉴权与可见模型，分别标注支持性 | 使用只读元数据。测试可验证密钥和目录权限，生成权限由真实调用结果确认 |
| `account(route, freshness)` | `AccountSnapshot` 或带原因的状态 | 能力可选，调用预算和缓存独立。金额、额度窗口和身份信息有独立权限过滤 |
| `query_execution(route, executionIdentity)`、`cancel_execution(...)` | 可选的执行查询及取消能力 | 用原派发身份与端点。能力缺失时返回明确证据状态，HTTP 连接关闭仅确认本地等待结束 |

`InferenceInput` 由服务端拼装系统指令、用户输入、获准发送的上下文、输出模式及可选版本化 schema。`ExecutionContext` 含请求、任务和调用 ID、deadline、取消范围以及可选进度回调。模型请求和账户请求的并发计量分开。下游接收到的 `InferenceResult` 同时携带结束原因、实际模型、可空用量和可选供应商请求 ID。只允许白名单字段进入持久化和对外 DTO。

### 4.1 参数与能力契约

| 参数 | 约束 |
| --- | --- |
| `modelId` | 使用服务商目录内实际模型 ID。API 模型须命中部署准入且满足用途能力。CLI 显示部署允许项，默认模型可解析时锁定其 ID 并显式传给适配器。仅在运行端未上报默认模型时保留原隐式默认行为，并标注实际模型未确认 |
| `temperature`、`topP` | 可选。前端按模型能力渲染，后端校验范围、参数组合和当前模型。CLI 的既有调用没有这两项可配置语义 |
| `maxOutputTokens` | 可选，校验模型范围与业务上限。各协议分别转换字段。未提供时按模型预设与应用上限确定 |
| `reasoningEffort` | 可选枚举，按适配器及模型的允许值映射。CLI 首期沿用部署设置。切换模型后重算支持项 |
| `timeoutSeconds` | 用途级上限内的可选客户端等待配置。适配器区分连接、首包、读空闲和总 deadline。公共研究受 Worker、流水线及下游校验预算约束 |
| `outputMode`、`schema`、工具与出站策略 | 由业务和部署策略决定。模型目录标注 `text`、`jsonObject`、`strictSchema` 等具体能力。JSON 合法性、schema 校验和业务验证各自检查 |

API 默认按后端预设生成请求，`null` 表示采用预设。超限或未知字段返回 `422 AI_PARAMS_INVALID` 或 `AI_CAPABILITY_UNSUPPORTED`，附可展示的字段错误。切换方式或模型后需要重验已保存草稿中的参数。自定义 HTTP 头、任意协议选项、工具权限和 CLI 启动参数由注册适配器维护。

### 4.2 具体适配器

- **Codex CLI。** 问答经 `codex_client.stream_chat`。报告经 `codex_client.completion`。研究将现有远程 `codex_client.research` 与本地 `preflight_codex/run_codex_research` 封入同一适配器。复用 Runner 认证、模型允许列表、私有与公共输入隔离、进程退出确认、账户缓存和超时。保持本地研究专用路径及其原有启动指令。运行端发布可用模型、可解析的默认模型及部署修订号。CLI 可执行文件、相关模型配置或 Runner 默认值变更时更新该修订号，未解析的默认模型仅可在原修订的运行端执行。移除已迁移调用点的重复 trace 入口。CLI 支持的执行和账户能力依据在用 CLI 版本及现有合同验证。[Codex 非交互模式](https://learn.chatgpt.com/docs/non-interactive-mode) · [Codex App Server](https://learn.chatgpt.com/docs/app-server)
- **OpenAI API。** 调用 `POST /v1/responses`，按模型能力传 `max_output_tokens`、`reasoning.effort` 等字段，使用当前请求内上下文并显式配置 `store: false`。非流式读取合格的输出项。流式只转发 `response.output_text.delta` 的正文，按 `response.completed`、`response.incomplete`、`response.failed`、拒答及错误分别收尾，提取响应中的实际模型和 `usage`。结构化场景根据能力使用 `text.format`，处理 schema 子集、拒答和截断。测试及可见模型读取使用 `GET /v1/models`。项目 Key 的模型权限和组织管理能力分别观测。[Responses 流事件](https://developers.openai.com/api/reference/resources/responses/streaming-events) · [Structured Outputs](https://developers.openai.com/api/docs/guides/structured-outputs) · [模型目录](https://developers.openai.com/api/reference/resources/models/methods/list) · [API Key 与服务账号](https://developers.openai.com/api/docs/guides/api-keys)
- **DeepSeek API。** 官方端点调用 `POST /chat/completions`，按模型和模式映射 `max_tokens` 等字段。流式读取 `choices[].delta.content`，以结束原因和协议终点判断完成，提取末段真实用量。分离 JSON Object 与严格 Schema 的能力，报告可使用其当前要求的 JSON Object 加本地验证。模型列表和余额各使用对应只读端点。读取模型列表成功但余额失败时保留已确认的鉴权状态。余额按原币种及观测时间展示。[Chat Completions](https://api-docs.deepseek.com/api/create-chat-completion/) · [模型目录](https://api-docs.deepseek.com/api/list-models/) · [用户余额](https://api-docs.deepseek.com/api/get-user-balance/)
- **新增服务商。** 注册稳定的服务商标识、适配器、模型参数 schema、能力与粒度、固定端点及鉴权策略，补齐合同测试和出站部署规则。以相同 HTTP 协议接入的服务商仍可声明不同的参数、结束事件、计费口径和账户能力。首期前端通过参数描述与账户能力渲染可用项。

### 4.3 公共研究的启用条件

首期公共研究使用经统一路由封装的 Codex CLI。平台配置及注册表保留公共研究用途。API 服务商只有通过冻结输入、严格结构输出、来源核验、研究执行证据和退出恢复验收，才可出现在该用途的可选项中。适配器必须明确其执行确认和取消能力，并在 [研究验收](../../research-acceptance.md) 要求下验收工具使用证据。仅生成可解析 JSON 或正文引用链接不足以证明已执行所要求的反方检索。

研究的幂等认领、预算、冷却、原始输出保护和发布验收沿用现行规则。[模型预算](../../../backend/jobs/research_budget.py) 需保留 CLI 前后额度观测预算及后处理预留。将来 API 用响应携带的用量，独立账户查询占用自己的预算。全过程受原流水线截止约束。恢复逻辑先读取运行记录的路由和调用身份，调用原适配器查询。CLI 重启或远程执行不可确认时保留现有不确定状态。未来 API 平台若无法查询已派发请求，超时或断连进入同一保守状态，保留当日槽位和冷却语义，由运营流程处置。证据缺失须保留可审计原因。

## 5. 配置、权限与凭据

### 5.1 持久化模型

表名为建议名，新增迁移按实施时的仓库迁移序列分配。

| 表 | 关键字段与约束 |
| --- | --- |
| `ai_profiles` | `id`、`scopeKind`、`tenantId`、`ownerUserId`、`label`、`state`。个人必须有租户和用户，租户必须只有租户，平台两者皆空。归属建立后固定。预置 CLI 由应用发布公共可选 DTO |
| `ai_profile_revisions` | 主键 `(profileId, revision)`。记录 `mode/providerCode/endpointId/endpointRevision/modelId/params/credentialId/credentialVersion`，写入后不可改。API 配置的凭据归属、服务商及端点须与版本一致 |
| `ai_route_bindings` | 每个 `(scopeKind, scopeKey, purpose)` 唯一，`scopeKey` 按作用域生成非空标识。指向精确配置版本或预置 CLI，有乐观锁修订号。数据库约束或事务校验防跨作用域绑定 |
| `ai_egress_policies` | 按 `(tenantId, purpose, providerCode)` 存储是否准入 API 和允许外发的业务字段集合，有独立乐观锁修订号。个人 API 问答的默认字段限于问题、系统指令、获准公共数据。默认私有字段集合为空 |
| `ai_credentials` | `(id, version)` 为主键，含 scope、服务商、端点身份、加密载荷或 secret reference、密钥加密版本、状态、撤销时间。只读 DTO 最多返回 `hasCredential` 和凭据状态 |
| `ai_dispatches` | `dispatchId`、不可变路由快照、已授权业务标识、去重键、最小请求摘要、状态、截止和观测时间，可选业务结果 ID。问答的唯一接纳键包含用户和租户。报告、研究、计划执行按各自现有执行 ID 及命令语义关联。快照保留观测所需非秘密参数和端点标识 |
| `ai_usage_calls` 增量 | 在原表增加安全的 `providerCode/mode/adapterKey/profileId/profileRevision/dispatchId/attemptNo/requestedModel/observedModel`，与已存在的任务关联。按 `dispatchId + attemptNo` 防重复计量。旧字段仍可供原页面读取 |

保存配置时在同一事务校验请求中的绑定修订号，写新配置和凭据版本、更新受影响的绑定并写脱敏审计事件。冲突返回当前修订号。问答与用户直发模型报告共享个人默认配置，租户报告和公共研究分别有独立绑定。移除仍被绑定引用的凭据须在一笔事务中解除或重绑相应配置，否则报冲突。撤销是单独的安全动作，保留历史记录并使引用立即失去派发资格。

以进入 `DISPATCHING` 的原子状态转换作为派发许可边界。转换与凭据撤销在同一授权记录上串行化，撤销先完成时该请求不可派发，派发许可先提交时把该请求视为可能已发送。网络请求与数据库事务独立。进程在此边界后崩溃且缺少执行证据时恢复为不确定，避免重复派发。API 与 Worker 的部署端登记同一运行修订号，派发前各自检查其配置与快照吻合，滚动更新不复用已变更执行端的旧版本标识。

### 5.2 授权与数据外发

- 个人可管理本租户内自己的配置和查看本人的账户状态与用量。租户 OWNER/ADMIN 管理租户的报告配置和数据外发策略，查看租户账本及租户配置的账户观测。平台管理接口需服务端核验平台角色。现有运维页共享 Codex 账户和公共用量继续满足当前运维及平台权限检查。
- 用户密钥代表服务商侧调用身份。租户资产与研究资料外发由业务权限和租户策略单独约束。默认 API 问答只发送问题、必要系统指令和获准的公共行情/新闻。持仓、数量、成本、盈亏、报告摘要等字段只有在租户策略允许、服务商端点获准且当前用户具有相应资产权限时才加入。启用私有上下文时使用 [资产作用域](../../../backend/portfolio/scope.py) 和现有 RLS，默认个人 `MINE`。个性化报告按业务必需字段验证外发许可，必需字段受限时走明确的业务降级。公共研究只使用现有公共输入契约。
- 先在短事务内读取 RLS 过滤后的最小数据，再调用外部 API。按允许字段投影后再拼装提示。派发使用快照许可与当前许可的交集，限制收紧后即时执行，放宽后从下一次接纳开始生效。用户文本和参考资料保持不可信数据的分隔。连接测试使用元数据，发送样例推理应另有明确动作和费用说明。普通推理路径不接收浏览器提供的持仓、系统指令、任意工具或额外地址。
- 使用现有 `tenant_transaction` 和数据库 RLS/列权限隔离 API 读取。Worker 运行角色可绕过 RLS，凭据访问以持久化作业归属、已验证的派发记录和用途为必要条件。显式区分租户计划任务的执行主体和报告所有者/推送受众，禁止以执行服务账号的个人默认配置代表任务。

### 5.3 密钥和出站

- 密钥提交走已认证的 TLS 请求体，前端用密码输入。后端配置响应、账户响应、审计、错误、流水线记录及遥测使用字段白名单。输入校验错误丢弃原始输入值。请求日志、APM、错误处理和测试夹具统一按认证字段过滤。配置列表、筛选和账户摘要不含可逆标识。
- 首期可在 PostgreSQL 保存独立 AES-GCM 加密载荷，主密钥由部署 secret 提供给授权的 API/Worker 进程，应用封装统一的 `CredentialStore` 以便接 secret manager。使用随机唯一 nonce 和 `keyId`，AAD 绑定租户、所有者、配置、凭据代际、服务商和端点。配置查询只读副本或只读仓储不接触明文。出站适配器在确认快照后按需解密。当前 [生产配置校验](../../../backend/config.py) 对旧 Worker/model 发送凭据的隔离保留。新增 AI 主密钥走独立配置，按开启的工作负载授予，以区分 API 的个人问答/报告职责和 Worker 的后台职责。
- API Key 仅发往与凭据绑定的已注册官方端点。服务商或目标端点改变时需要重新提交该目标的凭据。用户表单可选择后端准入的端点预设。若后续支持兼容网关，仅由平台登记固定 HTTPS origin、端口与基路径，验证 TLS、DNS 和实际连接目标，对私有/回环/链路本地等地址设置出站拒绝，禁用重定向和环境代理继承。受信内网 Codex Runner 走原独立安全链路。
- 账户缓存按作用域、配置版本、端点和凭据代际隔离。更换、撤销、注销、会话切换及时清理相应缓存或重新取数。启动时缺少授权工作负载的密钥配置则禁用对应 API 功能并报告配置错误。Codex 登录及认证卷由原运维方式管理，本地 CLI 子进程环境保持白名单，不继承新增主密钥或在内存中解出的服务商凭据。

## 6. HTTP 接口与前端交互

下列路径使用仓库 Domain API 的 `/v1` 前缀表示，部署经 Nginx 的 `/api` 前缀。普通 JSON 使用现有 `data/meta` envelope。错误响应含应用错误码和 `requestId`。个人、租户和平台管理接口各自执行权限检查。

| 方法与路径 | 合同 |
| --- | --- |
| `GET /v1/ai/catalog` | 返回启用的方式、服务商、端点预设、模型和参数描述，以及每个用途的可用能力。服务端目录与用户密钥查询到的模型列表求交集 |
| `GET /v1/ai/me/configuration` | 返回当前用户在当前租户可见的个人配置，以及按用途计算的 `effectiveRoute`。其中含 `mode/providerCode/modelId/profileRevision/routeVersion`、能力和可用状态 |
| `PUT /v1/ai/me/configuration` | 原子保存并激活个人绑定，可选引用已有配置或提交草稿，携带 `expectedBindingRevision`。返回更新后的脱敏配置。密钥动作使用 `KEEP/REPLACE/CLEAR`，只有 `REPLACE` 携带新值 |
| `POST /v1/ai/me/probe` | 接收拥有的配置及版本，或服务商、模型和待测试的草稿凭据。执行有速率限制的只读测试，返回配置校验、鉴权、可见模型和账户能力。草稿测试不入库，也不切换路由 |
| `GET /v1/ai/me/account?profileId=…&refresh=false`、`GET /v1/ai/me/usage` | 按当前用户权限返回账户观测或本人账本。作用域由服务端断言，分页和时间范围使用服务端限制 |
| `GET/PUT /v1/ai/tenant/configuration`、`GET/PUT /v1/ai/platform/configuration` | 管理租户的报告任务绑定或平台的公共研究绑定，使用独立角色门槛及相同版本合同 |
| `POST /v1/ai/{scope}/probe`、`GET /v1/ai/{scope}/account`（`tenant/platform`） | 使用与同作用域配置管理相同的鉴权。租户和平台分别查询自己管理的配置 |
| `GET/PUT /v1/ai/tenant/egress-policy` | 租户 OWNER/ADMIN 按用途与服务商读取或更新数据外发规则。携带独立的 `expectedPolicyRevision`，记录脱敏审计。平台限制仍优先生效 |
| `POST /v1/chat/stream`、`POST /v1/reports/generate` | 新客户端携带 `clientRequestId`、`expectedRouteVersion`，问答含 `protocolVersion: 2`。旧 `model` 字段仅接受与准入目标模型一致的值 |
| `GET /v1/ai/me/dispatches/{dispatchId}` | 经主体校验返回路由摘要及调度/业务终态。尚未收到服务端 ID 时，可用 `GET /v1/ai/me/dispatches?purpose=…&clientRequestId=…` 查询 |
| `GET /v1/operations/ai-usage` | 继续支持 `view=tasks/account/all` 及现有分页。任务加方式/服务商/模型过滤。账户可按有权查看的配置查询，缺省保留原共享 Codex 行为 |

「设置 → AI 推理」显示当前生效方式、服务商、模型和使用范围。选择 Codex CLI 时显示服务端就绪状态和允许的配置项。选择 API Key 时显示服务商、端点预设、密钥、模型及支持的模型参数。密钥初次输入、更换和移除明确区分。账户区域跟随选中并获准读取的配置，分别展示连接、余额/额度、观测时间和权限状态。

编辑状态和实际生效状态各有标识。「测试连接」只验证草稿或当前配置。「保存并使用」生效后刷新设置、下一问的有效路由及关联账户缓存。多端编辑冲突时保留表单草稿、读取服务端版本并提示用户检查后提交。密钥只放组件临时输入及单次请求体，不进入 React Query key、可持久化 mutation 缓存、local/sessionStorage 或前端日志。提交结束、关闭页面或切换主体时清空输入。

沿用现有 AuthSession 和 `privateQueryKey`。问答发送前显示当前生效路由，收到 `started` 后将返回的路由徽标固定在本条消息上。普通保存只影响下一问。服务端 409 时保留问题、刷新状态，并等待用户再次发送。个人设置显示个人用量，运维任务表使用每次实际派发的方式、服务商及模型，报告详情使用持久化的生成口径。账户卡按权限只展示对应本人、租户或平台可查看的字段。实现时同时检查业务页写死的 Codex 文案，以用途的生效路由或通用 AI 状态为准。

### 6.1 流式协议

保留 `POST /v1/chat/stream` 的 JSON data-only SSE。新前端指定 `protocolVersion: 2`。协商前的旧版响应继续提供原 `delta/done` 形状。版本 2 在发送流头前完成认证、接纳和路由校验，进入流后用以下事件。

```text
data: {"type":"started","seq":1,"dispatchId":"example","route":{"mode":"API_KEY","providerCode":"openai","modelId":"configured-model","routeVersion":"example-v8"}}

data: {"type":"delta","seq":2,"delta":"回答片段"}

data: {"type":"terminal","seq":3,"done":true,"status":"SUCCEEDED","observedModel":"observed-model","usage":{"inputTokens":120,"outputTokens":8,"totalTokens":128}}
```

终态的 `status` 为 `SUCCEEDED/FAILED/INCOMPLETE/UNCERTAIN/CANCELLED`，失败含固定 `errorCode`、可安全展示的提示与请求 ID。中断时可保留已生成片段并标注状态。通过显式终态确认完成。无终态 EOF、读取中止或 Nginx 超时按中断显示。用量和调度终态完成有界写入后发送终态。用量写入失败记录告警，已确认成功的回答仍可展示，用量标注不可用。

保留 15 秒注释心跳、Nginx 流式 location 的无缓存/无缓冲配置以及 `ClosingStreamingResponse` 的取消传播。心跳只维持应用代理链路，服务商请求的读空闲和总 deadline 照常计时。浏览器按增量 UTF-8 和 SSE 帧边界解析，覆盖拆分汉字、多 `data:` 行、CRLF 和注释。沿用 [通用 API 客户端](../../../frontend/src/api/client.ts) 的会话/鉴权规则，流端使用单独的 body reader。用户停止、抽屉卸载或账号/租户切换时调用 `AbortController`，释放 reader 和上游连接。主体切换清理旧主体可见消息和缓存。供应商鉴权失败显示配置问题，应用登录会话保持原状态。首期沿用单次提问语境，页面连续展示的历史仅保存在当前主体的抽屉内存。

### 6.2 超时、限流与错误

| 情况 | 表达及动作 |
| --- | --- |
| 配置变更、缺失、撤销或能力不符 | `AI_ROUTE_CHANGED`、`AI_NOT_CONFIGURED`、`AI_CREDENTIAL_REVOKED`、`AI_CAPABILITY_UNSUPPORTED`。接纳前错误返回常规 HTTP。预派发检查失败时保持零实际调用 |
| 上游认证、限流或余额限制 | `AI_PROVIDER_AUTH_FAILED`、`AI_RATE_LIMITED`、`AI_QUOTA_EXHAUSTED`，必要时带校验后的 `retryAfter`。流已打开时经终态返回。鉴权失败使用独立的应用状态码，避免前端把上游 401 当成会话失效 |
| 拒答、截断或不合法结构 | `AI_REFUSED`、`AI_OUTPUT_INCOMPLETE`、`AI_OUTPUT_INVALID`。保留真实返回的用量，按业务规则决定报告降级或研究失败 |
| 首包前取消、派发后超时/断开 | 能证实未派发或已退出时按取消/失败收尾。上游是否执行或计费无法确认时调用标 `UNCERTAIN`，用户界面可显示本地停止。处理取消时有界清理，研究按已锁定身份恢复 |

应用按租户、用途、配置及服务商限制并发和队列长度，CLI 保留 Runner 的容量控制。连接测试和账户查询单独限速。模型 SDK 配置首期默认关闭自动重试，应用只允许用户明确重发或业务确认未派发时回到已有执行机制。发送后遇到网络超时、已出首字或上游返回结果未知时避免自动重播，保持原服务商和调用记录。实际派发后仍需单独经过业务接受，模型调用成功与报告/研究业务成功分别记录。

## 7. 用量、费用与账户

### 7.1 统一调用账本

复用 [AI 用量设计](../../33.AI用量跟踪与运维展示设计.md) 的业务任务与推理调用两层。每次实际派发只写一条调用记录。具备真实调用 ID 的异常也落入同一行。解析、路由校验或确定性业务在派发前结束时，任务可记录终态和原因，调用数为零。并发控制允许的实际重试各记一次，按 `dispatchId + attemptNo` 防止重入重复记账。

- `UsageObservation` 记录输入、缓存命中输入、缓存写入输入、输出、推理输出和总 token，各字段独立可空，包含数据来源、完整性和原因。缓存输入是输入的子集，推理输出是输出的子集。OpenAI 读取 Responses 用量和细分字段。DeepSeek 归一化 prompt、completion、cache hit/miss。适配器先统一各服务商包含关系，聚合层再累加已确认的顶层口径。上游未给总量时，仅在输入和输出齐全且协议口径一致时计算总量。
- 一次流整合开始及最后事件中的用量，累计字段取最后可信值。流中断时保留已经确认的字段。对未知调用、未上报字段和历史数据覆盖情况使用 `null` 与原因。时间窗口内部分已知时，展示已知小计和覆盖数，完整口径的总量仍显示未知。上游明确上报的零可展示为零。
- CLI 延用同账户、同窗口、同周期的独立前后额度采样和并发归因检查。账户支持读取与支持以差值估算调用消耗是两项能力。普通 API 推理仅采集响应或末帧用量，账户余额查询独立触发。速率限制头描述请求数、token 速率和窗口，单独记录类型及观测时间。
- 币种费用使用 Decimal 和明确来源 `ESTIMATED`、`PROVIDER_BILLED` 或 `UNAVAILABLE`。估算需匹配实际模型、适用日期和价格目录修订号，并区分普通输入、缓存命中/写入、输出价格。推理输出属于输出口径。多币种分开展示。充值、余额变化、订阅百分点、credits、限流额度及结算金额各用自己的单位。缺字段、费率不完整或只有订阅信息时保留未知。
- 兼容旧账本，可确定来自 Codex 的历史记录展示 Codex。配置版本和历史账户归属未知时保持空值。同步迁移报告 [持久化](../../../backend/reports/service.py) 中的实际服务商、模型、调用 ID 和可空成本。报告先按已授权的上下文判断是否需要模型。确定性分支跳过 AI 路由校验，沿用原近期复用规则。模型分支锁定路由后才判断近期复用，要求请求输入口径与路由指纹一致。同一幂等请求重放时返回原报告。旧报告显示原始模型来源。

### 7.2 账户能力与界面

`AccountSnapshot` 返回 `providerCode`、公开的配置标识与版本、安全账号或项目标签、`observedAt`、`authStatus`，以及可选的 `balances[]`、`quotaWindows[]`、`rateLimitWindows[]`、`credits`。每种信息带 `source`、时间及 `READY/STALE/UNSUPPORTED/RESTRICTED/UNAVAILABLE` 状态。余额按币种解析为十进制字符串。鉴权状态与余额能力各自更新。

| 适配器 | 页面可展示 |
| --- | --- |
| Codex CLI | 平台管理员可查看已有账号标签、订阅类型和 CLI 可观测额度窗口/credits，普通用户仅看到 CLI 连接是否就绪 |
| OpenAI API | 配置的项目别名、Key 验证状态、可见模型与应用观测到的速率窗口。OpenAI 组织 Usage/Costs 是独立管理能力。首期使用项目 Key 与本应用账本，余额及供应商账单字段显示不可用。[OpenAI API 概览](https://developers.openai.com/api/reference/overview/) · [组织 Costs](https://developers.openai.com/api/reference/resources/admin/subresources/organization/subresources/usage/methods/costs) |
| DeepSeek API | 当前有权使用的配置状态与官方接口返回的余额，按其提供币种展示，明确观测时间。兼容协议接入者需独立声明余额能力。[DeepSeek 用户余额](https://api-docs.deepseek.com/api/get-user-balance/) |

运维任务列表和账户卡分别加载和更新。账户失败时，只可对相同身份展示带上次观测时间的过期快照。认证失效、配置切换或凭据旋转时使旧快照失效。运维台支持按用途、方式、服务商和模型查看实际调用，区分业务状态、模型状态、用量缺失、额度无法归因和无模型调用。「个人设置」展示本人账本。租户运维可看授权的任务遥测，个人配置名称、项目标识及账户信息由个人权限控制。页面时间使用北京时间，账本使用带时区的时间戳。

## 8. 实施顺序、上线与验收

1. **兼容重构。** 增加类型、路由、调用记账契约，以预置 CLI 接入问答、报告、每日研究及退出恢复。建立新旧端点的合同示例。运行中和历史研究优先按原执行标识恢复。对迁移前没有快照且仍占用模型槽的记录，仅在能核实原 CLI 部署身份时查询原执行，否则保持不确定。研究的路由快照与 `claim_daily_run/create_model_guard` 在同一认领事务提交。
2. **个人设置与 OpenAI。** 新增配置和用量兼容迁移、后端 API、凭据仓储、OpenAI 适配器及设置页。接入版本校验和问答 SSE v2，支持个人用量与账户观测。通过两种方式的切换、断开及幂等矩阵后开放个人 API 问答。这一阶段的个性化报告继续显示并使用预置 CLI，个人设置明确显示当前仅问答生效。
3. **第二服务商与非流式。** 加入 DeepSeek，验证流终点、可见模型和账户余额合同。补齐用户直发报告与租户计划报告，修复报告复用和账本字段。私有报告外发按租户策略启用。
4. **扩展研究用途。** 厂商和模型必须满足 §4.3 的证据与生命周期验收，才能加入平台公共研究目录。保持当前 CLI 的公共研究路由、槽位和历史恢复兼容。

先部署 additive 数据库迁移，再更新 API、Worker 和前端。CLI Runner 合同跟进有变更的版本。所有实际执行者就绪后开启对应 API 用途。现有 Docker Compose 的 API 启动依赖健康的 Runner。若部署需支持纯 API 模式，把该依赖移到 CLI 部署组合，并按路由能力报告就绪。常规回滚先停止接纳新 API 路由，由管理员显式迁移对应绑定，或保留原配置并显示功能暂停。等待或处置原在途执行后再回滚组件。已完成调用保留原配置版本与账本归属。

| 验收场景 | 通过条件 |
| --- | --- |
| CLI → OpenAI → DeepSeek → CLI | 每次使用版本一致的请求只命中所选适配器一次。核对 spy 参数、SSE 开始事件、报告元数据与同一调用账本 |
| 切换与并发 | 保存时另一浏览器持旧版本得到 409。正在进行的流和已认领/入队的作业仍用原快照。两次同时保存只有一个提交成功。进程重启后重复命令不触发第二次收费推理 |
| 身份与外发 | 多租户下同一用户互不串配置。拒绝跨用户、跨租户、跨用途引用配置或读取账户。租户 Worker 后台按绑定执行。公共研究不使用发起人个人 Key。模型传输只包含许可字段 |
| 失败与关闭 | 密钥无效、模型不支持、429、上游错误、首包前/中途取消、EOF 截断、撤销与服务端切换均有明确终态。至少检查其他适配器零调用、未知用量未写零、资源被释放 |
| 用量与账户 | CLI 若无可归因额度仍可返回 token。OpenAI 的项目认证成功可与余额能力缺失同时显示。DeepSeek 末帧采集和余额币种正确。轮换后清除旧账户信息。部分失败、无调用及历史数据显示正确 |
| 兼容与回归 | CLI 本地和 NAS Runner 问答及研究与现有行为一致。老问答客户端继续读取 v1，代理流式无缓冲。公共研究结果继续验证冻结输入、回执、退出恢复、成本槽和报告发布 |

主要验证分层使用协议夹具、模拟 HTTP/SSE、PostgreSQL RLS 与事务并发测试、FastAPI API/取消测试，以及 Vitest 设置、问答和运维组件测试。回归包含仓库现有 `test_codex_model_gateway.py`、`test_chat_disconnect.py`、`test_ai_usage_api.py`、研究生命周期和 Nginx 合约测试，以及前端 `settings.test.tsx`、`ai-usage.test.tsx`。最后在隔离的本地或预发布环境完成 CLI 和经授权的少量真实 API 联调，核实真实模型准入、流结束和用量字段。本文提供设计及未来验收约定，运行时能力以实施验证为准。
