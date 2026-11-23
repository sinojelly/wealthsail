import { useEffect, useId, useRef, useState, type FormEvent } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Bot } from "lucide-react";
import {
  aiRouteLabel,
  probeAiConfiguration,
  saveAiConfiguration,
  useAiAccountForRoute,
  useAiCatalog,
  useAiConfiguration,
  usePersonalAiUsage,
  type AiConfiguration,
  type AiDraft,
  type AiModel,
  type AiParameter,
  type InferenceMode,
  type InferenceParams,
  type InferenceScope,
} from "../../../api/ai-configuration";
import { HttpError } from "../../../api/client";
import {
  getSession,
  getSessionSubject,
  useAuthSession,
} from "../../../app/auth-session";
import { formatShanghaiDateTime } from "../../../lib/shanghai-time";

interface Draft {
  mode: InferenceMode;
  providerCode: string;
  modelId: string;
  params: Record<string, string>;
  apiKey: string;
  clearCredential: boolean;
}

const PARAMETER_LABELS: Record<string, string> = {
  temperature: "温度",
  topP: "Top P",
  maxOutputTokens: "最大输出 Token",
  reasoningEffort: "推理强度",
  timeoutSeconds: "超时（秒）",
};

const ACCOUNT_STATUSES: Record<string, string> = {
  READY: "已就绪",
  STALE: "观测已过期",
  RESTRICTED: "权限受限",
  NOT_CONFIGURED: "未配置",
  UNAUTHENTICATED: "认证失败",
  REJECTED: "认证失败",
  UNSUPPORTED: "服务商未提供",
  UNAVAILABLE: "暂不可用",
};

function draftFromConfiguration(
  configuration: AiConfiguration,
  firstProvider: string,
): Draft {
  const profile = configuration.configuredProfile;
  return {
    mode: configuration.effectiveRoute.mode,
    providerCode: profile?.providerCode ?? firstProvider,
    modelId: profile?.modelId ?? "",
    params: Object.fromEntries(
      Object.entries(profile?.params ?? {}).map(([name, value]) => [
        name,
        String(value),
      ]),
    ),
    apiKey: "",
    clearCredential: false,
  };
}

function readParams(
  definitions: AiParameter[],
  values: Draft["params"],
): InferenceParams | null {
  const result: InferenceParams = {};
  for (const parameter of definitions) {
    const raw = values[parameter.name]?.trim();
    if (!raw) continue;
    if (parameter.type === "enum") {
      if (!parameter.choices?.includes(raw)) return null;
      result[parameter.name] = raw;
    } else {
      const value = Number(raw);
      if (
        !Number.isFinite(value) ||
        (parameter.type === "integer" && !Number.isInteger(value)) ||
        (parameter.min !== undefined && value < parameter.min) ||
        (parameter.max !== undefined && value > parameter.max)
      )
        return null;
      result[parameter.name] = value;
    }
  }
  return result;
}

function errorCopy(error: unknown, action: "save" | "probe") {
  if (error instanceof HttpError) {
    if (error.status === 409) return "配置已更新，请核对当前生效项后重新保存。";
    if (error.status === 401) return "登录会话已失效，请重新登录后操作。";
    if (error.code === "AI_PROVIDER_AUTH_FAILED")
      return "服务商认证失败，请核对 API Key。";
    if (error.code === "AI_PARAMS_INVALID" || error.status === 422)
      return "请检查模型、密钥和参数。";
  }
  return action === "save"
    ? "保存 AI 推理配置失败，请稍后重试。"
    : "测试连接失败，请检查配置后重试。";
}

function AiInferenceEditor({
  subject,
  scope,
}: {
  subject: string;
  scope: InferenceScope;
}) {
  const id = useId();
  const configuration = useAiConfiguration(true, scope);
  const catalog = useAiCatalog();
  const queryClient = useQueryClient();
  const account = useAiAccountForRoute(
    scope,
    configuration.data?.effectiveRoute,
  );
  const usage = usePersonalAiUsage(scope === "me");
  const [draft, setDraft] = useState<Draft | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [testingModels, setTestingModels] = useState<AiModel[] | null>(null);
  const [pendingAction, setPendingAction] = useState<"save" | "probe" | null>(
    null,
  );
  const inFlight = useRef<AbortController | null>(null);

  useEffect(() => () => inFlight.current?.abort(), []);

  const providers =
    catalog.data?.providers.filter((item) => item.mode === "API_KEY") ?? [];
  const current = configuration.data;
  const form =
    draft ??
    (current
      ? draftFromConfiguration(current, providers[0]?.providerCode ?? "")
      : null);
  const provider = providers.find(
    (item) => item.providerCode === form?.providerCode,
  );
  const model = provider?.models.find(
    (item) => item.id === form?.modelId.trim(),
  );
  const parameters = model?.parameters ?? provider?.parameters ?? [];
  const savedCredential = !!current?.configuredProfile?.hasCredential;
  const keepCredential =
    savedCredential &&
    current?.configuredProfile?.providerCode === form?.providerCode;
  const params = form ? readParams(parameters, form.params) : null;
  const valid =
    !!form &&
    (form.mode === "CODEX_CLI" ||
      (!!provider &&
        !!form.modelId.trim() &&
        (keepCredential || !!form.apiKey.trim()) &&
        params !== null));

  function update(patch: Partial<Draft>) {
    if (!form) return;
    setDraft({ ...form, ...patch });
    setError(null);
    setNotice(null);
  }

  async function submit(action: "save" | "probe") {
    if (
      !current ||
      !form ||
      !valid ||
      inFlight.current ||
      getSessionSubject(getSession()) !== subject
    )
      return;
    const body: AiDraft =
      form.mode === "CODEX_CLI"
        ? {
            mode: "CODEX_CLI",
            credentialAction:
              action === "save" && form.clearCredential ? "CLEAR" : "KEEP",
          }
        : {
            mode: "API_KEY",
            providerCode: form.providerCode,
            modelId: form.modelId.trim(),
            params: params ?? {},
            credentialAction: form.apiKey.trim() ? "REPLACE" : "KEEP",
            ...(form.apiKey.trim() ? { apiKey: form.apiKey.trim() } : {}),
          };
    const controller = new AbortController();
    inFlight.current = controller;
    setPendingAction(action);
    setError(null);
    setNotice(null);
    try {
      if (action === "probe") {
        const result = await probeAiConfiguration(
          scope,
          body,
          controller.signal,
        );
        if (
          controller.signal.aborted ||
          getSessionSubject(getSession()) !== subject
        )
          return;
        setTestingModels(
          result.status === "READY" ? (result.models ?? null) : null,
        );
        setNotice(
          result.status === "READY"
            ? "连接测试通过。"
            : `连接状态：${ACCOUNT_STATUSES[result.status] ?? "暂不可用"}`,
        );
      } else {
        const saved = await saveAiConfiguration(
          scope,
          body,
          current.bindingRevision,
          controller.signal,
        );
        if (
          controller.signal.aborted ||
          getSessionSubject(getSession()) !== subject
        )
          return;
        queryClient.setQueryData(configuration.queryKey, saved);
        setDraft(null);
        setTestingModels(null);
        setNotice("AI 推理配置已保存。");
      }
    } catch (failure) {
      if (
        controller.signal.aborted ||
        getSessionSubject(getSession()) !== subject
      )
        return;
      setError(errorCopy(failure, action));
      if (action === "save") setDraft({ ...form, apiKey: "" });
      if (failure instanceof HttpError && failure.status === 409) {
        await configuration.refetch();
      }
    } finally {
      inFlight.current = null;
      if (
        !controller.signal.aborted &&
        getSessionSubject(getSession()) === subject
      ) {
        setPendingAction(null);
      }
    }
  }

  const accountData =
    account.data?.providerCode === current?.effectiveRoute.providerCode &&
    (!account.data?.routeVersion ||
      account.data.routeVersion === current?.effectiveRoute.routeVersion)
      ? account.data
      : undefined;
  return (
    <section className="panel">
      <div className="panel-header">
        <div>
          <h2>{scope === "me" ? "个人 AI 推理" : "租户报告推理"}</h2>
          <p>
            {scope === "me"
              ? "适用于当前租户内的投研对话和需要模型的手动研报"
              : "适用于当前租户需要模型的计划报告"}
          </p>
        </div>
        <Bot size={18} />
      </div>
      <div className="panel-body">
        {configuration.isError || catalog.isError ? (
          <div>
            <p className="field-error" role="alert">
              AI 推理配置暂不可用。
            </p>
            <button
              type="button"
              className="btn-ghost"
              onClick={() => {
                void configuration.refetch();
                void catalog.refetch();
              }}
            >
              重试
            </button>
          </div>
        ) : !current || !form || !catalog.data ? (
          <p className="muted">正在加载 AI 推理配置…</p>
        ) : (
          <>
            <p className="form-ok">
              当前生效：{aiRouteLabel(current.effectiveRoute)}
            </p>
            <form
              onSubmit={(event: FormEvent) => {
                event.preventDefault();
                void submit("save");
              }}
            >
              <fieldset className="form-grid" disabled={pendingAction !== null}>
                <div className="field">
                  <label htmlFor={`${id}-mode`}>推理方式</label>
                  <select
                    className="select"
                    id={`${id}-mode`}
                    value={form.mode}
                    onChange={(event) =>
                      update({
                        mode: event.target.value as InferenceMode,
                        apiKey: "",
                        clearCredential: false,
                        providerCode:
                          form.providerCode || providers[0]?.providerCode || "",
                      })
                    }
                  >
                    <option value="CODEX_CLI">Codex CLI</option>
                    <option value="API_KEY" disabled={providers.length === 0}>
                      API Key
                    </option>
                  </select>
                </div>
                {form.mode === "API_KEY" ? (
                  <>
                    <div className="field">
                      <label htmlFor={`${id}-provider`}>服务商</label>
                      <select
                        className="select"
                        id={`${id}-provider`}
                        value={form.providerCode}
                        onChange={(event) => {
                          setTestingModels(null);
                          update({
                            providerCode: event.target.value,
                            modelId: "",
                            params: {},
                            apiKey: "",
                          });
                        }}
                      >
                        {providers.map((item) => (
                          <option
                            key={item.providerCode}
                            value={item.providerCode}
                          >
                            {item.label}
                          </option>
                        ))}
                      </select>
                    </div>
                    <div className="field">
                      <label htmlFor={`${id}-model`}>模型 ID</label>
                      <input
                        className="input"
                        id={`${id}-model`}
                        list={`${id}-models`}
                        value={form.modelId}
                        onChange={(event) =>
                          update({ modelId: event.target.value, params: {} })
                        }
                        required
                      />
                      <datalist id={`${id}-models`}>
                        {(testingModels ?? provider?.models ?? []).map(
                          (item) => (
                            <option key={item.id} value={item.id}>
                              {item.label}
                            </option>
                          ),
                        )}
                      </datalist>
                    </div>
                    <div className="field">
                      <label htmlFor={`${id}-key`}>API Key</label>
                      <input
                        className="input"
                        id={`${id}-key`}
                        type="password"
                        autoComplete="new-password"
                        value={form.apiKey}
                        onChange={(event) =>
                          update({ apiKey: event.target.value })
                        }
                        placeholder={
                          keepCredential
                            ? "留空保留已保存凭据"
                            : "输入服务商 API Key"
                        }
                        required={!keepCredential}
                      />
                    </div>
                    {parameters.map((parameter) => {
                      const fieldId = `${id}-${parameter.name}`;
                      const value = form.params[parameter.name] ?? "";
                      const onChange = (value: string) =>
                        update({
                          params: { ...form.params, [parameter.name]: value },
                        });
                      return (
                        <div className="field" key={parameter.name}>
                          <label htmlFor={fieldId}>
                            {PARAMETER_LABELS[parameter.name] ?? parameter.name}
                          </label>
                          {parameter.type === "enum" ? (
                            <select
                              className="select"
                              id={fieldId}
                              value={value}
                              onChange={(event) => onChange(event.target.value)}
                            >
                              <option value="">使用默认值</option>
                              {parameter.choices?.map((choice) => (
                                <option key={choice} value={choice}>
                                  {choice}
                                </option>
                              ))}
                            </select>
                          ) : (
                            <input
                              className="input"
                              id={fieldId}
                              type="number"
                              value={value}
                              min={parameter.min}
                              max={parameter.max}
                              step={parameter.type === "integer" ? 1 : "any"}
                              placeholder="使用默认值"
                              onChange={(event) => onChange(event.target.value)}
                            />
                          )}
                        </div>
                      );
                    })}
                  </>
                ) : savedCredential ? (
                  <div className="field">
                    <label>
                      <input
                        type="checkbox"
                        checked={form.clearCredential}
                        onChange={(event) =>
                          update({ clearCredential: event.target.checked })
                        }
                      />{" "}
                      同时移除已保存的 API Key
                    </label>
                  </div>
                ) : null}
              </fieldset>
              <div className="row-actions">
                <button
                  type="button"
                  className="btn-ghost"
                  onClick={() => void submit("probe")}
                  disabled={!valid || pendingAction !== null}
                >
                  {pendingAction === "probe" ? "测试中…" : "测试连接"}
                </button>
                <button
                  type="submit"
                  className="btn-primary"
                  disabled={!valid || pendingAction !== null}
                >
                  {pendingAction === "save" ? "保存中…" : "保存并使用"}
                </button>
              </div>
            </form>
            {error ? (
              <p className="field-error" role="alert">
                {error}
              </p>
            ) : null}
            {notice ? (
              <p className="form-ok" role="status">
                {notice}
              </p>
            ) : null}
          </>
        )}
        <section aria-label="推理账户状态">
          <h3>推理账户</h3>
          <p className="muted">
            {account.isFetching
              ? "正在读取账户状态…"
              : accountData
                ? (ACCOUNT_STATUSES[
                    accountData.authStatus ?? accountData.status
                  ] ?? "暂不可用")
                : "账户状态暂不可用"}
          </p>
          {accountData?.observedAt ? (
            <p className="muted">
              观测时间 {formatShanghaiDateTime(accountData.observedAt)}
            </p>
          ) : null}
          {accountData?.balances?.map(({ currency, total }) => (
            <p key={currency}>
              余额 {currency} {total ?? "未知"}
            </p>
          ))}
          {accountData?.balanceStatus === "UNSUPPORTED" ? (
            <p className="muted">服务商未提供余额查询</p>
          ) : null}
          <button
            type="button"
            className="btn-ghost"
            disabled={!current || account.isFetching}
            onClick={() => void account.refresh()}
          >
            刷新账户状态
          </button>
        </section>
        {scope === "me" ? (
          <section aria-label="近期个人用量">
            <h3>近期个人用量</h3>
            {usage.data?.tasks?.length ? (
              <ul>
                {usage.data.tasks.map((task) => (
                  <li key={task.id}>
                    {task.taskName} · {task.models.join("、") || "模型未知"} ·{" "}
                    {task.totalTokens ?? "未知"} Token
                  </li>
                ))}
              </ul>
            ) : (
              <p className="muted">
                {usage.isPending
                  ? "正在读取用量…"
                  : usage.isError
                    ? "用量暂不可用"
                    : "暂无用量记录"}
              </p>
            )}
          </section>
        ) : null}
      </div>
    </section>
  );
}

export default function AiInferenceCard({
  scope = "me",
}: {
  scope?: InferenceScope;
}) {
  const subject = getSessionSubject(useAuthSession());
  return (
    <AiInferenceEditor
      key={`${subject}:${scope}`}
      subject={subject}
      scope={scope}
    />
  );
}
