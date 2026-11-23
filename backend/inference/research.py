"""Routes for public research with trusted execution receipts."""

from __future__ import annotations

from dataclasses import dataclass, field

from backend.integrations import codex_client
from backend.integrations.codex_research import (
    CodexUnavailableError,
    preflight_codex,
    run_codex_research,
)


@dataclass(frozen=True)
class _Runner:
    codex_runner_url: str
    codex_runner_token: str = field(repr=False)
    codex_timeout_seconds: float


@dataclass(frozen=True)
class PublicResearchRoute:
    """The platform's preflighted CLI route for one public research execution."""

    model: str | None
    timeout: float
    cli_version: str | None
    executable: str | None
    runner: _Runner | None = field(repr=False)

    @property
    def remote(self) -> bool:
        return self.runner is not None


async def prepare_public_research(settings, *, preflight_local=preflight_codex) -> PublicResearchRoute:
    """Resolve only the preset public CLI before acquiring a research slot."""
    model = getattr(settings, "daily_research_model", None) or getattr(settings, "codex_model", None)
    timeout = settings.daily_research_timeout_seconds
    url = getattr(settings, "codex_runner_url", "")
    runner = None
    if url:
        runner = _Runner(
            url, getattr(settings, "codex_runner_token", ""),
            getattr(settings, "codex_timeout_seconds", 90),
        )
        cli = await codex_client.preflight(runner)
    else:
        cli = await preflight_local(settings.daily_research_codex_path)
    executable = cli.get("executable") if runner is None else None
    if runner is None and not executable:
        raise CodexUnavailableError("Codex executable is unavailable")
    return PublicResearchRoute(
        model=model or cli.get("selectedModel"), timeout=timeout, cli_version=cli.get("version"),
        executable=executable, runner=runner,
    )


async def execute_public_research(
    route: PublicResearchRoute, prompt, schema, *, identity, lifecycle,
    on_exit=None, on_output=None, on_progress=None, run_local=run_codex_research,
):
    """Dispatch once, preserving the remote identity or the local process lifecycle."""
    if route.runner is not None:
        return await codex_client.research(
            route.runner, prompt, schema, timeout=route.timeout, model=route.model,
            identity=identity, on_exit=on_exit, on_output=on_output,
            on_progress=on_progress, trace_usage=False,
        )
    return await run_local(
        route.executable, prompt, schema, timeout=route.timeout,
        model=route.model, lifecycle=lifecycle,
    )
