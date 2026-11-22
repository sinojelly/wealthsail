import { useCallback, useSyncExternalStore } from "react";
import {
  getIntradayReferences,
  refreshIntradayReferences,
  refreshIntradayMappings,
  type IntradayReferenceBatch,
  type IntradayReferenceItem,
} from "../../api/intraday-references";

interface Snapshot {
  item?: IntradayReferenceItem;
  marketSession?: string;
  loading: boolean;
  failed: boolean;
  mappingFailed: boolean;
}

interface Work {
  at: number;
  method: "GET" | "POST" | "MAP";
}

interface Resource {
  code: string;
  snapshot: Snapshot;
  listeners: Set<() => void>;
  request?: AbortController;
  next?: Work;
  wakeAt: number;
  cooldownUntil: number;
  progressUntil?: number;
  resumeAfter: number;
  mappingResumeAt: number;
}

const idle: Snapshot = { loading: false, failed: false, mappingFailed: false };
const initial: Snapshot = {
  loading: true,
  failed: false,
  mappingFailed: false,
};
const resources = new Map<string, Resource>();
let timer: ReturnType<typeof setTimeout> | undefined;
let scheduled = false;
const maxBatchSize = 32;
const refreshInterval = 30_000;
const checkInterval = 60_000;
const pollInterval = 2_000;
const progressWindow = 10_000;
const focusWindow = 1_000;

function visible() {
  return document.visibilityState !== "hidden";
}

function publish(resource: Resource, patch: Partial<Snapshot>) {
  resource.snapshot = { ...resource.snapshot, ...patch };
  resource.listeners.forEach((listener) => listener());
}

function schedule() {
  if (scheduled) return;
  scheduled = true;
  queueMicrotask(() => {
    scheduled = false;
    runDueWork();
  });
}

function runDueWork() {
  clearTimeout(timer);
  timer = undefined;
  if (!visible()) return;
  const now = Date.now();
  const reads: Resource[] = [];
  const writes: Resource[] = [];
  const mappings: Resource[] = [];
  let nextAt = Infinity;
  for (const resource of resources.values()) {
    const work = resource.next;
    if (!resource.listeners.size || resource.request || !work) continue;
    if (work.at > now) nextAt = Math.min(nextAt, work.at);
    else
      (work.method === "GET"
        ? reads
        : work.method === "MAP"
          ? mappings
          : writes
      ).push(resource);
  }
  for (const [method, group] of [
    ["GET", reads],
    ["POST", writes],
    ["MAP", mappings],
  ] as const)
    for (let i = 0; i < group.length; i += maxBatchSize)
      void fetchBatch(group.slice(i, i + maxBatchSize), method);
  if (Number.isFinite(nextAt))
    timer = setTimeout(runDueWork, Math.min(nextAt - now, 2_147_483_647));
}

function localTime(
  value: string | null,
  batch: IntradayReferenceBatch,
  now: number,
) {
  const offset = Date.parse(value ?? "") - Date.parse(batch.serverNow);
  return Number.isFinite(offset) ? now + Math.max(0, offset) : null;
}

function update(
  resource: Resource,
  item: IntradayReferenceItem,
  batch: IntradayReferenceBatch,
  method: Work["method"],
) {
  const now = Date.now();
  const sessionTime = localTime(batch.nextSessionAt, batch, now);
  const nextSession =
    sessionTime != null && sessionTime > now ? sessionTime : null;
  const nextRefresh = localTime(item.nextRefreshAt, batch, now);
  resource.wakeAt = nextSession ?? Infinity;

  const calendarUnknown = batch.marketSession === "CALENDAR_UNKNOWN";
  resource.resumeAfter =
    now +
    (calendarUnknown && nextSession == null ? checkInterval : focusWindow);
  const mappingPending =
    item.mappingLookup?.status === "PENDING" ||
    item.mappingLookup?.status === "FETCHING";
  const inProgress = item.refreshStatus === "IN_PROGRESS" || mappingPending;
  resource.progressUntil = inProgress
    ? (resource.progressUntil ?? now + progressWindow)
    : undefined;
  let next: Work = {
    at: mappingPending
      ? Math.min(nextSession ?? Infinity, now + checkInterval)
      : (nextSession ?? now + checkInterval),
    method: "GET",
  };
  if (
    item.refreshStatus !== "IN_PROGRESS" &&
    !calendarUnknown &&
    item.refreshAllowed &&
    (!item.nextRefreshAt || nextRefresh != null)
  ) {
    const refreshAt =
      method === "POST" && (nextRefresh == null || nextRefresh === now)
        ? now + refreshInterval
        : (nextRefresh ?? now);
    if (refreshAt < next.at) next = { at: refreshAt, method: "POST" };
  } else if (
    !calendarUnknown &&
    nextRefresh != null &&
    nextRefresh > now &&
    nextRefresh < next.at
  ) {
    next = { at: nextRefresh, method: "GET" };
  }
  if (item.mappingLookup?.refreshAllowed) {
    const mappingAt = Math.max(now, resource.mappingResumeAt);
    if (mappingAt < next.at) next = { at: mappingAt, method: "MAP" };
  } else if (!mappingPending) {
    const mappingCheck = localTime(
      item.mappingLookup?.nextCheckAt ?? null,
      batch,
      now,
    );
    if (mappingCheck != null && mappingCheck > now && mappingCheck < next.at)
      next = { at: mappingCheck, method: "GET" };
  }
  if (inProgress) {
    const pollAt = now + pollInterval;
    if (pollAt <= (resource.progressUntil ?? 0) && pollAt < next.at)
      next = { at: pollAt, method: "GET" };
  }
  resource.next = next;
  publish(resource, {
    item,
    marketSession: batch.marketSession,
    loading: false,
    failed: false,
    mappingFailed:
      method === "GET" && item.mappingLookup?.refreshAllowed
        ? resource.snapshot.mappingFailed
        : false,
  });
}

function markFailed(resource: Resource, method: Work["method"]) {
  if (method === "MAP" && resource.snapshot.item?.mapping) {
    resource.next = { at: Date.now() + pollInterval, method: "GET" };
    publish(resource, { loading: false, mappingFailed: true });
    return;
  }
  resource.cooldownUntil = Date.now() + checkInterval;
  resource.next = { at: resource.cooldownUntil, method: "GET" };
  publish(resource, {
    loading: false,
    failed: true,
    mappingFailed: method === "MAP",
  });
}

async function fetchBatch(group: Resource[], method: Work["method"]) {
  const controller = new AbortController();
  for (const resource of group) {
    resource.next = undefined;
    resource.request = controller;
    if (method === "MAP") resource.mappingResumeAt = Date.now() + checkInterval;
    resource.resumeAfter = Date.now() + focusWindow;
    if (!resource.snapshot.loading) publish(resource, { loading: true });
  }
  try {
    const fetcher =
      method === "GET"
        ? getIntradayReferences
        : method === "MAP"
          ? refreshIntradayMappings
          : refreshIntradayReferences;
    const batch = await fetcher(
      group.map((resource) => resource.code),
      controller.signal,
    );
    if (controller.signal.aborted) return;
    const items = new Map(batch.items.map((item) => [item.fundCode, item]));
    for (const resource of group) {
      if (!resource.listeners.size) continue;
      const item = items.get(resource.code);
      if (item) update(resource, item, batch, method);
      else markFailed(resource, method);
    }
  } catch {
    if (!controller.signal.aborted)
      for (const resource of group)
        if (resource.listeners.size) markFailed(resource, method);
  } finally {
    for (const resource of group) resource.request = undefined;
    schedule();
  }
}

function requestRead(resource: Resource, manual = false) {
  const now = Date.now();
  const calendarUnknown =
    resource.snapshot.marketSession === "CALENDAR_UNKNOWN" &&
    !resource.snapshot.item?.mappingLookup;
  if (
    resource.request ||
    resource.cooldownUntil > now ||
    ((!manual || calendarUnknown) &&
      resource.resumeAfter > now &&
      resource.wakeAt > now)
  )
    return;
  resource.next = { at: now, method: "GET" };
}

function resume() {
  if (visible())
    for (const resource of resources.values())
      if (resource.listeners.size) requestRead(resource);
  schedule();
}

function subscribe(code: string, listener: () => void) {
  if (!resources.size) {
    window.addEventListener("focus", resume);
    document.addEventListener("visibilitychange", resume);
  }
  let resource = resources.get(code);
  if (!resource) {
    resource = {
      code,
      snapshot: initial,
      listeners: new Set(),
      next: { at: Date.now(), method: "GET" },
      cooldownUntil: 0,
      wakeAt: Infinity,
      resumeAfter: 0,
      mappingResumeAt: 0,
    };
    resources.set(code, resource);
  }
  resource.listeners.add(listener);
  schedule();
  const observed = resource;
  return () => {
    observed.listeners.delete(listener);
    queueMicrotask(() => {
      if (observed.listeners.size || resources.get(code) !== observed) return;
      resources.delete(code);
      const request = observed.request;
      if (
        request &&
        ![...resources.values()].some(
          (row) => row.request === request && row.listeners.size,
        )
      )
        request.abort();
      if (!resources.size) {
        clearTimeout(timer);
        timer = undefined;
        window.removeEventListener("focus", resume);
        document.removeEventListener("visibilitychange", resume);
      } else schedule();
    });
  };
}

export function useIntradayReference(code?: string) {
  const validCode = code && /^\d{6}$/.test(code) ? code : undefined;
  const observe = useCallback(
    (listener: () => void) =>
      validCode ? subscribe(validCode, listener) : () => undefined,
    [validCode],
  );
  const snapshot = useCallback(
    () => (validCode ? (resources.get(validCode)?.snapshot ?? initial) : idle),
    [validCode],
  );
  const value = useSyncExternalStore(observe, snapshot, () => idle);
  const refresh = useCallback(() => {
    if (!validCode || !visible()) return;
    const resource = resources.get(validCode);
    if (!resource?.listeners.size) return;
    requestRead(resource, true);
    schedule();
  }, [validCode]);
  return { ...value, refresh };
}
