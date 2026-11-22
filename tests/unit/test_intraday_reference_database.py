"""Real, owned PostgreSQL coverage for the public intraday reference cache."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
import importlib.util
import json
import os
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

import asyncpg
import pytest

from backend.common.database import apply_tenant_context

ROOT = Path(__file__).resolve().parents[2]
CONFIG = (
    ROOT / ".superpowers/sdd/2026-11-22-fund-intraday-reference/db-test-config.json"
)
NOW = datetime(2026, 11, 23, 10, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
pytestmark = pytest.mark.asyncio


def dsn():
    value = os.environ.get("INTRADAY_REFERENCE_TEST_DATABASE_URL")
    if not value and CONFIG.exists():
        value = json.loads(CONFIG.read_text("utf-8")).get("dsn")
    if not value:
        pytest.skip("owned intraday reference test PostgreSQL required")
    parsed = urlsplit(value)
    assert parsed.hostname in {"127.0.0.1", "localhost", "::1"}
    assert parsed.path == "/wealthsail_intraday_reference_test"
    return value


def repository():
    assert importlib.util.find_spec("backend.funds.intraday_reference_repository"), (
        "intraday reference repository is not implemented"
    )
    from backend.funds import intraday_reference_repository

    return intraday_reference_repository


@asynccontextmanager
async def database():
    conn = await asyncpg.connect(dsn())
    try:
        if not await conn.fetchval(
            "SELECT to_regclass('market.intraday_reference_quotes')"
        ):
            migration = ROOT / "migrations/111_fund_intraday_references.sql"
            assert migration.exists(), (
                "shared intraday reference storage migration is missing"
            )
            pytest.fail("apply the full migration set to the owned test database first")
        transaction = conn.transaction()
        await transaction.start()
        try:
            yield conn
        finally:
            await transaction.rollback()
    finally:
        await conn.close()


def target(symbol="159206"):
    return {
        "market": "SZSE",
        "symbol": symbol,
        "name": "卫星ETF永赢",
        "providerSymbol": "sz" + symbol,
        "relationKind": "TARGET_ETF",
        "sourceUri": "https://static.cninfo.com.cn/finalpage/2026-03-16/1225007578.PDF",
        "mappingVersion": "official-link-v1",
    }


def quote(item, now=NOW):
    return {
        **item,
        "metricKind": "ETF_MARKET_PRICE_RETURN",
        "price": "1.234",
        "previousReferencePrice": "1.250",
        "changePct": "-1.28",
        "baselineKind": "EXCHANGE_PREVIOUS_CLOSE",
        "quoteAsOf": now.isoformat(),
        "timestampKind": "SOURCE_SNAPSHOT",
        "fetchedAt": now.isoformat(),
        "provider": "sina",
        "providerName": "新浪财经",
        "sourceUri": "https://finance.sina.com.cn/fund/quotes/159206/bc.shtml",
        "quality": "FRESH",
        "closeConfirmed": False,
        "usableForTrading": False,
    }


async def test_verified_share_classes_share_target_and_unverified_relations_are_ignored():
    async with database() as conn:
        repo = repository()
        result = await repo.read_targets(conn, ["024194", "024195", "999999"], NOW)
        assert result["024194"][0]["symbol"] == "159206"
        assert result["024194"][0]["market"] == "SZSE"
        assert result["024195"][0]["providerSymbol"] == "sz159206"
        assert result.get("999999", []) == []
        await conn.execute(
            "UPDATE reference.fund_intraday_reference_links SET verified_at=$1 WHERE fund_code='024194'",
            NOW + timedelta(days=1),
        )
        assert not (await repo.read_targets(conn, ["024194"], NOW))["024194"]
        await conn.execute(
            "UPDATE reference.fund_intraday_reference_links SET verified_at=$1 WHERE fund_code='024194'",
            NOW,
        )
        await conn.execute(
            "UPDATE reference.fund_intraday_reference_links SET effective_to='2026-11-22' WHERE fund_code='024194'"
        )
        await conn.execute(
            "UPDATE reference.fund_intraday_reference_links SET status='DISABLED' WHERE fund_code='024195'"
        )
        result = await repo.read_targets(conn, ["024194", "024195"], NOW)
        assert not result.get("024194") and not result.get("024195")


async def test_precise_existing_index_links_are_references_but_benchmarks_are_not():
    async with database() as conn:
        repo = repository()
        result = await repo.read_targets(conn, ["000051"], NOW)
        assert result["000051"][0]["relationKind"] == "TRACKED_INDEX"
        assert result["000051"][0]["symbol"] == "000300"
        assert result["000051"][0]["providerSymbol"] == "sh000300"
        await conn.execute(
            "UPDATE reference.product_index_links SET relationship_type='BENCHMARK' WHERE fund_code='000051'"
        )
        assert not (await repo.read_targets(conn, ["000051"], NOW)).get("000051")


async def test_calendar_requires_matching_provenance_and_handles_published_holidays():
    async with database() as conn:
        repo = repository()
        trading_day, next_day = await repo.read_calendar(conn, NOW)
        assert trading_day is True
        assert next_day == (NOW + timedelta(days=1)).date()
        holiday = NOW.replace(month=10, day=1)
        await conn.execute(
            "UPDATE reference.market_calendar_confirmations SET confirmed_at=$1 WHERE market='SSE' AND calendar_date=$2",
            holiday,
            holiday.date(),
        )
        assert (await repo.read_calendar(conn, holiday))[0] is False
        assert (await repo.read_calendar(conn, NOW.replace(day=22)))[0] is False
        assert (await repo.read_calendar(conn, NOW.replace(year=2027)))[0] is None
        await conn.execute(
            "UPDATE reference.trading_calendars SET is_trading_day=false WHERE market='SSE' AND calendar_date=$1",
            NOW.date(),
        )
        assert (await repo.read_calendar(conn, NOW))[0] is None


async def test_real_calendar_upsert_also_confirms_its_exact_source_range():
    from backend.market.repository import upsert_trading_calendar_rows

    async with database() as conn:
        day = NOW.replace(year=2027)
        await conn.execute("SET LOCAL ROLE wealthsail_worker")
        assert await upsert_trading_calendar_rows(conn, [(day.date(), True)]) == 1
        assert (await repository().read_calendar(conn, day))[0] is True
        assert (await repository().read_calendar(conn, day + timedelta(days=1)))[
            0
        ] is None


async def test_api_can_write_public_cache_but_not_mapping_or_calendar():
    async with database() as conn:
        await conn.execute("SET LOCAL ROLE wealthsail_api")
        assert (await repository().read_targets(conn, ["024194", "000051"], NOW))[
            "024194"
        ]
        assert (await repository().read_calendar(conn, NOW))[0] is True
        item = target()
        claimed = await repository().claim_refresh(conn, [item], NOW)
        assert len(claimed) == 1
        assert await repository().complete_refresh(conn, claimed[0], quote(item), NOW)
        stored = await repository().read_quotes(conn, [item])
        assert stored[("SZSE", "159206")]["changePct"] == "-1.28"
        for table in (
            "reference.fund_intraday_reference_links",
            "reference.market_calendar_confirmations",
        ):
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                async with conn.transaction():
                    await conn.execute(f"UPDATE {table} SET source_uri=source_uri")
        assert not await conn.fetchval(
            "SELECT has_table_privilege('authenticated','market.intraday_reference_quotes','SELECT')"
        )
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            async with conn.transaction():
                await conn.fetch(
                    "SELECT * FROM market.intraday_reference_request_budgets"
                )


async def test_lease_is_target_wide_expiring_and_rejects_late_results():
    async with database() as conn:
        repo = repository()
        item = target()
        first = (await repo.claim_refresh(conn, [item, item], NOW))[0]
        assert await repo.claim_refresh(conn, [item], NOW + timedelta(seconds=1)) == []
        # An expired in-flight lease is recoverable even before the usual
        # successful-fetch cadence has elapsed.
        second = (await repo.claim_refresh(conn, [item], NOW + timedelta(seconds=9)))[0]
        assert first["leaseToken"] != second["leaseToken"]
        assert not await repo.complete_refresh(
            conn, first, quote(item), NOW + timedelta(seconds=9)
        )
        assert await repo.complete_refresh(
            conn, second, quote(item), NOW + timedelta(seconds=10)
        )
        assert await repo.claim_refresh(conn, [item], NOW + timedelta(seconds=20)) == []


async def test_failed_refresh_preserves_successful_sample_and_enters_bounded_cooldown():
    async with database() as conn:
        repo = repository()
        item = target()
        claimed = (await repo.claim_refresh(conn, [item], NOW))[0]
        assert await repo.complete_refresh(conn, claimed, quote(item), NOW)
        for seconds in (31, 62, 93):
            stamp = NOW + timedelta(seconds=seconds)
            claimed = (await repo.claim_refresh(conn, [item], stamp))[0]
            assert await repo.complete_refresh(
                conn, claimed, None, stamp, error_code="PROVIDER_TIMEOUT"
            )
        state = (await repo.read_states(conn, [item]))[("SZSE", "159206")]
        assert state["failures"] == 3 and state["errorCode"] == "PROVIDER_TIMEOUT"
        assert state["nextRefreshAt"] == NOW + timedelta(seconds=213)
        assert (
            await repo.claim_refresh(conn, [item], NOW + timedelta(seconds=120)) == []
        )
        saved = (await repo.read_quotes(conn, [item]))[("SZSE", "159206")]
        assert saved["quoteAsOf"] == NOW.isoformat()
        assert saved["fetchedAt"] == NOW.isoformat()


async def test_older_source_sample_cannot_replace_a_newer_sample():
    async with database() as conn:
        repo = repository()
        item = target()
        claimed = (await repo.claim_refresh(conn, [item], NOW))[0]
        assert await repo.complete_refresh(conn, claimed, quote(item), NOW)
        next_time = NOW + timedelta(seconds=31)
        claimed = (await repo.claim_refresh(conn, [item], next_time))[0]
        await repo.complete_refresh(
            conn, claimed, quote(item, NOW - timedelta(minutes=1)), next_time
        )
        saved = (await repo.read_quotes(conn, [item]))[("SZSE", "159206")]
        assert saved["quoteAsOf"] == NOW.isoformat()


async def test_wait_budget_exhaustion_is_not_counted_as_another_source_failure():
    async with database() as conn:
        repo = repository()
        item = target()
        for seconds, error in (
            (0, "PROVIDER_TIMEOUT"),
            (31, "PROVIDER_TIMEOUT"),
            (62, "BUDGET_EXHAUSTED"),
        ):
            stamp = NOW + timedelta(seconds=seconds)
            claimed = (await repo.claim_refresh(conn, [item], stamp))[0]
            assert await repo.complete_refresh(
                conn, claimed, None, stamp, error_code=error
            )
        state = (await repo.read_states(conn, [item]))[("SZSE", "159206")]
        assert state["failures"] == 2
        assert state["errorCode"] == "BUDGET_EXHAUSTED"
        assert state["nextRefreshAt"] == NOW + timedelta(seconds=92)
        stamp = NOW + timedelta(seconds=93)
        claimed = (await repo.claim_refresh(conn, [item], stamp))[0]
        assert await repo.complete_refresh(
            conn, claimed, None, stamp, error_code="PROVIDER_TIMEOUT"
        )
        state = (await repo.read_states(conn, [item]))[("SZSE", "159206")]
        assert state["failures"] == 3
        assert state["nextRefreshAt"] == stamp + timedelta(seconds=120)


async def test_close_confirmation_refresh_has_a_target_wide_sixty_second_floor():
    async with database() as conn:
        repo = repository()
        item = target()
        before_close = NOW.replace(hour=14, minute=59, second=50)
        claimed = (await repo.claim_refresh(conn, [item], before_close))[0]
        assert await repo.complete_refresh(
            conn, claimed, quote(item, before_close), before_close
        )
        assert (
            await repo.claim_refresh(conn, [item], before_close + timedelta(seconds=31))
            == []
        )
        stamp = before_close + timedelta(seconds=60)
        claimed = (await repo.claim_refresh(conn, [item], stamp))[0]
        # Even a dead lease in the close-confirmation window must respect the
        # source-wide sixty-second cadence before another request is admitted.
        assert (
            await repo.claim_refresh(conn, [item], stamp + timedelta(seconds=9)) == []
        )
        claimed = (
            await repo.claim_refresh(conn, [item], stamp + timedelta(seconds=60))
        )[0]
        finished = stamp + timedelta(seconds=61)
        assert await repo.complete_refresh(
            conn, claimed, quote(item, finished), finished
        )
        state = (await repo.read_states(conn, [item]))[(item["market"], item["symbol"])]
        assert state["nextRefreshAt"] == finished + timedelta(seconds=60)


async def test_independent_connections_contend_for_one_committed_target_lease():
    async with database():
        pass
    repo = repository()
    symbol = str(900000 + uuid4().int % 99999)
    item = target(symbol)
    connections = [await asyncpg.connect(dsn()) for _ in range(2)]
    try:
        results = await asyncio.gather(
            *(repo.claim_refresh(conn, [item], NOW) for conn in connections),
            return_exceptions=True,
        )
        assert all(isinstance(value, list) for value in results), results
        assert sorted(len(value) for value in results) == [0, 1]
    finally:
        await connections[0].execute(
            "DELETE FROM market.intraday_reference_refresh_state WHERE target_market='SZSE' AND target_symbol=$1",
            symbol,
        )
        await asyncio.gather(*(conn.close() for conn in connections))


async def test_actor_budget_rejects_spoofing_and_caps_burst_and_rolling_minute():
    async with database() as conn:
        actor, stranger, tenant = uuid4(), uuid4(), uuid4()
        await conn.execute(
            "INSERT INTO identity.tenants(id,name) VALUES($1,'Intraday reference test')",
            tenant,
        )
        await conn.execute(
            "INSERT INTO identity.profiles(id,nickname) VALUES($1,'Intraday reference test')",
            actor,
        )
        await conn.execute(
            "INSERT INTO identity.tenant_members(tenant_id,user_id,role) VALUES($1,$2,'VIEWER')",
            tenant,
            actor,
        )
        await apply_tenant_context(conn, str(actor), str(tenant))
        repo = repository()
        for seconds in (0, 10, 20):
            stamp = NOW + timedelta(seconds=seconds)
            for _ in range(4):
                assert await repo.consume_refresh_budget(conn, actor, stamp)
            assert not await repo.consume_refresh_budget(conn, actor, stamp)
        assert not await repo.consume_refresh_budget(
            conn, actor, NOW + timedelta(seconds=30)
        )
        assert await repo.consume_refresh_budget(
            conn, actor, NOW + timedelta(seconds=61)
        )
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            async with conn.transaction():
                await repo.consume_refresh_budget(conn, stranger, NOW)


async def test_real_service_coalesces_share_classes_without_holding_connection_during_provider(
    monkeypatch,
):
    from backend.common.tenancy import TenantContext
    from backend.funds import intraday_reference as service

    monkeypatch.setattr(service, "_source_enabled", lambda: True)
    actor, tenant = uuid4(), uuid4()
    pool = await asyncpg.create_pool(dsn(), min_size=1, max_size=2)
    ctx = TenantContext(str(actor), str(tenant), tenant_role="VIEWER")
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def provider(targets, **_kwargs):
        assert pool.get_idle_size() == pool.get_size(), (
            "provider must not hold a DB connection"
        )
        calls.extend((item["market"], item["symbol"]) for item in targets)
        entered.set()
        await release.wait()
        return [quote(target())]

    first = None
    try:
        async with pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO identity.tenants(id,name) VALUES($1,'Intraday service test')",
                tenant,
            )
            await conn.execute(
                "INSERT INTO identity.profiles(id,nickname) VALUES($1,'Intraday service test')",
                actor,
            )
            await conn.execute(
                "INSERT INTO identity.tenant_members(tenant_id,user_id,role) VALUES($1,$2,'VIEWER')",
                tenant,
                actor,
            )
        first = asyncio.create_task(
            service.refresh_references(
                pool, ctx, ["024194"], NOW, loader=provider, now_provider=lambda: NOW
            )
        )
        await asyncio.wait_for(entered.wait(), timeout=3)
        second = await service.refresh_references(
            pool, ctx, ["024195"], NOW, loader=provider, now_provider=lambda: NOW
        )
        assert second["items"][0]["refreshStatus"] == "IN_PROGRESS"
        release.set()
        result = await first
        assert calls == [("SZSE", "159206")]
        assert result["items"][0]["reference"]["changePct"] == "-1.28"
        assert result["items"][0]["reference"]["quoteAsOf"] == NOW.isoformat()
    finally:
        release.set()
        if first is not None and not first.done():
            await asyncio.gather(first, return_exceptions=True)
        async with pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM market.intraday_reference_quotes WHERE target_market='SZSE' AND target_symbol='159206'"
            )
            await conn.execute(
                "DELETE FROM market.intraday_reference_refresh_state WHERE target_market='SZSE' AND target_symbol='159206'"
            )
            await conn.execute(
                "DELETE FROM market.intraday_reference_request_budgets WHERE user_id=$1",
                actor,
            )
            await conn.execute(
                "DELETE FROM identity.tenant_members WHERE tenant_id=$1", tenant
            )
            await conn.execute("DELETE FROM identity.tenants WHERE id=$1", tenant)
            await conn.execute("DELETE FROM identity.profiles WHERE id=$1", actor)
        await pool.close()


async def test_independent_api_connections_share_two_expiring_provider_slots():
    repo = repository()
    assert hasattr(repo, "claim_provider_slot"), (
        "shared provider concurrency limit is missing"
    )
    connections = [await asyncpg.connect(dsn()) for _ in range(3)]
    claims = []
    try:
        for conn in connections:
            await conn.execute("SET ROLE wealthsail_api")
        claims = await asyncio.gather(
            *(repo.claim_provider_slot(conn, NOW) for conn in connections[:2])
        )
        assert all(claims)
        assert {claim["slot"] for claim in claims} == {1, 2}
        assert await repo.claim_provider_slot(connections[2], NOW) is None
        replacement = await repo.claim_provider_slot(
            connections[2], NOW + timedelta(seconds=9)
        )
        assert replacement is not None
        old = next(claim for claim in claims if claim["slot"] == replacement["slot"])
        claims.append(replacement)
        assert not await repo.release_provider_slot(connections[0], old)
        assert await repo.release_provider_slot(connections[2], replacement)
        assert not await repo.release_provider_slot(connections[2], replacement)
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await connections[2].execute(
                "INSERT INTO market.intraday_reference_provider_slots(slot) VALUES(3)"
            )
    finally:
        for claim in claims:
            if claim:
                await repo.release_provider_slot(connections[0], claim)
        await asyncio.gather(*(conn.close() for conn in connections))
