"""Authenticated configuration, account observations and personal AI usage."""

from __future__ import annotations

from collections import OrderedDict
from time import monotonic
from typing import Literal
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, Query

from backend.common.database import Pool, tenant_transaction
from backend.common.tenancy import TenantContext
from backend.config import Settings
from backend.dependencies import (
    get_pool,
    get_request_id,
    get_settings_dep,
    get_tenant_context,
    now_shanghai,
)
from backend.errors import RateLimitedError, ok
from backend.inference import configuration as config
from backend.inference import dispatch
from backend.integrations import codex_client

router = APIRouter(prefix="/ai", tags=["ai"])
ScopeName = Literal["me", "tenant"]
ProviderCode = Literal["openai", "deepseek"]

_observed_at: OrderedDict[tuple[str, str, str], float] = OrderedDict()


def _limit_observation(ctx: TenantContext, operation: str) -> None:
    # Process-local throttle for metadata calls. Sharing the limit between the
    # actor's scopes prevents switching profile/provider from bypassing it.
    key = (ctx.tenant_id, ctx.user_id, operation)
    now = monotonic()
    if now - _observed_at.get(key, -60.0) < 2:
        raise RateLimitedError("账户查询太频繁，请稍后重试")
    _observed_at[key] = now
    _observed_at.move_to_end(key)
    if len(_observed_at) > 4096:
        _observed_at.popitem(last=False)


def _scope(name: ScopeName, ctx: TenantContext) -> config.Scope:
    if name == "me":
        return config.Scope.personal(ctx)
    ctx.require_roles("OWNER", "ADMIN")
    return config.Scope.tenant(ctx)


def _response(data: dict, request_id: str) -> dict:
    return ok(data, request_id=request_id, as_of=now_shanghai())


@router.get("/catalog")
async def inference_catalog(
    settings: Settings = Depends(get_settings_dep),
    _ctx: TenantContext = Depends(get_tenant_context),
    request_id: str = Depends(get_request_id),
) -> dict:
    model_id = settings.codex_model
    cli = {
        "providerCode": "codex", "mode": "CODEX_CLI", "label": "Codex CLI",
        "models": [{"id": model_id, "label": model_id}] if model_id else [],
        "parameters": [],
    }
    enabled = config.api_key_enabled(settings)
    entries = [cli]
    if enabled:
        from backend.inference import providers

        entries += providers.catalog()["providers"]
    return _response({"providers": entries, "apiKeyEnabled": enabled}, request_id)


@router.get("/{scope}/configuration")
async def get_inference_configuration(
    scope: ScopeName,
    pool: Pool = Depends(get_pool),
    ctx: TenantContext = Depends(get_tenant_context),
    settings: Settings = Depends(get_settings_dep),
    request_id: str = Depends(get_request_id),
) -> dict:
    data = await config.read_configuration(pool, ctx, settings, _scope(scope, ctx))
    return _response(data, request_id)


@router.put("/{scope}/configuration")
async def update_inference_configuration(
    scope: ScopeName,
    body: config.ConfigurationUpdate,
    pool: Pool = Depends(get_pool),
    ctx: TenantContext = Depends(get_tenant_context),
    settings: Settings = Depends(get_settings_dep),
    request_id: str = Depends(get_request_id),
) -> dict:
    data = await config.save_configuration(
        pool, ctx, settings, _scope(scope, ctx), body, request_id=request_id
    )
    return _response(data, request_id)


async def _cli_health(settings: Settings, *, refresh: bool = False) -> dict:
    status = "UNAVAILABLE"
    observed_at = None
    if codex_client.is_configured(settings):
        snapshot = await codex_client.account(settings, refresh=refresh)
        if snapshot.get("status") in {"READY", "STALE"}:
            status = snapshot["status"]
            observed_at = snapshot.get("observedAt")
    return {"providerCode": "codex", "status": status, "observedAt": observed_at}


@router.post("/{scope}/probe")
async def probe_inference(
    scope: ScopeName,
    body: config.ProfileInput,
    pool: Pool = Depends(get_pool),
    ctx: TenantContext = Depends(get_tenant_context),
    settings: Settings = Depends(get_settings_dep),
    request_id: str = Depends(get_request_id),
) -> dict:
    authorized_scope = _scope(scope, ctx)
    _limit_observation(ctx, "probe")
    if body.mode == "CODEX_CLI":
        if config.input_credential(body) is not None or body.providerCode not in {None, "codex"}:
            raise config.RouteError("AI_PARAMS_INVALID", "请检查推理方式和服务商")
        data = await _cli_health(settings, refresh=True)
        model = settings.codex_model
        return _response({**data, "models": [{"id": model, "label": model}] if model else []}, request_id)
    if body.providerCode not in {"openai", "deepseek"} or body.credentialAction == "CLEAR":
        raise config.RouteError("AI_PARAMS_INVALID", "请检查服务商和 API Key")
    from backend.inference import providers

    try:
        if body.modelId:
            providers.validate_params(body.providerCode, body.modelId, body.params)
        credential = await config.credential_for_probe(pool, ctx, settings, authorized_scope, body)
        data = await providers.probe(body.providerCode, credential=credential)
    except providers.ProviderError as exc:
        raise config.RouteError(exc.code, exc.message, status=422) from None
    return _response(data, request_id)


@router.get("/{scope}/account")
async def get_inference_account(
    scope: ScopeName,
    refresh: bool = Query(default=False),
    pool: Pool = Depends(get_pool),
    ctx: TenantContext = Depends(get_tenant_context),
    settings: Settings = Depends(get_settings_dep),
    request_id: str = Depends(get_request_id),
) -> dict:
    authorized_scope = _scope(scope, ctx)
    _limit_observation(ctx, "account")
    route = await config._resolve(pool, ctx, settings, authorized_scope, None)
    if route.mode == "CODEX_CLI":
        return _response(
            {**(await _cli_health(settings, refresh=refresh)), "routeVersion": route.route_version},
            request_id,
        )
    from backend.inference import providers

    try:
        data = await providers.account(route.provider_code, credential=route.credential)
    except providers.ProviderError:
        data = {"status": "UNAVAILABLE", "providerCode": route.provider_code}
    return _response({**data, "routeVersion": route.route_version}, request_id)


@router.get("/me/usage")
async def get_personal_usage(
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    pool: Pool = Depends(get_pool),
    ctx: TenantContext = Depends(get_tenant_context),
    request_id: str = Depends(get_request_id),
) -> dict:
    from backend.ai_usage import repository

    try:
        async with tenant_transaction(pool, ctx.user_id, ctx.tenant_id) as conn:
            data = await repository.list_tasks(
                conn, ctx.tenant_id, user_id=ctx.user_id, limit=limit, offset=offset
            )
    except asyncpg.UndefinedTableError:
        data = {
            "tasks": [], "total": 0, "limit": limit, "offset": offset,
            "limitations": ["USAGE_LEDGER_NOT_MIGRATED"],
        }
    return _response(data, request_id)


@router.get("/me/dispatches")
async def get_chat_dispatch_by_request(
    purpose: Literal["CHAT"],
    clientRequestId: str = Query(pattern=dispatch.CLIENT_REQUEST_ID_PATTERN),  # noqa: N803
    pool: Pool = Depends(get_pool),
    ctx: TenantContext = Depends(get_tenant_context),
    request_id: str = Depends(get_request_id),
) -> dict:
    data = await dispatch.read_status(pool, ctx, client_request_id=clientRequestId)
    return _response(data, request_id)


@router.get("/me/dispatches/{dispatch_id}")
async def get_chat_dispatch(
    dispatch_id: UUID,
    pool: Pool = Depends(get_pool),
    ctx: TenantContext = Depends(get_tenant_context),
    request_id: str = Depends(get_request_id),
) -> dict:
    return _response(await dispatch.read_status(pool, ctx, dispatch_id=dispatch_id), request_id)


@router.get("/tenant/egress-policy")
async def get_egress_policy(
    pool: Pool = Depends(get_pool),
    ctx: TenantContext = Depends(get_tenant_context),
    request_id: str = Depends(get_request_id),
) -> dict:
    return _response(await config.read_egress_policies(pool, ctx), request_id)


@router.put("/tenant/egress-policy")
async def update_egress_policy(
    body: config.EgressUpdate,
    pool: Pool = Depends(get_pool),
    ctx: TenantContext = Depends(get_tenant_context),
    request_id: str = Depends(get_request_id),
) -> dict:
    return _response(await config.save_egress_policy(pool, ctx, body, request_id=request_id), request_id)
