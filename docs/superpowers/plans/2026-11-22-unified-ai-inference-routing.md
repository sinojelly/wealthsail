# 统一 AI 推理路由实施清单

> 实施者使用 superpowers:test-driven-development。每个任务先证明新增测试因行为缺失而失败，再实现、运行回归并按依赖拆分本地提交。

**目标**　在 WealthSail 的正常入口支持 Codex CLI 与 API Key 配置及准确切换，并归一化模型调用、流式问答、用量与账户观测。

**架构**　FastAPI API 与 Worker 复用服务端路由和服务商适配层。租户数据访问继续通过 PostgreSQL 和现有作用域。Codex Runner 保持原接口。

**技术栈**　Python、FastAPI、asyncpg、httpx、AES-GCM、React、TanStack Query、Vitest、pytest。

**设计**　[统一 AI 推理路由设计](../specs/2026-11-22-unified-ai-inference-routing-design.md)

## 全局约束

- 保存后的模式为服务端事实。已有调用使用接受时的版本，后端对过期的预期版本返回 `409 AI_ROUTE_CHANGED`。上游失败时其他适配器的调用数为零。
- 默认配置承接现有 Codex CLI。公共研究始终通过平台绑定，首期仅支持具有既有研究证据合同的 CLI 适配器。
- 官方 API 端点按服务商固定。凭据由服务端加密存储，客户端只获得状态标识和公开配置。测试使用假凭据和 HTTP 协议夹具。
- API 问答默认只使用问题、公共上下文和业务指令。私有语境经过租户外发策略和资产作用域校验。
- 独立记录业务与推理终态。保留真实提供的 token，用量和金额缺失为未知。
- 每次提交前检查改动范围与凭据。当前仓库存在用户进行中的基金及行情任务，提交使用明确的文件路径。

## 实施任务

### 1. 只读元数据与服务商协议

文件位于 `backend/inference/providers.py`、`tests/unit/test_inference_providers.py`。适配器提供 `complete`、`stream`、`probe`、`account`。调用参数为已解析的服务商标识、模型、支持的参数、凭据和业务输入。统一完成结果包含正文、实际模型与可空用量。流以正文片段和携带状态、模型及用量的终止事件归一化。

- [x] RED　模拟 OpenAI Responses 与 DeepSeek Chat Completions，断言端点、参数、流式终态及缺失用量的行为。连接测试只读，余额失败保留鉴权状态，端点禁止外部覆盖。
- [x] GREEN　实现两家官方端点适配、连接测试和账户能力。将上游身份、限流、截断及一般错误映射为稳定应用错误。
- [x] 验证　运行 `pytest tests/unit/test_inference_providers.py`，检查断流和不重试行为。

### 2. 配置、凭据与版本校验

文件位于 `backend/inference/configuration.py`、`backend/inference/api.py`、`backend/main.py`、`backend/config.py` 及新数据库迁移。配置用 `GET/PUT /v1/ai/me/configuration`，目录用 `GET /v1/ai/catalog`，探测、账户、个人用量各自有接口。默认用途先接问答。

- [x] RED　覆盖无绑定返回 CLI、租户和用户隔离、CAS 冲突、加密凭据的用途绑定、同一配置保留/轮换、未知服务商和不支持参数。
- [x] GREEN　实现都由服务器派生主体的仓储及接口。定义 `resolve_personal_route(pool, ctx, settings, expected_version=None)`，返回密钥和公开元数据分离的执行快照。
- [x] 验证　运行配置、迁移和权限测试，核对 UI 获取不到明文及 Runner 凭据。

### 3. Codex 兼容与流式执行

文件位于 `backend/inference/router.py`、`backend/chat/{api,service}.py` 及现有问答测试目录。路由以快照上的服务商选择唯一实现。SSE v2 提供 `started/delta/terminal`，旧客户端继续支持 `delta/done`。

- [x] RED　复现旧协议缺少路由终态，以及切换后重复请求误用当前路由版本校验。
- [x] GREEN　提问前进行路由校验，使用现有语境构造、SSE 心跳和取消链。API 只采集响应内用量。
- [x] 验证　运行问答断开、租户上下文、CLI 及 SSE v2 合约测试。在独立 PostgreSQL 用真实应用 HTTP 入口模拟 Codex → API → Codex，校验过期版本、限流零回退和账本。

### 4. 前端设置、问答和观测

文件位于 `frontend/src/api/ai-configuration.ts`、`frontend/src/features/settings/`、`frontend/src/features/chat/`、`frontend/src/features/operations/`。

- [x] RED　测试切换后生效版本、密码字段脱敏、保存冲突、API 流中断及历史调用实际模型。
- [x] GREEN　新增 AI 推理设置卡、测试连接、账户及本人用量，问答显示服务端确认的路线和终态。沿用会话私有 query key，账号或租户切换清理密钥及在途流。
- [x] 验证　运行相关 Vitest、typecheck、lint 及 build。

### 5. 非流式、运维与研究业务调用

文件位于 `backend/integrations/model_gateway.py`、`backend/reports/{api,service}.py`、`backend/jobs/`、`backend/ai_usage/`、`backend/operations/api.py`。

- [x] RED　覆盖报告按路由决定近期复用、Worker 以租户绑定执行、确定性报告零派发、研究 CLI 生命周期兼容、API 用量无 Codex 额度查取。
- [x] GREEN　兼容报告模型网关，在现有追踪边界记录真实服务商和模型。公共研究的 adapter 封装保留本地和 Runner 回执及恢复语义。
- [x] 验证　运行报告、模型网关、AI 用量、研究生命周期及退出恢复回归。

### 6. 集成、迁移与本地提交

- [x] 校验应用入口的配置 → 派发 → SSE → 用量链路，前端生产构建、静态检查和迁移专项通过。
- [x] 核对跨租户/作用域、旧快照持有、错误无回退、账户字段缺失和问答去重。
- [x] 完成按路径分批本地提交，记录验证边界。

## 启用与验收记录

1. 使用[仓库迁移器](../../11.数据库升级方法.md)应用迁移 113 和 114，再更新 API、Worker 和前端。迁移器保留原始 SQL 文件校验和，在自己的事务中执行实际 DDL。
2. 在 API 部署环境设置独立的 `AI_CREDENTIAL_ENCRYPTION_KEY`，内容为 32 字节随机密钥的 Base64 编码。租户后台报告启用 API Key 时，Worker 使用相同的凭据加密密钥。Codex CLI 继续使用原认证。
3. 在「设置 → AI 推理」选择方式。API Key 方式填写服务商、模型与密钥，可运行只读连接测试后保存。用新提问核对回答所标注的实际路线及个人用量。租户管理员可独立配置计划报告路线和私有报告上下文外发授权。

在独立 PostgreSQL 上应用迁移并回读，验证了成员权限、并发保存、凭据轮换及问答幂等。浏览器模拟链路覆盖桌面和手机。前端全量回归通过，后续账户主动刷新和重复提交两类状态另有专项验证。后端全量回归暴露的迁移事务和老报告入口问题已由专项覆盖。盘中参考等 23 个依赖数据库的用例改用独立 PostgreSQL 后通过。Windows 下 NAS 部署模拟的一项既有超时可独立复现。

真实供应商凭据及 NAS CLI 联调待在预发布执行。公共研究仍使用 Codex CLI。CLI 跨进程退出恢复继续按现行部署配置定位 Runner。数据库内的请求级幂等覆盖问答，报告按输入及路由匹配近期结果并沿用作业幂等机制。
