import type { ReactNode } from "react";
import { sourceHref, timeLabel } from "../macro-display";
import { useIntradayReference } from "../intraday-reference-resource";
import "./FundIntradayReference.css";

const sessions = new Map([
  ["PRE_OPEN", "开盘前"],
  ["CONTINUOUS", "交易中"],
  ["LUNCH_BREAK", "午间休市"],
  ["CLOSING_AUCTION", "收盘集合竞价"],
  ["CLOSE_CONFIRMATION", "收盘确认中"],
  ["CLOSED", "休市"],
  ["NON_TRADING_DAY", "非交易日"],
  ["CALENDAR_UNKNOWN", "交易日历待确认"],
]);

const qualities = new Map([
  ["STALE", "行情陈旧"],
  ["UNKNOWN_TIME", "来源时间待核对"],
  ["DELAYED", "延迟行情"],
  ["LAST_TRADE", "最近成交行情"],
  ["BREAK", "午休前行情"],
  ["CLOSED_REFERENCE", "最近交易参考"],
  ["CLOSE_UNCONFIRMED", "收盘行情待确认"],
  ["CLOSE_CONFIRMED", "收盘行情已确认"],
  ["UNAVAILABLE", "暂无可用行情"],
]);

function SourceLink({ uri, children }: { uri: string; children: ReactNode }) {
  const href = sourceHref(uri);
  return href ? (
    <a
      href={href}
      target="_blank"
      rel="noreferrer"
      onClick={(event) => event.stopPropagation()}
    >
      {children}
    </a>
  ) : (
    children
  );
}

function Change({ value }: { value?: string | null }) {
  const pct = value?.trim() ? Number(value) : NaN;
  const tone = !Number.isFinite(pct)
    ? "missing"
    : pct > 0
      ? "up"
      : pct < 0
        ? "down"
        : "flat";
  return (
    <strong
      className={`op-intraday-change op-intraday-change-${tone}`}
      aria-label="盘中参考涨跌幅"
    >
      {tone === "missing" ? "—" : `${pct > 0 ? "+" : ""}${pct.toFixed(2)}%`}
    </strong>
  );
}

export default function FundIntradayReference({
  code,
  compact = false,
}: {
  code: string;
  compact?: boolean;
}) {
  const { item, marketSession, loading, failed, mappingFailed, refresh } =
    useIntradayReference(code);
  const reference = item?.reference;
  const target = reference ?? item?.mapping;
  const lookup = item?.mappingLookup;
  const mappingPending =
    lookup?.status === "PENDING" || lookup?.status === "FETCHING";
  const mappingNote =
    !target && lookup
      ? failed || mappingFailed || lookup.status === "RETRY"
        ? "参考对象获取失败，稍后重试"
        : mappingPending
          ? "正在获取参考对象"
          : lookup.status === "NO_REFERENCE"
            ? lookup.reasonCode === "ACTIVE_FUND"
              ? "主动管理基金暂无可核验单一参考对象"
              : "未找到可核验的单一参考对象"
            : lookup.status === "NOT_REQUESTED"
              ? "准备获取参考对象"
              : undefined
      : undefined;
  const session = marketSession
    ? (sessions.get(marketSession) ?? "交易时段待确认")
    : undefined;
  const quality =
    reference && reference.quality !== "FRESH"
      ? (qualities.get(reference.quality) ?? "行情状态待核对")
      : undefined;
  const reasons = item?.reasonCodes ?? [];
  const sourcePending = reasons.includes("SOURCE_NOT_ACCEPTED");
  const providerFailed =
    reasons.includes("PROVIDER_TIMEOUT") ||
    reasons.includes("PROVIDER_UNAVAILABLE");
  const refreshNote =
    (failed || providerFailed) && !mappingNote
      ? reference
        ? "更新失败，保留上次行情"
        : "行情更新失败"
      : item?.refreshStatus === "IN_PROGRESS"
        ? "行情更新中"
        : undefined;
  const status = [
    session,
    quality,
    reasons.includes("ETF_UNAVAILABLE_INDEX_REFERENCE") &&
      "目标 ETF 行情不可用",
    sourcePending && "行情源待验收",
    target &&
      (mappingFailed || lookup?.status === "RETRY") &&
      "参考对象更新失败，保留已知对象",
    refreshNote,
    item?.refreshStatus === "COOLDOWN" && "刷新冷却中",
  ]
    .filter(Boolean)
    .join(" · ");
  const targetLabel =
    target &&
    [target.name, target.market, target.symbol].filter(Boolean).join(" ");
  const content = (
    <>
      <div className="op-intraday-value">
        <Change value={reference?.changePct} />
        {reference && (
          <small>
            {reference.metricKind === "ETF_MARKET_PRICE_RETURN"
              ? "ETF 市价涨跌"
              : "指数涨跌参考"}
            {!compact && " · 对比交易所昨收"}
          </small>
        )}
      </div>
      {targetLabel && <small>{targetLabel}</small>}
      {reference && (
        <small className="op-intraday-source">
          <SourceLink uri={reference.sourceUri}>
            {reference.providerName}
          </SourceLink>
          {" · "}
          {!compact && "来源时间 "}
          <time dateTime={reference.quoteAsOf}>
            {timeLabel(reference.quoteAsOf)}
          </time>
        </small>
      )}
      {!compact && item?.mapping && (
        <small>
          <SourceLink uri={item.mapping.sourceUri}>映射来源</SourceLink>
        </small>
      )}
      {mappingNote && <small>{mappingNote}</small>}
      {!target && lookup?.status === "RETRY" && lookup.nextCheckAt && (
        <small>
          下次检查{" "}
          <time dateTime={lookup.nextCheckAt}>
            {timeLabel(lookup.nextCheckAt)}
          </time>
        </small>
      )}
      {!reference &&
        !failed &&
        !providerFailed &&
        !sourcePending &&
        !mappingNote && (
          <small>
            {loading
              ? "读取盘中参考…"
              : target
                ? "暂无参考行情"
                : "暂无参考对象"}
          </small>
        )}
      {status && <small>{status}</small>}
    </>
  );

  return compact ? (
    <div className="op-intraday-compact">{content}</div>
  ) : (
    <section className="op-intraday-card" aria-label="盘中参考">
      <div className="op-intraday-heading">
        <strong>盘中参考</strong>
        {item &&
          (item.mapping || lookup) &&
          (!target ||
            (!sourcePending && marketSession !== "CALENDAR_UNKNOWN")) && (
            <button
              type="button"
              className="op-intraday-refresh"
              onClick={refresh}
              disabled={
                loading ||
                failed ||
                item.refreshStatus === "IN_PROGRESS" ||
                (!target && mappingPending)
              }
            >
              {loading ? "检查中…" : target ? "检查更新" : "检查参考对象"}
            </button>
          )}
      </div>
      {content}
    </section>
  );
}
