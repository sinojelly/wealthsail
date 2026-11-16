import { frozenPlan } from "./personal-funds.test-data";
import type { TodayFund } from "./today-action-board";
import { todayFundReading } from "./today-fund-reading";

it("keeps usable industry fundamentals in the card and moves other funds and audit text to the source disclosure", () => {
  const contaminated =
    "旧报告未执行产业周期反方核查，等待本轮研究补齐。004432左轨entryReady成立，铜铝回落不能当稀土盈利催化。" +
    "161726、0067565011040等待升级READY。";
  const valid = "稀土磁材订单连续回升，交付量增加100000吨。";
  const fund: TodayFund = {
    key: "011035",
    code: "011035",
    name: "稀土基金",
    plans: [frozenPlan("011035")],
    origins: [],
    insights: [{ title: "稀土研究", thesis: contaminated + valid }],
    priority: { rank: 4, distance: 9, expanded: false, label: "观望", percentile: 55, tone: "neutral" },
  };
  const result = todayFundReading(fund);
  expect(result.industry).toBe(valid);
  expect(result.audit).toEqual([contaminated + valid]);
});
