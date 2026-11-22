import { useCallback, useSyncExternalStore } from "react";
import {
  getIntradayReferences,
  refreshIntradayReferences,
  type IntradayReferenceBatch,
  type IntradayReferenceItem,
} from "../../api/intraday-references";

interface Snapshot {
  item?: IntradayReferenceItem;
  marketSession?: string;
  loading: boolean;
  failed: boolean;
}

interface Work {
  at: number;
  method: "GET" | "POST";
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
}

const idle: Snapshot = { loading: false, failed: false };
const initial: Snapshot = { loading: true, failed: false };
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
  let nextAt = Infinity;
  for (const resource of resources.values()) {
    const work = resource.next;
    if (!resource.listeners.size || resource.request || !work) continue;
    if (work.at > now) nextAt = Math.min(nextAt, work.at);
    else (work.method === "GET" ? reads : writes).push(resource);
  }
  for (const [method, group] of [
    ["GET", reads],
    ["POST", writes],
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
  const inProgress = item.refreshStatus === "IN_PROGRESS";
  resource.progressUntil = inProgress
    ? (resource.progressUntil ?? now + progressWindow)
    : undefined;
  let next: Work = { at: nextSession ?? now + checkInterval, method: "GET" };
  if (inProgress) {
    const pollAt = now + pollInterval;
    if (pollAt <= (resource.progressUntil ?? 0) && pollAt < next.at)
      next = { at: pollAt, method: "GET" };
  } else if (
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
  resource.next = next;
  publish(resource, {
    item,
    marketSession: batch.marketSession,
    loading: false,
    failed: false,
  });
}

function markFailed(resource: Resource) {
  resource.cooldownUntil = Date.now() + checkInterval;
  resource.next = { at: resource.cooldownUntil, method: "GET" };
  publish(resource, { loading: false, failed: true });
}

async function fetchBatch(group: Resource[], method: Work["method"]) {
  const controller = new AbortController();
  for (const resource of group) {
    resource.next = undefined;
    resource.request = controller;
    resource.resumeAfter = Date.now() + focusWindow;
    if (!resource.snapshot.loading) publish(resource, { loading: true });
  }
  try {
    const fetcher =
      method === "GET" ? getIntradayReferences : refreshIntradayReferences;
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
      else markFailed(resource);
    }
  } catch {
    if (!controller.signal.aborted)
      for (const resource of group)
        if (resource.listeners.size) markFailed(resource);
  } finally {
    for (const resource of group) resource.request = undefined;
    schedule();
  }
}

function requestRead(resource: Resource, manual = false) {
  const now = Date.now();
  const calendarUnknown =
    resource.snapshot.marketSession === "CALENDAR_UNKNOWN";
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
