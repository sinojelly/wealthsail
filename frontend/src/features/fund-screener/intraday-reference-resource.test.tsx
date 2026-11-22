import { act, cleanup, render, renderHook } from "@testing-library/react";
import * as api from "../../api/intraday-references";
import { useIntradayReference } from "./intraday-reference-resource";
import {
  intradayBatch,
  intradayItem,
  reportTime,
} from "./intraday-reference.test-data";

vi.mock("../../api/intraday-references", () => ({
  getIntradayReferences: vi.fn(),
  refreshIntradayReferences: vi.fn(),
}));

const code = "024194";
const get = vi.mocked(api.getIntradayReferences);
const post = vi.mocked(api.refreshIntradayReferences);

function after(seconds: number) {
  return new Date(Date.now() + seconds * 1000).toISOString();
}

async function tick(ms = 0) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

function Quote({ code }: { code: string }) {
  const { item } = useIntradayReference(code);
  return <output>{item?.fundCode}</output>;
}

let hidden = false;

beforeEach(() => {
  vi.resetAllMocks();
  vi.useFakeTimers();
  vi.setSystemTime(new Date(reportTime));
  hidden = false;
  vi.spyOn(document, "visibilityState", "get").mockImplementation(() =>
    hidden ? "hidden" : "visible",
  );
  get.mockImplementation(async (codes) =>
    intradayBatch(
      codes.map((value) => intradayItem(value)),
      { serverNow: after(0) },
    ),
  );
  post.mockImplementation(async (codes) =>
    intradayBatch(
      codes.map((value) => intradayItem(value)),
      { serverNow: after(0) },
    ),
  );
});

afterEach(async () => {
  cleanup();
  await tick();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

it("coalesces duplicate active codes and splits an initial read into at most 32 funds", async () => {
  const codes = [
    code,
    code,
    ...Array.from({ length: 32 }, (_, index) => String(index).padStart(6, "0")),
  ];
  render(codes.map((value, i) => <Quote key={i} code={value} />));
  await tick();
  const batches = get.mock.calls.map(([fundCodes]) => fundCodes);
  expect(batches.map((batch) => batch.length)).toEqual([32, 1]);
  expect(batches.flat().filter((value) => value === code)).toEqual([code]);
  expect(post).not.toHaveBeenCalled();
});

it("reads first and posts only once the server's refresh time has arrived", async () => {
  get.mockResolvedValueOnce(
    intradayBatch([
      intradayItem(code, { refreshAllowed: true, nextRefreshAt: after(5) }),
    ]),
  );
  const { result } = renderHook(() => useIntradayReference(code));
  await tick(4_999);
  expect(get).toHaveBeenCalledTimes(1);
  expect(post).not.toHaveBeenCalled();
  await tick(1);
  expect(post).toHaveBeenCalledExactlyOnceWith([code], expect.any(AbortSignal));
  expect(result.current.item?.fundCode).toBe(code);
});

it("fetches the first quote when a mapped fund has refresh permission but no stored quote", async () => {
  get.mockResolvedValueOnce(
    intradayBatch([
      intradayItem(code, {
        reference: null,
        refreshStatus: "UNAVAILABLE",
        refreshAllowed: true,
        nextRefreshAt: reportTime,
      }),
    ]),
  );
  renderHook(() => useIntradayReference(code));
  await tick(1);
  expect(post).toHaveBeenCalledExactlyOnceWith([code], expect.any(AbortSignal));
});

it("rechecks an expired server cooldown by GET before posting", async () => {
  get.mockResolvedValueOnce(
    intradayBatch([
      intradayItem(code, {
        refreshStatus: "COOLDOWN",
        refreshAllowed: false,
        nextRefreshAt: after(25),
      }),
    ]),
  );
  get.mockImplementationOnce(async () =>
    intradayBatch(
      [
        intradayItem(code, {
          refreshAllowed: true,
        }),
      ],
      { serverNow: after(0) },
    ),
  );
  renderHook(() => useIntradayReference(code));
  await tick(24_999);
  expect(post).not.toHaveBeenCalled();
  await tick(2);
  expect(get).toHaveBeenCalledTimes(2);
  expect(post).toHaveBeenCalledTimes(1);
});

it("uses a 30 second default refresh interval after a successful in-session POST", async () => {
  const response = async () =>
    intradayBatch([intradayItem(code, { refreshAllowed: true })], {
      serverNow: after(0),
    });
  get.mockImplementation(response);
  post.mockImplementation(response);
  renderHook(() => useIntradayReference(code));
  await tick(1);
  expect(post).toHaveBeenCalledTimes(1);
  await tick(29_999);
  expect(post).toHaveBeenCalledTimes(2);
});

it("pauses while hidden, merges visibility recovery with focus and stops after unmount", async () => {
  const view = renderHook(() => useIntradayReference(code));
  await tick();
  hidden = true;
  document.dispatchEvent(new Event("visibilitychange"));
  await tick(120_000);
  window.dispatchEvent(new Event("focus"));
  await tick();
  expect(get).toHaveBeenCalledTimes(1);

  hidden = false;
  document.dispatchEvent(new Event("visibilitychange"));
  await tick();
  window.dispatchEvent(new Event("focus"));
  await tick();
  expect(get).toHaveBeenCalledTimes(2);
  view.unmount();
  await tick(120_000);
  window.dispatchEvent(new Event("focus"));
  await tick();
  expect(get).toHaveBeenCalledTimes(2);
});

it("wakes with GET at the next session and rechecks the server's permission", async () => {
  get.mockResolvedValueOnce(
    intradayBatch([intradayItem(code)], {
      marketSession: "LUNCH_BREAK",
      nextSessionAt: after(20),
    }),
  );
  get.mockImplementationOnce(async () =>
    intradayBatch([intradayItem(code, { refreshAllowed: true })], {
      serverNow: after(0),
    }),
  );
  renderHook(() => useIntradayReference(code));
  await tick(19_999);
  expect(get).toHaveBeenCalledTimes(1);
  expect(post).not.toHaveBeenCalled();
  await tick(2);
  expect(get).toHaveBeenCalledTimes(2);
  expect(post).toHaveBeenCalledTimes(1);
});

it("only checks an unknown calendar by GET at most once a minute", async () => {
  get.mockImplementation(async () =>
    intradayBatch([intradayItem(code, { refreshAllowed: true })], {
      marketSession: "CALENDAR_UNKNOWN",
      serverNow: after(0),
    }),
  );
  renderHook(() => useIntradayReference(code));
  await tick(59_999);
  window.dispatchEvent(new Event("focus"));
  await tick();
  expect(get).toHaveBeenCalledTimes(1);
  await tick(1);
  expect(get).toHaveBeenCalledTimes(2);
  expect(post).not.toHaveBeenCalled();
});

it("polls a refresh in progress using GET for no more than ten seconds", async () => {
  get.mockImplementation(async () =>
    intradayBatch(
      [
        intradayItem(code, {
          refreshAllowed: true,
          refreshStatus: "IN_PROGRESS",
        }),
      ],
      {
        serverNow: after(0),
      },
    ),
  );
  renderHook(() => useIntradayReference(code));
  await tick(10_000);
  const count = get.mock.calls.length;
  expect(count).toBeGreaterThan(1);
  await tick(11_000);
  expect(get).toHaveBeenCalledTimes(count);
  expect(post).not.toHaveBeenCalled();
});

it.each([
  new Error("offline"),
  Object.assign(new Error("Too many requests"), { status: 429 }),
])(
  "retains the source timestamp and blocks further POSTs during the failure cooldown",
  async (failure) => {
    get.mockResolvedValueOnce(
      intradayBatch([intradayItem(code, { refreshAllowed: true })]),
    );
    post.mockRejectedValueOnce(failure);
    const { result } = renderHook(() => useIntradayReference(code));
    await tick(1);
    expect(result.current.failed).toBe(true);
    expect(result.current.item?.reference?.quoteAsOf).toBe(
      "2026-11-20T09:58:24+08:00",
    );
    act(() => result.current.refresh());
    window.dispatchEvent(new Event("focus"));
    await tick(30_000);
    expect(get).toHaveBeenCalledTimes(1);
    expect(post).toHaveBeenCalledTimes(1);
  },
);

it("reads again after the error cooldown and resumes a newly permitted refresh without focus", async () => {
  const noQuote = () =>
    intradayBatch(
      [intradayItem(code, { reference: null, refreshAllowed: true })],
      {
        serverNow: after(0),
      },
    );
  get.mockImplementation(async () => noQuote());
  post.mockRejectedValueOnce(new Error("offline"));
  const { result } = renderHook(() => useIntradayReference(code));
  await tick(59_999);
  expect(get).toHaveBeenCalledTimes(1);
  expect(post).toHaveBeenCalledTimes(1);
  expect(result.current.failed).toBe(true);
  await tick(2);
  expect(get).toHaveBeenCalledTimes(2);
  expect(post).toHaveBeenCalledTimes(2);
  expect(result.current.failed).toBe(false);
  expect(result.current.item?.reference?.changePct).toBe("1.25");
});
