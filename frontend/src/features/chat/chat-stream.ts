import type { EffectiveAiRoute } from "../../api/ai-configuration";
import { API_BASE_URL, getAccessToken } from "../../api/client";

type ChatStreamEvent =
  | { type: "started"; route: EffectiveAiRoute }
  | { type: "delta"; delta: string }
  | {
      type: "terminal";
      status: string;
      errorCode?: string;
      message?: string;
      observedModel?: string | null;
      usage?: { totalTokens?: number | null } | null;
    };

export class ChatRequestError extends Error {
  constructor(
    message: string,
    readonly code?: string,
  ) {
    super(message);
  }
}

function parseEvent(data: string): ChatStreamEvent | null {
  let event: {
    type?: string;
    route?: EffectiveAiRoute;
    done?: boolean;
    delta?: string;
    error?: string;
    errorCode?: string;
    message?: string;
    status?: string;
    observedModel?: string | null;
    usage?: { totalTokens?: number | null } | null;
  };
  try {
    event = JSON.parse(data);
  } catch {
    return null;
  }
  if (!event || typeof event !== "object") return null;
  if (event.type === "started" && event.route?.providerCode) {
    return { type: "started", route: event.route };
  }
  if (event.error || event.done === true || event.type === "terminal") {
    return {
      type: "terminal",
      status: event.status ?? (event.error ? "FAILED" : "SUCCEEDED"),
      errorCode: event.errorCode,
      message: event.message,
      observedModel: event.observedModel,
      usage: event.usage,
    };
  }
  if (typeof event.delta === "string")
    return { type: "delta", delta: event.delta };
  return null;
}

export async function* streamChat(
  message: string,
  expectedRouteVersion: string,
  clientRequestId: string,
  signal: AbortSignal,
): AsyncGenerator<ChatStreamEvent> {
  const headers = new Headers({
    "Content-Type": "application/json",
    Accept: "text/event-stream",
  });
  const token = getAccessToken();
  if (token) headers.set("Authorization", `Bearer ${token}`);
  const response = await fetch(`${API_BASE_URL}/v1/chat/stream`, {
    method: "POST",
    headers,
    body: JSON.stringify({
      message,
      protocolVersion: 2,
      expectedRouteVersion,
      clientRequestId,
    }),
    signal,
    credentials: "include",
    cache: "no-store",
  });

  if (!response.ok) {
    const body = await response.json().catch(() => null);
    const code = body?.error?.code ?? body?.detail?.code;
    const message =
      response.status === 401
        ? "登录会话已失效，请重新登录。"
        : `对话请求失败（HTTP ${response.status}）。`;
    throw new ChatRequestError(
      message,
      typeof code === "string" ? code : undefined,
    );
  }

  const reader = response.body?.getReader();
  if (!reader) throw new ChatRequestError("响应体不可读。");

  const decoder = new TextDecoder();
  const data: string[] = [];
  let buffer = "";
  try {
    while (true) {
      const { done, value } = await reader.read();
      buffer += decoder.decode(value, { stream: !done });
      let newline = buffer.indexOf("\n");
      while (newline >= 0) {
        const line = buffer.slice(0, newline).replace(/\r$/, "");
        buffer = buffer.slice(newline + 1);
        if (line === "" && data.length) {
          const event = parseEvent(data.join("\n"));
          data.length = 0;
          if (event) {
            yield event;
            if (event.type === "terminal") return;
          }
        } else if (line.startsWith("data:")) {
          data.push(line.slice(5).replace(/^ /, ""));
        }
        newline = buffer.indexOf("\n");
      }
      if (done) break;
    }
    throw new ChatRequestError(
      "与推理服务的连接中断，结果未确认。",
      "AI_STREAM_INTERRUPTED",
    );
  } finally {
    try {
      await reader.cancel();
    } catch {
      // The connection may already be closed or aborted.
    } finally {
      reader.releaseLock();
    }
  }
}
