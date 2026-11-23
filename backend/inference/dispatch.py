"""Claim and observe one billable chat dispatch per scoped browser request ID."""

from __future__ import annotations

from hashlib import sha256
from hmac import compare_digest, new
import json
import re
from typing import Any
from uuid import UUID

import asyncpg

from backend.common.database import Pool, tenant_transaction
from backend.common.tenancy import TenantContext
from backend.config import Settings
from backend.errors import NotFoundError
from backend.inference.configuration import ResolvedRoute, RouteError


CLIENT_REQUEST_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$"
_SELECT = """
    SELECT id, request_digest, route::text, error_code, started_at, finished_at,
           CASE WHEN status='RUNNING' AND started_at < statement_timestamp() - interval '2 hours'
                THEN 'UNCERTAIN' ELSE status END AS status
      FROM research.ai_chat_dispatches
     WHERE tenant_id=$1 AND user_id=$2
"""
_TERMINAL_STATUSES = frozenset({"SUCCEEDED", "FAILED", "INCOMPLETE", "UNCERTAIN", "CANCELLED"})
_ERROR_CODE = re.compile(r"[A-Z][A-Z0-9_]{0,79}\Z")


def input_digest(settings: Settings, ctx: TenantContext, message: str, model: str | None) -> str:
    if not settings.jwt_secret:
        raise RouteError("AI_DISPATCH_UNAVAILABLE", "问答请求验证未配置", status=503)
    payload = json.dumps(
        ["wealthsail-ai/chat/v1", ctx.tenant_id, ctx.user_id, message, model],
        ensure_ascii=False, separators=(",", ":"),
    )
    return new(settings.jwt_secret.encode(), payload.encode(), sha256).hexdigest()


def _migration_missing() -> RouteError:
    return RouteError("AI_DISPATCH_UNAVAILABLE", "问答请求记录尚未完成数据库升级", status=503)


def _reject_duplicate(record: Any, digest: str) -> None:
    if not compare_digest(record["request_digest"], digest):
        raise RouteError("AI_REQUEST_CONFLICT", "同一请求编号不能用于不同提问", status=409)
    if record["status"] == "RUNNING":
        error = RouteError("AI_REQUEST_IN_PROGRESS", "该提问已在执行中", status=409)
    else:
        error = RouteError("AI_REQUEST_ALREADY_FINISHED", "该提问已结束，请查询原请求状态", status=409)
    error.field_errors = [
        {"field": "dispatchId", "message": str(record["id"])},
        {"field": "status", "message": record["status"]},
    ]
    raise error


async def reject_existing(
    pool: Pool, ctx: TenantContext, client_request_id: str, digest: str,
) -> None:
    """Check before resolving the current route. Claim still protects concurrent requests."""
    try:
        async with tenant_transaction(pool, ctx.user_id, ctx.tenant_id) as conn:
            record = await conn.fetchrow(
                _SELECT + " AND client_request_id=$3",
                UUID(ctx.tenant_id), UUID(ctx.user_id), client_request_id,
            )
            if record is not None:
                _reject_duplicate(record, digest)
    except asyncpg.UndefinedTableError:
        raise _migration_missing() from None


async def claim(
    pool: Pool, ctx: TenantContext, dispatch_id: UUID, client_request_id: str,
    digest: str, route: ResolvedRoute,
) -> None:
    # Construct the persisted route from the public projection only.
    try:
        async with tenant_transaction(pool, ctx.user_id, ctx.tenant_id) as conn:
            result = await conn.fetchval(
                """
                INSERT INTO research.ai_chat_dispatches
                    (id,tenant_id,user_id,client_request_id,request_digest,route)
                VALUES ($1,$2,$3,$4,$5,$6)
                ON CONFLICT (tenant_id,user_id,client_request_id) DO NOTHING
                RETURNING id
                """,
                dispatch_id, UUID(ctx.tenant_id), UUID(ctx.user_id),
                client_request_id, digest, json.dumps(route.public(), ensure_ascii=False),
            )
            if result is None:
                record = await conn.fetchrow(
                    _SELECT + " AND client_request_id=$3",
                    UUID(ctx.tenant_id), UUID(ctx.user_id), client_request_id,
                )
                if record is None:
                    raise RouteError("AI_DISPATCH_UNAVAILABLE", "无法确认问答执行状态", status=503)
                _reject_duplicate(record, digest)
    except asyncpg.UndefinedTableError:
        raise _migration_missing() from None


async def finish(
    pool: Pool, ctx: TenantContext, dispatch_id: UUID, status: str, error_code: str | None = None,
) -> None:
    if not isinstance(error_code, str) or _ERROR_CODE.fullmatch(error_code) is None:
        error_code = None
    async with tenant_transaction(pool, ctx.user_id, ctx.tenant_id) as conn:
        await conn.execute(
            """
            UPDATE research.ai_chat_dispatches
               SET status=$4,error_code=$5,finished_at=statement_timestamp()
             WHERE tenant_id=$1 AND user_id=$2 AND id=$3 AND status='RUNNING'
            """,
            UUID(ctx.tenant_id), UUID(ctx.user_id), dispatch_id,
            status if status in _TERMINAL_STATUSES else "UNCERTAIN",
            error_code,
        )


async def read_status(
    pool: Pool, ctx: TenantContext, *, dispatch_id: UUID | None = None, client_request_id: str | None = None,
) -> dict:
    try:
        async with tenant_transaction(pool, ctx.user_id, ctx.tenant_id) as conn:
            condition, value = (
                (" AND id=$3", dispatch_id) if dispatch_id is not None
                else (" AND client_request_id=$3", client_request_id)
            )
            row = await conn.fetchrow(_SELECT + condition, UUID(ctx.tenant_id), UUID(ctx.user_id), value)
    except asyncpg.UndefinedTableError:
        raise _migration_missing() from None
    if row is None:
        raise NotFoundError("未找到该问答执行记录")
    return {
        "dispatchId": str(row["id"]),
        "purpose": "CHAT",
        "status": row["status"],
        "route": json.loads(row["route"]),
        "errorCode": row["error_code"],
        "startedAt": row["started_at"].isoformat(),
        "finishedAt": row["finished_at"].isoformat() if row["finished_at"] else None,
    }
