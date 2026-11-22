import { useId, useState } from "react";
import type { ActionableZoneResult } from "../../../api/investment";
import { fundDisplayName, planPrice } from "../plan-display";
import { fundOperationDistance } from "../fund-operation-distance";
import { finitePrice } from "../quantitative-position";
import FundIntradayReference from "./FundIntradayReference";
import "./OperationQuickTable.css";

export interface OperationQuickRow {
  id: string;
  code: string;
  market?: string | null;
  name: string;
  status: string;
  tone?: string;
  caution?: string;
  plan?: ActionableZoneResult | null;
  currentNav?: number | string | null;
  currentNavAsOf?: string | null;
  currentChangePct?: number | string | null;
  recentChanges?: {
    threeDayPct: number | null;
    weekPct: number | null;
  };
  holdingReturnPct?: number | string | null;
  advice: string;
}

const previewRows = 5;

function percent(value: number | string | null | undefined, signed = false) {
  if (
    value == null ||
    String(value).trim() === "" ||
    !Number.isFinite(Number(value))
  )
    return "—";
  const pct = Number(value);
  return `${signed && pct > 0 ? "+" : ""}${pct.toFixed(2)}%`;
}

function Change({
  value,
  label,
}: {
  value: number | string | null | undefined;
  label: string;
}) {
  const valid =
    value != null &&
    String(value).trim() !== "" &&
    Number.isFinite(Number(value));
  const tone = !valid
    ? "missing"
    : Number(value) > 0
      ? "up"
      : Number(value) < 0
        ? "down"
        : "flat";
  return (
    <span className={`op-nav-change op-nav-change-${tone}`} aria-label={label}>
      {percent(value, true)}
    </span>
  );
}

export default function OperationQuickTable({
  rows,
  onSelect,
  returnView = "holding",
  intradayEnabled = true,
}: {
  rows: readonly OperationQuickRow[];
  onSelect: (id: string) => void;
  returnView?: "holding" | "recent";
  intradayEnabled?: boolean;
}) {
  const [expanded, setExpanded] = useState(false);
  const tableId = useId();
  const visibleRows = expanded ? rows : rows.slice(0, previewRows);
  return (
    <section className="op-operation-quick" aria-label="今日操作速览表">
      <h3>⚡ 今日操作速览</h3>
      {rows.length ? (
        <>
          <div
            className="op-operation-quick-scroll"
            tabIndex={0}
            role="region"
            aria-label="滚动查看操作表格"
          >
            <table
              id={tableId}
              aria-label="今日操作速览"
              data-intraday={intradayEnabled}
            >
              <thead>
                <tr>
                  <th scope="col">基金名称与代码</th>
                  <th scope="col">状态</th>
                  <th scope="col">
                    已披露净值 / 该日涨跌
                    <small>净值日期 · 近两年分位</small>
                  </th>
                  {intradayEnabled && <th scope="col">盘中参考</th>}
                  <th scope="col">参考买区／卖区</th>
                  <th scope="col">参考止盈空间</th>
                  <th scope="col">
                    {returnView === "recent" ? "最近涨跌情况" : "我的持仓盈亏"}
                  </th>
                  <th scope="col">操作参考</th>
                </tr>
              </thead>
              <tbody>
                {visibleRows.map((row) => {
                  const position = fundOperationDistance(
                    row.plan,
                    row.currentNav,
                  );
                  const current =
                    row.currentNav === undefined
                      ? position.current
                      : finitePrice(row.currentNav);
                  const firstTarget =
                    position.sellLow != null && current != null
                      ? position.sellLow / current - 1
                      : null;
                  const navDate =
                    row.currentNavAsOf === undefined &&
                    row.currentNav === undefined
                      ? row.plan?.asOf
                      : row.currentNavAsOf;
                  const dailyChange =
                    current == null
                      ? null
                      : row.currentChangePct === undefined &&
                          row.currentNav === undefined
                        ? row.plan?.currentChangePct
                        : row.currentChangePct;
                  const format = (value: number | null) =>
                    value == null
                      ? "—"
                      : row.plan
                        ? planPrice(value, row.plan)
                        : value.toFixed(4);
                  const range = (low: number | null, high: number | null) =>
                    low == null || high == null
                      ? "—"
                      : `${format(low)}–${format(high)}`;
                  return (
                    <tr key={row.id} onClick={() => onSelect(row.id)}>
                      <th scope="row">
                        <button type="button">
                          {fundDisplayName(row.name, row.code)}{" "}
                          <small>{row.code}</small>
                        </button>
                      </th>
                      <td>
                        <span
                          className="op-position-badge"
                          data-tone={row.tone}
                        >
                          {row.status}
                        </span>
                        {row.caution && (
                          <span className="op-operation-quick-caution">
                            {row.caution}
                          </span>
                        )}
                      </td>
                      <td className="op-operation-quick-number">
                        {format(current)}
                        <Change value={dailyChange} label="净值当日涨跌幅" />
                        <small>
                          {navDate?.slice(0, 10) ?? "日期待补齐"} · 分位{" "}
                          {percent(position.percentile)}
                        </small>
                      </td>
                      {intradayEnabled && (
                        <td>
                          {/^\d{6}$/.test(row.code) &&
                          (row.market ?? row.plan?.market ?? "FUND_CN") ===
                            "FUND_CN" ? (
                            <FundIntradayReference code={row.code} compact />
                          ) : (
                            "—"
                          )}
                        </td>
                      )}
                      <td className="op-operation-quick-number">
                        <span>买 {range(position.low, position.high)}</span>
                        <small>
                          卖 {range(position.sellLow, position.sellHigh)}
                        </small>
                      </td>
                      <td className="op-operation-quick-number">
                        {firstTarget == null
                          ? "—"
                          : firstTarget <= 0
                            ? "已达卖区"
                            : percent(firstTarget * 100, true)}
                      </td>
                      <td className="op-operation-quick-number">
                        {returnView === "recent" ? (
                          <>
                            <div>
                              近3天{" "}
                              <Change
                                value={row.recentChanges?.threeDayPct}
                                label="近3天涨跌幅"
                              />
                            </div>
                            <div>
                              近1周{" "}
                              <Change
                                value={row.recentChanges?.weekPct}
                                label="近1周涨跌幅"
                              />
                            </div>
                          </>
                        ) : (
                          percent(row.holdingReturnPct, true)
                        )}
                      </td>
                      <td>{row.advice}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
          {returnView === "recent" && (
            <small className="op-operation-quick-note">
              近3天、近1周分别按最近3、5个净值日的单位净值累计涨跌计算；数据不足显示
              —。
            </small>
          )}
          {rows.length > previewRows && (
            <button
              type="button"
              className="op-operation-quick-toggle"
              aria-expanded={expanded}
              aria-controls={tableId}
              onClick={() => setExpanded(!expanded)}
            >
              {expanded
                ? `收起至前 ${previewRows} 只`
                : `查看全部 ${rows.length} 只`}
            </button>
          )}
        </>
      ) : (
        <p>暂无达到买区、卖区或趋势条件的基金。</p>
      )}
    </section>
  );
}
