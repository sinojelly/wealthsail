"""Dispatch a locked inference route to its configured implementation."""

from __future__ import annotations

from contextlib import aclosing
from typing import TYPE_CHECKING

from backend.ai_usage.tracker import trace_inference, trace_stream
from backend.integrations import codex_client

if TYPE_CHECKING:
    from backend.config import Settings
    from backend.inference.configuration import ResolvedRoute


async def stream(
    settings: Settings, route: ResolvedRoute | None, *, system_prompt: str, user_prompt: str
):
    if route is None or route.mode == "CODEX_CLI":
        source = codex_client.stream_chat(
            settings, system_prompt=system_prompt, user_prompt=user_prompt,
            model=route.model_id if route else settings.codex_model,
        )
    else:
        from backend.inference import providers

        source = trace_stream(
            settings, model=route.model_id, route=route, operation_iterator=providers.stream(
                route.provider_code, credential=route.credential, model_id=route.model_id,
                params=route.params, system_prompt=system_prompt, user_prompt=user_prompt,
            ),
        )
    async with aclosing(source):
        async for event in source:
            yield event


async def complete(
    settings: Settings, route: ResolvedRoute | None, *, system_prompt: str,
    user_prompt: str, json_mode: bool,
) -> dict:
    if route is None or route.mode == "CODEX_CLI":
        kwargs = {"system_prompt": system_prompt, "user_prompt": user_prompt, "json_mode": json_mode}
        if route is not None:
            kwargs["model"] = route.model_id
        return await codex_client.completion(settings, **kwargs)

    from backend.inference import providers

    return await trace_inference(
        settings, model=route.model_id, call_type="completion", route=route,
        operation=lambda: providers.complete(
            route.provider_code, credential=route.credential, model_id=route.model_id,
            params=route.params, system_prompt=system_prompt, user_prompt=user_prompt,
            json_mode=json_mode,
        ),
    )
