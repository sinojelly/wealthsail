"""The chat entry point exposes the route used by its stream."""

import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest

from backend.chat import api
from backend.chat.service import ChatService
from backend.common.tenancy import TenantContext
from backend.config import Settings
from backend.inference.configuration import default_cli_route
from backend.integrations import codex_client


def sse_events(chunks):
    return [json.loads(chunk.removeprefix("data: ")) for chunk in chunks if chunk.startswith("data: ")]


def patch_context(monkeypatch):
    @asynccontextmanager
    async def transaction(*_args, **_kwargs):
        yield object()

    @asynccontextmanager
    async def task(*_args, **_kwargs):
        yield None

    monkeypatch.setattr(api, "tenant_transaction", transaction)
    monkeypatch.setattr(api, "usage_task", task)
    monkeypatch.setattr(api, "resolve_personal_route", AsyncMock(
        side_effect=lambda _pool, _ctx, settings, _version: default_cli_route(settings),
    ))
    monkeypatch.setattr(ChatService, "read_database_context", AsyncMock(return_value={"holdings": "private units"}))
    monkeypatch.setattr(ChatService, "build_system_context", AsyncMock(return_value="system context"))


@pytest.mark.asyncio
async def test_v2_reports_the_legacy_codex_route_and_terminal_usage(monkeypatch):
    patch_context(monkeypatch)
    monkeypatch.setattr(codex_client, "is_configured", lambda _: True)

    async def stream(*_args, **kwargs):
        assert kwargs["model"] == "configured-model"
        yield {"delta": "答案"}
        yield {"done": True, "model": "configured-model", "usage": {"input_tokens": 2, "output_tokens": 1}}

    monkeypatch.setattr(codex_client, "stream_chat", stream)
    response = await api.chat_stream(
        api.ChatMessage(message="hello", protocolVersion=2),
        pool=object(),
        ctx=TenantContext("user-1", "tenant-1", tenant_role="OWNER"),
        settings=Settings(_env_file=None, codex_model="configured-model"),
    )

    events = sse_events([chunk async for chunk in response.body_iterator])
    assert [event.get("type") for event in events] == ["started", "delta", "terminal"]
    assert [event["seq"] for event in events] == [1, 2, 3]
    assert events[0]["route"]["mode"] == "CODEX_CLI"
    assert events[0]["route"]["modelId"] == "configured-model"
    assert events[1]["delta"] == "答案"
    assert events[2]["status"] == "SUCCEEDED"
    assert events[2]["usage"]["inputTokens"] == 2
