import { cleanup, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { installLogin, logout } from "../../app/auth-session";
import { renderWithSession } from "../../test/render-with-session";
import { meFixture } from "../../test/fixtures";
import SettingsPage from "./SettingsPage";

const useMeMock = vi.hoisted(() => vi.fn());
vi.mock("../../api/hooks", () => ({
  useMe: useMeMock,
}));
vi.mock("./components/ProfileCard", () => ({ default: () => null }));

const cli = {
  effectiveRoute: {
    mode: "CODEX_CLI",
    providerCode: "codex",
    modelId: null,
    profileRevision: null,
    routeVersion: "cli-v1",
  },
  bindingRevision: 0,
  configuredProfile: null,
};
const catalog = {
  providers: [
    {
      providerCode: "codex",
      mode: "CODEX_CLI",
      label: "Codex CLI",
      models: [],
      parameters: [],
    },
    {
      providerCode: "openai",
      mode: "API_KEY",
      label: "OpenAI",
      models: [],
      parameters: [],
    },
  ],
};

const openai = {
  effectiveRoute: {
    mode: "API_KEY",
    providerCode: "openai",
    modelId: "model-tested",
    profileRevision: 1,
    routeVersion: "openai-v2",
  },
  bindingRevision: 1,
  configuredProfile: {
    providerCode: "openai",
    modelId: "model-tested",
    params: {},
    hasCredential: true,
    profileRevision: 1,
  },
};

function envelope(data: unknown) {
  return Response.json({ data, meta: { requestId: "ai-settings" } });
}

beforeEach(async () => {
  useMeMock.mockReturnValue({ data: null, error: null });
  await installLogin({
    accessToken: "fixture-session",
    tokenType: "bearer",
    expiresIn: 3600,
    user: {
      id: "user-1",
      nickname: "测试用户",
      email: "user@example.test",
      tenantId: "tenant-1",
      tenantName: "测试租户",
      role: "OWNER",
      platformRoles: [],
    },
  });
});

afterEach(async () => {
  cleanup();
  await logout({ notifyServer: false });
  vi.unstubAllGlobals();
});

it("requests fresh account metadata when the user refreshes a cached snapshot", async () => {
  const accountUrls: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url.endsWith("/catalog")) return envelope(catalog);
      if (url.endsWith("/configuration")) return envelope(cli);
      if (url.includes("/account")) {
        accountUrls.push(url);
        return envelope({
          providerCode: "codex",
          status: url.endsWith("?refresh=true") ? "READY" : "STALE",
        });
      }
      return envelope({ tasks: [], total: 0 });
    }),
  );
  const user = userEvent.setup();
  renderWithSession(<SettingsPage />);
  await user.click(screen.getByRole("button", { name: /^AI 推理/ }));
  await screen.findByText("观测已过期");
  await user.click(screen.getByRole("button", { name: "刷新账户状态" }));
  expect(await screen.findByText("已就绪")).toBeVisible();
  expect(accountUrls.map((url) => url.slice(url.indexOf("/v1/")))).toEqual([
    "/v1/ai/me/account",
    "/v1/ai/me/account?refresh=true",
  ]);
});

it("switches the effective route only after saving and clears the submitted key", async () => {
  const submitted: unknown[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith("/catalog")) return envelope(catalog);
      if (url.endsWith("/configuration") && init?.method === "PUT") {
        submitted.push(JSON.parse(String(init.body)));
        return envelope(openai);
      }
      if (url.endsWith("/configuration")) return envelope(cli);
      if (url.includes("/account"))
        return envelope({
          status: "READY",
          providerCode: "openai",
          balanceStatus: "UNSUPPORTED",
        });
      return envelope({
        tasks: [
          {
            id: "1",
            taskName: "历史投研问答",
            models: ["configured-model"],
            totalTokens: null,
          },
        ],
        total: 1,
      });
    }),
  );
  const user = userEvent.setup();
  renderWithSession(<SettingsPage />);

  await user.click(screen.getByRole("button", { name: /^AI 推理/ }));
  await user.selectOptions(await screen.findByLabelText("推理方式"), "API_KEY");
  await user.type(screen.getByLabelText("模型 ID"), "model-tested");
  await user.type(screen.getByLabelText("API Key"), "fixture-secret");
  expect(screen.getByLabelText("API Key")).toHaveAttribute("type", "password");
  expect(screen.getByText("当前生效：Codex CLI")).toBeVisible();

  await user.click(screen.getByRole("button", { name: "保存并使用" }));
  expect(
    await screen.findByText("当前生效：OpenAI · model-tested"),
  ).toBeVisible();
  expect(screen.getByLabelText("API Key")).toHaveValue("");
  expect(submitted).toEqual([
    {
      expectedBindingRevision: 0,
      mode: "API_KEY",
      providerCode: "openai",
      modelId: "model-tested",
      params: {},
      credentialAction: "REPLACE",
      apiKey: "fixture-secret",
    },
  ]);
  expect(JSON.stringify(window.localStorage)).not.toContain("fixture-secret");
  expect(await screen.findByText("服务商未提供余额查询")).toBeVisible();
  expect(
    screen.getByText("历史投研问答 · configured-model · 未知 Token"),
  ).toBeVisible();
});

it("retains the model draft and refreshes a conflicting revision without resubmitting", async () => {
  let reads = 0;
  let saves = 0;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith("/catalog")) return envelope(catalog);
      if (url.endsWith("/configuration") && init?.method === "PUT") {
        saves += 1;
        return Response.json(
          { error: { code: "AI_ROUTE_CHANGED", message: "配置已更改" } },
          { status: 409 },
        );
      }
      if (url.endsWith("/configuration")) {
        reads += 1;
        return envelope(reads === 1 ? cli : openai);
      }
      return envelope({ status: "UNSUPPORTED", tasks: [], total: 0 });
    }),
  );
  const user = userEvent.setup();
  renderWithSession(<SettingsPage />);

  await user.click(screen.getByRole("button", { name: /^AI 推理/ }));
  await user.selectOptions(await screen.findByLabelText("推理方式"), "API_KEY");
  await user.type(screen.getByLabelText("模型 ID"), "my-draft");
  await user.type(screen.getByLabelText("API Key"), "fixture-secret");
  await user.click(screen.getByRole("button", { name: "保存并使用" }));

  await waitFor(() => expect(reads).toBe(2));
  expect(await screen.findByRole("alert")).toHaveTextContent("配置已更新");
  expect(screen.getByLabelText("模型 ID")).toHaveValue("my-draft");
  expect(screen.getByLabelText("API Key")).toHaveValue("");
  expect(saves).toBe(1);
});

it("lets a tenant owner review the independent report route and explicitly allow report context", async () => {
  useMeMock.mockReturnValue({
    data: { ...meFixture, activeRole: "OWNER" },
    error: null,
  });
  const saves: unknown[] = [];
  const policy = {
    providerCode: "openai",
    purpose: "REPORT",
    policyRevision: 0,
    allowPrivateContext: false,
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith("/catalog")) return envelope(catalog);
      if (url.endsWith("/me/configuration")) return envelope(cli);
      if (url.endsWith("/tenant/configuration")) return envelope(openai);
      if (url.endsWith("/tenant/egress-policy") && init?.method === "PUT") {
        saves.push(JSON.parse(String(init.body)));
        return envelope({
          ...policy,
          policyRevision: 1,
          allowPrivateContext: true,
        });
      }
      if (url.endsWith("/tenant/egress-policy"))
        return envelope({ policies: [policy] });
      if (url.includes("/account"))
        return envelope({ status: "READY", providerCode: "openai" });
      return envelope({ tasks: [], total: 0 });
    }),
  );
  const user = userEvent.setup();
  renderWithSession(<SettingsPage />);
  await user.click(screen.getByRole("button", { name: /^AI 推理/ }));
  await user.click(screen.getByRole("button", { name: "租户报告配置" }));
  expect(
    await screen.findByText("当前生效：OpenAI · model-tested"),
  ).toBeVisible();
  const approval = await screen.findByLabelText(
    "允许 OpenAI 接收个性化报告所需数据",
  );
  expect(approval).not.toBeChecked();
  await user.click(approval);
  await user.click(
    screen.getByRole("button", { name: "保存 OpenAI 外发策略" }),
  );

  await screen.findByText("外发策略已保存。");
  expect(saves).toEqual([
    {
      providerCode: "openai",
      purpose: "REPORT",
      expectedPolicyRevision: 0,
      allowPrivateContext: true,
    },
  ]);
});
