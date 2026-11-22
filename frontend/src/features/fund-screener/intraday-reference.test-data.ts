import type {
  IntradayReferenceBatch,
  IntradayReferenceItem,
} from "../../api/intraday-references";

export const reportTime = "2026-11-20T10:00:00+08:00";

export function intradayItem(
  fundCode: string,
  patch: Partial<IntradayReferenceItem> = {},
): IntradayReferenceItem {
  const mapping = {
    relationKind: "SAME_FUND_ETF",
    market: "SSE",
    symbol: "512170",
    name: "医疗ETF",
    sourceUri: "https://example.org/fund-mapping",
    mappingVersion: "v1",
  };
  return {
    fundCode,
    fundMarket: "FUND_CN",
    mapping,
    reference: {
      ...mapping,
      metricKind: "ETF_MARKET_PRICE_RETURN",
      changePct: "1.25",
      price: "1.0125",
      previousReferencePrice: "1.0000",
      baselineKind: "EXCHANGE_PREVIOUS_CLOSE",
      quoteAsOf: "2026-11-20T09:58:24+08:00",
      timestampKind: "SOURCE",
      fetchedAt: "2026-11-20T09:59:00+08:00",
      provider: "example",
      providerName: "示例行情",
      sourceUri: "https://example.org/quotes/512170",
      quality: "FRESH",
      closeConfirmed: false,
      usableForTrading: false,
    },
    refreshAllowed: false,
    refreshStatus: "IDLE",
    nextRefreshAt: null,
    reasonCodes: [],
    ...patch,
  };
}

export function intradayBatch(
  items: IntradayReferenceItem[],
  patch: Partial<IntradayReferenceBatch> = {},
): IntradayReferenceBatch {
  return {
    serverNow: reportTime,
    marketSession: "CONTINUOUS",
    marketTradeDate: "2026-11-20",
    nextSessionAt: null,
    items,
    ...patch,
  };
}
