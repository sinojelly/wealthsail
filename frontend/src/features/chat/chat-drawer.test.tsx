import {
  act,
  cleanup,
  fireEvent,
  screen,
  waitFor,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { installLogin, logout } from "../../app/auth-session";
import { renderWithSession } from "../../test/render-with-session";
import ChatDrawer from "./ChatDrawer";

const route = {
  mode: "API_KEY",
  providerCode: "openai",
  modelId: "configured-model",
  profileRevision: 2,
  routeVersion: "route-v2",
};

function config(routeVersion = "route-v2") {
  return Response.json({
    data: { effectiveRoute: { ...route, routeVersion }, bindingRevision: 2 },
    meta: { requestId: "get-route" },
  });
}

const fixtureLogin = {
  accessToken: "fixture-session",
  tokenType: "bearer",
  expiresIn: 3600,
  user: {
    id: "user-1",
    nickname: "测试用户",
    email: "user@example.test",
    tenantId: "tenant-1",
    tenantName: "测试租户",
    role: "OWNER" as const,
    platformRoles: [],
  },
};

beforeEach(() => installLogin(fixtureLogin));

afterEach(async () => {
  cleanup();
  await logout({ notifyServer: false });
  vi.unstubAllGlobals();
});

it("shows the locked route and keeps received text when the stream ends without a terminal event", async () => {
  let requestBody: unknown;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith("/configuration")) return config();
      requestBody = JSON.parse(String(init?.body));
      const stream = [
        ": heartbeat",
        "",
        `data: ${JSON.stringify({ type: "started", seq: 1, dispatchId: "test", route })}`,
        "",
        'data: {"type":"delta","seq":2,',
        'data: "delta":"部分回答"}',
        "",
        "",
      ].join("\r\n");
      const bytes = new TextEncoder().encode(stream);
      return new Response(
        new ReadableStream({
          start(controller) {
            for (let i = 0; i < bytes.length; i += 2)
              controller.enqueue(bytes.slice(i, i + 2));
            controller.close();
          },
        }),
        { headers: { "Content-Type": "text/event-stream" } },
      );
    }),
  );
  const user = userEvent.setup();
  renderWithSession(<ChatDrawer />);

  await user.click(screen.getByRole("button", { name: "打开 AI 对话" }));
  await screen.findByText("当前推理：OpenAI · configured-model");
  fireEvent.change(screen.getByLabelText("向投研助手提问"), {
    target: { value: "我的问题" },
  });
  await user.click(screen.getByRole("button", { name: "发送" }));

  expect(await screen.findByText("部分回答")).toBeVisible();
  expect(screen.getByText("OpenAI · configured-model")).toBeVisible();
  expect(screen.getByRole("alert")).toHaveTextContent("连接中断");
  expect(requestBody).toEqual({
    message: "我的问题",
    protocolVersion: 2,
    expectedRouteVersion: "route-v2",
    clientRequestId: expect.any(String),
  });
});

it("refreshes the route and leaves the question ready to resend after a conflict", async () => {
  let reads = 0;
  let attempts = 0;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url.endsWith("/configuration"))
        return config(++reads === 1 ? "route-v2" : "route-v3");
      attempts += 1;
      return Response.json(
        { error: { code: "AI_ROUTE_CHANGED", message: "配置已变更" } },
        { status: 409 },
      );
    }),
  );
  const user = userEvent.setup();
  renderWithSession(<ChatDrawer />);

  await user.click(screen.getByRole("button", { name: "打开 AI 对话" }));
  await screen.findByText("当前推理：OpenAI · configured-model");
  fireEvent.change(screen.getByLabelText("向投研助手提问"), {
    target: { value: "需保留的问题" },
  });
  await user.click(screen.getByRole("button", { name: "发送" }));

  expect(await screen.findByRole("alert")).toHaveTextContent("推理配置已变更");
  expect(screen.getByLabelText("向投研助手提问")).toHaveValue("需保留的问题");
  await waitFor(() => expect(reads).toBe(2));
  expect(attempts).toBe(1);
});

it("aborts the old conversation and hides all old messages when the tenant switches", async () => {
  let signal: AbortSignal | null | undefined;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith("/configuration")) return config();
      signal = init?.signal;
      return new Promise<Response>((_resolve, reject) => {
        signal?.addEventListener("abort", () => reject(signal?.reason), {
          once: true,
        });
      });
    }),
  );
  const user = userEvent.setup();
  renderWithSession(<ChatDrawer />);

  await user.click(screen.getByRole("button", { name: "打开 AI 对话" }));
  await screen.findByText("当前推理：OpenAI · configured-model");
  fireEvent.change(screen.getByLabelText("向投研助手提问"), {
    target: { value: "原租户的提问" },
  });
  await user.click(screen.getByRole("button", { name: "发送" }));
  await waitFor(() => expect(signal?.aborted).toBe(false));
  expect(screen.getByText("原租户的提问")).toBeVisible();

  await act(() =>
    installLogin({
      ...fixtureLogin,
      accessToken: "fixture-next-tenant",
      user: { ...fixtureLogin.user, tenantId: "tenant-2" },
    }),
  );

  expect(signal?.aborted).toBe(true);
  expect(screen.queryByText("原租户的提问")).not.toBeInTheDocument();
  await user.click(await screen.findByRole("button", { name: "打开 AI 对话" }));
  expect(screen.queryByText("原租户的提问")).not.toBeInTheDocument();
});

it.each([
  ["AI_REQUEST_IN_PROGRESS", "此问题仍在生成。"],
  ["AI_REQUEST_ALREADY_FINISHED", "此问题已经结束，本次没有重新生成。"],
])(
  "shows a duplicate request status for %s without refreshing the route",
  async (code, message) => {
    let configurationReads = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        if (url.endsWith("/configuration")) {
          configurationReads += 1;
          return config();
        }
        return Response.json({ error: { code } }, { status: 409 });
      }),
    );
    const user = userEvent.setup();
    renderWithSession(<ChatDrawer />);
    await user.click(screen.getByRole("button", { name: "打开 AI 对话" }));
    await screen.findByText("当前推理：OpenAI · configured-model");
    await user.type(screen.getByLabelText("向投研助手提问"), "已提交的问题");
    await user.click(screen.getByRole("button", { name: "发送" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(message);
    expect(configurationReads).toBe(1);
  },
);

it("still reads the legacy delta and done stream contract", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url.endsWith("/configuration")) return config();
      return new Response(
        'data: {"delta":"旧版回答"}\n\ndata: {"done":true}\n\n',
      );
    }),
  );
  const user = userEvent.setup();
  renderWithSession(<ChatDrawer />);

  await user.click(screen.getByRole("button", { name: "打开 AI 对话" }));
  await screen.findByText("当前推理：OpenAI · configured-model");
  fireEvent.change(screen.getByLabelText("向投研助手提问"), {
    target: { value: "兼容测试" },
  });
  await user.click(screen.getByRole("button", { name: "发送" }));

  expect(await screen.findByText("旧版回答")).toBeVisible();
  await waitFor(() =>
    expect(
      screen.queryByRole("button", { name: "停止生成" }),
    ).not.toBeInTheDocument(),
  );
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});
