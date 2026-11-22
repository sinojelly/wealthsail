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
  refreshIntradayMappings: vi.fn(),
}));

const code = "024194";
const get = vi.mocked(api.getIntradayReferences);
const post = vi.mocked(api.refreshIntradayReferences);
const map = vi.mocked(api.refreshIntradayMappings);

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

it.each(["NON_TRADING_DAY", "CALENDAR_UNKNOWN"])(
  "requests an allowed missing reference mapping during %s without fetching quotes",
  async (marketSession) => {
    get.mockResolvedValueOnce(
      intradayBatch(
        [
          intradayItem(code, {
            mapping: null,
            reference: null,
            mappingLookup: {
              status: "NOT_REQUESTED",
              refreshAllowed: true,
              nextCheckAt: null,
              reasonCode: null,
            },
          }),
        ],
        { marketSession },
      ),
    );
    map.mockResolvedValueOnce(
      intradayBatch(
        [
          intradayItem(code, {
            mapping: null,
            reference: null,
            mappingLookup: {
              status: "PENDING",
              refreshAllowed: false,
              nextCheckAt: null,
              reasonCode: null,
            },
          }),
        ],
        { marketSession },
      ),
    );
    render(
      <>
        <Quote code={code} />
        <Quote code={code} />
      </>,
    );
    await tick();
    expect(map).toHaveBeenCalledExactlyOnceWith(
      [code],
      expect.any(AbortSignal),
    );
    expect(post).not.toHaveBeenCalled();
  },
);

it("polls a queued mapping for ten seconds then returns to minute checks without enqueueing it again", async () => {
  const nextCheckAt = after(30);
  const pending = () =>
    intradayBatch(
      [
        intradayItem(code, {
          mapping: null,
          reference: null,
          mappingLookup: {
            status: "FETCHING",
            refreshAllowed: false,
            nextCheckAt,
            reasonCode: null,
          },
        }),
      ],
      {
        marketSession: "NON_TRADING_DAY",
        serverNow: after(0),
        nextSessionAt: after(3600),
      },
    );
  get.mockImplementation(async () => pending());
  renderHook(() => useIntradayReference(code));
  await tick(10_000);
  expect(get).toHaveBeenCalledTimes(6);
  await tick(59_999);
  expect(get).toHaveBeenCalledTimes(6);
  await tick(1);
  expect(get).toHaveBeenCalledTimes(7);
  expect(map).not.toHaveBeenCalled();
  expect(post).not.toHaveBeenCalled();
});

it("does not infer permission to discover an absent mapping from legacy responses", async () => {
  get.mockResolvedValueOnce(
    intradayBatch([intradayItem(code, { mapping: null, reference: null })]),
  );
  renderHook(() => useIntradayReference(code));
  await tick();
  expect(map).not.toHaveBeenCalled();
});

it("keeps an existing mapped quote on its ordinary refresh cadence while its metadata lookup is pending", async () => {
  const nextRefreshAt = after(3);
  get.mockImplementation(async () =>
    intradayBatch(
      [
        intradayItem(code, {
          refreshAllowed: true,
          nextRefreshAt,
          mappingLookup: {
            status: "PENDING",
            refreshAllowed: false,
            nextCheckAt: null,
            reasonCode: null,
          },
        }),
      ],
      { serverNow: after(0) },
    ),
  );
  renderHook(() => useIntradayReference(code));
  await tick(3_000);
  expect(post).toHaveBeenCalledExactlyOnceWith([code], expect.any(AbortSignal));
  expect(map).not.toHaveBeenCalled();
});

it("does not immediately enqueue mapping twice when a response still carries the prior permission", async () => {
  const unmapped = (refreshAllowed: boolean) =>
    intradayBatch(
      [
        intradayItem(code, {
          mapping: null,
          reference: null,
          mappingLookup: {
            status: refreshAllowed ? "NOT_REQUESTED" : "PENDING",
            refreshAllowed,
            nextCheckAt: null,
            reasonCode: null,
          },
        }),
      ],
      { marketSession: "NON_TRADING_DAY", serverNow: after(0) },
    );
  get.mockImplementation(async () => unmapped(true));
  map.mockResolvedValueOnce(unmapped(true));
  map.mockImplementation(async () => unmapped(false));
  renderHook(() => useIntradayReference(code));
  await tick();
  expect(map).toHaveBeenCalledTimes(1);
});

it("rechecks mapping retry permission at the server's next check time", async () => {
  const nextCheckAt = after(4);
  get.mockResolvedValueOnce(
    intradayBatch(
      [
        intradayItem(code, {
          mapping: null,
          reference: null,
          mappingLookup: {
            status: "RETRY",
            refreshAllowed: false,
            nextCheckAt,
            reasonCode: "PROVIDER_UNAVAILABLE",
          },
        }),
      ],
      { marketSession: "NON_TRADING_DAY" },
    ),
  );
  get.mockImplementationOnce(async () =>
    intradayBatch(
      [
        intradayItem(code, {
          mapping: null,
          reference: null,
          mappingLookup: {
            status: "RETRY",
            refreshAllowed: true,
            nextCheckAt,
            reasonCode: "PROVIDER_UNAVAILABLE",
          },
        }),
      ],
      { marketSession: "NON_TRADING_DAY", serverNow: after(0) },
    ),
  );
  map.mockImplementationOnce(async () =>
    intradayBatch([intradayItem(code)], {
      marketSession: "NON_TRADING_DAY",
      serverNow: after(0),
    }),
  );
  renderHook(() => useIntradayReference(code));
  await tick(3_999);
  expect(map).not.toHaveBeenCalled();
  await tick(1);
  expect(get).toHaveBeenCalledTimes(2);
  expect(map).toHaveBeenCalledTimes(1);
});

it("keeps an existing quote eligible when only the mapping enqueue endpoint fails", async () => {
  const nextRefreshAt = after(5);
  get.mockImplementation(async () =>
    intradayBatch(
      [
        intradayItem(code, {
          refreshAllowed: true,
          nextRefreshAt,
          mappingLookup: {
            status: "READY",
            refreshAllowed: true,
            nextCheckAt: null,
            reasonCode: null,
          },
        }),
      ],
      { serverNow: after(0) },
    ),
  );
  map.mockRejectedValueOnce(new Error("mapping endpoint unavailable"));
  const { result } = renderHook(() => useIntradayReference(code));
  await tick(1);
  expect(result.current.item?.reference?.changePct).toBe("1.25");
  await tick(4_999);
  expect(post).toHaveBeenCalledTimes(1);
  expect(map).toHaveBeenCalledTimes(1);
});
