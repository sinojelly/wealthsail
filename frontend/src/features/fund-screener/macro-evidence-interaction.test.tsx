import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { expect, it } from "vitest";
import type {
  DailyResearch,
  Direction,
  MarketEvidence,
  OpportunityContext,
  OpportunitySeries,
} from "../../api/investment";
import MacroContextStrip from "./components/MacroContextStrip";
import { cycleFacts } from "./macro-cycle-overview";

const macro = (
  code: string,
  value = 5,
): OpportunityContext["items"][number] => ({
  code,
  label: code === "PMI" ? "制造业 PMI" : code === "PPI_YOY" ? "PPI同比" : code,
  value,
  unit: code === "PMI" ? "" : "%",
  state: "READY",
  valueVerification: "VERIFIED",
  asOf: "2026-09-01",
  referencePeriod: "2026-09",
  publishedAt: null,
  source: "国家统计局",
  sourceUri: "https://www.stats.gov.cn/",
  periodChange: 1.2,
  benchmark: { value: 0, label: "同比涨跌参照" },
  interpretation: {
    level: "OBSERVED",
    momentum: "OBSERVED",
    summary: "已采集价格事实，需结合行业成本与利润研究。",
    limitations: [],
    methodVersion: "macro-research-v1",
  },
  history: [
    {
      asOf: "2026-08-01",
      value: value - 1.2,
      unit: code === "PMI" ? "" : "%",
      source: "国家统计局",
    },
    {
      asOf: "2026-09-01",
      value,
      unit: code === "PMI" ? "" : "%",
      source: "国家统计局",
    },
  ],
});
const series = (code: string): OpportunitySeries => ({
  code,
  label: code,
  value: 1.9,
  unit: "%",
  state: "READY",
  frequency: "DAILY",
  asOf: "2026-10-16",
  sourceName: "实际来源",
  sourceUri: "https://example.org/rates",
  publishedAt: null,
  retrievedAt: "2026-10-16T00:00:00Z",
  availableAt: "2026-10-16T00:00:00Z",
  timeBasis: "RETRIEVAL_ONLY",
  methodVersion: "actual-v1",
  changes: {
    previousValue: 1.8,
    change5Samples: null,
    change20Samples: null,
    changeUnit: "bp",
    median: null,
    percentile: null,
    sampleCount: 2,
  },
  history: [
    { date: "2026-10-15", value: 1.8, state: "READY" },
    { date: "2026-10-16", value: 1.9, state: "READY" },
  ],
});
const direction = (id: string): Direction => ({
  id,
  marketId: id.split(":")[0],
  marketLabel: "A股",
  styleId: id.split(":")[1],
  label: "研究方向",
  framework: "研究",
});
const energy: NonNullable<DailyResearch["report"]>["energy"][number] = {
  id: "energy:brent",
  code: "DCOILBRENTEU",
  label: "布伦特原油",
  value: 72.2,
  unit: "USD/barrel",
  frequency: "DAILY",
  asOf: "2026-10-16",
  sourceUri: "https://www.eia.gov/",
  retrievedAt: "2026-10-16T12:00:00Z",
  publishedAt: null,
  timeBasis: "OBSERVATION_ONLY",
  state: "READY",
  previousValue: 70.1,
  previousDate: "2026-10-15",
  change: 2.1,
  changePct: 0.02996,
  sampleCount: 100,
};
function withEnergy(row = energy): DailyResearch {
  return {
    methodVersion: "daily-v1",
    state: "READY",
    runId: "report-1",
    scheduledFor: null,
    startedAt: null,
    completedAt: null,
    asOf: null,
    nextRunAt: null,
    report: {
      summary: "实际日报",
      coverage: [],
      sources: [],
      events: [],
      upcoming: [],
      energy: [row],
    },
  };
}
function show(
  data: OpportunityContext,
  directionId?: string,
  selectedIndexId?: string,
  months = 36,
) {
  const element = (
    next = data,
    nextDirection = directionId,
    nextIndex = selectedIndexId,
    nextMonths = months,
  ) => (
    <MemoryRouter initialEntries={["/?researchOpen=1&researchTab=macro"]}>
      <MacroContextStrip
        data={next}
        error={false}
        selectedDirection={nextDirection ? direction(nextDirection) : undefined}
        selectedIndexId={nextIndex}
        months={nextMonths}
      />
    </MemoryRouter>
  );
  const view = render(element());
  return (
    next = data,
    nextDirection = directionId,
    nextIndex = selectedIndexId,
    nextMonths = months,
  ) => view.rerender(element(next, nextDirection, nextIndex, nextMonths));
}
const open = (name: string) =>
  userEvent.setup().click(screen.getByRole("button", { name }));
const full = (label: string) => open(`查看${label}完整证据`);

it("keeps the real PPI graph next to its core grid with matching accessible controls", async () => {
  show({ state: "READY", items: [macro("PPI_YOY")] });
  await full("PPI同比");
  const graph = screen.getByRole("img", { name: "PPI同比 历史走势" });
  expect(graph.querySelectorAll("circle")).toHaveLength(2);
  expect(graph).toHaveAttribute("height", "280");
  const detail = screen.getByRole("region", { name: "PPI同比证据详情" });
  expect(
    within(screen.getByRole("region", { name: "核心指标" })).getByRole("img"),
  ).toBe(graph);
  expect(detail.closest(".op-compact-metrics")).toBeNull();
  expect(
    screen.getByRole("button", { name: "收起PPI同比完整证据" }),
  ).toHaveAttribute("aria-controls", detail.id);
  expect(
    within(detail).getByText("连续月变化：+1.20 个百分点"),
  ).toBeInTheDocument();
});

it("allows all remaining evidence groups and pending evidence to stay expanded independently", async () => {
  show({
    state: "READY",
    items: [macro("PMI"), macro("CPI_YOY"), macro("M2_YOY"), macro("PPI_YOY")],
    series: [
      series("CN_T10"),
      series("M1_YOY"),
      series("TSF_STOCK_YOY"),
      series("SHIBOR_7D"),
      series("HOUSE_HAIKOU_NEW_MOM"),
      series("DXY"),
      { ...series("DR007"), value: null, state: "NOT_COLLECTED" },
    ],
  });
  const labels = ["通胀与成本", "利率与信用", "四城地产", "全球风险与市场"];
  for (const [index, label] of labels.entries()) {
    await open(label);
    for (const expanded of labels.slice(0, index + 1)) {
      const button = screen.getByRole("button", { name: expanded });
      expect(button).toHaveAttribute("aria-expanded", "true");
      expect(
        document.getElementById(button.getAttribute("aria-controls")!),
      ).toBeVisible();
    }
  }
  await open("待补充数据项 · 1 项");
  await open("利率与信用");
  expect(screen.getByRole("button", { name: "利率与信用" })).toHaveAttribute(
    "aria-expanded",
    "false",
  );
  for (const label of [
    "通胀与成本",
    "四城地产",
    "全球风险与市场",
    "待补充数据项 · 1 项",
  ]) {
    expect(screen.getByRole("button", { name: label })).toHaveAttribute(
      "aria-expanded",
      "true",
    );
  }
  await open("利率与信用");
  expect(screen.getByRole("button", { name: "利率与信用" })).toHaveAttribute(
    "aria-expanded",
    "true",
  );
});

it("keeps grouped PPI detail open when other groups toggle and clears it when its own group collapses", async () => {
  show({
    state: "READY",
    items: [macro("PMI"), macro("CPI_YOY"), macro("M2_YOY"), macro("PPI_YOY")],
    series: [
      series("CN_T10"),
      series("M1_YOY"),
      series("TSF_STOCK_YOY"),
      series("DXY"),
    ],
  });
  await open("通胀与成本");
  await full("PPI同比");
  const inflation = screen.getByRole("region", { name: "通胀与成本证据" });
  expect(
    within(inflation).getByRole("img", { name: "PPI同比 历史走势" }),
  ).toBeInTheDocument();
  await open("全球风险与市场");
  expect(
    screen.getByRole("img", { name: "PPI同比 历史走势" }),
  ).toBeInTheDocument();
  await open("全球风险与市场");
  expect(
    screen.getByRole("img", { name: "PPI同比 历史走势" }),
  ).toBeInTheDocument();
  await open("通胀与成本");
  expect(screen.queryByRole("img")).not.toBeInTheDocument();
  await open("通胀与成本");
  expect(
    screen.getByRole("button", { name: "查看PPI同比完整证据" }),
  ).toHaveAttribute("aria-expanded", "false");
  await full("PPI同比");
  await open("通胀与成本");
  expect(screen.queryByRole("img")).not.toBeInTheDocument();
});

it("uses distinct indicator identities across macro and market series sharing a code", async () => {
  show({
    state: "READY",
    items: [macro("PPI_YOY")],
    series: [{ ...series("PPI_YOY"), label: "另一个来源序列" }],
  });
  await userEvent.click(screen.getByText("其他来源与口径 · PPI同比"));
  expect(
    screen.getByRole("img", { name: "另一个来源序列 历史观察" }),
  ).toBeInTheDocument();
  expect(
    screen.queryByRole("img", { name: "PPI同比 历史走势" }),
  ).not.toBeInTheDocument();
  expect(
    screen.getByRole("button", { name: "查看PPI同比完整证据" }),
  ).toHaveAttribute("aria-expanded", "false");
});

it("clears selected evidence when direction or observation window changes", async () => {
  const data: OpportunityContext = {
    state: "READY",
    items: [macro("PPI_YOY")],
  };
  const rerender = show(data, "a-share:broad");
  await full("PPI同比");
  rerender(data, "a-share:cyclical");
  expect(screen.queryByRole("img")).not.toBeInTheDocument();
  await full("PPI同比");
  rerender(data, "a-share:cyclical", undefined, 12);
  expect(screen.queryByRole("img")).not.toBeInTheDocument();
});

it("does not revive a removed selection when the indicator returns", async () => {
  const data: OpportunityContext = {
    state: "READY",
    items: [macro("PPI_YOY"), macro("PMI")],
  };
  const rerender = show(data);
  await full("PPI同比");
  rerender({ ...data, items: [data.items[1]] });
  rerender(data);
  expect(screen.queryByRole("img")).not.toBeInTheDocument();
});

it("preserves zero and old observations while merging missing, conflicted and unverified evidence", async () => {
  show({
    state: "READY",
    items: [
      macro("CPI_YOY", 0),
      { ...macro("PMI", 50), state: "STALE" },
      { ...macro("PPI_YOY"), state: "CONFLICT", valueVerification: "CONFLICT" },
      { ...macro("M2_YOY"), valueVerification: "PENDING", state: "UNVERIFIED" },
      {
        ...macro("UNKNOWN", Number.NaN),
        valueVerification: "UNAVAILABLE",
        state: "UNAVAILABLE",
      },
    ],
    series: [{ ...series("CN_T10"), value: null, state: "NOT_COLLECTED", history: [] }],
  });
  const core = screen.getByRole("region", { name: "核心指标" });
  expect(within(core).getAllByRole("article")).toHaveLength(2);
  expect(within(core).getByText("0 %")).toBeInTheDocument();
  expect(within(core).getByText(/2026年9月.*旧期证据/)).toBeInTheDocument();
  expect(
    screen.queryByRole("button", { name: "查看PPI同比完整证据" }),
  ).not.toBeInTheDocument();
  await open("待补充数据项 · 4 项");
  const pending = screen.getByRole("region", { name: "待补充证据清单" });
  expect(within(pending).getByText(/PPI同比.*证据冲突/)).toBeInTheDocument();
  expect(within(pending).getByText(/M2_YOY.*待核对/)).toBeInTheDocument();
  await full("PPI同比");
  expect(
    within(pending).getByRole("img", { name: "PPI同比 历史走势" }),
  ).toBeInTheDocument();
});

it("keeps known closing observations out of the folded pending data list", async () => {
  const data: OpportunityContext = {
    state: "READY",
    items: [],
    alphaPublic: {
      observations: [{ code: "CN_T10", value: 4, referenceDate: "2026-10-17" }],
    },
    series: [
      { ...series("CN_T10"), value: null, state: "NOT_COLLECTED" },
      { ...series("CN_CSI300"), label: "沪深300", unit: "点", value: null, state: "CONFLICT" },
      { ...series("CN_SH_COMP"), label: "上证指数", unit: "点", value: null, state: "NOT_COLLECTED", history: [] },
    ],
  };
  expect(cycleFacts(data).find((fact) => fact.code === "CN_T10")?.value).toBe("1.90");
  show(data);
  expect(screen.getByRole("article", { name: "CN_T10" })).toHaveTextContent("1.9 %");
  expect(screen.getByRole("article", { name: "沪深300" })).toHaveTextContent("旧期证据");
  const toggle = screen.getByRole("button", { name: "待补充数据项 · 1 项" });
  expect(toggle).toHaveAttribute("aria-expanded", "false");
  expect(screen.queryByText(/上证指数.*暂无有效数值/)).not.toBeInTheDocument();
  await userEvent.setup().click(toggle);
  const pending = screen.getByRole("region", { name: "待补充证据清单" });
  expect(within(pending).getByText(/上证指数.*暂无有效数值/)).toBeVisible();
  expect(within(pending).queryByText(/CN_T10|沪深300/)).not.toBeInTheDocument();
});

it("labels the most recent Treasury observation separately from the report's observation", () => {
  const effective = {
    ...series("US_T10_NOMINAL"),
    label: "美国10年期名义国债收益率",
    value: 5.15,
    changes: { ...series("US_T10_NOMINAL").changes, change5Samples: 22 },
  };
  const daily = withEnergy();
  daily.report!.cycleInsights = {
    macroSnapshot: {
      items: [],
      series: [{ ...effective, asOf: "2026-10-15", value: 5.1, sourceName: "美国财政部" }],
    },
  };
  show({ state: "READY", items: [], series: [effective], dailyResearch: daily });
  const reading = screen.getByRole("article", { name: effective.label });
  expect(reading).toHaveTextContent("最新观察日 2026年10月16日");
  expect(reading).toHaveTextContent("报告采用 2026年10月15日 的读数：5.1 % · 美国财政部");
  expect(reading).toHaveTextContent("近5个可比较样本：+22 基点");
});

it("does not force unavailable observations into six primary cards", () => {
  show({
    state: "UNAVAILABLE",
    items: [
      {
        ...macro("PMI"),
        value: null,
        state: "UNAVAILABLE",
        valueVerification: "UNAVAILABLE",
      },
    ],
  });
  expect(
    within(screen.getByRole("region", { name: "核心指标" })).queryByRole(
      "article",
    ),
  ).not.toBeInTheDocument();
  expect(screen.getByText(/尚无已采集的核心指标/)).toBeInTheDocument();
});

it("prioritizes PPI and actual energy for the existing cyclical direction", async () => {
  show(
    {
      state: "READY",
      items: [
        macro("PMI"),
        macro("CPI_YOY"),
        macro("M2_YOY"),
        macro("PPI_YOY"),
      ],
      dailyResearch: withEnergy(),
    },
    "a-share:cyclical",
  );
  const cards = within(
    screen.getByRole("region", { name: "核心指标" }),
  ).getAllByRole("article");
  expect(cards[0]).toHaveAccessibleName("PPI同比");
  expect(cards[1]).toHaveAccessibleName("布伦特原油");
  await full("布伦特原油");
  const graph = screen.getByRole("img", { name: "布伦特原油 两次实际观察" });
  expect(graph.querySelectorAll("circle")).toHaveLength(2);
  expect(screen.getByText(/仅展示前次与当前两次实际观察/)).toBeInTheDocument();
  expect(screen.queryByText(/100 个历史样本/)).not.toBeInTheDocument();
  expect(
    within(
      screen.getByRole("region", { name: "布伦特原油证据详情" }),
    ).getByText("相邻变化：+2.100 美元/桶"),
  ).toBeInTheDocument();
});

it("shows domestic retail ceilings with both units and keeps US diesel out of the current evidence wall", async () => {
  const fuel = {
    ...series("CN_FUEL_92"),
    label: "北京92号汽油最高零售价",
    unit: "元/升",
    value: 7.28,
    metadata: { retailCnyPerTonne: 9820 },
    history: [
      {
        date: "2026-10-10",
        state: "READY",
        value: 7.16,
        retailCnyPerTonne: 9660,
      },
      {
        date: "2026-10-16",
        state: "READY",
        value: 7.28,
        retailCnyPerTonne: 9820,
      },
    ],
  };
  show(
    {
      state: "READY",
      items: [],
      series: [fuel, { ...series("GASDESW"), label: "美国柴油" }],
    },
    "a-share:cyclical",
  );
  const compact = screen.getByRole("article", { name: fuel.label });
  expect(compact).toHaveTextContent("7.28 元/升");
  expect(compact).toHaveTextContent("9,820 元/吨");
  expect(screen.queryByText("美国柴油")).not.toBeInTheDocument();
  await full(fuel.label);
  const detail = screen.getByRole("region", { name: `${fuel.label}证据详情` });
  expect(
    within(detail).getByRole("img", { name: `${fuel.label} 历史观察` }),
  ).toBeVisible();
  const point = within(detail).getByRole("button", { name: /2026年10月10日/ });
  await userEvent.click(point);
  expect(within(detail).getByRole("status")).toHaveTextContent("9,660 元/吨");
});

it("opens the same current Brent history from the compact indicator, with frozen Brent separately dated", async () => {
  const brent = {
    ...series("US_BRENT"),
    label: "布伦特原油现货",
    unit: "USD/barrel",
    value: 92.14,
    asOf: "2026-11-11",
    history: [
      { date: "2026-11-10", value: 93.25, state: "READY" },
      { date: "2026-11-11", value: 92.14, state: "READY" },
    ],
  };
  show(
    {
      state: "READY",
      items: [],
      series: [brent],
      dailyResearch: withEnergy({
        ...energy,
        value: 107.03,
        asOf: "2026-11-03",
      }),
    },
    "a-share:cyclical",
  );
  const compact = screen.getByRole("article", { name: brent.label });
  expect(compact).toHaveTextContent("92.14 美元/桶");
  expect(screen.queryByText("107.030 美元/桶")).not.toBeInTheDocument();
  await full(brent.label);
  const detail = screen.getByRole("region", { name: `${brent.label}证据详情` });
  expect(
    within(detail).getByRole("img", { name: `${brent.label} 历史观察` }),
  ).toBeVisible();
  expect(detail).toHaveTextContent("92.14 美元/桶");
  await userEvent.click(within(compact).getByText(/其他来源与口径/));
  expect(
    within(compact).getByText(/报告时点快照.*2026年11月3日/),
  ).toBeVisible();
  expect(within(compact).getByText("107.030 美元/桶")).toBeVisible();
});

it.each([
  [null, "2026-10-15", /前次观察缺少有效数值/],
  [70.1, "bad-date", /观察日期无效/],
  [70.1, "2026-10-17", /前次观察应早于当前观察/],
] as const)(
  "explains why energy with previous value %s and date %s cannot form a chart",
  async (previousValue, previousDate, reason) => {
    show(
      {
        state: "READY",
        items: [],
        dailyResearch: withEnergy({ ...energy, previousValue, previousDate }),
      },
      "a-share:cyclical",
    );
    await full("布伦特原油");
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
    expect(screen.getByText(reason)).toBeInTheDocument();
  },
);

const market = (indexId: string, label: string): MarketEvidence => ({
  indexId,
  label,
  state: "PARTIAL",
  asOf: "2026-10-16",
  historyQuality: "CONFLICT",
  trendWindow: { start: "2025-10-01", end: "2026-10-16", sampleCount: 250 },
  valuation: {
    state: "PARTIAL",
    pe: {
      state: "INSUFFICIENT",
      latest: 13.2,
      sampleCount: 1,
      sourceUri: "https://example.org/pe",
    },
  },
  trend: {
    state: "READY",
    ma200: 3900,
    distanceMA200: -0.01,
    momentum63: -0.02,
  },
  risk: { state: "UNKNOWN" },
  earnings: { state: "UNKNOWN" },
  missingEvidence: ["企业盈利"],
  sourceUri: "https://example.org/index",
});
it("puts only the selected broad index trend and independent PE ahead of macro evidence", async () => {
  show(
    {
      state: "READY",
      items: [macro("PMI")],
      marketEvidence: [market("hs300", "沪深300"), market("csi500", "中证500")],
    },
    "a-share:broad",
    "csi500",
  );
  const core = screen.getByRole("region", { name: "核心指标" });
  expect(within(core).getAllByRole("article")[0]).toHaveAccessibleName(
    "中证500价格趋势",
  );
  expect(within(core).getAllByRole("article")[1]).toHaveAccessibleName(
    "中证500PE",
  );
  expect(within(core).queryByText(/沪深300/)).not.toBeInTheDocument();
  expect(within(core).getByText(/相对MA200：-1%/)).toBeInTheDocument();
  expect(within(core).getByText(/PE倍数为独立事实/)).toBeInTheDocument();
  await full("中证500价格趋势");
  expect(screen.getByText(/250 个实际样本/)).toBeInTheDocument();
  expect(screen.getByText(/当前窗口不代表完整历史已核验/)).toBeInTheDocument();
  expect(screen.queryByRole("img")).not.toBeInTheDocument();
});

it("explains genuinely missing PPI history instead of mounting an empty chart", async () => {
  show({ state: "READY", items: [{ ...macro("PPI_YOY"), history: [] }] });
  await full("PPI同比");
  expect(screen.queryByRole("img")).not.toBeInTheDocument();
  expect(screen.getByText(/历史序列尚未采集/)).toBeInTheDocument();
});

it("never promotes stale but conflicted or unverified values into collected primary evidence", async () => {
  show({
    state: "STALE",
    items: [
      { ...macro("PPI_YOY"), state: "STALE", valueVerification: "CONFLICT" },
      { ...macro("CPI_YOY"), state: "STALE", valueVerification: "PENDING" },
    ],
  });
  expect(
    within(screen.getByRole("region", { name: "核心指标" })).queryByRole(
      "article",
    ),
  ).not.toBeInTheDocument();
  await open("待补充数据项 · 2 项");
  expect(screen.getByText(/PPI同比.*证据冲突/)).toBeInTheDocument();
  expect(screen.getByText(/CPI_YOY.*待核对/)).toBeInTheDocument();
});

it("keeps the selected indicator identity when input ordering changes", async () => {
  const first = macro("PPI_YOY"),
    second = macro("PMI");
  const data: OpportunityContext = { state: "READY", items: [first, second] };
  const rerender = show(data);
  await full("PPI同比");
  rerender({ ...data, items: [second, first] });
  expect(
    screen.getByRole("img", { name: "PPI同比 历史走势" }),
  ).toBeInTheDocument();
  expect(
    screen.getByRole("button", { name: "查看制造业 PMI完整证据" }),
  ).toHaveAttribute("aria-expanded", "false");
});

it("keeps the actual permission reason beside an unavailable series", async () => {
  show({
    state: "READY",
    items: [],
    series: [{ ...series("DXY"), value: null, state: "PERMISSION_REQUIRED" }],
  });
  await open("待补充数据项 · 1 项");
  expect(screen.getByText(/DXY.*需要来源授权/)).toBeInTheDocument();
});

it.each([
  [[{ asOf: "bad-date", value: 3.8 }], /观察日期无效/],
  [[{ asOf: "2026-08-01", value: Number.NaN }], /观察数值无效/],
  [[{ asOf: "2026-08-01", value: 3.8, state: "CONFLICT" }], /冲突或不可用观察/],
] as const)(
  "explains unusable PPI history without misreporting it as uncollected",
  async (history, reason) => {
    show({
      state: "READY",
      items: [{ ...macro("PPI_YOY"), history: [...history] }],
    });
    await full("PPI同比");
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
    expect(screen.getByText(reason)).toBeInTheDocument();
  },
);
