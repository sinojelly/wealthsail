from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from decimal import Decimal
import importlib.util

import httpx
import pytest

NOW = datetime.fromisoformat("2026-11-22T19:00:00+08:00")
SOURCE = datetime.fromisoformat("2026-11-20T15:00:00+08:00")


def provider():
    assert importlib.util.find_spec("backend.integrations.china_turnover"), (
        "independent dated turnover provider is missing"
    )
    from backend.integrations import china_turnover

    return china_turnover


def rows():
    return [
        {
            "f12": f"{prefix}{i:03d}",
            "f13": market,
            "f6": "100000000",
            "f124": int(SOURCE.timestamp()),
        }
        for prefix, count, market in (
            ("600", 1000, 1),
            ("601", 1000, 1),
            ("000", 1000, 0),
            ("300", 1000, 0),
            ("920", 500, 0),
        )
        for i in range(count)
    ]


def test_weekend_collection_keeps_friday_source_date_and_explicit_unconfirmed_close():
    record = provider().turnover_record(rows(), 4500, NOW)
    assert record["referenceDate"] == "2026-11-20"
    assert Decimal(record["value"]) == Decimal("4500.00")
    assert record["metadata"]["closeConfirmed"] is False
    assert record["metadata"]["scope"] == "SSE_SZSE_BSE_A_SHARES"
    assert record["metadata"]["sourceAsOf"] == SOURCE.isoformat()


def test_explicit_zero_turnover_halted_stock_keeps_coverage_without_mixing_old_amount():
    data = rows()
    data[-1]["f6"] = "0"
    data[-1]["f124"] = int((SOURCE - timedelta(days=14)).timestamp())
    record = provider().turnover_record(data, 4500, NOW)
    assert record["value"] == "4499.00"
    assert record["metadata"]["exchangeCounts"]["BSE"] == 500
    assert record["referenceDate"] == "2026-11-20"


def test_explicit_zero_volume_can_explain_missing_halted_amount_and_clock():
    data = rows()
    data[-1].update(f5=0, f6="-", f124="-")
    record = provider().turnover_record(data, 4500, NOW)
    assert record["value"] == "4499.00"
    assert record["metadata"]["zeroVolumeRows"] == 1


def test_entire_exchange_without_dated_trades_cannot_be_assumed_current():
    data = rows()
    for row in data[-500:]:
        row.update(f5=0, f6="-", f124="-")
    with pytest.raises(ValueError):
        provider().turnover_record(data, 4500, NOW)


@pytest.mark.parametrize(
    "mutation",
    [
        "old_amount",
        "before_close",
        "no_bse",
        "duplicate",
        "missing_page",
        "wrong_market",
        "bad_amount",
    ],
)
def test_incomplete_or_mixed_date_market_snapshots_cannot_create_turnover(mutation):
    data = rows()
    total = len(data)
    if mutation == "old_amount":
        data[0]["f124"] = int((SOURCE - timedelta(days=1)).timestamp())
    elif mutation == "before_close":
        data[0]["f124"] = int((SOURCE - timedelta(minutes=1)).timestamp())
    elif mutation == "no_bse":
        data = data[:-500]
        total = len(data)
    elif mutation == "duplicate":
        data[-1] = data[-2]
    elif mutation == "missing_page":
        total += 100
    elif mutation == "wrong_market":
        data[0]["f13"] = 0
    else:
        data[0]["f6"] = "-"
    with pytest.raises(ValueError):
        provider().turnover_record(data, total, NOW)


@pytest.mark.asyncio
async def test_provider_http_failure_does_not_supply_a_fabricated_zero():
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(429))
    ) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await provider().fetch_turnover_snapshot(NOW, client=client)


@pytest.mark.asyncio
async def test_turnover_refresh_is_independent_even_when_main_market_refresh_is_skipped(
    monkeypatch,
):
    from backend.jobs import opportunity_market

    assert hasattr(opportunity_market, "sync_turnover_reference"), (
        "turnover collection still depends on report sessions"
    )
    calls = []

    async def macro(*_args, **_kwargs):
        return {"status": "SKIPPED"}

    async def turnover(*_args, **_kwargs):
        calls.append(True)

    stop = __import__("asyncio").Event()

    async def wait(event, seconds):
        event.set()

    monkeypatch.setattr(opportunity_market, "sync_opportunity_market", macro)
    monkeypatch.setattr(opportunity_market, "sync_turnover_reference", turnover)
    await opportunity_market.run_opportunity_market_service(
        object(), now_provider=lambda: NOW, wait=wait, stop_event=stop
    )
    assert calls == [True]


@pytest.mark.asyncio
async def test_collector_releases_db_connection_before_network_and_records_failed_attempt(
    monkeypatch,
):
    assert importlib.util.find_spec("backend.jobs.china_turnover"), (
        "independent turnover collector is missing"
    )
    from backend.jobs import china_turnover as job

    active = 0
    results = []

    class Conn:
        pass

    @asynccontextmanager
    async def connection(*_args):
        nonlocal active
        active += 1
        try:
            yield Conn()
        finally:
            active -= 1

    async def claim(*_args):
        return {"id": "claim"}

    async def finish(conn, claim, now, result):
        results.append(result)

    async def network(*_args, **_kwargs):
        assert active == 0
        raise TimeoutError("source")

    monkeypatch.setattr(job, "system_connection", connection)
    monkeypatch.setattr(job, "claim_refresh", claim)
    monkeypatch.setattr(job, "finish_refresh", finish)
    await job.sync_turnover_reference(
        object(), NOW, loader=network, now_provider=lambda: NOW
    )
    assert results[0]["status"] == "UNAVAILABLE"
    assert results[0]["reason"] == "TimeoutError"
