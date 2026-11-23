import { useQuery, useQueryClient } from "@tanstack/react-query";
import { privateQueryKey, useAuthSession } from "../app/auth-session";
import { HttpError, request } from "./client";
import type { AiUsageTasksResponse } from "./ai-usage";
import { aiProviderLabel } from "../lib/ai-inference";

export type InferenceMode = "CODEX_CLI" | "API_KEY";
export type InferenceScope = "me" | "tenant";
export type InferenceParams = Record<string, number | string>;

export interface EffectiveAiRoute {
  mode: InferenceMode;
  providerCode: string;
  modelId: string | null;
  routeVersion: string;
  profileRevision: number | null;
}

export interface AiParameter {
  name: string;
  type: "number" | "integer" | "enum";
  min?: number;
  max?: number;
  choices?: string[];
}

export interface AiModel {
  id: string;
  label: string;
  parameters?: AiParameter[];
}

export interface AiProvider {
  providerCode: string;
  mode: InferenceMode;
  label: string;
  models: AiModel[];
  parameters: AiParameter[];
}

export interface AiConfiguration {
  effectiveRoute: EffectiveAiRoute;
  bindingRevision: number;
  configuredProfile?: {
    providerCode: string;
    modelId: string;
    params: InferenceParams;
    hasCredential: boolean;
    profileRevision: number;
  } | null;
}

export interface AiDraft {
  mode: InferenceMode;
  providerCode?: string;
  modelId?: string;
  params?: InferenceParams;
  credentialAction: "KEEP" | "REPLACE" | "CLEAR";
  apiKey?: string;
}

interface AiProbe {
  status: string;
  models?: AiModel[];
}

interface PersonalAiAccount {
  status: string;
  providerCode: string;
  authStatus?: string;
  observedAt?: string | null;
  balanceStatus?: string;
  routeVersion?: string;
  balances?: { currency: string; total: string | null }[];
}

const AI_ROOT = "/v1/ai";
const NO_AUTH_REPLAY = { authLifecycle: false };
export function aiRouteLabel(route: EffectiveAiRoute, model?: string | null) {
  const name = aiProviderLabel(route.providerCode);
  const displayedModel = model ?? route.modelId;
  return displayedModel ? `${name} · ${displayedModel}` : name;
}

export function useAiConfiguration(
  enabled = true,
  scope: InferenceScope = "me",
) {
  const session = useAuthSession();
  const queryKey = privateQueryKey(session, "ai", "configuration", scope);
  const query = useQuery({
    queryKey,
    queryFn: async ({ signal }) =>
      (
        await request<AiConfiguration>(`${AI_ROOT}/${scope}/configuration`, {
          signal,
        })
      ).data,
    enabled: enabled && !!session,
    retry: false,
    staleTime: 15_000,
  });
  const { data, isError, refetch } = query;
  return { data, isError, refetch, queryKey };
}

export function useAiCatalog() {
  const session = useAuthSession();
  return useQuery({
    queryKey: privateQueryKey(session, "ai", "catalog"),
    queryFn: async ({ signal }) =>
      (await request<{ providers: AiProvider[] }>("/v1/ai/catalog", { signal }))
        .data,
    enabled: !!session,
    retry: false,
    staleTime: 30_000,
  });
}

export async function saveAiConfiguration(
  scope: InferenceScope,
  draft: AiDraft,
  expectedBindingRevision: number,
  signal: AbortSignal,
) {
  return (
    await request<AiConfiguration>(
      `${AI_ROOT}/${scope}/configuration`,
      {
        method: "PUT",
        body: JSON.stringify({ ...draft, expectedBindingRevision }),
        signal,
      },
      NO_AUTH_REPLAY,
    )
  ).data;
}

export async function probeAiConfiguration(
  scope: InferenceScope,
  draft: AiDraft,
  signal: AbortSignal,
) {
  return (
    await request<AiProbe>(
      `${AI_ROOT}/${scope}/probe`,
      {
        method: "POST",
        body: JSON.stringify(draft),
        signal,
      },
      NO_AUTH_REPLAY,
    )
  ).data;
}

export function useAiAccountForRoute(
  scope: InferenceScope,
  route: EffectiveAiRoute | undefined,
) {
  const session = useAuthSession();
  const queryClient = useQueryClient();
  const queryKey = privateQueryKey(
    session,
    "ai",
    "account",
    scope,
    route?.routeVersion ?? "",
  );
  const path = `${AI_ROOT}/${scope}/account`;
  const read = async (signal: AbortSignal, fresh: boolean) =>
    (
      await request<PersonalAiAccount>(fresh ? `${path}?refresh=true` : path, {
        signal,
      })
    ).data;
  const retry = (failures: number, error: unknown) =>
    failures === 0 && error instanceof HttpError && error.status === 429;
  const { data, isFetching } = useQuery({
    queryKey,
    queryFn: ({ signal }) => read(signal, false),
    enabled: !!session && !!route,
    retry,
    retryDelay: 2_000,
    staleTime: 30_000,
  });
  const refresh = () =>
    queryClient
      .fetchQuery({
        queryKey,
        queryFn: ({ signal }) => read(signal, true),
        retry,
        retryDelay: 2_000,
        staleTime: 0,
      })
      .catch(() => undefined);
  return { data, isFetching, refresh };
}

export function usePersonalAiUsage(enabled: boolean) {
  const session = useAuthSession();
  return useQuery({
    queryKey: privateQueryKey(session, "ai", "usage"),
    queryFn: async ({ signal }) =>
      (
        await request<AiUsageTasksResponse>("/v1/ai/me/usage?limit=10", {
          signal,
        })
      ).data,
    enabled: enabled && !!session,
    retry: false,
    staleTime: 30_000,
  });
}

interface TenantAiEgressPolicy {
  providerCode: string;
  purpose: "REPORT";
  policyRevision: number;
  allowPrivateContext: boolean;
}

export function useTenantAiEgressPolicies() {
  const session = useAuthSession();
  const queryKey = privateQueryKey(session, "ai", "egress-policy");
  const query = useQuery({
    queryKey,
    queryFn: async ({ signal }) =>
      (
        await request<{ policies: TenantAiEgressPolicy[] }>(
          "/v1/ai/tenant/egress-policy",
          { signal },
        )
      ).data,
    enabled: session?.role === "OWNER" || session?.role === "ADMIN",
    retry: false,
  });
  const { data, isError, refetch } = query;
  return { data, isError, refetch, queryKey };
}

export async function saveTenantAiEgressPolicy(
  policy: TenantAiEgressPolicy,
  allowPrivateContext: boolean,
) {
  return (
    await request<TenantAiEgressPolicy>(
      "/v1/ai/tenant/egress-policy",
      {
        method: "PUT",
        body: JSON.stringify({
          providerCode: policy.providerCode,
          purpose: policy.purpose,
          expectedPolicyRevision: policy.policyRevision,
          allowPrivateContext,
        }),
      },
      NO_AUTH_REPLAY,
    )
  ).data;
}
