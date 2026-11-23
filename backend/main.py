"""WealthSail FastAPI application entrypoint.

Mounts every domain router under /api/v1, wires the unified error envelope,
the request-id middleware and the asyncpg pool lifecycle.

Run:  uvicorn backend.main:app --reload
"""

from __future__ import annotations

import logging
import os
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from backend import __version__
from backend.common.database import Pool, create_pool, verify_runtime_login_boundary
from backend.common.timing import request_trace
from backend.config import Settings, get_settings, validate_runtime_settings
from backend.debug.api import router as debug_router
from backend.errors import MoneyJSONResponse, register_exception_handlers, request_id_of
from backend.funds.api import router as funds_router
from backend.investment.api import router as investment_router
from backend.investment.radar_api import router as opportunity_router
from backend.investment.decision_api import router as decision_router
from backend.investment.study_api import router as study_router
from backend.investment.fund_watch_api import router as fund_watch_router
from backend.investment.personal_funds_api import router as personal_funds_router
from backend.investment.research_debug_api import router as research_debug_router
from backend.investment.research_acceptance_api import router as research_acceptance_router
from backend.investment.research_history_repair_api import router as research_history_repair_router
from backend.investment.research_preview_api import router as research_preview_router
from backend.investment.research_topic_api import router as research_topic_router
from backend.investment.research_fund_recommendation_api import router as research_fund_recommendation_router
from backend.chat.api import router as chat_router
from backend.identity.api import router as identity_router
from backend.identity.platform_api import router as platform_identity_router
from backend.inference.api import router as inference_router
from backend.integrations.wecom import close_http_client, router as wecom_router
from backend.market.api import router as market_router
from backend.operations.api import router as operations_router
from backend.portfolio.api import router as portfolio_router
from backend.reports.api import router as reports_router
from backend.research.api import router as research_router
from backend.risk.api import router as risk_router
from backend.trading.api import router as trading_router
from backend.watchlist.api import router as watchlist_router

logger = logging.getLogger("wealthsail.main")
http_logger = logging.getLogger("wealthsail.http")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings: Settings = app.state.settings
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    pool = await create_pool(
        settings.database_url,
        min_size=settings.db_pool_min_size,
        max_size=settings.db_pool_max_size,
        statement_cache_size=settings.db_statement_cache_size,
    )
    await verify_runtime_login_boundary(
        pool, process="api", skip=not settings.is_production
    )
    app.state.db_pool = pool
    logger.info("database pool ready (env=%s)", settings.app_env)
    try:
        yield
    finally:
        await close_http_client()
        await pool.close()
        logger.info("database pool closed")


def create_app() -> FastAPI:
    settings = validate_runtime_settings(get_settings(), process="api")
    app = FastAPI(
        title="WealthSail API",
        version=__version__,
        description="投研平台模块化单体后端（资产看板 / 研报 / 风控 / 身份 / 运维）",
        lifespan=lifespan,
        default_response_class=MoneyJSONResponse,
    )
    app.state.settings = settings

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Request-Id", "X-Request-Time-Ms", "Server-Timing"],
    )

    @app.middleware("http")
    async def request_id_middleware(request: Request, call_next):
        request_id = request_id_of(request)
        request.state.request_id = request_id
        start = time.perf_counter()

        def safe_header(name: str) -> str:
            value = request.headers.get(name, "-")
            return value.replace("\r", " ").replace("\n", " ")[:160] or "-"

        def log_request(
            trace, status: int, *, allow: str = "-", location: str = "-"
        ) -> None:
            duration_ms = round((time.perf_counter() - start) * 1000, 1)
            # Deliberately exclude query strings, bodies, filenames, cookies,
            # and authorization headers. Import packages contain financial data.
            http_logger.log(
                logging.WARNING if status >= 400 else logging.INFO,
                (
                    "http_request method=%s path=%s status=%s request_id=%s "
                    "duration_ms=%s allow=%s host=%s forwarded_proto=%s "
                    "forwarded_host=%s location=%s db_queries=%s db_ms=%.1f pool_wait_ms=%.1f"
                ),
                request.method,
                request.url.path,
                status,
                request_id,
                duration_ms,
                allow,
                safe_header("Host"),
                safe_header("X-Forwarded-Proto"),
                safe_header("X-Forwarded-Host"),
                location,
                trace.sql_count,
                trace.sql_ms,
                trace.stages.get("db.pool_wait", 0),
            )

        with request_trace(request_id) as trace:
            http_logger.info(
                "http_request_start method=%s path=%s request_id=%s",
                request.method,
                request.url.path,
                trace.request_id,
            )
            try:
                response = await call_next(request)
            except Exception:
                log_request(trace, 500)
                raise

            duration_ms = round((time.perf_counter() - start) * 1000, 1)
            response.headers["X-Request-Id"] = request_id
            response.headers["X-Request-Time-Ms"] = str(duration_ms)
            response.headers["Server-Timing"] = trace.server_timing(duration_ms)
            allow = response.headers.get("Allow", "-")[:80] or "-"
            location = (
                response.headers.get("Location", "-").split("?", 1)[0][:240] or "-"
            )
            log_request(trace, response.status_code, allow=allow, location=location)
            return response

    register_exception_handlers(app)

    # 静态资源（头像上传产物）: /static/avatars/...
    static_dir = Path(__file__).resolve().parent / "static"
    static_dir.mkdir(parents=True, exist_ok=True)
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    prefix = settings.api_prefix
    app.include_router(portfolio_router, prefix=prefix)
    app.include_router(reports_router, prefix=prefix)
    app.include_router(research_router, prefix=prefix)
    app.include_router(risk_router, prefix=prefix)
    app.include_router(identity_router, prefix=prefix)
    app.include_router(platform_identity_router, prefix=prefix)
    app.include_router(operations_router, prefix=prefix)
    app.include_router(wecom_router, prefix=prefix)
    app.include_router(chat_router, prefix=prefix)
    app.include_router(inference_router, prefix=prefix)
    app.include_router(market_router, prefix=prefix)
    app.include_router(trading_router, prefix=prefix)
    app.include_router(watchlist_router, prefix=prefix)
    app.include_router(funds_router, prefix=prefix)
    app.include_router(investment_router, prefix=prefix)
    app.include_router(opportunity_router, prefix=prefix)
    app.include_router(decision_router, prefix=prefix)
    app.include_router(study_router, prefix=prefix)
    app.include_router(fund_watch_router, prefix=prefix)
    app.include_router(personal_funds_router, prefix=prefix)
    app.include_router(research_debug_router, prefix=prefix)
    app.include_router(research_acceptance_router, prefix=prefix)
    app.include_router(research_history_repair_router, prefix=prefix)
    app.include_router(research_preview_router, prefix=prefix)
    app.include_router(research_topic_router, prefix=prefix)
    app.include_router(research_fund_recommendation_router, prefix=prefix)
    app.include_router(debug_router, prefix=prefix)

    @app.get("/healthz", tags=["system"])
    async def healthz(request: Request) -> JSONResponse:
        pool: Pool = request.app.state.db_pool
        db_ok = False
        try:
            async with pool.acquire() as conn:
                await conn.fetchval("SELECT 1")
            db_ok = True
        except Exception:  # noqa: BLE001
            logger.exception("healthz db probe failed")
        commit = os.environ.get("WEALTHSAIL_BUILD_COMMIT", "").strip()
        return JSONResponse(
            {
                "status": "ok" if db_ok else "degraded",
                "db": "up" if db_ok else "down",
                "version": __version__,
                "gitCommit": commit if re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit) else None,
                "requestId": request.state.request_id,
            },
            status_code=200 if db_ok else 503,
        )

    @app.get("/", tags=["system"])
    async def root() -> dict:
        return {
            "service": "wealthsail-api",
            "version": __version__,
            "docs": "/docs",
            "health": "/healthz",
        }

    return app


app = create_app()
