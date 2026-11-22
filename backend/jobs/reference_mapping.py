"""Independent metadata discovery, including startup coverage and closed days."""

import asyncio
import logging
from datetime import timedelta

from backend.common.database import system_connection
from backend.dependencies import now_shanghai
from backend.funds import reference_mapping_repository as repository

logger = logging.getLogger("wealthsail.reference_mapping")


async def enqueue_known_funds(pool, now):
    from backend.jobs.fund_nav_range_sync import _load_held_funds

    async with system_connection(pool) as conn:
        held = await _load_held_funds(conn)
        others = await conn.fetch(
            """SELECT fund_code FROM reference.research_fund_catalog WHERE market='FUND_CN'
               UNION SELECT fund_code FROM research.fund_watch_preferences WHERE enabled AND fund_market='FUND_CN'
               UNION SELECT symbol FROM identity.watchlist WHERE asset_type='FUND'
               UNION SELECT scope->>'fundCode' FROM research.study_tracks
                 WHERE enabled AND scope->>'fundMarket'='FUND_CN'"""
        )
        codes = {item.fund_code for item in held}
        codes.update(row[0] for row in others if row[0])
        codes = sorted(
            code
            for code in codes
            if len(code) == 6 and code.isascii() and code.isdigit()
        )
        async with conn.transaction():
            await repository.enqueue(conn, codes, now, authorize=False)
    return len(codes)


async def run_mapping_batch(pool, now, *, loader=None, now_provider=None):
    if loader is None:
        from backend.integrations.fund_reference_mapping import (
            discover_reference_targets,
        )

        loader = discover_reference_targets
    current_time = now_provider or now_shanghai
    leases = []
    async with system_connection(pool) as conn:
        async with conn.transaction():
            for _ in range(2):
                lease = await repository.claim(conn, now)
                if lease is None:
                    break
                leases.append(lease)

    async def collect(lease):
        try:
            async with asyncio.timeout(12):
                result = await loader(lease["fundCode"], timeout=10)
        except Exception as exc:
            logger.warning(
                "reference mapping failed fund=%s error_class=%s",
                lease["fundCode"],
                type(exc).__name__,
            )
            result = {
                "status": "RETRY",
                "reasonCode": "SOURCE_UNAVAILABLE",
                "targets": [],
                "evidence": {},
            }
        async with system_connection(pool) as conn:
            async with conn.transaction():
                await repository.complete(conn, lease, result, current_time())

    await asyncio.gather(*(collect(lease) for lease in leases))
    return len(leases)


async def run_reference_mapping_worker(pool, *, stop_event=None, now_provider=None):
    """Persist requests first; outages/restarts cannot lose requested coverage."""
    stop_event = stop_event or asyncio.Event()
    clock = now_provider or now_shanghai
    next_bootstrap = None
    while not stop_event.is_set():
        now = clock()
        if next_bootstrap is None or next_bootstrap <= now:
            try:
                await enqueue_known_funds(pool, now)
                next_bootstrap = now + timedelta(hours=6)
            except Exception as exc:
                next_bootstrap = now + timedelta(minutes=5)
                logger.warning(
                    "reference mapping bootstrap retry error_class=%s",
                    type(exc).__name__,
                )
        try:
            await run_mapping_batch(pool, now, now_provider=clock)
        except Exception as exc:
            logger.warning(
                "reference mapping worker retry error_class=%s", type(exc).__name__
            )
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=5)
        except TimeoutError:
            pass
