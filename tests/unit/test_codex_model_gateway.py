"""Report callers keep their interface while every model execution uses Codex."""

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend.integrations import codex_client, model_gateway


@pytest.mark.asyncio
async def test_report_gateway_uses_codex_without_any_model_api_key(monkeypatch):
    call = AsyncMock(return_value={"content": '{"summary":"report"}', "model": "approved-codex", "usage": {"input_tokens": 12, "output_tokens": 5}, "cost_cny": "0.0000"})
    monkeypatch.setattr(codex_client, "completion", call)
    settings = SimpleNamespace(model_api_key=None, codex_model=None)
    result = await model_gateway.chat_completion(settings=settings, system_prompt="tenant facts", user_prompt="report")
    assert result.content == '{"summary":"report"}'
    assert result.model == "approved-codex"
    assert result.usage == {"prompt_tokens": 12, "completion_tokens": 5}
    assert result.cost_cny == Decimal("0.0000")
    call.assert_awaited_once_with(settings, system_prompt="tenant facts", user_prompt="report", json_mode=True)


@pytest.mark.asyncio
async def test_gateway_preserves_cached_tokens_without_counting_them_twice(monkeypatch):
    monkeypatch.setattr(codex_client, "completion", AsyncMock(return_value={
        "content": "{}", "model": "fixture", "usage": {"prompt_tokens": 100, "cached_input_tokens": 75, "completion_tokens": 9, "total_tokens": 109},
    }))
    result = await model_gateway.chat_completion(settings=SimpleNamespace(), system_prompt="facts", user_prompt="report")
    assert result.usage == {"prompt_tokens": 100, "cached_input_tokens": 75, "completion_tokens": 9, "total_tokens": 109}


@pytest.mark.asyncio
async def test_report_gateway_uses_locked_api_route_and_unknown_cost(monkeypatch):
    from backend.inference import providers

    api = AsyncMock(return_value={"content": "{}", "model": "actual-model", "usage": {"prompt_tokens": 8}})
    cli = AsyncMock(side_effect=AssertionError("CLI must not run for an API route"))
    monkeypatch.setattr(providers, "complete", api)
    monkeypatch.setattr(codex_client, "completion", cli)
    route = SimpleNamespace(
        mode="API_KEY", provider_code="openai", model_id="requested-model",
        params={"maxOutputTokens": 128}, credential="fixture", route_version="route-7",
    )

    result = await model_gateway.chat_completion(
        settings=SimpleNamespace(), system_prompt="approved context", user_prompt="report", route=route,
    )

    assert (result.provider, result.model, result.cost_cny) == ("openai", "actual-model", None)
    api.assert_awaited_once_with(
        "openai", credential="fixture", model_id="requested-model", params={"maxOutputTokens": 128},
        system_prompt="approved context", user_prompt="report", json_mode=True,
    )
    cli.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("error,expected", [(codex_client.CodexNotConfiguredError("safe"), model_gateway.ModelNotConfiguredError), (codex_client.CodexCallError("safe"), model_gateway.ModelCallError)])
async def test_report_gateway_maps_safe_errors_without_provider_retry(monkeypatch, error, expected):
    call = AsyncMock(side_effect=error)
    monkeypatch.setattr(codex_client, "completion", call)
    with pytest.raises(expected):
        await model_gateway.chat_completion(settings=SimpleNamespace(), system_prompt="scope", user_prompt="text")
    assert call.await_count == 1
