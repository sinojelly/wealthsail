import { useState, useRef, useEffect, useCallback } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { Bot, Send, X, Loader2, MessageSquare } from "lucide-react";
import {
  aiRouteLabel,
  useAiConfiguration,
  type EffectiveAiRoute,
} from "../../api/ai-configuration";
import {
  getSession,
  getSessionSubject,
  useAuthSession,
} from "../../app/auth-session";
import { createIdempotencyKey } from "../../lib/idempotency";
import { ChatRequestError, streamChat } from "./chat-stream";

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------
interface ChatMessage {
  id: string;
  role: "user" | "assistant";
  content: string;
  route?: EffectiveAiRoute;
  error?: string;
  stopNotice?: string;
  totalTokens?: number | null;
  observedModel?: string | null;
}

const ERROR_MESSAGES: Record<string, string> = {
  AI_ROUTE_CHANGED: "推理配置已变更，请核对当前方式后重新发送。",
  AI_NOT_CONFIGURED: "推理配置不可用，请在个人中心检查 AI 推理设置。",
  AI_PROVIDER_AUTH_FAILED: "服务商认证失败，请检查 AI 推理配置。",
  AI_RATE_LIMITED: "服务商暂时限流，请稍后再试。",
  AI_QUOTA_EXHAUSTED: "服务商额度不足，请检查推理账户。",
  AI_OUTPUT_INCOMPLETE: "模型输出未完整结束。",
  AI_REQUEST_IN_PROGRESS: "此问题仍在生成。",
  AI_REQUEST_ALREADY_FINISHED: "此问题已经结束，本次没有重新生成。",
};

// ---------------------------------------------------------------------------
// Component
// ---------------------------------------------------------------------------
function SessionChatDrawer({ subject }: { subject: string }) {
  const [open, setOpen] = useState(false);
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [input, setInput] = useState("");
  const [streaming, setStreaming] = useState(false);
  const {
    data: configuration,
    refetch: refreshRoute,
    isError: routeError,
  } = useAiConfiguration(open);
  const route = configuration?.effectiveRoute;
  const inFlight = useRef<AbortController | null>(null);
  const queuedMarketAsk = useRef(0);
  const messagesEndRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const toggleRef = useRef<HTMLButtonElement>(null);

  useEffect(
    () => () => {
      queuedMarketAsk.current += 1;
      inFlight.current?.abort();
    },
    [],
  );

  // Auto-scroll to bottom
  useEffect(() => {
    messagesEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages, streaming]);

  // Focus input when drawer opens
  useEffect(() => {
    if (!open) return;
    const timer = setTimeout(() => inputRef.current?.focus(), 100);
    return () => clearTimeout(timer);
  }, [open]);

  const closeDrawer = useCallback(() => {
    queuedMarketAsk.current += 1;
    inFlight.current?.abort();
    setOpen(false);
    toggleRef.current?.focus();
  }, []);

  useEffect(() => {
    if (!open) return;
    function onKeyDown(event: KeyboardEvent) {
      if (event.key === "Escape") closeDrawer();
    }
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [closeDrawer, open]);

  const sendText = useCallback(
    async (text: string, expectedRouteVersion: string) => {
      const trimmed = text.trim();
      if (
        !trimmed ||
        inFlight.current ||
        getSessionSubject(getSession()) !== subject
      )
        return;
      const commandId = createIdempotencyKey();
      const controller = new AbortController();
      inFlight.current = controller;
      const userMsg: ChatMessage = {
        id: `u-${commandId}`,
        role: "user",
        content: trimmed,
      };
      const assistantId = `a-${commandId}`;
      const assistantMsg: ChatMessage = {
        id: assistantId,
        role: "assistant",
        content: "",
      };

      setInput("");
      setMessages((prev) => [...prev, userMsg, assistantMsg]);
      setStreaming(true);

      function patchReply(
        patch: (message: ChatMessage) => Partial<ChatMessage>,
      ) {
        if (getSessionSubject(getSession()) !== subject) return;
        setMessages((previous) =>
          previous.map((item) =>
            item.id === assistantId ? { ...item, ...patch(item) } : item,
          ),
        );
      }
      try {
        for await (const event of streamChat(
          trimmed,
          expectedRouteVersion,
          commandId,
          controller.signal,
        )) {
          if (controller.signal.aborted) break;
          if (event.type === "started")
            patchReply(() => ({ route: event.route }));
          if (event.type === "delta")
            patchReply((item) => ({ content: item.content + event.delta }));
          if (event.type === "terminal")
            patchReply(() => ({
              observedModel: event.observedModel,
              totalTokens: event.usage?.totalTokens,
              stopNotice:
                event.status === "CANCELLED" ? "生成已停止。" : undefined,
              error:
                event.status === "SUCCEEDED" || event.status === "CANCELLED"
                  ? undefined
                  : (ERROR_MESSAGES[event.errorCode ?? ""] ??
                    event.message ??
                    "推理未成功完成。"),
            }));
        }
      } catch (err: unknown) {
        if (!controller.signal.aborted) {
          const code = err instanceof ChatRequestError ? err.code : undefined;
          patchReply(() => ({
            error:
              ERROR_MESSAGES[code ?? ""] ??
              (err instanceof ChatRequestError
                ? err.message
                : "与推理服务的连接中断，结果未确认。"),
          }));
          if (
            code === "AI_ROUTE_CHANGED" &&
            getSessionSubject(getSession()) === subject
          ) {
            setInput(trimmed);
            await refreshRoute();
          }
        }
      } finally {
        if (inFlight.current === controller) inFlight.current = null;
        if (getSessionSubject(getSession()) === subject) {
          if (controller.signal.aborted)
            patchReply(() => ({ stopNotice: "生成已停止。" }));
          setStreaming(false);
        }
      }
    },
    [refreshRoute, subject],
  );

  const sendMessage = useCallback(() => {
    if (route) void sendText(input, route.routeVersion);
  }, [input, route, sendText]);

  // 外部触发：市场热点点击行等 → 打开抽屉并直接提问
  useEffect(() => {
    function onAsk(event: Event) {
      const detail = (event as CustomEvent<{ message?: string }>).detail;
      if (!detail?.message || subject === "anonymous") return;
      setOpen(true);
      if (route) {
        void sendText(detail.message, route.routeVersion);
      } else {
        const question = detail.message;
        const sequence = ++queuedMarketAsk.current;
        setInput(question);
        void refreshRoute().then(({ data }) => {
          const version = data?.effectiveRoute.routeVersion;
          if (sequence === queuedMarketAsk.current && version) {
            void sendText(question, version);
          }
        });
      }
    }
    window.addEventListener("wealthsail:chat-ask", onAsk);
    return () => window.removeEventListener("wealthsail:chat-ask", onAsk);
  }, [refreshRoute, route, sendText, subject]);

  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      sendMessage();
    }
  };

  return (
    <>
      {/* Floating toggle button */}
      <button
        ref={toggleRef}
        className="chat-fab"
        onClick={() => (open ? closeDrawer() : setOpen(true))}
        aria-label={open ? "关闭对话" : "打开 AI 对话"}
        title={open ? "关闭对话" : "AI 投研助手"}
      >
        {open ? <X size={22} /> : <MessageSquare size={22} />}
      </button>

      {/* Drawer panel */}
      {open && (
        <div
          className="chat-drawer"
          role="dialog"
          aria-modal="true"
          aria-label="WealthSail 投研助手"
        >
          {/* Header */}
          <div className="chat-header">
            <Bot size={20} />
            <span>WealthSail 投研助手</span>
            <button
              className="chat-close"
              onClick={closeDrawer}
              aria-label="关闭"
            >
              <X size={18} />
            </button>
          </div>
          <div className="chat-route">
            {route ? (
              `当前推理：${aiRouteLabel(route)}`
            ) : routeError ? (
              <button
                type="button"
                className="btn-ghost"
                onClick={() => void refreshRoute()}
              >
                推理配置加载失败 · 重试
              </button>
            ) : (
              "正在读取推理配置…"
            )}
          </div>

          {/* Messages area */}
          <div
            className="chat-messages"
            aria-live="polite"
            aria-busy={streaming}
          >
            {messages.length === 0 && (
              <div className="chat-welcome">
                <Bot size={32} />
                <p>你好，我是 WealthSail 投研助手</p>
                <span>我可以帮你解读持仓、分析市场、回答投研问题</span>
              </div>
            )}

            {messages.map((msg) => (
              <div
                key={msg.id}
                className={`chat-bubble ${msg.role === "user" ? "user" : "assistant"}`}
              >
                {msg.role === "user" ? (
                  <p>{msg.content}</p>
                ) : (
                  <>
                    {msg.route ? (
                      <div className="chat-answer-route">
                        {aiRouteLabel(msg.route, msg.observedModel)}
                      </div>
                    ) : null}
                    {msg.content ? (
                      <div className="chat-markdown">
                        <ReactMarkdown remarkPlugins={[remarkGfm]}>
                          {msg.content}
                        </ReactMarkdown>
                      </div>
                    ) : streaming &&
                      msg.id === messages.at(-1)?.id &&
                      !msg.error ? (
                      <div className="chat-typing">
                        <Loader2 size={16} className="spin" />
                        <span>思考中...</span>
                      </div>
                    ) : null}
                    {msg.error ? (
                      <p className="field-error" role="alert">
                        {msg.error}
                      </p>
                    ) : null}
                    {msg.stopNotice ? (
                      <p className="chat-answer-route" role="status">
                        {msg.stopNotice}
                      </p>
                    ) : null}
                    {msg.totalTokens != null ? (
                      <div className="chat-answer-route">
                        {msg.totalTokens} Token
                      </div>
                    ) : null}
                  </>
                )}
              </div>
            ))}
            <div ref={messagesEndRef} />
          </div>

          {/* Input area */}
          <div className="chat-input-bar">
            <input
              ref={inputRef}
              className="chat-input"
              aria-label="向投研助手提问"
              placeholder="输入你的问题…"
              value={input}
              onChange={(e) => {
                queuedMarketAsk.current += 1;
                setInput(e.target.value);
              }}
              onKeyDown={handleKeyDown}
              disabled={streaming}
              maxLength={4000}
            />
            {streaming ? (
              <button
                className="chat-send chat-send--stop"
                onClick={() => inFlight.current?.abort()}
                aria-label="停止生成"
                title="停止生成"
              >
                <X size={18} />
              </button>
            ) : (
              <button
                className="chat-send"
                onClick={sendMessage}
                disabled={!input.trim() || !route}
                aria-label="发送"
              >
                <Send size={18} />
              </button>
            )}
          </div>
        </div>
      )}
    </>
  );
}

export default function ChatDrawer() {
  const subject = getSessionSubject(useAuthSession());
  return <SessionChatDrawer key={subject} subject={subject} />;
}
