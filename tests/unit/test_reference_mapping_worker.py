from contextlib import asynccontextmanager
from datetime import datetime
import importlib.util

import pytest

NOW = datetime.fromisoformat("2026-11-22T13:00:00+08:00")


@pytest.mark.asyncio
async def test_mapping_worker_fetches_outside_transactions_and_isolates_source_failure(
    monkeypatch,
):
    assert importlib.util.find_spec("backend.jobs.reference_mapping"), (
        "independent reference worker is missing"
    )
    from backend.jobs import reference_mapping as job

    active = 0
    completed = []
    leases = [
        {"fundCode": "011035", "leaseToken": "first"},
        {"fundCode": "000689", "leaseToken": "second"},
    ]

    class Repository:
        async def claim(self, conn, now):
            return leases.pop(0) if leases else None

        async def complete(self, conn, lease, result, now):
            completed.append((lease["fundCode"], result["status"]))
            return True

    class Connection:
        @asynccontextmanager
        async def transaction(self):
            yield

    @asynccontextmanager
    async def connection(*_args):
        nonlocal active
        active += 1
        try:
            yield Connection()
        finally:
            active -= 1

    async def provider(code, **_kwargs):
        assert active == 0, "metadata network must not occupy a DB connection"
        if code == "011035":
            return {"status": "READY", "targets": [{"symbol": "516150"}]}
        raise TimeoutError("source unavailable")

    monkeypatch.setattr(job, "repository", Repository())
    monkeypatch.setattr(job, "system_connection", connection)
    await job.run_mapping_batch(
        object(), NOW, loader=provider, now_provider=lambda: NOW
    )
    assert sorted(completed) == [("000689", "RETRY"), ("011035", "READY")]


@pytest.mark.asyncio
async def test_bootstrap_failure_does_not_block_already_queued_page_requests(
    monkeypatch,
):
    import asyncio
    from backend.jobs import reference_mapping as job

    stop = asyncio.Event()
    calls = []

    async def bootstrap(*_args):
        calls.append("bootstrap")
        raise RuntimeError("optional holdings scan unavailable")

    async def batch(*_args, **_kwargs):
        calls.append("batch")
        stop.set()
        return 1

    monkeypatch.setattr(job, "enqueue_known_funds", bootstrap)
    monkeypatch.setattr(job, "run_mapping_batch", batch)
    task = asyncio.create_task(
        job.run_reference_mapping_worker(
            object(), stop_event=stop, now_provider=lambda: NOW
        )
    )
    try:
        await asyncio.wait_for(asyncio.shield(task), timeout=0.2)
    except TimeoutError:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert calls == ["bootstrap", "batch"]
