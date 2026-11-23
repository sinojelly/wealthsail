// 与后端 /api/v1 统一信封契约对齐的 DTO 类型。
// 金额一律为十进制字符串（DecimalString），严禁在前端账本路径转为 number。

export type DecimalString = string;
export type QualityCode = "FRESH" | "ESTIMATED" | "STALE" | "MISSING";
export type ValuationStatus = "READY" | "SYNCING" | "PARTIAL" | "UNAVAILABLE";
export type ReportSession =
  "PRE_MARKET" | "INTRADAY" | "FUND_1430" | "POST_MARKET";
export type ReportSubscriptions = Record<ReportSession, boolean>;
export type ReportSubscriptionUpdate = Partial<ReportSubscriptions>;
export type TenantRole = "OWNER" | "ADMIN" | "EDITOR" | "VIEWER";
export type InvitableTenantRole = Exclude<TenantRole, "OWNER">;
export type PlatformRole = "PLATFORM_ADMIN" | "SUPPORT";
export type AssetScopeKind = "MINE" | "TENANT" | "MEMBER";
export interface PortfolioAssetScope {
  kind: AssetScopeKind;
  memberId?: string;
}

// ---------------------------------------------------------------------------
// 统一信封
// ---------------------------------------------------------------------------
export interface ApiMeta {
  requestId: string;
  asOf: string;
  qualityStatus: QualityCode;
  schemaVersion: number;
  scope?: AssetScopeKind;
  memberId?: string | null;
  tenantId?: string;
}

export interface ApiEnvelope<T> {
  data: T;
  meta: ApiMeta;
}

export interface ApiFieldError {
  field: string;
  message: string;
}

export interface ApiErrorBody {
  error: {
    code: string;
    message: string;
    retryable: boolean;
    fieldErrors: ApiFieldError[];
  };
  requestId: string;
}

// ---------------------------------------------------------------------------
// portfolio
// ---------------------------------------------------------------------------
export interface AllocationItem {
  category: string;
  amount: DecimalString;
  value: DecimalString | null; // 百分比；总资产不完整时不可计算
}

export interface RiskPreviewDto {
  draftId: string;
  expectedVersion: number;
  previousMaxPosition: DecimalString | null;
  nextMaxPosition: DecimalString;
  impactedHoldings: number;
  newAlerts: number;
  policyHash: string;
  status: "PREVIEW";
}

export interface RiskConfirmDto {
  id: string;
  version: number;
  status: "CONFIRMED";
  policyHash: string;
}

export interface PortfolioSummary {
  totalAsset: DecimalString | null;
  knownValue: DecimalString;
  valuationCoveragePct: DecimalString;
  unpricedPositionCount: number;
  valuationStatus: ValuationStatus;
  valuationPendingCount: number;
  currency: string;
  cashBalance: DecimalString;
  positionsMarketValue: DecimalString | null;
  dailyPnl: DecimalString | null;
  dailyPnlRate: DecimalString | null;
  holdingPnl: DecimalString | null;
  holdingPnlRate: DecimalString | null;
  // Cash-flow-aware result since the account baseline, plus the optional
  // historical cumulative PnL explicitly supplied by the account owner.
  cumulativePnl: DecimalString | null;
  // Reserved until a cash-flow-weighted/TWR denominator is implemented.
  cumulativePnlRate: DecimalString | null;
  performanceBaselineAsOf: string | null;
  performanceBaselineMixed: boolean;
  allocation: AllocationItem[];
  qualityStatus: QualityCode;
  // A new tenant has no observed portfolio date until its first confirmed import.
  asOf: string | null;
  positionCount: number;
}

export interface PerformanceBaselineDto {
  accountId: string;
  accountName: string;
  baselineAsOf: string;
  baselineTotalAsset: DecimalString;
  initialCumulativePnl: DecimalString;
  source: "AUTO_NAV" | "AUTO_MIGRATION" | "USER";
  version: number;
  createdAt: string | null;
}

export interface PositionDto {
  instrumentId: string;
  symbol: string;
  name: string;
  type: string; // A股 / 场内ETF / 场外基金 / 现金 …
  quantity: string;
  avgCost: DecimalString;
  price: DecimalString | null;
  marketValue: DecimalString | null;
  weight: DecimalString | null;
  pnl: DecimalString | null;
  pnlRate: DecimalString | null;
  quality: QualityCode;
  valuationStatus: Exclude<ValuationStatus, "PARTIAL">;
  accountId: string;
  account: {
    id: string;
    name: string | null;
    ownershipScope: "UNASSIGNED" | "PERSONAL" | "SHARED";
    owners: Array<{ userId: string; name: string | null }>;
  };
  holdingPeriod: HoldingPeriodDto | null;
  rangeMetrics: FundRangeMetricsDto | null;
  intradayEstimate: FundIntradayEstimateDto | null;
}

export interface FundIntradayEstimateDto {
  value: DecimalString | null;
  changePct: DecimalString | null;
  lower: DecimalString | null;
  upper: DecimalString | null;
  coveragePct: DecimalString | null;
  disclosedOn: string | null;
  confirmedNav: DecimalString | null;
  confirmedNavAsOf: string | null;
  asOf: string;
  quality: QualityCode;
  methodVersion: string | null;
  explanation: string | null;
}

export interface HoldingPeriodDto {
  startedOn: string | null;
  days: number | null;
  method:
    | "TRANSACTION_RECONCILED"
    | "PORTFOLIO_ACTIVITY_ESTIMATE"
    | "PARTIAL_HISTORY"
    | "MISMATCH"
    | "INSUFFICIENT_DATA"
    | "USER_CONFIRMED";
  confidence: "HIGH" | "MEDIUM" | "LOW" | "NONE";
  canConfirm: boolean;
}

export interface FundRangeMetricsDto {
  high: DecimalString | null;
  highDate: string | null;
  low: DecimalString | null;
  lowDate: string | null;
  fromHighPct: DecimalString | null;
  fromLowPct: DecimalString | null;
  rangePositionPct: DecimalString | null;
  status: "READY" | "PENDING" | "PARTIAL" | "CONFLICT";
  qualityReasons: string[];
  asOf: string | null;
}

export interface HoldingStartConfirmationResult {
  accountId: string;
  instrumentId: string;
  startedOn: string;
  metricsStatus: "PENDING" | "UNCHANGED";
  recalculationRequired: boolean;
  jobKey: string | null;
}

export interface HoldingStartEstimateConfirmation {
  accountId: string;
  instrumentId: string;
  startedOn: string;
}

export interface HoldingStartEstimateBatchResult {
  confirmedCount: number;
  createdCount: number;
  recalculationCount: 0;
  status: "CONFIRMED";
}

export type TiantianComparisonStatus =
  "NEW" | "UNCHANGED" | "CHANGED" | "CLOSED" | "CONFLICT";

export type TiantianDuplicatePolicy = "AUTO" | "RESTORE" | "REPARSE";
export type TiantianPreviewDisposition =
  | "CREATED"
  | "RESTORED_DRAFT"
  | "ALREADY_CONFIRMED"
  | "REPARSED"
  | "USER_DECISION_REQUIRED";
export type TiantianFreshness = "FRESH" | "STALE";
export type TiantianFreshnessReason =
  | "ACCOUNT_FACTS_CHANGED"
  | "PREVIEW_ENGINE_CHANGED"
  | "NEWER_SOURCE_SNAPSHOT_CONFIRMED";
export type TiantianImportAction = "VIEW" | "CONFIRM" | "CANCEL" | "REPARSE";

export interface TiantianImportPosition {
  itemId: string;
  instrumentId: string | null;
  symbol: string;
  name: string;
  quantity: DecimalString;
  unitCost: DecimalString;
  marketValue: DecimalString | null;
  sourceNav?: DecimalString | null;
  sourceNavDate?: string | null;
  comparisonStatus: TiantianComparisonStatus;
  candidateHoldingStartedOn: string | null;
  holdingStartStatus: string;
  holdingStartMethod:
    | "TRANSACTION_RECONCILED"
    | "PORTFOLIO_ACTIVITY_ESTIMATE"
    | "PARTIAL_HISTORY"
    | "MISMATCH"
    | "INSUFFICIENT_DATA";
  holdingStartConfidence: "HIGH" | "MEDIUM" | "LOW" | "NONE";
  holdingStartReasons: string[];
  validationStatus?: "VALID" | "INVALID";
  validationErrors?: string[];
}

export interface TiantianImportDetail {
  batchId: string;
  status: "DRAFT" | "CONFIRMED" | "CANCELLED";
  version: number;
  previewDisposition?: TiantianPreviewDisposition;
  sourceType?: "TIANTIAN_FUND_ZIP";
  sourceAsOf?: string;
  package: {
    schemaVersion: string;
    collectorVersion?: string;
    parserVersion?: string;
    positionsAsOf?: string;
    sourceWindowStart?: string | null;
    sourceWindowEnd?: string | null;
  };
  sourceBinding: {
    bindingId: string;
    status: "PENDING" | "ACTIVE" | "DISABLED";
    accountId?: string;
    displayName: string;
  };
  account?: { accountId: string; name: string };
  summary: {
    total: number;
    new: number;
    unchanged: number;
    changed: number;
    closed: number;
    conflict: number;
  };
  positions: TiantianImportPosition[];
  historySummary: {
    importable: number;
    duplicated: number;
    reviewRequired?: number;
  };
  excludedSummary: {
    cashManagement: number;
    nonPosting: number;
  };
  warnings: string[];
  blockingErrors: string[];
  validationStatus?: "VALID" | "INVALID";
  freshness: TiantianFreshness;
  freshnessReasons: TiantianFreshnessReason[];
  availableActions: TiantianImportAction[];
  terminalReason: "USER_CANCELLED" | "SUPERSEDED_BY_REPARSE" | "EXPIRED" | null;
  supersedesBatchId: string | null;
  canConfirm: boolean;
  metricsStatus?:
    "READY" | "PENDING" | "PARTIAL" | "CONFLICT" | "FAILED" | null;
  createdAt?: string;
  updatedAt?: string;
}

export interface TiantianImportListItem {
  batchId: string;
  status: TiantianImportDetail["status"];
  version: number;
  sourceAsOf: string;
  summary: TiantianImportDetail["summary"];
  validationStatus: "VALID" | "INVALID";
  freshness: TiantianFreshness;
  freshnessReasons: TiantianFreshnessReason[];
  availableActions: TiantianImportAction[];
  terminalReason: TiantianImportDetail["terminalReason"];
  supersedesBatchId: string | null;
  account: { accountId: string; name: string };
  createdAt: string;
  updatedAt: string;
}

export interface TiantianImportList {
  items: TiantianImportListItem[];
  nextCursor: string | null;
}

export interface TiantianConfirmPayload {
  decisions: Array<{ itemId: string; startedOn: string }>;
  confirmEmpty: boolean;
}

export interface TiantianImportConfirmation {
  batchId: string;
  status: "CONFIRMED";
  version: number;
  metricsStatus: "PENDING";
  positionCount: number;
  historyImported: number;
  historyDuplicated: number;
}

export type InstrumentType = "STOCK" | "ETF" | "FUND";

export interface WatchlistItem {
  symbol: string;
  assetName: string;
  assetType: InstrumentType;
  addedAt: string;
}

export interface InstrumentSearchResult {
  symbol: string;
  name: string;
  market: string;
  type: InstrumentType;
  source?: "local" | "live";
}

export interface PositionMutationPayload {
  symbol: string;
  name?: string;
  assetType: InstrumentType;
  quantity: string;
  avgCost: string;
  buyDate?: string;
}

export interface PositionImportDraft {
  batchId: string;
  status: "DRAFT";
  version: number;
  item: {
    itemId: string;
    symbol: string;
    name: string;
    assetType: InstrumentType;
    quantity: DecimalString;
    unitCost: DecimalString;
    tradeDate: string;
    accountId: string;
    validationStatus: "VALID";
  };
}

export interface PositionImportConfirmation {
  batchId: string;
  status: "CONFIRMED";
  version: number;
  eventId: string;
}

export interface CsvPositionImportResult {
  batchId: string;
  status: "CONFIRMED";
  version: number;
  importedCount: number;
  eventIds: string[];
  replayed: boolean;
}

export interface NavPoint {
  date: string;
  totalNav: DecimalString | null;
  dailyPnl: DecimalString | null;
  cashBalance: DecimalString;
}

export interface NavTrend {
  points: NavPoint[];
  benchmark: null;
  currency: string;
  timezone: string;
}

// ---------------------------------------------------------------------------
// reports
// ---------------------------------------------------------------------------
export type ReportVariant =
  | "STANDARD"
  | "PRE_MARKET_MACRO"
  | "PRE_MARKET_PERSONALIZED"
  | (string & {});

export interface ReportSummary {
  id: string;
  session: ReportSession;
  variant?: ReportVariant;
  audienceUserId?: string | null;
  title: string;
  subtitle: string;
  tradeDate: string;
  version: number;
  generatedAt: string;
  status: string;
  qualityStatus: QualityCode;
}

export interface ReportItem {
  id: string;
  itemType:
    "FACT" | "RISK" | "ACTION_PLAN" | "TODO" | "FUND_ESTIMATE" | "ALERT";
  severity: "INFO" | "WARNING" | "CRITICAL";
  title: string;
  body: string;
  actionPlan: unknown;
  quality: QualityCode;
  evidence: ReportEvidence[];
}

export interface ReportEvidence {
  id: string;
  claimType: "FACT" | "INFERENCE" | "OPINION";
  sourceSnapshotId: string | null;
  sourceName: string | null;
  originUri: string | null;
  asOf: string;
  excerpt: string | null;
  quality: QualityCode;
  contentHash: string | null;
}

export interface ReportVersionRef {
  id: string;
  version: number;
  status: string;
  asOf: string;
  supersedesReportId: string | null;
}

export interface ModelRunInfo {
  provider: string;
  model: string;
  status: string;
  tokenUsage: { prompt_tokens?: number; completion_tokens?: number };
  costCny: DecimalString | null;
  startedAt: string;
  finishedAt: string;
  errorClass: string | null;
}

export interface ReportDetail {
  id: string;
  session: ReportSession;
  variant?: ReportVariant;
  audienceUserId?: string | null;
  title: string;
  subtitle: string;
  tradeDate: string;
  version: number;
  status: string;
  asOf: string;
  qualityStatus: QualityCode;
  summary: string;
  policyCheckStatus: string;
  validUntil: string;
  supersedesReportId: string | null;
  modelRun: ModelRunInfo | null;
  items: ReportItem[];
  versionHistory: ReportVersionRef[];
}

// ---------------------------------------------------------------------------
// risk
// ---------------------------------------------------------------------------
export interface RiskPolicy {
  id: string;
  version: number;
  status: "DRAFT" | "CONFIRMED" | "RETIRED";
  effectiveFrom: string;
  effectiveTo: string | null;
  confirmedAt: string | null;
  confirmedBy: string | null;
  confirmationProvenance: string | null;
  policyHash: string;
  accountId: string | null;
}

export interface RiskBudget {
  maxDrawdownLimit: DecimalString | null;
  singlePositionLimit: DecimalString | null;
  equityTargetPct: DecimalString | null;
  bondTargetPct: DecimalString | null;
  goldTargetPct: DecimalString | null;
  cashTargetPct: DecimalString | null;
  rebalanceTolerancePct: DecimalString | null;
  minCashRatio: DecimalString | null;
  investmentHorizonMonths: number | null;
  cashNeedAmount: DecimalString | null;
  allowedAssetTypes: string[] | null;
  alertBudgetPerDay: number | null;
}

export interface PoliciesResponse {
  current: RiskPolicy | null;
  history: RiskPolicy[];
  budget: RiskBudget;
}

export interface RiskRule {
  id: string;
  ruleType: string;
  name: string;
  params: Record<string, unknown>;
  silenceWindowMinutes: number;
  status: string;
  instrumentName: string | null;
  lastTriggeredAt: string | null;
}

export interface RiskCheck {
  check: string;
  name: string;
  limit: DecimalString;
  current: DecimalString;
  status: "OK" | "WARNING" | "VIOLATION";
  message: string;
}

export interface RulesResponse {
  rules: RiskRule[];
  checks: RiskCheck[];
}

// ---------------------------------------------------------------------------
// identity
// ---------------------------------------------------------------------------
export interface LoginUser {
  id: string;
  email: string;
  nickname: string;
  tenantId: string;
  tenantName: string;
  role: TenantRole;
  platformRoles: PlatformRole[];
}

export interface LoginResponse {
  accessToken: string;
  tokenType: string;
  expiresIn: number;
  user: LoginUser;
}

export interface BindingCredential {
  token: string;
  expiresInSeconds: number;
  channelType: string;
}

export interface InvitationCredential {
  invitationId: string;
  token: string;
  email: string;
  role: InvitableTenantRole;
  expiresAt: string;
}

export interface PersonalTenantInvitationCredential {
  invitationId: string;
  token: string;
  email: string;
  tenantName: string;
  purpose: "CREATE_PERSONAL_TENANT";
  role: "OWNER";
  expiresAt: string;
}

export interface MeProfile {
  id: string;
  email: string | null;
  nickname: string;
  avatarUrl: string | null;
  createdAt: string;
}

export interface MeTenant {
  tenantId: string;
  name: string;
  role: TenantRole;
  status: string;
}

export interface TenantUpdateResult {
  tenantId: string;
  name: string;
}

export interface MeBinding {
  id: string;
  channelType: string;
  externalUsername: string | null;
  status: string;
  boundAt: string | null;
  lastUsedAt: string | null;
}

export interface MeMember {
  userId: string;
  nickname: string;
  email: string | null;
  role: TenantRole;
  status: string;
}

export interface MeResponse {
  profile: MeProfile;
  activeTenantId: string;
  activeRole: TenantRole;
  defaultTenantId: string | null;
  defaultAssetScope: "MINE" | "TENANT";
  platformRoles: PlatformRole[];
  reportSubscriptions: ReportSubscriptions;
  tenants: MeTenant[];
  members: MeMember[];
  bindings: MeBinding[];
}

// ---------------------------------------------------------------------------
// operations
// ---------------------------------------------------------------------------
export interface OpsJob {
  id: string;
  jobName: string;
  cronExpr: string;
  reportSession: ReportSession | null;
  isEnabled: boolean;
}

export interface OpsJobRun {
  id: string;
  jobId: string | null;
  jobKey: string;
  startedAt: string;
  finishedAt: string | null;
  status: "PENDING" | "RUNNING" | "COMPLETED" | "FAILED" | "ABSTAINED";
  errorClass: string | null;
  durationSeconds: number | null;
}

export interface OpsJobsResponse {
  jobs: OpsJob[];
  runs: OpsJobRun[];
  researchRuns?: OpsResearchRun[];
}

export interface OpsResearchRun {
  runId: string;
  status: "READY" | "FAILED" | "RUNNING" | "UNCERTAIN";
  startedAt: string;
  finishedAt: string | null;
  errorClass: string | null;
  canPreview: boolean;
  previewMissingReasons?: string[];
}

export interface FreshnessInfo {
  latestAsOf: string | null;
  freshCount: number;
  total: number;
}

export interface FreshnessResponse {
  nav: FreshnessInfo;
  positions: FreshnessInfo;
}

export interface FundEstimateOperationsStatus {
  session: "FUND_1430";
  canRun: boolean;
  unavailableReason: "NON_TRADING_DAY" | null;
  calendar: {
    status: "READY" | "DEGRADED" | "MISSING";
    today: string;
    isTradingDay: boolean;
    latestTradingDate: string | null;
  };
  run: {
    id: string;
    status: "PENDING" | "RUNNING" | "COMPLETED" | "FAILED" | "ABSTAINED";
    startedAt: string;
    finishedAt: string | null;
    errorClass: string | null;
  } | null;
  coverage: {
    heldFundCount: number;
    estimatedCount: number;
    unavailableCount: number;
    latestAsOf: string | null;
  };
}

export interface FundEstimateRunRequest {
  created: boolean;
  reason: null;
  run: NonNullable<FundEstimateOperationsStatus["run"]>;
}

export type OutboxStatus =
  "PENDING" | "SENDING" | "SENT" | "UNKNOWN" | "DEAD" | "CANCELLED";

export interface OutboxMessage {
  id: string;
  topic: string;
  aggregateType: string;
  aggregateId: string;
  availableAt: string;
  status: OutboxStatus;
  attemptCount: number;
  sentAt: string | null;
  createdAt: string;
}

export interface OutboxResponse {
  counts: {
    pending: number;
    sending: number;
    sent: number;
    unknown: number;
    dead: number;
    cancelled: number;
  };
  recent: OutboxMessage[];
}

export interface AuditRow {
  id: string;
  actorType: string;
  actorId: string;
  action: string;
  resourceType: string;
  resourceId: string;
  correlationId: string | null;
  createdAt: string;
}
