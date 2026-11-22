"""Authenticated HTTP endpoints for the shared fund-screener cache."""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field

from backend.common.database import Pool, tenant_transaction
from backend.common.tenancy import TenantContext
from backend.dependencies import (
    get_pool,
    get_request_id,
    get_tenant_context,
    now_shanghai,
)
from backend.errors import ok
from backend.funds import service


router = APIRouter(prefix="/funds", tags=["funds"])


class IntradayReferenceRefreshRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fund_codes: list[Annotated[str, Field(pattern=r"^[0-9]{6}$")]] = Field(
        alias="fundCodes", min_length=1, max_length=32
    )


@router.get("/intraday-references")
async def intraday_references(
    codes: str = Query(pattern=r"^[0-9]{6}(,[0-9]{6}){0,31}$", max_length=223),
    pool: Pool = Depends(get_pool),
    ctx: TenantContext = Depends(get_tenant_context),
    request_id: str = Depends(get_request_id),
) -> dict:
    """Read public ETF/index reference cache without provider requests."""
    from backend.funds.intraday_reference import read_references

    data = await read_references(pool, ctx, codes.split(","), now_shanghai())
    return ok(data, request_id=request_id, as_of=now_shanghai())


@router.post(
    "/intraday-references/mappings/refresh", status_code=status.HTTP_202_ACCEPTED
)
async def refresh_reference_mappings(
    body: IntradayReferenceRefreshRequest,
    pool: Pool = Depends(get_pool),
    ctx: TenantContext = Depends(get_tenant_context),
    request_id: str = Depends(get_request_id),
) -> dict:
    from backend.funds.intraday_reference import request_reference_mappings

    data = await request_reference_mappings(pool, ctx, body.fund_codes, now_shanghai())
    return ok(data, request_id=request_id, as_of=now_shanghai())


@router.post("/intraday-references/refresh")
async def refresh_intraday_references(
    body: IntradayReferenceRefreshRequest,
    response: Response,
    pool: Pool = Depends(get_pool),
    ctx: TenantContext = Depends(get_tenant_context),
    request_id: str = Depends(get_request_id),
) -> dict:
    """Refresh only display references; no NAV/portfolio/report writes."""
    from backend.funds.intraday_reference import refresh_references

    data = await refresh_references(pool, ctx, body.fund_codes, now_shanghai())
    if any(item.get("refreshStatus") == "IN_PROGRESS" for item in data["items"]):
        response.status_code = status.HTTP_202_ACCEPTED
    return ok(data, request_id=request_id, as_of=now_shanghai())


@router.get("/quotes")
async def latest_fund_quotes(
    codes: str = Query(pattern=r"^[0-9]{6}(,[0-9]{6}){0,31}$", max_length=223),
    pool: Pool = Depends(get_pool),
    ctx: TenantContext = Depends(get_tenant_context),
    request_id: str = Depends(get_request_id),
) -> dict:
    """Read stored display quotes; ordinary page reads never call a provider."""
    from backend.funds.latest_quotes import read_local_fund_quotes

    now = now_shanghai()
    async with tenant_transaction(pool, ctx.user_id, ctx.tenant_id) as conn:
        data = await read_local_fund_quotes(conn, codes.split(","), now)
    return ok(data, request_id=request_id, as_of=now_shanghai())


@router.post("/quotes/refresh")
async def refresh_fund_quotes(
    codes: str = Query(pattern=r"^[0-9]{6}(,[0-9]{6}){0,31}$", max_length=223),
    pool: Pool = Depends(get_pool),
    ctx: TenantContext = Depends(get_tenant_context),
    request_id: str = Depends(get_request_id),
) -> dict:
    """Explicit public quote refresh; provider I/O is outside the DB transaction."""
    from backend.funds.latest_quotes import latest_quote_cache

    now = now_shanghai()
    async with tenant_transaction(pool, ctx.user_id, ctx.tenant_id) as conn:
        trading_day = await conn.fetchval(
            "SELECT is_trading_day FROM reference.trading_calendars WHERE market='SSE' AND calendar_date=$1",
            now.date(),
        )
    data = await latest_quote_cache.get(
        codes.split(","), now, trading_day=trading_day, allow_external_fetch=True
    )
    return ok(data, request_id=request_id, as_of=now_shanghai())


@router.get("/search")
async def search_funds(
    keyword: str = Query(min_length=1, max_length=100),
    pool: Pool = Depends(get_pool),
    ctx: TenantContext = Depends(get_tenant_context),
    request_id: str = Depends(get_request_id),
) -> dict:
    """Search cached fund ranges; an empty result is a normal outcome.  An
    exact six-digit code miss auto-enqueues one durable Worker fetch job."""

    async with tenant_transaction(pool, ctx.user_id, ctx.tenant_id) as conn:
        data = await service.search(conn, keyword, tenant_id=ctx.tenant_id)
    return ok(data, request_id=request_id, as_of=now_shanghai())


@router.get("/browse")
async def browse_funds(
    category: str = Query(min_length=2, max_length=20),
    pool: Pool = Depends(get_pool),
    ctx: TenantContext = Depends(get_tenant_context),
    request_id: str = Depends(get_request_id),
) -> dict:
    """Browse cached funds by quick-filter category; cache-only, no fetching."""

    async with tenant_transaction(pool, ctx.user_id, ctx.tenant_id) as conn:
        data = await service.browse(conn, category)
    return ok(data, request_id=request_id, as_of=now_shanghai())


@router.get("/{fund_code}/range")
async def fund_range(
    fund_code: str,
    pool: Pool = Depends(get_pool),
    ctx: TenantContext = Depends(get_tenant_context),
    request_id: str = Depends(get_request_id),
) -> dict:
    """Read one accumulated-NAV range; absence is returned as NOT_COLLECTED."""

    async with tenant_transaction(pool, ctx.user_id, ctx.tenant_id) as conn:
        data = await service.get_range(conn, fund_code)
    return ok(data, request_id=request_id, as_of=now_shanghai())


@router.post("/{fund_code}/fetch", status_code=status.HTTP_202_ACCEPTED)
async def fetch_fund_range(
    fund_code: str,
    pool: Pool = Depends(get_pool),
    ctx: TenantContext = Depends(get_tenant_context),
    request_id: str = Depends(get_request_id),
) -> dict:
    """Queue an on-demand range refresh. Provider I/O runs only in the Worker."""

    async with tenant_transaction(pool, ctx.user_id, ctx.tenant_id) as conn:
        data = await service.enqueue_fetch(
            conn, tenant_id=ctx.tenant_id, fund_code=fund_code
        )
    return ok(data, request_id=request_id, as_of=now_shanghai())


@router.get("/{fund_code}/nav-history")
async def fund_nav_history(
    fund_code: str,
    period: Literal["6m", "1y", "2y", "all"] = Query(default="2y"),
    pool: Pool = Depends(get_pool),
    ctx: TenantContext = Depends(get_tenant_context),
    request_id: str = Depends(get_request_id),
) -> dict:
    """Read disclosed local NAV without provider I/O or implicit job creation."""
    from backend.funds.nav_history import get_nav_history

    async with tenant_transaction(pool, ctx.user_id, ctx.tenant_id) as conn:
        data = await get_nav_history(
            conn,
            fund_code,
            period,
            tenant_id=ctx.tenant_id,
            user_id=ctx.user_id,
            now=now_shanghai(),
        )
    return ok(data, request_id=request_id, as_of=now_shanghai())


@router.post("/{fund_code}/nav-history/refresh", status_code=status.HTTP_202_ACCEPTED)
async def refresh_fund_nav_history(
    fund_code: str,
    period: Literal["6m", "1y", "2y", "all"] = Query(default="2y"),
    pool: Pool = Depends(get_pool),
    ctx: TenantContext = Depends(get_tenant_context),
    request_id: str = Depends(get_request_id),
) -> dict:
    from backend.funds.nav_history import request_nav_history_refresh

    async with tenant_transaction(pool, ctx.user_id, ctx.tenant_id) as conn:
        data = await request_nav_history_refresh(
            conn,
            fund_code,
            period,
            tenant_id=ctx.tenant_id,
            user_id=ctx.user_id,
            now=now_shanghai(),
        )
    return ok(data, request_id=request_id, as_of=now_shanghai())
