import { useId, useState, type ReactNode } from "react";
import type {
  MarketEvidence,
  OpportunityContext,
  OpportunitySeries,
} from "../../../api/investment";
import {
  changeLabel,
  macroUnit,
  metricValue,
  monthLabel,
  sourceHref,
  timeLabel,
  unitLabel,
  type MacroItem,
} from "../macro-display";
import { EvidenceCard, SeriesCard } from "./EvidenceCards";
import EnergyEvidence from "./EnergyEvidence";
import { energyUnit } from "../energy-display";
import "../macro-evidence.css";
import { indicatorMeaning } from "../indicator-meaning";

const categories = [
  { id: "growth", label: "经济增长", codes: ["PMI"] },
  {
    id: "a-share",
    label: "A股指数与量能",
    codes: [
      "CN_SH_COMP",
      "CN_CSI300",
      "CN_A_TURNOVER",
      "INDEX_TREND",
      "INDEX_PE",
    ],
  },
  {
    id: "inflation",
    label: "通胀与成本",
    codes: [
      "CPI_YOY",
      "PPI_YOY",
      "US_BRENT",
      "GASDESW",
      "CN_FUEL_92",
      "CN_FUEL_95",
      "CN_FUEL_DIESEL_0",
    ],
  },
  {
    id: "credit",
    label: "利率与信用",
    codes: [
      "M2_YOY",
      "CN_T10",
      "DR007",
      "M1_YOY",
      "M1_M2_GAP",
      "SHIBOR_7D",
      "TSF_STOCK_YOY",
      "CORP_MEDLONG_LOANS_YTD",
    ],
  },
  {
    id: "housing",
    label: "四城地产",
    codes: [
      "HOUSE_HAIKOU_NEW_MOM",
      "HOUSE_HAIKOU_SECOND_MOM",
      "HOUSE_SANYA_NEW_MOM",
      "HOUSE_SANYA_SECOND_MOM",
      "HOUSE_SHANGHAI_NEW_MOM",
      "HOUSE_SHANGHAI_SECOND_MOM",
      "HOUSE_SHENZHEN_NEW_MOM",
      "HOUSE_SHENZHEN_SECOND_MOM",
    ],
  },
  { id: "global", label: "全球风险与市场", codes: [] },
] as const;
const categoryFor = (code: string) =>
  categories.find((category) =>
    (category.codes as readonly string[]).includes(code),
  ) ?? categories[categories.length - 1];
type IndicatorId =
  | `macro:${string}`
  | `series:${string}`
  | `energy:${string}`
  | `index:${string}:${"trend" | "pe"}`;
type EvidenceRow = {
  id: IndicatorId;
  code: string;
  label: string;
  value: number | null;
  unit: string | null;
  date: string;
  period?: string | null;
  frequency?: string;
  snapshot?: boolean;
  state: string;
  valueLabel?: string;
  change?: string;
  reference?: string;
  summary: string;
  detail: () => ReactNode;
};
function AlternativeSources({
  label,
  rows,
}: {
  label: string;
  rows: EvidenceRow[];
}) {
  const [open, setOpen] = useState(false);
  return (
    <details
      open={open}
      onToggle={(event) => setOpen(event.currentTarget.open)}
    >
      <summary>其他来源与口径 · {label}</summary>
      {open && (
        <>
          <p>各来源保留原始日期与定义。</p>
          {rows.map((row) => (
            <div key={row.id}>
              {row.snapshot && <p>报告时点快照 · {row.date}</p>}
              {row.detail()}
            </div>
          ))}
        </>
      )}
    </details>
  );
}
type Props = {
  data: OpportunityContext;
  renderMacro?: (item: MacroItem) => ReactNode;
  marketId?: string;
  directionId?: string;
  selectedIndexId?: string;
  months?: number;
  historical?: boolean;
};
const finite = (value: number | null | undefined): value is number =>
  value != null && Number.isFinite(value);
const usable = (row: EvidenceRow) =>
  finite(row.value) &&
  ["READY", "VERIFIED", "STALE", "OBSERVED"].includes(row.state);
const statusLabels: Record<string, string> = {
  READY: "已采集观察",
  VERIFIED: "数值已核对",
  OBSERVED: "已采集观察",
  STALE: "旧期证据，需更新",
  CONFLICT: "证据冲突",
  UNAVAILABLE: "暂无可靠数值",
  NOT_COLLECTED: "尚未采集",
  PERMISSION_REQUIRED: "需要来源授权",
  UNVERIFIED: "数值来源待核对",
  PENDING: "数值来源待核对",
};
const statusLabel = (state: string) =>
  statusLabels[state] ?? "来源或状态待核验";
const percent = (value: number | null | undefined) =>
  finite(value) ? `${metricValue(value * 100)}%` : "暂不可计算";

const treasuryCodes = new Set(["US_T10_NOMINAL", "US_T10_REAL"]);
const retainedCloseCodes = new Set(["CN_T10", "CN_SH_COMP", "CN_CSI300"]);

function retainedReading(series: OpportunitySeries, historical?: boolean) {
  if (
    historical || !retainedCloseCodes.has(series.code) ||
    series.state === "PERMISSION_REQUIRED" || finite(series.value)
  ) return series;
  const latest = (series.history ?? []).reduce<OpportunitySeries["history"][number] | undefined>(
    (seen, point) =>
      finite(point.value) && Number.isFinite(Date.parse(point.date)) &&
      ["OBSERVED", "READY", "STALE"].includes(point.state) &&
      (!seen || point.date > seen.date) ? point : seen,
    undefined,
  );
  if (!latest) return series;
  return {
    ...series,
    value: latest.value,
    asOf: latest.date,
    state: "STALE" as const,
    sourceUri: latest.sourceUri ?? series.sourceUri,
    sourceName: latest.sourceName ?? series.sourceName,
    retrievedAt: latest.retrievedAt ?? null,
    availableAt: latest.availableAt ?? null,
    publishedAt: latest.publishedAt ?? null,
    changes: {
      ...series.changes,
      previousValue: null,
      periodChange: null,
      change5Samples: null,
      change20Samples: null,
      median: null,
      percentile: null,
    },
  };
}

function IndexEvidence({
  index,
  kind,
}: {
  index: MarketEvidence;
  kind: "trend" | "pe";
}) {
  const pe = index.valuation.pe;
  const href = sourceHref(
    kind === "pe" ? (pe?.sourceUri ?? index.sourceUri) : index.sourceUri,
  );
  return (
    <article className="op-evidence-card op-index-evidence">
      <strong>
        {index.label}
        {kind === "trend" ? "价格趋势" : "PE"}
      </strong>
      <div className="op-evidence-layout">
        <p>
          当前接口未提供可绘制的指数历史序列，以下保留已采集事实；完整指数研究见下方工作台。
        </p>
        <div className="op-evidence-facts">
          {kind === "trend" ? (
            <>
              <p className="op-series-value">
                相对MA200：{percent(index.trend.distanceMA200)}
              </p>
              <p>63期动量：{percent(index.trend.momentum63)}</p>
              <p>MA200：{metricValue(index.trend.ma200)}</p>
              {index.trendWindow && (
                <p>
                  实际趋势窗口：{timeLabel(index.trendWindow.start)} 至{" "}
                  {timeLabel(index.trendWindow.end)} ·{" "}
                  {index.trendWindow.sampleCount} 个实际样本
                </p>
              )}
              {index.historyQuality !== "READY" && (
                <p>
                  当前窗口不代表完整历史已核验；完整历史仍有缺期、冲突或待核查证据。
                </p>
              )}
              <p>
                指数价格趋势可作为双轨研究依据，基金价格仍使用对应标的口径。
              </p>
            </>
          ) : (
            <>
              <p className="op-series-value">{metricValue(pe?.latest)} 倍</p>
              <p>PE倍数为独立事实；低估分支使用已核验历史分位。</p>
              <p>
                已采集 {pe?.sampleCount ?? "未知数量"} 个估值样本；
                {pe?.percentile == null
                  ? "历史分位暂不可计算。"
                  : `已有历史分位：${metricValue(pe.percentile)}%。`}
              </p>
              {index.valuation.summary && <p>{index.valuation.summary}</p>}
            </>
          )}
          <p>观察期：{timeLabel(index.asOf)}</p>
        </div>
      </div>
      <details className="op-evidence-metadata">
        <summary>查看{index.label}数据依据</summary>
        {!!index.missingEvidence.length && (
          <p>待核查：{index.missingEvidence.join("、")}</p>
        )}
        <p>历史时点与回测验证保留各自原始状态。</p>
        {href && (
          <a href={href} target="_blank" rel="noreferrer">
            查看{index.label}证据来源
          </a>
        )}
      </details>
    </article>
  );
}

function evidenceRows({
  data,
  renderMacro,
  selectedIndexId,
  directionId,
  historical,
}: Props): EvidenceRow[] {
  const reportSeries = data.dailyResearch?.report?.cycleInsights?.macroSnapshot?.series ?? [];
  const rows: EvidenceRow[] = [
    ...data.items.map((item): EvidenceRow => ({
      id: `macro:${item.code}`,
      code: item.code,
      label: item.label,
      value: item.value,
      unit: macroUnit(item),
      date: monthLabel(item.referencePeriod ?? item.asOf),
      period: (item.referencePeriod ?? item.asOf)?.slice(0, 7),
      frequency: "MONTHLY",
      state: ["CONFLICT", "UNAVAILABLE"].includes(item.state)
        ? item.state
        : item.valueVerification && item.valueVerification !== "VERIFIED"
          ? item.valueVerification
          : item.state === "STALE"
            ? "STALE"
            : (item.valueVerification ?? item.state),
      change: `连续月变化：${changeLabel(item.periodChange, item)}`,
      reference:
        item.benchmark && finite(item.benchmark.value)
          ? `${item.benchmark.label}：${metricValue(item.benchmark.value)} ${macroUnit(item)}`
          : undefined,
      summary: item.interpretation?.summary || indicatorMeaning(item.code),
      detail: () =>
        renderMacro ? renderMacro(item) : <EvidenceCard item={item} />,
    })),
    ...(data.series ?? [])
      .filter((item) => historical || item.code !== "GASDESW")
      .map((item) => retainedReading(item, historical))
      .map((item): EvidenceRow => {
        const change =
          item.frequency === "MONTHLY"
            ? item.changes.periodChange
            : item.changes.change5Samples;
        const unit =
          item.changes.changeUnit === "bp"
            ? "基点"
            : item.changes.changeUnit === "pp"
              ? "个百分点"
              : unitLabel(item.changes.changeUnit, "") || null;
        const treasury = treasuryCodes.has(item.code);
        const reportReading = treasury && !historical && reportSeries.find((saved) =>
          saved.code === item.code && !!saved.asOf && finite(saved.value) &&
          (saved.asOf !== item.asOf || saved.value !== item.value) &&
          ["OBSERVED", "READY", "STALE"].includes(saved.state),
        );
        return {
          id: `series:${item.code}`,
          code: item.code,
          label: item.label,
          value: item.value,
          unit: unitLabel(item.unit),
          date:
            item.frequency === "MONTHLY"
              ? monthLabel(item.referencePeriod ?? item.asOf)
              : `${treasury ? (historical ? "报告观察日 " : "最新观察日 ") : ""}${timeLabel(item.asOf)}`,
          period:
            item.frequency === "MONTHLY"
              ? (item.referencePeriod ?? item.asOf)?.slice(0, 7)
              : item.asOf,
          frequency: item.frequency,
          state: item.state,
          change:
            item.frequency === "YTD"
              ? "年内累计值，不跨年比较。"
              : `${item.frequency === "MONTHLY" ? "连续月变化" : "近5个可比较样本"}：${finite(change) && unit ? `${change > 0 ? "+" : ""}${metricValue(change)} ${unit}` : "暂不可计算"}`,
          reference: reportReading
            ? `报告采用 ${timeLabel(reportReading.asOf)} 的读数：${metricValue(reportReading.value)} ${unitLabel(reportReading.unit)}${reportReading.sourceName ? ` · ${reportReading.sourceName}` : ""}`
            : finite(item.metadata?.retailCnyPerTonne)
            ? `同批次：${metricValue(item.metadata.retailCnyPerTonne)} 元/吨`
            : finite(item.changes.median)
              ? `历史样本中位数：${metricValue(item.changes.median)} ${unitLabel(item.unit, "")}`
              : undefined,
          summary:
            indicatorMeaning(item.code) ??
            "实际市场观察，需结合当前资产与其他证据独立判断。",
          detail: () => <SeriesCard series={item} />,
        };
      }),
    ...(data.dailyResearch?.report?.energy ?? [])
      .filter((item) => historical || item.code !== "GASDESW")
      .map((item): EvidenceRow => ({
        id: `energy:${item.code}`,
        code: item.code === "DCOILBRENTEU" ? "US_BRENT" : item.code,
        label: item.label,
        value: item.value,
        unit: energyUnit(item.unit),
        date: timeLabel(item.asOf),
        period: item.asOf,
        frequency: item.frequency,
        snapshot: true,
        state: item.state,
        change: `相邻变化：${finite(item.change) ? `${item.change > 0 ? "+" : ""}${item.change.toFixed(3)} ${energyUnit(item.unit)}` : "暂不可计算"}`,
        summary: "报告时点能源价格快照。",
        detail: () => <EnergyEvidence row={item} />,
      })),
  ];
  const index =
    directionId === "a-share:broad" && selectedIndexId
      ? data.marketEvidence?.find((row) => row.indexId === selectedIndexId)
      : undefined;
  if (index) {
    rows.push({
      id: `index:${index.indexId}:trend`,
      code: "INDEX_TREND",
      label: `${index.label}价格趋势`,
      value: finite(index.trend.distanceMA200)
        ? index.trend.distanceMA200 * 100
        : null,
      unit: "%",
      date: timeLabel(index.asOf),
      state: index.trend.state,
      valueLabel: `相对MA200：${percent(index.trend.distanceMA200)}`,
      change: `63期动量：${percent(index.trend.momentum63)}`,
      summary: "指数趋势观察，双轨区间见下方工作台。",
      detail: () => <IndexEvidence index={index} kind="trend" />,
    });
    const pe = index.valuation.pe;
    rows.push({
      id: `index:${index.indexId}:pe`,
      code: "INDEX_PE",
      label: `${index.label}PE`,
      value: pe?.latest ?? null,
      unit: "倍",
      date: timeLabel(index.asOf),
      // Insufficient valuation history does not erase an independent PE observation or certify qualification.
      state:
        pe &&
        ["READY", "INSUFFICIENT"].includes(pe.state) &&
        ["READY", "PARTIAL"].includes(index.valuation.state)
          ? "OBSERVED"
          : (pe?.state ?? "UNAVAILABLE"),
      summary: "PE倍数为独立事实；低估分支使用已核验历史分位。",
      detail: () => <IndexEvidence index={index} kind="pe" />,
    });
  }
  return [...new Map(rows.map((row) => [row.id, row])).values()];
}

export default function MacroEvidencePanel(props: Props) {
  const rows = evidenceRows(props);
  // Reordering preserves identity. A disappearing identity or new research scope discards its selection.
  const scope = JSON.stringify([
    props.directionId,
    props.marketId,
    props.selectedIndexId,
    props.months ?? props.data.months,
    rows.map((row) => `${row.id}:${usable(row)}`).sort(),
  ]);
  return (
    <EvidenceContent
      key={scope}
      rows={rows}
      marketId={props.marketId}
      directionId={props.directionId}
    />
  );
}

function EvidenceContent({
  rows,
  marketId,
  directionId,
}: {
  rows: EvidenceRow[];
  marketId?: string;
  directionId?: string;
}) {
  const [selected, setSelected] = useState<IndicatorId | null>(null);
  const [expandedGroups, setExpandedGroups] = useState<Set<string>>(
    () => new Set(),
  );
  const panelId = useId();
  const preferred =
    directionId === "a-share:cyclical"
      ? [
          "PPI_YOY",
          "US_BRENT",
          "CN_FUEL_92",
          "CN_FUEL_DIESEL_0",
          "PMI",
          "CPI_YOY",
          "M2_YOY",
        ]
      : marketId === "gold" || marketId === "us"
        ? ["US_T10_REAL", "US_T10_NOMINAL", "DXY", "USD_CNY", "PMI", "CPI_YOY"]
        : [
            "INDEX_TREND",
            "INDEX_PE",
            "PMI",
            "CPI_YOY",
            "M2_YOY",
            "CN_T10",
            "M1_YOY",
            "TSF_STOCK_YOY",
            "US_T10_NOMINAL",
            "US_T10_REAL",
          ];
  const primary = new Map<string, EvidenceRow>();
  for (const row of rows) {
    const previous = primary.get(row.code);
    if (
      !previous ||
      (!usable(previous) && usable(row)) ||
      (usable(previous) === usable(row) &&
        ((previous.snapshot && !row.snapshot) ||
          (!!previous.snapshot === !!row.snapshot &&
            row.frequency === previous.frequency &&
            (row.period ?? "") > (previous.period ?? ""))))
    )
      primary.set(row.code, row);
  }
  const primaryRows = [...primary.values()];
  const available = primaryRows.filter(usable),
    pending = primaryRows.filter((row) => !usable(row));
  const rank = (code: string) =>
    preferred.includes(code) ? preferred.indexOf(code) : 99;
  const core = [...available]
    .sort((a, b) => rank(a.code) - rank(b.code))
    .slice(0, 6);
  const remaining = available.filter((row) => !core.includes(row));
  const active = rows.find((row) => row.id === selected);
  const detailId = (row: EvidenceRow) => `${panelId}-${row.id}-detail`;
  function toggleGroup(id: string) {
    const members =
      id === "pending"
        ? pending
        : remaining.filter((row) => categoryFor(row.code).id === id);
    if (expandedGroups.has(id) && members.some((row) => row.id === selected)) {
      setSelected(null);
    }
    setExpandedGroups((current) => {
      const next = new Set(current);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }
  function evidenceButton(row: EvidenceRow) {
    return (
      <button
        type="button"
        aria-expanded={selected === row.id}
        aria-controls={detailId(row)}
        onClick={() => setSelected(selected === row.id ? null : row.id)}
      >
        {selected === row.id ? "收起" : "查看"}
        {row.label}完整证据
      </button>
    );
  }
  function compact(row: EvidenceRow) {
    return (
      <article
        key={row.id}
        className="op-compact-metric"
        aria-label={row.label}
      >
        <strong>{row.label}</strong>
        <p>
          {row.valueLabel ??
            `${row.id.startsWith("energy:") && finite(row.value) ? row.value.toFixed(3) : metricValue(row.value, row.code === "PMI" ? 1 : 2)} ${row.unit ?? ""}`.trim()}
        </p>
        <small>
          {categoryFor(row.code).label} · {row.date} · {statusLabel(row.state)}
        </small>
        {row.change && <small>{row.change}</small>}
        {row.reference && <small>{row.reference}</small>}
        <span className="op-compact-explanation">{row.summary}</span>
        {evidenceButton(row)}
        {rows.some(
          (other) => other.code === row.code && other.id !== row.id,
        ) && (
          <AlternativeSources
            label={row.label}
            rows={rows.filter(
              (other) => other.code === row.code && other.id !== row.id,
            )}
          />
        )}
      </article>
    );
  }
  function detail(owner: EvidenceRow[]) {
    return active && owner.includes(active) ? (
      <section
        key={active.id}
        id={detailId(active)}
        className="op-evidence-detail"
        aria-label={`${active.label}证据详情`}
      >
        {active.detail()}
      </section>
    ) : null;
  }
  return (
    <div className="op-evidence-panel">
      <section aria-label="核心指标">
        <h3>核心指标</h3>
        <div className="op-compact-metrics">{core.map(compact)}</div>
        {!core.length && <p>尚无已采集的核心指标；未知数值不作为零。</p>}
        {detail(core)}
      </section>
      {!!remaining.length && (
        <section className="op-evidence-groups" aria-label="其余证据分组">
          <h3>其余证据</h3>
          {categories
            .filter((category) =>
              remaining.some((row) => categoryFor(row.code).id === category.id),
            )
            .map((category) => {
              const members = remaining.filter(
                (row) => categoryFor(row.code).id === category.id,
              );
              return (
                <section
                  key={category.id}
                  className="op-evidence-group"
                  aria-label={`${category.label}证据`}
                >
                  <button
                    type="button"
                    aria-expanded={expandedGroups.has(category.id)}
                    aria-controls={`${panelId}-${category.id}`}
                    onClick={() => toggleGroup(category.id)}
                  >
                    {category.label}
                  </button>
                  {expandedGroups.has(category.id) && (
                    <div id={`${panelId}-${category.id}`}>
                      <div className="op-compact-metrics">
                        {members.map(compact)}
                      </div>
                      {detail(members)}
                    </div>
                  )}
                </section>
              );
            })}
        </section>
      )}
      {!!pending.length && (
        <section className="op-evidence-pending" aria-label="待补充证据">
          <button
            type="button"
            aria-expanded={expandedGroups.has("pending")}
            aria-controls={`${panelId}-pending`}
            onClick={() => toggleGroup("pending")}
          >
            待补充数据项 · {pending.length} 项
          </button>
          {expandedGroups.has("pending") && (
            <section id={`${panelId}-pending`} aria-label="待补充证据清单">
              <ul>
                {pending.map((row) => (
                  <li key={row.id}>
                    <span>
                      {row.label} · {!finite(row.value) && "暂无有效数值 · "}
                      {statusLabel(row.state)} · {row.date}
                    </span>
                    {evidenceButton(row)}
                  </li>
                ))}
              </ul>
              {detail(pending)}
            </section>
          )}
        </section>
      )}
    </div>
  );
}
