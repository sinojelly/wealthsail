"""Chat API: POST /api/v1/chat/stream — SSE streaming endpoint."""

from __future__ import annotations

from contextlib import aclosing
import logging
from typing import AsyncGenerator, Literal
from uuid import uuid4

import anyio
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from backend.ai_usage.tracker import usage_task
from backend.chat.service import ChatService, ChatRequest, _sse, legacy_event
from backend.common.database import Pool, tenant_transaction
from backend.common.tenancy import TenantContext
from backend.config import Settings
from backend.dependencies import (
    get_pool,
    get_settings_dep,
    get_tenant_context,
)
from backend.inference import dispatch
from backend.inference.configuration import resolve_personal_route

router = APIRouter(prefix="/chat", tags=["chat"])
logger = logging.getLogger(__name__)


class ClosingStreamingResponse(StreamingResponse):
    """Close a body suspended at yield when ASGI sending fails or disconnects."""

    async def __call__(self, scope, receive, send):
        try:
            return await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                close = getattr(self.body_iterator, "aclose", None)
                if close is not None:
                    await close()


class ChatMessage(BaseModel):
    message: str = Field(min_length=1, max_length=4000, description="用户消息内容")
    model: str | None = Field(default=None, description="可选覆盖模型名称")
    expectedRouteVersion: str | None = Field(default=None, max_length=128)
    clientRequestId: str | None = Field(default=None, pattern=dispatch.CLIENT_REQUEST_ID_PATTERN)
    protocolVersion: Literal[1, 2] = 1


def _resolve_model(requested: str | None, configured: str) -> str:
    """Allow the configured production model only; callers cannot choose cost."""
    if requested is None or requested == configured:
        return configured
    raise ValueError("requested chat model is not allowed")


@router.post("/stream", response_model=None)
async def chat_stream(
    body: ChatMessage,
    pool: Pool = Depends(get_pool),
    ctx: TenantContext = Depends(get_tenant_context),
    settings: Settings = Depends(get_settings_dep),
) -> StreamingResponse:
    """Resolve the effective route before opening the response."""
    chat_svc = ChatService(settings)
    digest = None
    if body.clientRequestId is not None:
        digest = dispatch.input_digest(settings, ctx, body.message, body.model)
        await dispatch.reject_existing(pool, ctx, body.clientRequestId, digest)
    route = await resolve_personal_route(pool, ctx, settings, body.expectedRouteVersion)
    try:
        model = _resolve_model(body.model, route.model_id or "codex")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="请求的模型未获准使用") from exc

    dispatch_id = uuid4()
    if body.clientRequestId is not None and digest is not None:
        await dispatch.claim(pool, ctx, dispatch_id, body.clientRequestId, digest, route)
    provider_entered = False

    async def _reply_stream():
        nonlocal provider_entered
        database_context = {}
        if route.mode == "CODEX_CLI":
            async with tenant_transaction(pool, ctx.user_id, ctx.tenant_id) as conn:
                database_context = await chat_svc.read_database_context(conn, ctx.tenant_id)
        system_context = await chat_svc.build_system_context(database_context, body.message)
        request = ChatRequest(
            user_id=ctx.user_id,
            tenant_id=ctx.tenant_id,
            message=body.message,
            model=model,
        )
        provider_entered = True
        async with aclosing(chat_svc.stream_events(request, system_context, route)) as events:
            async for event in events:
                yield event

    async def _event_stream() -> AsyncGenerator[str, None]:
        terminal = None
        versioned = body.protocolVersion == 2
        seq = 0
        try:
            async with usage_task(
                pool, settings, tenant_id=ctx.tenant_id, user_id=ctx.user_id,
                task_type="CHAT", task_name="投研对话",
            ):
                if versioned:
                    seq += 1
                    yield _sse({"type": "started", "seq": seq, "dispatchId": str(dispatch_id), "route": route.public()})
                async with aclosing(_reply_stream()) as events:
                    async for event in events:
                        if event is None:
                            yield ": heartbeat\n\n"
                        elif event["type"] == "terminal":
                            terminal = event
                        elif versioned:
                            seq += 1
                            yield _sse({**event, "seq": seq})
                        else:
                            yield _sse({"delta": event["delta"]})
        finally:
            if body.clientRequestId is not None:
                status = terminal["status"] if terminal else ("UNCERTAIN" if provider_entered else "CANCELLED")
                try:
                    with anyio.fail_after(3, shield=True):
                        await dispatch.finish(pool, ctx, dispatch_id, status, terminal and terminal.get("errorCode"))
                except Exception as error:
                    logger.warning("chat dispatch finalization failed error_class=%s", type(error).__name__)
        if terminal is not None:
            if versioned:
                yield _sse({**terminal, "seq": seq + 1})
            else:
                for chunk in legacy_event(terminal):
                    yield chunk

    return ClosingStreamingResponse(
        _event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",  # 兼容 Nginx 反向代理的流式缓冲
            "Connection": "keep-alive",
        },
    )
