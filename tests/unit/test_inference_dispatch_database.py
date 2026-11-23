"""The chat route replays request status through the real PostgreSQL boundary."""

from contextlib import asynccontextmanager
import json
from unittest.mock import AsyncMock
from uuid import UUID

import asyncpg
from httpx import ASGITransport, AsyncClient
import pytest

from backend.chat import api
from backend.chat.service import ChatService
from backend.config import Settings
from backend.dependencies import get_pool, get_settings_dep, get_tenant_context
from backend.inference.configuration import ResolvedRoute, RouteError
from backend.inference import providers
from backend.integrations import codex_client
from backend.main import create_app

from test_inference_configuration_database import _isolated_dsn, _member, _settings


@pytest.mark.asyncio
async def test_completed_chat_is_not_repeated_after_route_switch(monkeypatch):
    async with asyncpg.create_pool(_isolated_dsn(), min_size=1, max_size=4) as pool:
        actor = await _member(pool)
        route = ResolvedRoute("API_KEY", "openai", "example-model", {}, "original-version")
        resolve = AsyncMock(return_value=route)
        monkeypatch.setattr(api, "resolve_personal_route", resolve)
        monkeypatch.setattr(ChatService, "build_system_context", AsyncMock(return_value="context"))

        @asynccontextmanager
        async def no_usage(*args, **kwargs):
            yield

        async def events(*args, **kwargs):
            yield {"type": "delta", "delta": "answer"}
            yield {"type": "terminal", "done": True, "status": "SUCCEEDED"}

        monkeypatch.setattr(api, "usage_task", no_usage)
        monkeypatch.setattr(ChatService, "stream_events", events)
        app = create_app()
        app.dependency_overrides[get_pool] = lambda: pool
        app.dependency_overrides[get_tenant_context] = lambda: actor
        app.dependency_overrides[get_settings_dep] = lambda: Settings(_env_file=None, jwt_secret="t" * 40)
        request = {
            "message": "fixture private prompt", "protocolVersion": 2,
            "expectedRouteVersion": "original-version", "clientRequestId": "original-id",
        }
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            original = await client.post("/api/v1/chat/stream", json=request)
            assert original.status_code == 200
            assert "SUCCEEDED" in original.text
            resolve.side_effect = RouteError("AI_ROUTE_CHANGED", "changed", status=409)
            replay = await client.post("/api/v1/chat/stream", json=request)
            assert replay.status_code == 409
            assert replay.json()["error"]["code"] == "AI_REQUEST_ALREADY_FINISHED"
            assert resolve.await_count == 1
            conflict = await client.post("/api/v1/chat/stream", json={**request, "message": "new prompt"})
            assert conflict.json()["error"]["code"] == "AI_REQUEST_CONFLICT"

            status = await client.get("/api/v1/ai/me/dispatches?purpose=CHAT&clientRequestId=original-id")
            assert status.status_code == 200
            assert status.json()["data"]["status"] == "SUCCEEDED"
            assert status.json()["data"]["route"]["routeVersion"] == "original-version"
            dispatch_id = status.json()["data"]["dispatchId"]
            other_actor = await _member(pool, UUID(actor.tenant_id), role="VIEWER")
            app.dependency_overrides[get_tenant_context] = lambda: other_actor
            invisible = await client.get(f"/api/v1/ai/me/dispatches/{dispatch_id}")
            assert invisible.status_code == 404

        async with pool.acquire() as conn:
            evidence = await conn.fetchval(
                "SELECT d::text FROM research.ai_chat_dispatches d WHERE user_id=$1", UUID(actor.user_id),
            )
            assert "fixture private prompt" not in evidence
            assert "answer" not in evidence


@pytest.mark.asyncio
async def test_configured_chat_switches_adapters_and_records_api_usage(monkeypatch):
    async with asyncpg.create_pool(_isolated_dsn(), min_size=1, max_size=4) as pool:
        actor = await _member(pool)
        settings = _settings().model_copy(update={"jwt_secret": "f" * 40, "codex_model": "fixture-codex"})
        observed = []
        monkeypatch.setattr(codex_client, "is_configured", lambda _: True)
        monkeypatch.setattr(ChatService, "read_database_context", AsyncMock(return_value={"holdings": "PRIVATE"}))

        async def system_context(_, facts, __):
            return json.dumps(facts)

        async def cli(_, **kwargs):
            assert "PRIVATE" in kwargs["system_prompt"]
            observed.append(("codex", kwargs["model"]))
            yield {"delta": "CLI text"}
            yield {"done": True}

        async def provider(code, **kwargs):
            assert "PRIVATE" not in kwargs["system_prompt"]
            assert kwargs["credential"] == "fixture-credential"
            assert kwargs["params"] == {"maxOutputTokens": 120}
            observed.append((code, kwargs["model_id"]))
            if kwargs["user_prompt"] == "fail":
                raise providers.ProviderError("AI_RATE_LIMITED")
            yield {"delta": "API text"}
            yield {"done": True, "model": "gpt-4.1-mini", "usage": {"prompt_tokens": 8, "completion_tokens": 5}}

        monkeypatch.setattr(ChatService, "build_system_context", system_context)
        monkeypatch.setattr(codex_client, "stream_chat", cli)
        monkeypatch.setattr(providers, "stream", provider)
        app = create_app()
        app.dependency_overrides[get_pool] = lambda: pool
        app.dependency_overrides[get_tenant_context] = lambda: actor
        app.dependency_overrides[get_settings_dep] = lambda: settings
        config_url = "/api/v1/ai/me/configuration"
        chat_url = "/api/v1/chat/stream"

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            async def submit(configuration, client_id, message="question"):
                return await client.post(chat_url, json={
                    "message": message, "protocolVersion": 2, "clientRequestId": client_id,
                    "expectedRouteVersion": configuration["effectiveRoute"]["routeVersion"],
                })

            first = (await client.get(config_url)).json()["data"]
            assert "CLI text" in (await submit(first, "cli-first")).text
            api_reply = await client.put(config_url, json={
                "mode": "API_KEY", "expectedBindingRevision": first["bindingRevision"],
                "providerCode": "openai", "modelId": "gpt-4.1-mini", "credentialAction": "REPLACE",
                "apiKey": "fixture-credential", "params": {"maxOutputTokens": 120},
            })
            assert api_reply.status_code == 200
            api_config = api_reply.json()["data"]
            assert (await submit(first, "stale-route")).json()["error"]["code"] == "AI_ROUTE_CHANGED"
            assert "API text" in (await submit(api_config, "api-first")).text
            assert "AI_RATE_LIMITED" in (await submit(api_config, "api-failed", "fail")).text
            cli_config = (await client.put(config_url, json={
                "mode": "CODEX_CLI", "expectedBindingRevision": api_config["bindingRevision"],
            })).json()["data"]
            assert "CLI text" in (await submit(cli_config, "cli-final")).text
            usage = (await client.get("/api/v1/ai/me/usage")).json()["data"]

        assert observed == [
            ("codex", "fixture-codex"), ("openai", "gpt-4.1-mini"),
            ("openai", "gpt-4.1-mini"), ("codex", "fixture-codex"),
        ]
        api_calls = [call for task in usage["tasks"] for call in task["calls"]]
        assert {(call["providerCode"], call["status"], call["totalTokens"]) for call in api_calls} == {
            ("openai", "SUCCEEDED", 13), ("openai", "FAILED", None),
        }
