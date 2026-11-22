"""Service behavior at controlled storage and external-provider boundaries."""

from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from backend.common.tenancy import TenantContext
from backend.funds import intraday_reference as service


NOW = datetime(2026, 11, 20, 10, 32, 16, tzinfo=ZoneInfo("Asia/Shanghai"))
CTX = TenantContext(
    "00000000-0000-0000-0000-000000000001",
    "00000000-0000-0000-0000-000000000002",
    tenant_role="VIEWER",
)
ETF = {
    "market": "SZSE",
    "symbol": "159206",
    "name": "卫星ETF永赢",
    "relationKind": "TARGET_ETF",
    "providerSymbol": "sz159206",
    "sourceUri": "https://example.test/official-link.pdf",
    "mappingVersion": "reviewed-v1",
}
INDEX = {
    "market": "SSE",
    "symbol": "000300",
    "name": "沪深300",
    "relationKind": "TRACKED_INDEX",
    "providerSymbol": "sh000300",
    "sourceUri": "https://example.test/official-index.pdf",
    "mappingVersion": "index-v1",
}


def quote(target=ETF, **changes):
    return {
        "market": target["market"],
        "symbol": target["symbol"],
        "price": "1.234",
        "previousReferencePrice": "1.250",
        "changePct": "-1.28",
        "baselineKind": "EXCHANGE_PREVIOUS_CLOSE",
        "quoteAsOf": (NOW - timedelta(seconds=1)).isoformat(),
        "fetchedAt": NOW.isoformat(),
        "timestampKind": "SOURCE_SNAPSHOT",
        "provider": "sina",
        "providerName": "新浪财经",
        "sourceUri": "https://finance.sina.com.cn/",
        "closeConfirmed": False,
        **changes,
    }


def key(target):
    return target["market"], target["symbol"]


class Storage:
    def __init__(self):
        self.targets = {"024194": [ETF], "024195": [ETF], "000051": [INDEX]}
        self.quotes = {}
        self.states = {}
        self.trading_day = True
        self.active = False
        self.budget = True
        self.completed = []
        self.slot_available = True
        self.slot_releases = []
        self.budget_calls = 0
        self.mapping_states = {}

    async def read_mapping_states(self, conn, codes):
        return self.mapping_states

    async def read_targets(self, conn, codes, now):
        return {code: deepcopy(self.targets.get(code, [])) for code in codes}

    async def read_calendar(self, conn, now):
        return self.trading_day, None

    async def read_quotes(self, conn, targets):
        return deepcopy(self.quotes)

    async def read_states(self, conn, targets):
        return deepcopy(self.states)

    async def consume_refresh_budget(self, conn, user_id, now):
        self.budget_calls += 1
        return self.budget

    async def claim_provider_slot(self, conn, now):
        return {"slot": 1, "leaseToken": "owned-slot"} if self.slot_available else None

    async def release_provider_slot(self, conn, slot):
        self.slot_releases.append(slot)
        return True

    async def claim_refresh(self, conn, targets, now):
        claimed = []
        for target in targets:
            state = self.states.get(key(target), {})
            if (
                state.get("leaseUntil", now) > now
                or state.get("nextRefreshAt", now) > now
            ):
                continue
            token = str(uuid4())
            self.states[key(target)] = {
                "leaseUntil": now + timedelta(seconds=8),
                "nextRefreshAt": now + timedelta(seconds=30),
                "leaseToken": token,
            }
            claimed.append({**target, "leaseToken": token})
        return claimed

    async def complete_refresh(self, conn, target, value, now, error_code=None):
        self.completed.append((key(target), error_code))
        self.states[key(target)] = {
            "nextRefreshAt": now + timedelta(seconds=30),
            "failures": 0 if value else 1,
            "errorCode": error_code,
        }
        if value:
            self.quotes[key(target)] = deepcopy(value)
        return True


@pytest.fixture
def storage(monkeypatch):
    repo = Storage()

    @asynccontextmanager
    async def transaction(*_args):
        assert not repo.active
        repo.active = True
        try:
            yield repo
        finally:
            repo.active = False

    monkeypatch.setattr(service, "repository", repo, raising=False)
    monkeypatch.setattr(service, "tenant_transaction", transaction, raising=False)
    monkeypatch.setattr(service, "_source_enabled", lambda: True, raising=False)
    return repo


@pytest.mark.asyncio
async def test_read_uses_cached_source_time_and_keeps_reference_out_of_nav(storage):
    storage.quotes[key(ETF)] = quote()
    result = await service.read_references(
        object(), CTX, ["024194", "024194", "123456"], NOW
    )
    assert len(result["items"]) == 2
    first, missing = result["items"]
    assert first["reference"]["changePct"] == "-1.28"
    assert first["reference"]["providerName"] == "新浪财经"
    assert first["reference"]["quoteAsOf"] == "2026-11-20T10:32:15+08:00"
    assert first["reference"]["usableForTrading"] is False
    assert "confirmedNav" not in first and "currentEstimate" not in first
    assert missing["mapping"] is None and missing["reference"] is None
    assert "NO_MAPPING" in missing["reasonCodes"]
    assert not storage.completed


@pytest.mark.asyncio
async def test_refresh_deduplicates_share_classes_and_fetches_outside_transactions(
    storage,
):
    seen = []

    async def provider(targets, **_kwargs):
        assert not storage.active, "provider must not keep a DB transaction open"
        seen.extend(key(target) for target in targets)
        return [quote()]

    result = await service.refresh_references(
        object(),
        CTX,
        ["024194", "024195"],
        NOW,
        loader=provider,
        now_provider=lambda: NOW,
    )
    assert seen == [("SZSE", "159206")]
    assert [item["reference"]["changePct"] for item in result["items"]] == [
        "-1.28",
        "-1.28",
    ]
    assert storage.completed == [(("SZSE", "159206"), None)]


@pytest.mark.asyncio
@pytest.mark.parametrize("trading_day", [False, None])
async def test_refresh_never_calls_provider_when_calendar_does_not_confirm_open(
    storage, trading_day
):
    storage.trading_day = trading_day

    async def forbidden(*_args, **_kwargs):
        raise AssertionError("non-trading or unknown calendar must not fetch")

    result = await service.refresh_references(
        object(), CTX, ["024194"], NOW, loader=forbidden, now_provider=lambda: NOW
    )
    assert result["items"][0]["reference"] is None
    assert result["items"][0]["refreshAllowed"] is False
    assert not storage.completed


@pytest.mark.asyncio
async def test_refresh_without_mapping_never_fetches_or_consumes_work(storage):
    async def forbidden(*_args, **_kwargs):
        raise AssertionError("unmapped product must not fetch")

    result = await service.refresh_references(
        object(), CTX, ["123456"], NOW, loader=forbidden, now_provider=lambda: NOW
    )
    assert result["items"][0]["reasonCodes"] == ["NO_MAPPING"]
    assert not storage.completed


@pytest.mark.asyncio
async def test_failed_refresh_preserves_last_successful_quote_and_time(storage):
    old = quote(
        quoteAsOf="2026-11-20T10:00:00+08:00", fetchedAt="2026-11-20T10:00:01+08:00"
    )
    storage.quotes[key(ETF)] = old

    async def failed(*_args, **_kwargs):
        raise TimeoutError("provider timeout")

    result = await service.refresh_references(
        object(), CTX, ["024194"], NOW, loader=failed, now_provider=lambda: NOW
    )
    ref = result["items"][0]["reference"]
    assert ref["quoteAsOf"] == old["quoteAsOf"]
    assert ref["fetchedAt"] == old["fetchedAt"]
    assert ref["quality"] == "STALE"
    assert storage.completed[0][1] is not None


@pytest.mark.asyncio
async def test_inflight_lease_returns_progress_without_duplicate_network_work(storage):
    storage.states[key(ETF)] = {
        "leaseUntil": NOW + timedelta(seconds=5),
        "nextRefreshAt": NOW + timedelta(seconds=30),
    }

    async def forbidden(*_args, **_kwargs):
        raise AssertionError("active public lease must be reused")

    result = await service.refresh_references(
        object(), CTX, ["024194"], NOW, loader=forbidden, now_provider=lambda: NOW
    )
    assert result["items"][0]["refreshStatus"] == "IN_PROGRESS"
    assert not storage.completed


@pytest.mark.asyncio
async def test_exact_index_reference_remains_an_index_and_keeps_its_own_baseline(
    storage,
):
    storage.quotes[key(INDEX)] = quote(
        INDEX, price="4000", previousReferencePrice="4100", changePct="-2.44"
    )
    result = await service.read_references(object(), CTX, ["000051"], NOW)
    ref = result["items"][0]["reference"]
    assert ref["metricKind"] == "INDEX_PRICE_RETURN"
    assert ref["symbol"] == "000300"
    assert ref["price"] == "4000" and ref["previousReferencePrice"] == "4100"


@pytest.mark.asyncio
async def test_refresh_budget_rejection_does_not_claim_or_fetch(storage):
    from backend.errors import RateLimitedError

    storage.budget = False

    async def forbidden(*_args, **_kwargs):
        raise AssertionError("rejected refresh must not fetch")

    with pytest.raises(RateLimitedError):
        await service.refresh_references(
            object(), CTX, ["024194"], NOW, loader=forbidden, now_provider=lambda: NOW
        )
    assert storage.states == {} and not storage.completed


@pytest.mark.asyncio
async def test_provider_response_for_another_instrument_is_not_attached_to_requested_fund(
    storage,
):
    async def wrong(*_args, **_kwargs):
        return [quote(INDEX)]

    result = await service.refresh_references(
        object(), CTX, ["024194"], NOW, loader=wrong, now_provider=lambda: NOW
    )
    assert result["items"][0]["reference"] is None
    assert storage.completed == [(("SZSE", "159206"), "PROVIDER_UNAVAILABLE")]


@pytest.mark.asyncio
async def test_close_confirmation_exposes_one_minute_refresh_floor(storage):
    checked = NOW.replace(hour=15, minute=0, second=0)
    storage.quotes[key(ETF)] = quote(
        quoteAsOf=checked.isoformat(), fetchedAt=checked.isoformat()
    )
    storage.states[key(ETF)] = {"nextRefreshAt": checked + timedelta(seconds=30)}
    result = await service.read_references(
        object(), CTX, ["024194"], checked + timedelta(seconds=31)
    )
    item = result["items"][0]
    assert item["refreshAllowed"] is False
    assert item["nextRefreshAt"] == (checked + timedelta(seconds=60)).isoformat()


@pytest.mark.asyncio
async def test_close_confirmation_honors_previous_attempt_even_without_success(storage):
    attempted = NOW.replace(hour=14, minute=59, second=50)
    storage.states[key(ETF)] = {
        "lastAttemptAt": attempted,
        "nextRefreshAt": attempted + timedelta(seconds=30),
    }
    result = await service.read_references(
        object(), CTX, ["024194"], attempted + timedelta(seconds=31)
    )
    item = result["items"][0]
    assert item["refreshAllowed"] is False
    assert item["nextRefreshAt"] == (attempted + timedelta(seconds=60)).isoformat()


@pytest.mark.asyncio
async def test_unaccepted_source_is_readable_but_never_automatically_collected(
    storage, monkeypatch
):
    from backend.integrations import intraday_reference_quotes

    monkeypatch.setattr(service, "_source_enabled", lambda: False)
    storage.quotes[key(ETF)] = quote()

    async def forbidden(*_args, **_kwargs):
        raise AssertionError("unaccepted source must not fetch")

    monkeypatch.setattr(intraday_reference_quotes, "fetch_reference_quotes", forbidden)
    for result in (
        await service.read_references(object(), CTX, ["024194"], NOW),
        await service.refresh_references(object(), CTX, ["024194"], NOW),
    ):
        item = result["items"][0]
        assert item["reference"]["changePct"] == "-1.28"
        assert item["refreshAllowed"] is False
        assert item["refreshStatus"] == "UNAVAILABLE"
        assert "SOURCE_NOT_ACCEPTED" in item["reasonCodes"]
    assert not storage.states and not storage.completed


@pytest.mark.asyncio
async def test_current_exact_index_can_fallback_from_stale_etf_without_claiming_freshness(
    storage,
):
    storage.targets["024194"] = [ETF, INDEX]
    storage.quotes[key(ETF)] = quote(quoteAsOf="2026-11-19T15:00:00+08:00")
    storage.quotes[key(INDEX)] = quote(INDEX, timestampKind="UNKNOWN_TIME")
    item = (await service.read_references(object(), CTX, ["024194"], NOW))["items"][0]
    assert item["reference"]["symbol"] == "000300"
    assert item["reference"]["quality"] == "UNKNOWN_TIME"
    assert "ETF_UNAVAILABLE_INDEX_REFERENCE" in item["reasonCodes"]


@pytest.mark.asyncio
async def test_closed_or_unmapped_post_still_consumes_actor_request_budget(storage):
    storage.trading_day = False
    await service.refresh_references(object(), CTX, ["024194"], NOW)
    storage.trading_day = True
    await service.refresh_references(object(), CTX, ["999999"], NOW)
    assert storage.budget_calls == 2


@pytest.mark.asyncio
async def test_provider_uses_and_releases_shared_slot_even_after_failure(storage):
    async def failed(*_args, **_kwargs):
        assert not storage.active
        raise TimeoutError("network budget")

    await service.refresh_references(
        object(), CTX, ["024194"], NOW, loader=failed, now_provider=lambda: NOW
    )
    assert storage.slot_releases == [{"slot": 1, "leaseToken": "owned-slot"}]


@pytest.mark.asyncio
async def test_full_shared_slots_bound_wait_and_never_start_provider(storage):
    storage.slot_available = False
    seen = []

    async def forbidden(*_args, **_kwargs):
        seen.append(True)
        return [quote()]

    await service.refresh_references(
        object(), CTX, ["024194"], NOW, loader=forbidden, now_provider=lambda: NOW
    )
    assert not seen
    assert storage.completed == [(("SZSE", "159206"), "BUDGET_EXHAUSTED")]
    assert not storage.slot_releases


@pytest.mark.asyncio
async def test_missing_mapping_can_be_requested_on_weekend_with_quote_source_disabled(
    storage, monkeypatch
):
    monkeypatch.setattr(service, "_source_enabled", lambda: False)
    storage.trading_day = False
    result = await service.read_references(object(), CTX, ["123456"], NOW)
    assert result["items"][0]["mappingLookup"] == {
        "status": "NOT_REQUESTED",
        "refreshAllowed": True,
        "nextCheckAt": None,
        "reasonCode": None,
    }


@pytest.mark.asyncio
async def test_lookup_in_progress_and_negative_cache_do_not_enqueue_on_each_view(
    storage,
):
    storage.mapping_states["123456"] = {
        "status": "RUNNING",
        "nextCheckAt": NOW,
        "leaseUntil": NOW + timedelta(seconds=20),
        "reasonCode": None,
    }
    storage.mapping_states["654321"] = {
        "status": "NO_REFERENCE",
        "nextCheckAt": NOW + timedelta(days=7),
        "reasonCode": "ACTIVE_FUND",
    }
    result = await service.read_references(object(), CTX, ["123456", "654321"], NOW)
    first, second = [item["mappingLookup"] for item in result["items"]]
    assert first["status"] == "FETCHING" and first["refreshAllowed"] is False
    assert second["status"] == "NO_REFERENCE" and second["refreshAllowed"] is False
    assert second["reasonCode"] == "ACTIVE_FUND"
