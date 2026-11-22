import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import OperationQuickTable from "./components/OperationQuickTable";
import { frozenPlan } from "./personal-funds.test-data";
import * as intraday from "../../api/intraday-references";
import { intradayBatch, intradayItem } from "./intraday-reference.test-data";

it("shows the first five complete rows and lets keyboard users open any additional fund", async () => {
  const rows = Array.from({ length: 7 }, (_, index) => ({
    id: `fund-${index}`,
    name: `第${index + 1}只基金`,
    code: String(index).padStart(6, "0"),
    status: "接近买区",
    holdingReturnPct: index === 6 ? "20.88" : null,
    advice: "观察价格是否落入参考买区",
  }));
  const onSelect = vi.fn();
  render(<OperationQuickTable rows={rows} onSelect={onSelect} />);

  const table = screen.getByRole("table", { name: "今日操作速览" });
  expect(within(table).getAllByRole("row")).toHaveLength(6);
  expect(within(table).queryByRole("row", { name: /第7只基金/ })).toBeNull();
  const toggle = screen.getByRole("button", { name: "查看全部 7 只" });
  expect(toggle).toHaveAttribute("aria-expanded", "false");
  expect(toggle).toHaveAttribute("aria-controls", table.id);
  await userEvent.click(toggle);
  expect(within(table).getAllByRole("row")).toHaveLength(8);
  const lastRow = within(table).getByRole("row", { name: /第7只基金/ });
  expect(within(lastRow).getByText("+20.88%")).toHaveClass(
    "op-operation-quick-number",
  );
  within(lastRow).getByRole("button").focus();
  await userEvent.keyboard("{Enter}");
  expect(onSelect).toHaveBeenCalledExactlyOnceWith("fund-6");

  await userEvent.click(screen.getByRole("button", { name: "收起至前 5 只" }));
  expect(within(table).getAllByRole("row")).toHaveLength(6);
});

it.each([
  { value: "1.25", text: "+1.25%", tone: "up" },
  { value: "-0.38", text: "-0.38%", tone: "down" },
  { value: "0", text: "0.00%", tone: "flat" },
])(
  "shows the NAV date and its $tone daily return beside the NAV",
  ({ value, text, tone }) => {
    const plan = frozenPlan("000001");
    plan.currentChangePct = "99";
    render(
      <OperationQuickTable
        rows={[
          {
            id: "one",
            code: "000001",
            name: "示例基金",
            status: "接近买区",
            plan,
            currentNav: "1.25",
            currentNavAsOf: "2026-11-16",
            currentChangePct: value,
            advice: "观察",
          },
        ]}
        onSelect={() => {}}
      />,
    );
    const row = screen.getByRole("row", { name: /示例基金/ });
    const change = within(row).getByLabelText("净值当日涨跌幅");
    expect(change).toHaveTextContent(text);
    expect(change).toHaveClass(`op-nav-change-${tone}`);
    expect(change.closest("td")).toHaveTextContent("1.2500");
    expect(change.closest("td")).toHaveTextContent("2026-11-16");
    expect(
      screen.getByRole("columnheader", { name: /已披露净值.*该日涨跌/ }),
    ).toBeVisible();
  },
);

it("shows independent three-day and weekly returns in recent mode, including unavailable data", () => {
  render(
    <OperationQuickTable
      returnView="recent"
      rows={[
        {
          id: "one",
          code: "000001",
          name: "示例基金",
          status: "接近买区",
          advice: "观察",
          holdingReturnPct: "88",
          currentChangePct: null,
          recentChanges: { threeDayPct: 2.5, weekPct: -1.25 },
        },
        {
          id: "two",
          code: "000002",
          name: "缺资料基金",
          status: "接近买区",
          advice: "观察",
        },
      ]}
      onSelect={() => {}}
    />,
  );
  expect(
    screen.getByRole("columnheader", { name: "最近涨跌情况" }),
  ).toBeVisible();
  expect(
    screen.queryByRole("columnheader", { name: "我的持仓盈亏" }),
  ).toBeNull();
  const row = screen.getByRole("row", { name: /示例基金/ });
  expect(within(row).getByLabelText("近3天涨跌幅")).toHaveTextContent("+2.50%");
  expect(within(row).getByLabelText("近1周涨跌幅")).toHaveTextContent("-1.25%");
  expect(row).not.toHaveTextContent("88.00%");
  const missing = screen.getByRole("row", { name: /缺资料基金/ });
  expect(within(missing).getByLabelText("近3天涨跌幅")).toHaveTextContent("—");
  expect(within(missing).getByLabelText("近1周涨跌幅")).toHaveTextContent("—");
});

it("does not reuse a plan daily change when the NAV was explicitly replaced", () => {
  const plan = frozenPlan("000001");
  plan.currentChangePct = "99";
  render(
    <OperationQuickTable
      rows={[
        {
          id: "one",
          code: "000001",
          name: "示例基金",
          status: "接近买区",
          advice: "观察",
          plan,
          currentNav: "1.25",
          currentChangePct: null,
        },
      ]}
      onSelect={() => {}}
    />,
  );
  expect(screen.getByLabelText("净值当日涨跌幅")).toHaveTextContent("—");
});

it("requests only visible quick-table rows until the list is expanded", async () => {
  const get = vi
    .spyOn(intraday, "getIntradayReferences")
    .mockImplementation(async (codes) =>
      intradayBatch(codes.map((code) => intradayItem(code))),
    );
  try {
    const rows = Array.from({ length: 7 }, (_, index) => ({
      id: String(index),
      code: String(100001 + index),
      name: `示例基金 ${index}`,
      status: "接近买区",
      advice: "观察",
    }));
    render(<OperationQuickTable rows={rows} onSelect={() => {}} />);
    expect(
      screen.getByRole("columnheader", { name: "盘中参考" }),
    ).toBeVisible();
    expect(await screen.findAllByText("+1.25%")).toHaveLength(5);
    expect(get.mock.calls.map(([codes]) => codes)).toEqual([
      ["100001", "100002", "100003", "100004", "100005"],
    ]);
    await userEvent.click(
      screen.getByRole("button", { name: "查看全部 7 只" }),
    );
    await waitFor(() => expect(screen.getAllByText("+1.25%")).toHaveLength(7));
    expect(get.mock.lastCall?.[0]).toEqual(["100006", "100007"]);
  } finally {
    get.mockRestore();
  }
});
