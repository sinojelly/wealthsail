import type { FundNavHistory } from "../../api/funds";
import { finitePrice } from "./quantitative-position";

export function recentNavChanges(
  points: FundNavHistory["points"],
  currentNav: string | number | null | undefined,
  asOf: string | null | undefined,
): {
  threeDayPct: number | null;
  weekPct: number | null;
} {
  const unavailable = { threeDayPct: null, weekPct: null };
  const current = finitePrice(currentNav);
  const date = asOf?.slice(0, 10);
  if (current == null || !date) return unavailable;
  const byDate = new Map<string, number>();
  for (const point of points) {
    const nav = finitePrice(point.unitNav);
    if (
      nav != null &&
      /^\d{4}-\d{2}-\d{2}$/.test(point.date) &&
      point.date <= date
    )
      byDate.set(point.date, nav);
  }
  const history = [...byDate].sort(([a], [b]) => a.localeCompare(b));
  const last = history.at(-1);
  // The curve and displayed NAV must end at the same observation.
  if (!last || last[0] !== date || last[1].toFixed(4) !== current.toFixed(4))
    return unavailable;
  const change = (days: number) => {
    const base = history.at(-days - 1)?.[1];
    return base == null ? null : (last[1] / base - 1) * 100;
  };
  return { threeDayPct: change(3), weekPct: change(5) };
}
