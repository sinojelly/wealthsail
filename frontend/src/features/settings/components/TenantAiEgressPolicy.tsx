import { useId, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import {
  saveTenantAiEgressPolicy,
  useTenantAiEgressPolicies,
} from "../../../api/ai-configuration";
import { HttpError } from "../../../api/client";
import {
  getSession,
  getSessionSubject,
  useAuthSession,
} from "../../../app/auth-session";
import { aiProviderLabel } from "../../../lib/ai-inference";

type Policy = Parameters<typeof saveTenantAiEgressPolicy>[0];

function PolicyForm({
  policy,
  disabled,
  save,
}: {
  policy: Policy;
  disabled: boolean;
  save: (policy: Policy, next: boolean) => Promise<void>;
}) {
  const [allowed, setAllowed] = useState(policy.allowPrivateContext);
  const id = useId();
  const provider = aiProviderLabel(policy.providerCode);
  return (
    <form
      className="field"
      onSubmit={(event) => {
        event.preventDefault();
        void save(policy, allowed);
      }}
    >
      <label htmlFor={id}>
        <input
          id={id}
          type="checkbox"
          checked={allowed}
          disabled={disabled}
          onChange={(event) => setAllowed(event.target.checked)}
        />{" "}
        允许 {provider} 接收个性化报告所需数据
      </label>
      <div>
        <button
          type="submit"
          className="btn-ghost"
          disabled={disabled || allowed === policy.allowPrivateContext}
        >
          保存 {provider} 外发策略
        </button>
      </div>
    </form>
  );
}

export default function TenantAiEgressPolicy() {
  const subject = getSessionSubject(useAuthSession());
  const policies = useTenantAiEgressPolicies();
  const queryClient = useQueryClient();
  const [pending, setPending] = useState(false);
  const [status, setStatus] = useState<"saved" | "conflict" | "error" | null>(
    null,
  );

  async function save(policy: Policy, next: boolean) {
    if (pending || getSessionSubject(getSession()) !== subject) return;
    setPending(true);
    setStatus(null);
    try {
      const updated = await saveTenantAiEgressPolicy(policy, next);
      if (getSessionSubject(getSession()) !== subject) return;
      queryClient.setQueryData(policies.queryKey, {
        policies:
          policies.data?.policies.map((item) =>
            item.providerCode === updated.providerCode ? updated : item,
          ) ?? [],
      });
      void queryClient.invalidateQueries({
        queryKey: [...policies.queryKey.slice(0, -1), "configuration"],
      });
      setStatus("saved");
    } catch (failure) {
      if (getSessionSubject(getSession()) !== subject) return;
      if (failure instanceof HttpError && failure.status === 409) {
        setStatus("conflict");
        await policies.refetch();
      } else {
        setStatus("error");
      }
    } finally {
      setPending(false);
    }
  }

  return (
    <section className="panel">
      <div className="panel-header">
        <div>
          <h2>报告数据外发</h2>
          <p>
            个性化报告可能包含持仓及收益等数据。按服务商授权后，相应 API
            才能接收报告所需数据。
          </p>
        </div>
      </div>
      <div className="panel-body">
        {policies.data ? (
          policies.data.policies.map((policy) => (
            <PolicyForm
              key={`${policy.providerCode}:${policy.policyRevision}`}
              policy={policy}
              disabled={pending}
              save={save}
            />
          ))
        ) : policies.isError ? (
          <p className="field-error" role="alert">
            外发策略暂不可用。
          </p>
        ) : (
          <p className="muted">正在读取外发策略…</p>
        )}
        {status === "saved" ? (
          <p className="form-ok" role="status">
            外发策略已保存。
          </p>
        ) : null}
        {status === "conflict" ? (
          <p className="field-error" role="alert">
            外发策略已更新，请核对后重新保存。
          </p>
        ) : null}
        {status === "error" ? (
          <p className="field-error" role="alert">
            外发策略保存失败。
          </p>
        ) : null}
      </div>
    </section>
  );
}
