import { fireEvent, render, screen } from "@testing-library/react";
import * as api from "../../../api/intraday-references";
import { intradayBatch, intradayItem } from "../intraday-reference.test-data";
import FundIntradayReference from "./FundIntradayReference";

vi.mock("../../../api/intraday-references", () => ({
  getIntradayReferences: vi.fn(),
  refreshIntradayReferences: vi.fn(),
}));

const get = vi.mocked(api.getIntradayReferences);
const code = "024194";

beforeEach(() => vi.resetAllMocks());

it.each([
  ["1.25", "+1.25%", "up"],
  ["-0.38", "-0.38%", "down"],
  ["0", "0.00%", "flat"],
  [null, "—", "missing"],
])(
  "renders the actual source percentage and $2 tone for $0",
  async (changePct, text, tone) => {
    const item = intradayItem(code);
    item.reference!.changePct = changePct;
    get.mockResolvedValue(intradayBatch([item]));
    render(<FundIntradayReference code={code} />);
    const change = await screen.findByLabelText("盘中参考涨跌幅");
    expect(change).toHaveTextContent(text);
    expect(change).toHaveClass(`op-intraday-change-${tone}`);
  },
);

it("identifies the reference target, quote provider, time and stale closing data", async () => {
  const item = intradayItem(code);
  item.reference!.quality = "STALE";
  get.mockResolvedValue(intradayBatch([item], { marketSession: "CLOSED" }));
  const onRowSelect = vi.fn();
  render(
    <div onClick={onRowSelect}>
      <FundIntradayReference code={code} />
    </div>,
  );
  expect(await screen.findByText(/医疗ETF.*512170/)).toBeVisible();
  const source = screen.getByRole("link", { name: "示例行情" });
  expect(source).toHaveAttribute("href", "https://example.org/quotes/512170");
  expect(screen.getByRole("link", { name: "映射来源" })).toHaveAttribute(
    "href",
    "https://example.org/fund-mapping",
  );
  expect(screen.getByText(/2026年11月20日 09:58/)).toHaveAttribute(
    "datetime",
    "2026-11-20T09:58:24+08:00",
  );
  expect(screen.getByText(/休市.*陈旧/)).toBeVisible();
  fireEvent.click(source);
  expect(onRowSelect).not.toHaveBeenCalled();
});

it("communicates missing mapping and an unknown market session without showing zero", async () => {
  const item = intradayItem(code, { mapping: null, reference: null });
  get.mockResolvedValue(
    intradayBatch([item], { marketSession: "UNKNOWN_ENUM" }),
  );
  render(<FundIntradayReference code={code} />);
  expect(await screen.findByText(/暂无参考对象/)).toBeVisible();
  expect(screen.getByText(/交易时段待确认/)).toBeVisible();
  expect(screen.queryByText("0.00%")).toBeNull();
});

it("checks the server when the user requests a detail update and keeps the button out of compact rows", async () => {
  const item = intradayItem(code);
  const updated = intradayItem(code);
  updated.reference!.changePct = "-0.25";
  get.mockResolvedValueOnce(intradayBatch([item]));
  get.mockResolvedValueOnce(intradayBatch([updated]));
  render(
    <>
      <FundIntradayReference code={code} />
      <FundIntradayReference code={code} compact />
    </>,
  );
  expect(await screen.findAllByText("+1.25%")).toHaveLength(2);
  fireEvent.click(screen.getByRole("button", { name: "检查更新" }));
  expect(await screen.findAllByText("-0.25%")).toHaveLength(2);
  expect(get).toHaveBeenCalledTimes(2);
  expect(api.refreshIntradayReferences).not.toHaveBeenCalled();
});

it.each(["PROVIDER_TIMEOUT", "PROVIDER_UNAVAILABLE"])(
  "shows the server's %s refresh failure and cooldown alongside the retained quote",
  async (reasonCode) => {
    get.mockResolvedValue(
      intradayBatch([
        intradayItem(code, {
          refreshStatus: "COOLDOWN",
          reasonCodes: [reasonCode],
        }),
      ]),
    );
    render(
      <>
        <FundIntradayReference code={code} />
        <FundIntradayReference code={code} compact />
      </>,
    );
    expect(await screen.findAllByText("+1.25%")).toHaveLength(2);
    expect(
      screen.getAllByText(/更新失败，保留上次行情.*刷新冷却中/),
    ).toHaveLength(2);
    expect(screen.getAllByText(/2026年11月20日 09:58/)).toHaveLength(2);
  },
);

it("distinguishes an index fallback from the unavailable target ETF in both display modes", async () => {
  const item = intradayItem(code, {
    reasonCodes: ["ETF_UNAVAILABLE_INDEX_REFERENCE"],
  });
  Object.assign(item.reference!, {
    metricKind: "INDEX_PRICE_RETURN",
    symbol: "000300",
    name: "沪深300",
  });
  get.mockResolvedValue(intradayBatch([item]));
  render(
    <>
      <FundIntradayReference code={code} />
      <FundIntradayReference code={code} compact />
    </>,
  );
  expect(await screen.findAllByText(/指数涨跌参考/)).toHaveLength(2);
  expect(screen.getAllByText(/沪深300.*000300/)).toHaveLength(2);
  expect(screen.getAllByText(/目标 ETF 行情不可用/)).toHaveLength(2);
});

it("shows a mapped fund with a source pending acceptance as unavailable", async () => {
  get.mockResolvedValue(
    intradayBatch([
      intradayItem(code, {
        reference: null,
        refreshStatus: "UNAVAILABLE",
        reasonCodes: ["SOURCE_NOT_ACCEPTED"],
      }),
    ]),
  );
  render(
    <>
      <FundIntradayReference code={code} />
      <FundIntradayReference code={code} compact />
    </>,
  );
  expect(await screen.findAllByText(/行情源待验收/)).toHaveLength(2);
  expect(screen.queryByText("0.00%")).toBeNull();
});
