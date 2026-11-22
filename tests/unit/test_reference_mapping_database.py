"""Owned PostgreSQL behavior for durable public fund-reference discovery."""

from datetime import timedelta
import importlib.util
from pathlib import Path

import asyncpg
import pytest

from test_intraday_reference_database import NOW, database

pytestmark = pytest.mark.asyncio


def repository():
    assert importlib.util.find_spec("backend.funds.reference_mapping_repository"), (
        "automatic reference mapping repository is missing"
    )
    from backend.funds import reference_mapping_repository

    return reference_mapping_repository


async def ready(conn):
    if not await conn.fetchval(
        "SELECT to_regclass('reference.fund_reference_mapping_jobs')"
    ):
        migration = (
            Path(__file__).resolve().parents[2]
            / "migrations/112_fund_reference_mapping_jobs.sql"
        )
        assert migration.exists(), "durable reference discovery migration is missing"
        await conn.execute(migration.read_text("utf-8"))


def result(code="011035", target="516150"):
    return {
        "status": "READY",
        "reasonCode": None,
        "sourceUri": f"https://fund.eastmoney.com/{code}.html",
        "sourceName": "天天基金产品档案",
        "evidence": {"relationshipLabel": "查看场内ETF"},
        "targets": [
            {
                "market": "SSE",
                "symbol": target,
                "name": "稀土ETF",
                "providerSymbol": "sh" + target,
                "relationKind": "TARGET_ETF",
                "sourceUri": f"https://fund.eastmoney.com/{code}.html",
                "mappingVersion": "eastmoney-profile-v1:explicit-link",
            }
        ],
    }


async def test_queue_is_public_deduplicated_and_expired_worker_tokens_are_fenced():
    async with database() as conn:
        await ready(conn)
        repo = repository()
        await repo.enqueue(conn, ["011035", "011035"], NOW, authorize=False)
        assert len(await repo.read_states(conn, ["011035"])) == 1
        first = await repo.claim(conn, NOW)
        assert first["fundCode"] == "011035"
        assert await repo.claim(conn, NOW + timedelta(seconds=1)) is None
        second = await repo.claim(conn, NOW + timedelta(seconds=31))
        assert second["leaseToken"] != first["leaseToken"]
        assert not await repo.complete(
            conn, first, result(), NOW + timedelta(seconds=32)
        )
        assert await repo.complete(conn, second, result(), NOW + timedelta(seconds=32))
        states = await repo.read_states(conn, ["011035"])
        assert states["011035"]["status"] == "READY"
        assert states["011035"]["nextCheckAt"] == NOW + timedelta(days=30, seconds=32)
        rows = await conn.fetch(
            "SELECT target_symbol,source_uri FROM reference.fund_intraday_reference_links WHERE fund_code='011035' AND status='VERIFIED'"
        )
        assert [(r["target_symbol"], r["source_uri"]) for r in rows] == [
            ("516150", "https://fund.eastmoney.com/011035.html")
        ]


async def test_failed_lookup_preserves_existing_verified_mapping_and_has_retry_time():
    async with database() as conn:
        await ready(conn)
        repo = repository()
        await repo.enqueue(conn, ["024194"], NOW, authorize=False)
        lease = await repo.claim(conn, NOW)
        await repo.complete(
            conn,
            lease,
            {
                "status": "RETRY",
                "reasonCode": "SOURCE_UNAVAILABLE",
                "targets": [],
                "evidence": {},
            },
            NOW,
        )
        state = (await repo.read_states(conn, ["024194"]))["024194"]
        assert state["status"] == "RETRY"
        assert state["nextCheckAt"] == NOW + timedelta(minutes=15)
        assert (
            await conn.fetchval(
                "SELECT count(*) FROM reference.fund_intraday_reference_links WHERE fund_code='024194' AND status='VERIFIED'"
            )
            == 1
        )


async def test_no_single_reference_is_negative_cached_and_not_requeued_on_every_view():
    async with database() as conn:
        await ready(conn)
        repo = repository()
        await repo.enqueue(conn, ["000689"], NOW, authorize=False)
        lease = await repo.claim(conn, NOW)
        await repo.complete(
            conn,
            lease,
            {
                "status": "NO_REFERENCE",
                "reasonCode": "ACTIVE_FUND",
                "targets": [],
                "evidence": {},
            },
            NOW,
        )
        await repo.enqueue(
            conn, ["000689"], NOW + timedelta(minutes=1), authorize=False
        )
        assert await repo.claim(conn, NOW + timedelta(minutes=1)) is None
        state = (await repo.read_states(conn, ["000689"]))["000689"]
        assert state["status"] == "NO_REFERENCE"
        assert state["reasonCode"] == "ACTIVE_FUND"
        assert state["nextCheckAt"] == NOW + timedelta(days=7)


async def test_api_cannot_complete_or_mutate_mapping_jobs_directly():
    async with database() as conn:
        await ready(conn)
        await conn.execute("SET LOCAL ROLE wealthsail_api")
        for sql in (
            "INSERT INTO reference.fund_reference_mapping_jobs(fund_code) VALUES('011035')",
            "UPDATE reference.fund_intraday_reference_links SET status='DISABLED'",
        ):
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                async with conn.transaction():
                    await conn.execute(sql)


async def test_authenticated_viewer_can_only_enqueue_through_checked_function():
    from uuid import uuid4
    from backend.common.database import apply_tenant_context

    async with database() as conn:
        await ready(conn)
        actor, tenant = uuid4(), uuid4()
        await conn.execute(
            "INSERT INTO identity.tenants(id,name) VALUES($1,'Mapping test')", tenant
        )
        await conn.execute(
            "INSERT INTO identity.profiles(id,nickname) VALUES($1,'Mapping test')",
            actor,
        )
        await conn.execute(
            "INSERT INTO identity.tenant_members(tenant_id,user_id,role) VALUES($1,$2,'VIEWER')",
            tenant,
            actor,
        )
        await apply_tenant_context(conn, str(actor), str(tenant))
        repo = repository()
        await repo.enqueue(conn, ["011035"], NOW)
        assert (await repo.read_states(conn, ["011035"]))["011035"][
            "status"
        ] == "PENDING"
        with pytest.raises(asyncpg.InvalidParameterValueError):
            async with conn.transaction():
                await conn.execute(
                    "SELECT reference.request_fund_reference_mappings($1,$2)",
                    ["bad"],
                    NOW,
                )


async def test_worker_startup_queues_existing_public_catalog_without_report_switches(
    monkeypatch,
):
    from contextlib import asynccontextmanager
    from backend.jobs import reference_mapping as job

    async with database() as conn:
        await ready(conn)
        await conn.execute("SET LOCAL ROLE wealthsail_worker")

        @asynccontextmanager
        async def connection(*_args):
            yield conn

        monkeypatch.setattr(job, "system_connection", connection)
        assert await job.enqueue_known_funds(object(), NOW) > 0
        assert "000051" in await repository().read_states(conn, ["000051"])


async def test_weekend_page_request_worker_and_cache_read_use_the_real_shared_database(
    monkeypatch,
):
    from uuid import uuid4
    from backend.common.tenancy import TenantContext
    from backend.funds import intraday_reference as service
    from backend.jobs.reference_mapping import run_mapping_batch
    from test_intraday_reference_database import dsn

    actor, tenant = uuid4(), uuid4()
    pool = await asyncpg.create_pool(dsn(), min_size=1, max_size=2)
    now = NOW.replace(day=22)
    ctx = TenantContext(str(actor), str(tenant), tenant_role="VIEWER")
    monkeypatch.setattr(service, "_source_enabled", lambda: False)

    async def provider(code, **_kwargs):
        assert code == "011035"
        assert pool.get_idle_size() == pool.get_size()
        return result()

    try:
        async with pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO identity.tenants(id,name) VALUES($1,'Mapping integration test')",
                tenant,
            )
            await conn.execute(
                "INSERT INTO identity.profiles(id,nickname) VALUES($1,'Mapping integration test')",
                actor,
            )
            await conn.execute(
                "INSERT INTO identity.tenant_members(tenant_id,user_id,role) VALUES($1,$2,'VIEWER')",
                tenant,
                actor,
            )
        initial = await service.read_references(pool, ctx, ["011035"], now)
        assert initial["items"][0]["mappingLookup"]["status"] == "NOT_REQUESTED"
        queued = await service.request_reference_mappings(pool, ctx, ["011035"], now)
        assert queued["marketSession"] == "NON_TRADING_DAY"
        assert queued["items"][0]["mappingLookup"]["status"] == "PENDING"
        await run_mapping_batch(pool, now, loader=provider, now_provider=lambda: now)
        ready = (await service.read_references(pool, ctx, ["011035"], now))["items"][0]
        assert ready["mapping"]["symbol"] == "516150"
        assert ready["mapping"]["sourceUri"] == "https://fund.eastmoney.com/011035.html"
        assert ready["mappingLookup"]["status"] == "READY"
        assert ready["refreshAllowed"] is False
    finally:
        async with pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM reference.fund_intraday_reference_links WHERE fund_code='011035' AND mapping_version LIKE 'eastmoney-profile-v1:%'"
            )
            await conn.execute(
                "DELETE FROM reference.fund_reference_mapping_jobs WHERE fund_code='011035'"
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
