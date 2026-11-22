import { requestWithTimeout } from "./client";

export interface IntradayReferenceMapping {
  relationKind: string;
  market: string;
  symbol: string;
  name: string;
  sourceUri: string;
  mappingVersion: string;
}

export interface IntradayReferenceQuote {
  relationKind: string;
  market: string;
  symbol: string;
  name: string;
  metricKind: "ETF_MARKET_PRICE_RETURN" | "INDEX_PRICE_RETURN";
  changePct: string | null;
  price: string;
  previousReferencePrice: string;
  baselineKind: "EXCHANGE_PREVIOUS_CLOSE";
  quoteAsOf: string;
  timestampKind: string;
  fetchedAt: string;
  provider: string;
  providerName: string;
  sourceUri: string;
  quality: string;
  closeConfirmed: boolean;
  usableForTrading: false;
}

export interface IntradayReferenceItem {
  fundCode: string;
  fundMarket: "FUND_CN";
  mapping: IntradayReferenceMapping | null;
  reference: IntradayReferenceQuote | null;
  refreshAllowed: boolean;
  refreshStatus: "IDLE" | "IN_PROGRESS" | "COOLDOWN" | "UNAVAILABLE";
  nextRefreshAt: string | null;
  reasonCodes: string[];
  mappingLookup?: {
    status:
      | "NOT_REQUESTED"
      | "PENDING"
      | "FETCHING"
      | "READY"
      | "NO_REFERENCE"
      | "RETRY";
    refreshAllowed: boolean;
    nextCheckAt: string | null;
    reasonCode: string | null;
  };
}

export interface IntradayReferenceBatch {
  serverNow: string;
  marketSession: string;
  marketTradeDate: string | null;
  nextSessionAt: string | null;
  items: IntradayReferenceItem[];
}

const path = "/v1/funds/intraday-references";

function normalizedCodes(codes: readonly string[]) {
  const normalized = [...new Set(codes)].sort();
  if (
    !normalized.length ||
    normalized.length > 32 ||
    normalized.some((code) => !/^\d{6}$/.test(code))
  ) {
    throw new RangeError("盘中参考请求须包含 1–32 个六位基金代码");
  }
  return normalized;
}

export async function getIntradayReferences(
  codes: readonly string[],
  signal?: AbortSignal,
): Promise<IntradayReferenceBatch> {
  const query = new URLSearchParams({
    codes: normalizedCodes(codes).join(","),
  });
  const envelope = await requestWithTimeout<IntradayReferenceBatch>(
    `${path}?${query}`,
    { signal },
  );
  return envelope.data;
}

export async function refreshIntradayReferences(
  codes: readonly string[],
  signal?: AbortSignal,
): Promise<IntradayReferenceBatch> {
  const envelope = await requestWithTimeout<IntradayReferenceBatch>(
    `${path}/refresh`,
    {
      method: "POST",
      body: JSON.stringify({ fundCodes: normalizedCodes(codes) }),
      signal,
    },
  );
  return envelope.data;
}

export async function refreshIntradayMappings(
  codes: readonly string[],
  signal?: AbortSignal,
): Promise<IntradayReferenceBatch> {
  const envelope = await requestWithTimeout<IntradayReferenceBatch>(
    `${path}/mappings/refresh`,
    {
      method: "POST",
      body: JSON.stringify({ fundCodes: normalizedCodes(codes) }),
      signal,
    },
  );
  return envelope.data;
}
