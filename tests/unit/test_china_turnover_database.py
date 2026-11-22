from datetime import timedelta
from decimal import Decimal

import pytest

from test_intraday_reference_database import database
from test_china_turnover_collection import NOW, rows

pytestmark = pytest.mark.asyncio


async def test_worker_deduplicates_attempts_and_persists_dated_reference_without_sentiment_writes():
    from backend.integrations.china_turnover import turnover_record
    from backend.jobs.china_turnover import (
        claim_refresh,
        finish_refresh,
        persist_record,
    )
    from backend.macro.china_market_dashboard import read_turnover

    async with database() as conn:
        await conn.execute("SET LOCAL ROLE wealthsail_worker")
        before = await conn.fetchval("SELECT count(*) FROM market.market_sentiment")
        claim = await claim_refresh(conn, NOW)
        assert claim is not None
        assert await claim_refresh(conn, NOW + timedelta(minutes=15)) is None
        record = turnover_record(rows(), 4500, NOW)
        await persist_record(conn, record, NOW)
        await persist_record(conn, record, NOW)
        assert (
            await conn.fetchval(
                "SELECT count(*) FROM market.opportunity_series_observations WHERE code='CN_A_TURNOVER' AND method_version=$1",
                record["methodVersion"],
            )
            == 1
        )
        assert (
            await conn.fetchval("SELECT count(*) FROM market.market_sentiment")
            == before
        )
        await finish_refresh(conn, claim, NOW, {"status": "COMPLETED"})
        result = await read_turnover(conn, NOW)
        assert str(result["value"]) == "4500.00"
        assert result["asOf"] == "2026-11-20"
        assert "收盘参考" in result["label"]
        assert result["collection"]["state"] == "COMPLETED"
        assert (
            await claim_refresh(conn, NOW + timedelta(hours=1, seconds=1)) is not None
        )


async def test_known_close_snapshot_wins_over_same_day_unconfirmed_reference():
    from backend.integrations.china_turnover import turnover_record
    from backend.integrations.china_market_trends import TURNOVER_METHOD
    from backend.jobs.china_turnover import persist_record
    from backend.macro.china_market_dashboard import read_turnover

    async with database() as conn:
        record = turnover_record(rows(), 4500, NOW)
        await persist_record(conn, record, NOW)
        earned = NOW.replace(day=20, hour=16, minute=0)
        await conn.execute(
            """INSERT INTO market.market_sentiment(trade_date,source_name,source_as_of,retrieved_at,quality_status,method_version,turnover)
                              VALUES($1,'AkShare-OpenSource',$2,$3,'FRESH',$4,4600)""",
            earned.date(),
            earned,
            NOW,
            TURNOVER_METHOD,
        )
        result = await read_turnover(conn, NOW)
        assert result["value"] == Decimal("4600")
        assert result["methodVersion"] == TURNOVER_METHOD
        assert len(result["history"]) == 1
