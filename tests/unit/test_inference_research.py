from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend.inference import research
from backend.integrations import codex_client


@pytest.mark.asyncio
async def test_remote_research_retains_address_model_and_deadline_after_preflight(monkeypatch):
    settings = SimpleNamespace(
        codex_runner_url="http://runner-a.example",
        codex_runner_token="fixture-runner-token",
        codex_timeout_seconds=30,
        daily_research_model=None,
        codex_model=None,
        daily_research_timeout_seconds=300,
    )
    preflight = AsyncMock(return_value={"version": "codex-cli fixture", "selectedModel": "approved"})
    monkeypatch.setattr(codex_client, "preflight", preflight)
    result = {"summary": "public"}
    received = []

    async def invoke(runner, prompt, schema, **options):
        received.append((runner.codex_runner_url, runner.codex_runner_token, prompt, schema, options))
        return result

    monkeypatch.setattr(codex_client, "research", invoke)
    local = AsyncMock(side_effect=AssertionError("must not use local CLI"))
    route = await research.prepare_public_research(settings, preflight_local=local)

    settings.codex_runner_url = ""
    settings.codex_runner_token = "different-token"
    settings.daily_research_model = "changed"
    settings.daily_research_timeout_seconds = 600
    identity, lifecycle = {"fixture": "run"}, object()

    answer = await research.execute_public_research(
        route, "public input", {"type": "object"},
        identity=identity, lifecycle=lifecycle, run_local=local,
    )
    assert answer is result
    assert route.remote
    assert route.cli_version == "codex-cli fixture"
    assert route.model == "approved"
    assert "fixture-runner-token" not in repr(route)
    assert received == [(
        "http://runner-a.example", "fixture-runner-token", "public input", {"type": "object"},
        {"timeout": 300, "model": "approved", "identity": identity,
         "on_exit": None, "on_output": None, "on_progress": None, "trace_usage": False},
    )]
    local.assert_not_awaited()


@pytest.mark.asyncio
async def test_local_research_keeps_preflight_executable_and_lifecycle(monkeypatch):
    settings = SimpleNamespace(
        codex_runner_url="",
        daily_research_codex_path="configured-path",
        daily_research_model="research-model",
        codex_model="chat-model",
        daily_research_timeout_seconds=900,
        provider_code="openai",
    )
    preflight_local = AsyncMock(return_value={
        "executable": "resolved-path", "version": "codex-cli fixture", "selectedModel": "cli-default",
    })
    run_local = AsyncMock(return_value={"summary": "local"})
    remote = AsyncMock(side_effect=AssertionError("must not use remote CLI"))
    monkeypatch.setattr(codex_client, "preflight", remote)
    monkeypatch.setattr(codex_client, "research", remote)

    route = await research.prepare_public_research(settings, preflight_local=preflight_local)
    lifecycle = object()
    answer = await research.execute_public_research(
        route, "packet", {"type": "object"}, identity={}, lifecycle=lifecycle, run_local=run_local,
    )

    assert answer == {"summary": "local"}
    assert not route.remote
    preflight_local.assert_awaited_once_with("configured-path")
    run_local.assert_awaited_once_with(
        "resolved-path", "packet", {"type": "object"},
        timeout=900, model="research-model", lifecycle=lifecycle,
    )
    remote.assert_not_awaited()


@pytest.mark.asyncio
async def test_remote_preflight_failure_never_falls_back_to_local(monkeypatch):
    settings = SimpleNamespace(
        codex_runner_url="http://runner.example",
        daily_research_codex_path="available-local",
        daily_research_timeout_seconds=900,
    )
    probe = AsyncMock(side_effect=codex_client.CodexCallError("unavailable"))
    monkeypatch.setattr(codex_client, "preflight", probe)
    local = AsyncMock()

    with pytest.raises(codex_client.CodexCallError):
        await research.prepare_public_research(settings, preflight_local=local)
    probe.assert_awaited_once()
    local.assert_not_awaited()
