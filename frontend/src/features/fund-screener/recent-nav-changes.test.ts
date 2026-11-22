import { recentNavChanges } from "./recent-nav-changes";

const points = [
  { date: "2026-11-09", unitNav: "1.00" },
  { date: "2026-11-10", unitNav: "1.04" },
  { date: "2026-11-11", unitNav: "1.10" },
  { date: "2026-11-12", unitNav: "1.08" },
  { date: "2026-11-13", unitNav: "1.05" },
  { date: "2026-11-16", unitNav: "1.10" },
];

it("compounds three and five NAV days across a weekend instead of adding daily percentages", () => {
  const changes = recentNavChanges(points, "1.10", "2026-11-16");
  expect(changes.threeDayPct).toBe(0);
  expect(changes.weekPct).toBeCloseTo(10);
});

it("ignores future, duplicate and invalid observations without mutating the history", () => {
  const input = [
    ...[...points].reverse(),
    points[1],
    { date: "2026-11-17", unitNav: "99" },
    { date: "2026-11-15", unitNav: "NaN" },
    { date: "2026-11-14", unitNav: "0" },
  ];
  const original = [...input];
  expect(recentNavChanges(input, "1.10", "2026-11-16").weekPct).toBeCloseTo(10);
  expect(input).toEqual(original);
});

it("leaves unavailable periods empty and never attaches old returns to a newer NAV", () => {
  const short = recentNavChanges(points.slice(-2), "1.10", "2026-11-16");
  expect(short.threeDayPct).toBeNull();
  expect(short.weekPct).toBeNull();
  for (const [nav, date] of [
    ["1.11", "2026-11-16"],
    ["1.10", "2026-11-17"],
    [null, "2026-11-16"],
  ]) {
    expect(recentNavChanges(points, nav, date)).toEqual({
      threeDayPct: null,
      weekPct: null,
    });
  }
});
