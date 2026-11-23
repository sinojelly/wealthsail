"""Compatibility interface for report generation over the inference router."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, DecimalException
from typing import TYPE_CHECKING

from backend.config import Settings
from backend.inference import router
from backend.inference.providers import ProviderError
from backend.integrations import codex_client
from backend.integrations.codex_research import normalize_usage

if TYPE_CHECKING:
    from backend.inference.configuration import ResolvedRoute


class ModelNotConfiguredError(Exception):
    """Raised when Codex is not configured or authenticated."""


class ModelCallError(Exception):
    """Raised when one model invocation fails."""


@dataclass(frozen=True)
class ModelResult:
    content: str
    model: str
    usage: dict[str, int]
    cost_cny: Decimal | None
    provider: str = "codex"
    route_version: str | None = None


async def chat_completion(
    *,
    settings: Settings,
    system_prompt: str,
    user_prompt: str,
    temperature: float = 0.3,
    json_mode: bool = True,
    route: ResolvedRoute | None = None,
) -> ModelResult:
    """Use the locked settings. Existing callers default to Codex."""
    try:
        body = await router.complete(
            settings, route, system_prompt=system_prompt, user_prompt=user_prompt,
            json_mode=json_mode,
        )
        usage = body.get("usage") or {}
        provider = route.provider_code if route else "codex"
        cost = body.get("cost_cny")
        return ModelResult(
            content=body["content"], model=body.get("model") or (route.model_id if route else None) or provider,
            usage=normalize_usage(usage),
            cost_cny=Decimal(str(cost)) if cost is not None else None,
            provider=provider, route_version=route.route_version if route else None,
        )
    except codex_client.CodexNotConfiguredError as exc:
        raise ModelNotConfiguredError("Codex 尚未配置或未完成认证") from exc
    except ProviderError as exc:
        raise ModelCallError(exc.code) from exc
    except (codex_client.CodexCallError, ValueError, TypeError, KeyError,
            AttributeError, DecimalException, TimeoutError) as exc:
        raise ModelCallError("Codex 报告生成暂时不可用") from exc
