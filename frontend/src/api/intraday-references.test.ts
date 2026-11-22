import {
  getIntradayReferences,
  refreshIntradayReferences,
  refreshIntradayMappings,
} from "./intraday-references";

afterEach(() => vi.unstubAllGlobals());

it("reads and refreshes the same normalized fund codes through the separate endpoints", async () => {
  const data = {
    serverNow: "2026-11-20T10:00:00+08:00",
    marketSession: "CONTINUOUS",
    marketTradeDate: "2026-11-20",
    nextSessionAt: null,
    items: [],
  };
  const fetcher = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(
    async () => new Response(JSON.stringify({ data, meta: {} })),
  );
  vi.stubGlobal("fetch", fetcher);
  const { signal } = new AbortController();
  const codes = ["024194", "000001", "024194"];

  await expect(getIntradayReferences(codes, signal)).resolves.toEqual(data);
  await expect(refreshIntradayReferences(codes, signal)).resolves.toEqual(data);
  await expect(refreshIntradayMappings(codes, signal)).resolves.toEqual(data);
  expect(fetcher).toHaveBeenNthCalledWith(
    1,
    "/api/v1/funds/intraday-references?codes=000001%2C024194",
    expect.objectContaining({ signal: expect.any(AbortSignal) }),
  );
  expect(fetcher.mock.calls[0][1].method ?? "GET").toBe("GET");
  expect(fetcher).toHaveBeenNthCalledWith(
    2,
    "/api/v1/funds/intraday-references/refresh",
    expect.objectContaining({
      method: "POST",
      body: '{"fundCodes":["000001","024194"]}',
      signal: expect.any(AbortSignal),
    }),
  );
  expect(fetcher).toHaveBeenNthCalledWith(
    3,
    "/api/v1/funds/intraday-references/mappings/refresh",
    expect.objectContaining({
      method: "POST",
      body: '{"fundCodes":["000001","024194"]}',
      signal: expect.any(AbortSignal),
    }),
  );
});
