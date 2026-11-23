"""Paid API attempts use response telemetry with the locked provider identity."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend.ai_usage import repository, tracker


@pytest.mark.asyncio
async def test_api_usage_preserves_provider_and_never_samples_cli_account(monkeypatch):
    write = AsyncMock()
    monkeypatch.setattr(
        tracker, "active_task", lambda: SimpleNamespace(id="task", start=AsyncMock(), write=write),
    )
    snapshot = AsyncMock()
    monkeypatch.setattr(tracker, "account_snapshot", snapshot)
    route = SimpleNamespace(mode="API_KEY", provider_code="openai", route_version="route-8")

    async def paid_operation():
        return {"content": "result", "model": "provider-model", "usage": {"input_tokens": 7, "output_tokens": 3}}

    await tracker.trace_inference(
        object(), model="requested-model", call_type="completion", operation=paid_operation, route=route,
    )

    snapshot.assert_not_called()
    kind, finished = write.await_args.args
    assert kind == "finish_call"
    assert finished["route"] == {
        "mode": "API_KEY", "providerCode": "openai", "routeVersion": "route-8",
        "requestedModel": "requested-model",
    }
    assert finished["model"] == "provider-model"
    assert finished["tokens"]["totalTokens"] == 10


def test_usage_history_dto_displays_the_original_api_route():
    dto = repository.call_dto({
        "id": "call", "model": "resolved", "call_type": "chat",
        "status": "SUCCEEDED", "started_at": None, "finished_at": None,
        "details": {"route": {
            "mode": "API_KEY", "providerCode": "deepseek", "routeVersion": "8",
            "requestedModel": "deepseek-chat",
        }},
    })
    assert (dto["providerCode"], dto["mode"], dto["requestedModel"]) == ("deepseek", "API_KEY", "deepseek-chat")
