import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import OperationQuickTable from "./components/OperationQuickTable";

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
