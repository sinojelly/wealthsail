# Fund Intraday Reference Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在今日重点和我的基金速览及详情显示可追溯的基金盘中 ETF/指数涨跌参考，并在开市、页面可见时自动刷新。

**Status:** 代码与专项验证完成；全量回归有超时限制，见文末执行结果。行情源默认待验收，未部署 NAS。

**Architecture:** 独立 GET 缓存 / POST 刷新 API，使用 PostgreSQL 共享快照、短租约与请求限额。按官方关系解析目标 ETF 或跟踪指数，按代码批量查询新浪场内行情并保存源时间；前端独立 resource 合并订阅，不进入 NAV、账本或研究触发链路。

**Tech Stack:** Python 3.12、FastAPI/httpx/asyncpg、PostgreSQL、React/TypeScript、pytest、Vitest、Playwright。

**Spec:** [基金盘中涨跌参考行情调研与接入设计](../../36.基金盘中涨跌参考行情调研与接入设计.md)。用户已确认并要求列计划后直接 TDD 实现。

## Global Constraints

- 第一阶段实现 ETF/指数价格参考；IOPV 不作为此次交付的必需功能，不购买付费权限。
- GET 不访问外部源；普通认证用户可调用受限 POST，网络 I/O 不在 DB 事务中。
- 不覆盖 NAV、日涨跌、近 3/5 个净值日涨跌，不更新账本或研究判断；历史冻结模式零新行情请求。
- 上海时区；明确交易日确认；30 秒刷新门槛（收盘确认段 60 秒）、90 秒源新鲜度、4 秒合计采集预算、8 秒租约、3 次失败后 120 秒冷却。
- 缺失/无映射/陈旧/休市诚实展示，数值上涨红、下跌绿、持平黑。始终可见参考对象、行情来源和源时间。
- 保留用户已有两个 external-access 未跟踪文档；各功能完成验证与复核后仅本地提交。

## Review Focus

- 源行情日期不能被抓取时刻替换，上午样本不能升级成收盘确认。
- 相同 ETF 的 A/C 类、重叠 batch、多 API 进程合并采集，旧租约结果不能覆写新数据。
- 老交易日历的推测行不算可信确认，法定节假日/调休周末不能误抓。
- 午休/开盘恢复、focus/visibility、请求失败、无 nextSessionAt 时不会卡死或形成请求循环。
- 页面历史模式、无关基金市场、旧研究事件和账本保持隔离。

## Shared Interfaces

`GET /api/v1/funds/intraday-references?codes=024194,...` 和 `POST /api/v1/funds/intraday-references/refresh`（JSON `{fundCodes:[...]}`），每批 1–32 个六位代码，重复代码归一化。

API `data` 合同：

```typescript
type IntradayReferenceBatch = {
  serverNow: string;
  marketSession: string;
  marketTradeDate: string | null;
  nextSessionAt: string | null;
  items: Array<{
    fundCode: string;
    fundMarket: "FUND_CN";
    mapping: {
      relationKind: string;
      market: string;
      symbol: string;
      name: string;
      sourceUri: string;
      mappingVersion: string;
    } | null;
    reference: {
      relationKind: string;
      market: string;
      symbol: string;
      name: string;
      metricKind: "ETF_MARKET_PRICE_RETURN" | "INDEX_PRICE_RETURN";
      changePct: string | null;
      price: string;
      previousReferencePrice: string;
      baselineKind: "EXCHANGE_PREVIOUS_CLOSE";
      quoteAsOf: string;
      timestampKind: string;
      fetchedAt: string;
      provider: string;
      providerName: string;
      sourceUri: string;
      quality: string;
      closeConfirmed: boolean;
      usableForTrading: false;
    } | null;
    refreshAllowed: boolean;
    refreshStatus: "IDLE" | "IN_PROGRESS" | "COOLDOWN" | "UNAVAILABLE";
    nextRefreshAt: string | null;
    reasonCodes: string[];
  }>;
};
```

后端 reference target 字典：`market,symbol,name,providerSymbol,relationKind,sourceUri,mappingVersion`（camelCase）。提供方返回报价也用 camelCase；DB 层负责行与 target/quote 字典转换。

## Task 1: 行情适配与时间状态（独立纯逻辑）

**Files:** 新增 `backend/integrations/intraday_reference_quotes.py`、`backend/funds/intraday_reference_policy.py`；测试 `tests/unit/test_intraday_reference_provider.py`、`test_intraday_reference_policy.py`。

**Interfaces:** `parse_sina_quotes(payload, targets, received_at) -> list[dict]`；`async fetch_reference_quotes(targets, *, timeout=3.5, client=None) -> list[dict]`。`session_state(now, trading_day, *, next_trading_date=None) -> dict` 返回 `marketSession,refreshAllowed,nextSessionAt,marketTradeDate`；`quote_quality(quote, now, session) -> str`。

- [x] 先写最小失败测试：真实结构的响应解析成 -1.28%、原日期/时刻与来源；零分母/空值/错误代码/超前时间拒绝，未知时间不能伪实时。
- [x] 运行两份测试观察缺失行为失败；实现带明确市场前缀的批量 httpx 查询，限时、有限数值和真实源时间校验，绝不全量抓取。
- [x] 补充开盘、午休、收盘竞价、15:00–15:05确认、非交易日与日历未知、90秒陈旧、昨日缓存及无新成交行为；实现纯时间策略。
- [x] 新增开发探针（若必要）：只读有限真实 ETF/指数，不存正式 DB，周日响应仅验证字段。
- [x] 运行 pytest/Ruff，记录红绿证据和实测限制；由主代理复核提交。

## Task 2: 共享存储、日历确认与映射

**Files:** 新增 `migrations/111_fund_intraday_references.sql`、`backend/funds/intraday_reference_repository.py`；修改 `backend/market/repository.py` 的真实日历写入（如需）；测试 `tests/unit/test_intraday_reference_database.py` 及日历写入测试。

**Interfaces:** 模块函数 `read_targets(conn,codes,now) -> dict[fundCode,list[target]]`、`read_calendar(conn,now) -> tuple[bool|None,date|None]`、`read_quotes(conn,targets) -> dict[(market,symbol),quote]`、`read_states(conn,targets) -> dict[(market,symbol),dict]`、`claim_refresh(conn,targets,now) -> list[dict(target+leaseToken)]`、`complete_refresh(conn,target,quote_or_none,now,error_code=None) -> bool`、`consume_refresh_budget(conn,user_id,now) -> bool`。

跨进程供应方并发：`claim_provider_slot(conn,now) -> {slot,leaseToken}|None`、`release_provider_slot(conn,slot) -> bool`；两行固定槽位，8 秒 token 租约，认领/释放均为短事务。`read_calendar` 第二项为未来最近已确认开市日。

- [x] 写失败 DB 行为测试：A/C 同一目标、已过期/未核验映射不选、普通 API 角色只可写新缓存、租约竞争/到期回收/迟到写拒绝、连续失败冷却、成功样本时间不被失败刷新。
- [x] 迁移建立官方关系表、按 provider 的 quote 表、不含 provider 的刷新状态表、每用户受限请求计数及来源明确的 calendar confirmations；撤销 PUBLIC/authenticated 权限，API 仅获必要新表权限。
- [x] 播种已核验的 024194/024195→SZSE:159206，source 采用设计文档披露证据；已有精确 TRACKS/ETF_LINK→index 关系可作明确指数参考，BENCHMARK 不升级。ETF_LINK 本身不能冒充目标ETF。
- [x] 以已发布的交易所2026休市安排建立可追溯的2026年日历确认，并与基础日历一致；后续真实源日历写入同步留下确认。不得为未知年份猜工作日。`read_calendar` 同时核对原值和确认记录。
- [x] 原子认领：标的级别30秒门槛（收盘确认段60秒）和8秒token租约；成功/失败写回必须token仍有效；3次源失败120秒冷却，单用户12次/分钟/短突发4次限制。
- [x] 在可用的自有测试 PostgreSQL 运行真实事务/权限/并发测试；若不可用则报告并至少完成 SQL 解析、仓库调用合同与行为测试，不声称 DB 实测。
- [x] 运行相关测试/Ruff/SQL语法校验，主代理复核提交。

## Task 3: 服务与认证 API

**Files:** 新增 `backend/funds/intraday_reference.py`；修改 `backend/funds/api.py`；新增 `tests/unit/test_intraday_reference_api.py`、`test_intraday_reference_service.py`。

**Interfaces:** `async read_references(pool,ctx,codes,now) -> batch`；`async refresh_references(pool,ctx,codes,now, *, loader=None, now_provider=None) -> batch`。使用上述 repository/provider/policy，所有 DB 操作均为短 `tenant_transaction`，Provider 在其外执行。

- [x] 先写 GET 零 Provider、VIEWER可刷新、非法批量拒绝、无映射不抓、休市/日历未知不抓、已有缓存更新来源时间等失败用例并观察红。
- [x] 实现共享合同、参考选择/显式指数降级、按target去重、有界4秒批量网络、两个跨进程共享并发槽以及按单项返回失败状态。
- [x] 增加租约被其他进程持有返回进行中、无quote与陈旧旧quote保留、故障不改变 NAV/ledger/研究等测试。
- [x] API注册在动态基金路由之前；遵循统一错误envelope与普通认证；非法请求400、限频429。
- [x] 回归 existing fund latest quotes、study intraday、calendar、personal-funds 等相关用例并提交。

## Task 4: 前端订阅与两个页面展示

**Files:** 新增 `frontend/src/api/intraday-references.ts` 及测试；新增 `frontend/src/features/fund-screener/intraday-reference-resource.ts` 及测试；新增 `components/FundIntradayReference.tsx` 和相应 CSS/测试；修改 `OperationQuickTable.tsx/.css`、`TodayFocus.tsx`、`OpportunityFundReference.tsx`、`MyFundsWorkspace.tsx` 及必要集成测试。

**Interfaces:** 导出 shared contract 对应 TS 类型及 `getIntradayReferences(codes,signal?)`、`refreshIntradayReferences(codes,signal?)`；hook `useIntradayReference(code?:string)` 返回 `{item?,marketSession?,loading,failed,refresh}`。

- [x] 先写失败测试：真实组件显示对象代码、providerName/可点击来源、源时间、涨跌符号红绿黑；空值非0，陈旧/休市/无映射可理解。
- [x] resource先GET；服务端允许且到期才自动POST；每批32、跨组件同code去重、按nextRefreshAt/nextSessionAt唤醒，开市默认30秒。隐藏页面停止轮询，focus/恢复合并，卸载清理；进行中只GET最多10秒；错误有冷却，不无限补POST。
- [x] 午休/开盘有轻量唤醒；日历未知且无nextSessionAt时最多每60秒只GET检查，不擅自POST。收到429/网络失败保留最近值和真实时间。
- [x] 速览新增“盘中参考”列；其历史模式由TodayFocus传入禁用，默认供我的基金使用；仅挂载当前可见行。标题“已披露净值 / 该日涨跌”。详情展示完整来源/目标/时间，历史冻结详情不挂载hook。MyFunds仅当前FUND_CN详情挂载，历史复盘子区不挂载。
- [x] resource使用独立事件/数据，不复用fund-quotes-updated，不影响旧NAV/计划判断；匿名/测试请求失败不破坏页面。
- [x] 针对性红绿通过后运行类型检查、Lint、前端全量 `pnpm test --maxWorkers=2` 和 build；主代理复核提交。

## Task 5: 验证、复核与交付

- [x] 复核设计覆盖与各任务提交；修复实际发现的问题，按依赖拆分本地commit。
- [x] 运行后端相关纯逻辑/API/DB与迁移测试；明确记录DB/真实源未覆盖的环境限制。
- [x] 用现有Playwright检查真实组件桌面与手机、源链接、展开交互及休市/失败状态；截图和临时脚本放仓库外，保留明确样例数据标签。
- [x] 更新设计文档实施状态与接入/迁移说明，计划勾选完成事项；不把周日样本称为开盘实测，不声称已部署NAS。
- [x] `git diff --check`、检查提交范围与无认证资料后本地commit；报告功能、测试、提交及实际源/开盘验收限制。

## 执行结果与验收边界

- 已按 TDD 完成五项任务；独立复核发现的六项问题均已修复。HTTP202、收盘60秒门槛、当前指数降级、源验收开关、全局并发槽位与排队失败计数均先有失败断言，再转绿。
- 后端相关回归 **261 passed, 1 skipped**，覆盖14项真实PostgreSQL行为；可选SQL解析器未安装的检查跳过，111已由真实PostgreSQL标准迁移器执行并通过readback。测试集群已关闭，未修改用户应用库。
- 前端最终专项7文件 **95 passed**（`--maxWorkers=1 --testTimeout=15000`，只调整本次执行参数）；类型检查、Lint、生产构建通过。Chromium桌面/窄屏验收通过。浏览器使用模拟HTTP与可见性事件，确认来源链接、红绿黑、当前详情、历史零请求、隐藏暂停及恢复合并。
- 后端全量初跑6414通过、434跳过、3失败：本次两项迁移规则断言已修正并通过；既有NAS部署脚本在本机Git Bash子进程20秒超时，隔离重跑仍超时。前端全量初跑1270通过、只读边界mock失败已修；后续全量发生多项时序超时（曾记录单例超过23分钟），隔离复跑其中两个文件23项通过。全量套件未宣称全绿，未放宽仓库测试超时配置或改无关业务。
- 交付包括迁移111及独立行情试点开关。默认 `FUND_INTRADAY_REFERENCE_SOURCE=disabled`，NAS交易时段显式 `sina_pilot` 供验收；当前新浪源保留UNKNOWN_TIME和未确认收盘，周日字段探测不等于盘中时效验收。未部署NAS，未推送远端。
