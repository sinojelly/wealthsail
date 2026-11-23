"""Deterministic push contracts for tenants with active positions."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from unittest.mock import ANY, AsyncMock

import pytest

from backend.common.tenancy import TenantContext
from backend.config import Settings
from backend.integrations.model_gateway import ModelResult
from backend.reports import service as report_service
from backend.reports.holding_trends import HoldingTrend
from backend.reports.shared_market_brief import SharedBriefResult


def _context() -> dict:
    return {
        "summary": {
            "dailyPnl": "1250.00",
            "dailyPnlRate": "1.25",
            "qualityStatus": "FRESH",
        },
        "positions": [
            {
                "name": "超长名称核心资产一号",
                "symbol": "600036",
                "quantity": "100",
                "weight": "45.00",
                "quality": "FRESH",
                "valuationStatus": "READY",
            },
            {
                "name": "估值过期基金",
                "symbol": "110022",
                "quantity": "200",
                "weight": "20.00",
                "quality": "STALE",
                "valuationStatus": "READY",
            },
        ],
        "policy": {"single_position_limit": "30.00"},
        "marketSentiment": {
            "totalUp": 3200,
            "totalDown": 1800,
            "sentimentScore": "63.50",
            "qualityStatus": "FRESH",
            "tradeDate": "2026-08-31",
        },
    }


def test_personalized_push_has_four_grounded_sections_and_stays_under_300_chars() -> (
    None
):
    formatter = getattr(report_service, "_format_personalized_push_content", None)
    assert formatter is not None, "personalized push formatter is not implemented"

    content = formatter(_context(), session="INTRADAY")

    assert content.count("一句话总结：") == 1
    assert content.count("持仓健康度：") == 1
    assert content.count("具体行动建议：") == 1
    assert content.count("今日市场信号：") == 1
    assert "当日 +1.25%" in content
    assert "主要贡献标的暂无法可靠归因" in content
    assert "估值过期基金" in content and "估值过期" in content
    assert "600036" in content and "45.00%" in content and "30.00%" in content
    assert "等待" in content and "暂停增加" in content
    assert "上涨 3200 家、下跌 1800 家" in content
    assert len(content) <= 300
    assert len(content.splitlines()) == 4
    action_line = content.splitlines()[2]
    assert action_line.endswith("再平衡。")
    assert "…" not in action_line


def test_personalized_push_does_not_invent_missing_daily_return_or_contributor() -> (
    None
):
    formatter = getattr(report_service, "_format_personalized_push_content", None)
    assert formatter is not None, "personalized push formatter is not implemented"
    context = _context()
    context["summary"]["dailyPnlRate"] = None
    context["summary"]["dailyPnl"] = None

    content = formatter(context, session="PRE_MARKET")

    assert "当日涨跌幅暂不可用" in content
    assert "主要贡献标的暂无法可靠归因" in content
    assert "None" not in content


def test_personalized_push_ignores_closed_positions_in_health_and_actions() -> None:
    formatter = getattr(report_service, "_format_personalized_push_content", None)
    assert formatter is not None, "personalized push formatter is not implemented"
    context = _context()
    context["positions"].append(
        {
            "name": "已清仓旧标的",
            "symbol": "000001",
            "quantity": "0",
            "weight": "99.00",
            "quality": "STALE",
            "valuationStatus": "READY",
        }
    )

    content = formatter(context, session="INTRADAY")

    assert "000001" not in content
    assert "已清仓旧标的" not in content


def test_personalized_push_keeps_overweight_threshold_after_multiple_stale_positions() -> (
    None
):
    formatter = getattr(report_service, "_format_personalized_push_content", None)
    assert formatter is not None, "personalized push formatter is not implemented"
    context = _context()
    context["positions"].append(
        {
            "name": "另一只估值过期的超长基金名称",
            "symbol": "161725",
            "quantity": "10",
            "weight": "5.00",
            "quality": "STALE",
            "valuationStatus": "READY",
        }
    )

    content = formatter(context, session="FUND_1430")
    health_line = content.splitlines()[1]

    assert "110022" in health_line and "161725" in health_line
    assert "600036" in health_line
    assert "45.00%" in health_line and "30.00%" in health_line
    assert "…" not in health_line


def test_personalized_push_compacts_long_symbols_without_hiding_actions_or_limits() -> (
    None
):
    formatter = getattr(report_service, "_format_personalized_push_content", None)
    assert formatter is not None, "personalized push formatter is not implemented"
    context = _context()
    context["positions"] = [
        {
            "name": "长期估值标的一",
            "symbol": "US0378331005",
            "quantity": "10",
            "weight": "35.00",
            "quality": "STALE",
        },
        {
            "name": "长期估值标的二",
            "symbol": "US5949181045",
            "quantity": "10",
            "weight": "10.00",
            "quality": "STALE",
        },
        {
            "name": "长期估值标的三",
            "symbol": "US02079K3059",
            "quantity": "10",
            "weight": "5.00",
            "quality": "STALE",
        },
    ]

    content = formatter(context, session="INTRADAY")
    health_line, action_line = content.splitlines()[1:3]

    assert "35.00%" in health_line and "30.00%" in health_line
    assert "暂停增加暴露" in action_line and action_line.endswith("再平衡。")
    assert not health_line.endswith("…")
    assert not action_line.endswith("…")


@pytest.mark.asyncio
@pytest.mark.parametrize("actor_type,resolver_name", [
    ("USER", "resolve_personal_route"),
    ("SYSTEM_WORKER", "resolve_tenant_route"),
])
async def test_model_report_checks_its_route_before_reusing_recent_other_provider(
    monkeypatch, actor_type, resolver_name,
) -> None:
    from backend.inference.configuration import ResolvedRoute

    @asynccontextmanager
    async def transaction(*_args, **_kwargs):
        yield object()

    context = _context()
    route = ResolvedRoute(
        "API_KEY", "openai", "fixture-model", {}, "current-route",
        credential="fixture", private_report_context_allowed=True,
    )
    resolver = AsyncMock(return_value=route)
    monkeypatch.setattr(report_service, resolver_name, resolver, raising=False)
    monkeypatch.setattr(report_service, "private_context_allowed", AsyncMock(return_value=True), raising=False)
    monkeypatch.setattr(report_service, "tenant_transaction", transaction)
    monkeypatch.setattr(report_service.repository, "latest_report", AsyncMock(return_value={
        "id": "old-cli-report", "created_at": report_service.now_shanghai(), "route_version": "old-route",
    }))
    replay = AsyncMock(return_value={"id": "old-cli-report"})
    monkeypatch.setattr(report_service, "get_report_detail", replay)
    complete = AsyncMock(return_value=ModelResult(
        content='{"summary":"摘要","items":[]}', model="fixture-model", usage={}, cost_cny=None,
        provider="openai", route_version="current-route",
    ))
    monkeypatch.setattr(report_service, "chat_completion", complete)
    monkeypatch.setattr(report_service, "_persist_generation", AsyncMock(return_value={"id": "new-report"}))

    result = await report_service.generate_report(
        object(), TenantContext("user-1", "tenant-1", tenant_role="OWNER"),
        Settings(_env_file=None), "INTRADAY", context=context, actor_type=actor_type,
    )

    assert result["id"] == "new-report"
    assert complete.await_args.kwargs["route"] == route
    resolver.assert_awaited_once()
    replay.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("saved_permission,active_permission", [(False, True), (True, False)])
async def test_api_report_requires_egress_permission_both_at_acceptance_and_dispatch(
    monkeypatch, saved_permission, active_permission,
) -> None:
    from backend.inference.configuration import ResolvedRoute

    @asynccontextmanager
    async def transaction(*_args, **_kwargs):
        yield object()

    route = ResolvedRoute(
        "API_KEY", "openai", "fixture-model", {}, "accepted-route",
        credential="fixture", private_report_context_allowed=saved_permission,
    )
    monkeypatch.setattr(report_service, "resolve_personal_route", AsyncMock(return_value=route))
    monkeypatch.setattr(report_service, "private_context_allowed", AsyncMock(return_value=active_permission))
    monkeypatch.setattr(report_service, "tenant_transaction", transaction)
    monkeypatch.setattr(report_service.repository, "latest_report", AsyncMock(return_value=None))
    complete = AsyncMock(return_value=ModelResult(content="{}", model="fixture-model", usage={}, cost_cny=None))
    persist = AsyncMock(return_value={"id": "local-report"})
    monkeypatch.setattr(report_service, "chat_completion", complete)
    monkeypatch.setattr(report_service, "_persist_generation", persist)

    await report_service.generate_report(
        object(), TenantContext("user-1", "tenant-1", tenant_role="OWNER"),
        Settings(_env_file=None), "INTRADAY", context=_context(),
    )

    complete.assert_not_called()
    assert persist.await_args.kwargs["error_class"] == "AI_EGRESS_RESTRICTED"


@pytest.mark.asyncio
async def test_post_market_holdings_generation_is_fully_deterministic(
    monkeypatch,
) -> None:
    context = _context()
    captured: dict = {}

    @asynccontextmanager
    async def transaction(*_args, **_kwargs):
        yield object()

    async def persist(_conn, **kwargs):
        captured.update(kwargs)
        return {"id": "report-1"}

    model = AsyncMock(
        return_value=ModelResult(
            content=(
                '{"summary":"报告摘要","items":[{"item_type":"FACT",'
                '"severity":"INFO","title":"事实","body":"正文"}]}'
            ),
            model="test-model",
            usage={},
            cost_cny=Decimal("0"),
        )
    )
    monkeypatch.setattr(report_service, "tenant_transaction", transaction)
    monkeypatch.setattr(
        report_service, "build_report_context", AsyncMock(return_value=context)
    )
    monkeypatch.setattr(
        report_service.repository, "latest_report", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(report_service, "chat_completion", model)
    monkeypatch.setattr(report_service, "_persist_generation", persist)

    result = await report_service.generate_report(
        object(),
        TenantContext("user-1", "tenant-1", tenant_role="OWNER"),
        Settings(_env_file=None),
        "POST_MARKET",
    )

    assert result == {"id": "report-1"}
    assert model.await_count == 0
    assert captured["generation_mode"] == "POST_MARKET_DETERMINISTIC"
    assert captured["push_content"].startswith("1. 今日结果：")
    assert len(captured["push_content"]) <= 300


@pytest.mark.asyncio
async def test_forced_generation_bypasses_recent_replay_and_targets_delivery_user(
    monkeypatch,
) -> None:
    context = _context()
    captured: dict = {}

    @asynccontextmanager
    async def transaction(*_args, **_kwargs):
        yield object()

    async def persist(_conn, **kwargs):
        captured.update(kwargs)
        return {"id": "report-forced"}

    recent = {
        "id": "report-recent",
        "version": 1,
        "created_at": report_service.now_shanghai(),
    }
    monkeypatch.setattr(report_service, "tenant_transaction", transaction)
    monkeypatch.setattr(
        report_service, "build_report_context", AsyncMock(return_value=context)
    )
    monkeypatch.setattr(
        report_service.repository, "latest_report", AsyncMock(return_value=recent)
    )
    monkeypatch.setattr(
        report_service,
        "chat_completion",
        AsyncMock(
            return_value=ModelResult(
                content='{"summary":"摘要","items":[]}',
                model="test-model",
                usage={},
                cost_cny=Decimal("0"),
            )
        ),
    )
    monkeypatch.setattr(report_service, "_persist_generation", persist)

    result = await report_service.generate_report(
        object(),
        TenantContext("user-1", "tenant-1", tenant_role="OWNER"),
        Settings(_env_file=None),
        "POST_MARKET",
        force=True,
        delivery_user_id="user-2",
    )

    assert result == {"id": "report-forced"}
    assert captured["delivery_user_id"] == "user-2"


@pytest.mark.asyncio
@pytest.mark.parametrize("positions", [[], _context()["positions"]])
async def test_pre_market_generation_is_deterministic_for_every_holdings_mode(
    monkeypatch,
    positions,
) -> None:
    context = {
        **_context(),
        "positions": positions,
        "preMarket": {
            "usIndices": [],
            "a50Future": None,
            "economicEvents": [],
            "subscriptionRedemptionChanges": [],
            "corporateActions": [],
            "fundCutoffRules": [],
        },
    }
    captured: dict = {}

    @asynccontextmanager
    async def transaction(*_args, **_kwargs):
        yield object()

    async def persist(_conn, **kwargs):
        captured.update(kwargs)
        return {"id": "pre-market-report"}

    model = AsyncMock()
    shared_generate = AsyncMock()
    monkeypatch.setattr(report_service, "tenant_transaction", transaction)
    monkeypatch.setattr(
        report_service, "build_report_context", AsyncMock(return_value=context)
    )
    monkeypatch.setattr(
        report_service.repository, "latest_report", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        report_service.shared_market_brief, "get_or_generate", shared_generate
    )
    monkeypatch.setattr(report_service, "chat_completion", model)
    monkeypatch.setattr(report_service, "_persist_generation", persist)

    result = await report_service.generate_report(
        object(),
        TenantContext("user-1", "tenant-1", tenant_role="OWNER"),
        Settings(_env_file=None),
        "PRE_MARKET",
    )

    assert result == {"id": "pre-market-report"}
    model.assert_not_awaited()
    shared_generate.assert_not_awaited()
    assert captured["generation_mode"] == "PRE_MARKET_DETERMINISTIC"
    assert captured["model_result"] is None
    assert len(captured["push_content"]) <= 200
    assert captured["draft"]["summary"].startswith("## 持仓概览\n\n")
    assert "1. 隔夜市场速览：" in captured["draft"]["summary"]


@pytest.mark.asyncio
@pytest.mark.parametrize("positions", [[], _context()["positions"]])
async def test_fund_1430_generation_is_deterministic_for_every_holdings_mode(
    monkeypatch,
    positions,
) -> None:
    context = {
        **_context(),
        "positions": positions,
        "fundEstimates": [],
        "fund1430": {"fundCutoffRules": []},
    }
    captured: dict = {}

    @asynccontextmanager
    async def transaction(*_args, **_kwargs):
        yield object()

    async def persist(_conn, **kwargs):
        captured.update(kwargs)
        return {"id": "fund-report"}

    model = AsyncMock()
    shared_generate = AsyncMock()
    monkeypatch.setattr(report_service, "tenant_transaction", transaction)
    monkeypatch.setattr(
        report_service, "build_report_context", AsyncMock(return_value=context)
    )
    monkeypatch.setattr(
        report_service.repository, "latest_report", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        report_service.shared_market_brief, "get_or_generate", shared_generate
    )
    monkeypatch.setattr(report_service, "chat_completion", model)
    monkeypatch.setattr(report_service, "_persist_generation", persist)

    result = await report_service.generate_report(
        object(),
        TenantContext("user-1", "tenant-1", tenant_role="OWNER"),
        Settings(_env_file=None),
        "FUND_1430",
    )

    assert result == {"id": "fund-report"}
    model.assert_not_awaited()
    shared_generate.assert_not_awaited()
    assert captured["generation_mode"] == "FUND_1430_DETERMINISTIC"
    assert captured["model_result"] is None
    assert len(captured["push_content"]) <= 200
    assert captured["draft"]["summary"].startswith(
        "📊 今日基金估值（盘中估算，非最终净值；数据截至 "
    )


def test_pre_market_audit_names_the_deterministic_generator_without_a_model_run() -> (
    None
):
    details = report_service._delivery_audit_details(
        session="PRE_MARKET",
        version=1,
        degraded=False,
        delivery_count=1,
        generation_mode="PRE_MARKET_DETERMINISTIC",
    )

    assert details["generationMode"] == "PRE_MARKET_DETERMINISTIC"
    assert details["generatorVersion"] == "pre-market-deterministic-v1"


def test_fund_1430_audit_names_deterministic_generator_without_model_run() -> None:
    details = report_service._delivery_audit_details(
        session="FUND_1430",
        version=1,
        degraded=False,
        delivery_count=1,
        generation_mode="FUND_1430_DETERMINISTIC",
    )

    assert details["generationMode"] == "FUND_1430_DETERMINISTIC"
    assert details["generatorVersion"] == "fund-1430-deterministic-v1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("session", "generation_mode"),
    [
        ("PRE_MARKET", "PRE_MARKET_DETERMINISTIC"),
        ("FUND_1430", "FUND_1430_DETERMINISTIC"),
        ("POST_MARKET", "POST_MARKET_DETERMINISTIC"),
    ],
)
async def test_deterministic_report_persistence_does_not_create_a_model_run(
    monkeypatch, session, generation_mode
) -> None:
    insert_model_run = AsyncMock()
    insert_report = AsyncMock(return_value="report-1")
    monkeypatch.setattr(
        report_service.repository, "latest_report", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(report_service.repository, "insert_model_run", insert_model_run)
    monkeypatch.setattr(report_service.repository, "insert_report", insert_report)
    monkeypatch.setattr(report_service.repository, "insert_report_items", AsyncMock())
    monkeypatch.setattr(
        report_service.repository,
        "insert_report_outbox_deliveries",
        AsyncMock(return_value=0),
    )
    monkeypatch.setattr(report_service, "write_audit", AsyncMock())
    monkeypatch.setattr(
        report_service,
        "get_report_detail",
        AsyncMock(return_value={"id": "report-1"}),
    )

    await report_service._persist_generation(
        object(),
        ctx=TenantContext("user-1", "tenant-1", tenant_role="OWNER"),
        session=session,
        trade_date=date(2026, 9, 1),
        started_at=report_service.now_shanghai(),
        context={"positions": [], "preMarket": {}},
        draft={
            "summary": "盘前摘要",
            "items": [],
            "quality": "UNAVAILABLE",
            "status": "PARTIAL",
            "policy_check_status": "WARNING",
        },
        model_result=None,
        error_class=None,
        job_run_id=None,
        actor_type="USER",
        generation_mode=generation_mode,
        shared_brief_id=None,
        shared_cache_hit=False,
        shared_context_hash=None,
        push_content="摘要",
    )

    insert_model_run.assert_not_awaited()
    assert insert_report.await_args.kwargs["model_run_id"] is None


@pytest.mark.asyncio
async def test_debug_delivery_receipt_and_audit_share_report_transaction(
    monkeypatch,
) -> None:
    """A successful debug response must describe the atomically persisted delivery."""
    audit = AsyncMock()
    outbox_lookup = AsyncMock(return_value="outbox-1")
    monkeypatch.setattr(
        report_service.repository, "latest_report", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        report_service.repository,
        "insert_report",
        AsyncMock(return_value="report-1"),
    )
    monkeypatch.setattr(report_service.repository, "insert_report_items", AsyncMock())
    monkeypatch.setattr(
        report_service.repository,
        "insert_report_outbox_deliveries",
        AsyncMock(return_value=1),
    )
    monkeypatch.setattr(
        report_service.repository, "get_report_outbox_id", outbox_lookup
    )
    monkeypatch.setattr(report_service, "write_audit", audit)
    monkeypatch.setattr(
        report_service,
        "get_report_detail",
        AsyncMock(return_value={"id": "report-1"}),
    )

    result = await report_service._persist_generation(
        object(),
        ctx=TenantContext("user-1", "tenant-1", tenant_role="OWNER"),
        session="PRE_MARKET",
        trade_date=date(2026, 9, 1),
        started_at=report_service.now_shanghai(),
        context={"positions": [], "preMarket": {}},
        draft={
            "summary": "盘前摘要",
            "items": [],
            "quality": "UNAVAILABLE",
            "status": "PARTIAL",
            "policy_check_status": "WARNING",
        },
        model_result=None,
        error_class=None,
        job_run_id=None,
        actor_type="USER",
        generation_mode="PRE_MARKET_DETERMINISTIC",
        shared_brief_id=None,
        shared_cache_hit=False,
        shared_context_hash=None,
        push_content="摘要",
        delivery_user_id="user-2",
        trigger_audit_action="DEBUG_REPORT_TRIGGERED",
        trigger_audit_details={"targetUserId": "user-2"},
    )

    assert result == {"id": "report-1", "_deliveryOutboxId": "outbox-1"}
    outbox_lookup.assert_awaited_once_with(ANY, "tenant-1", "report-1", "user-2")
    assert audit.await_count == 2
    assert audit.await_args_list[1].kwargs["action"] == "DEBUG_REPORT_TRIGGERED"
    assert audit.await_args_list[1].kwargs["details"] == {
        "targetUserId": "user-2",
        "session": "PRE_MARKET",
        "variant": "STANDARD",
        "audienceUserId": None,
        "outboxId": "outbox-1",
    }


@pytest.mark.asyncio
async def test_no_holdings_generation_keeps_shared_brief_path(monkeypatch) -> None:
    context = {**_context(), "positions": []}
    captured: dict = {}

    @asynccontextmanager
    async def transaction(*_args, **_kwargs):
        yield object()

    async def persist(_conn, **kwargs):
        captured.update(kwargs)
        return {"id": "report-shared"}

    shared_result = SharedBriefResult(
        id="brief-1",
        draft={
            "summary": "共享市场简报",
            "items": [
                {
                    "item_type": "FACT",
                    "severity": "INFO",
                    "title": "今日大盘风向",
                    "body": "市场广度保持均衡。",
                }
            ],
        },
        source_context={},
        context_hash="hash-1",
        model_result=None,
        error_class=None,
        cache_hit=True,
    )
    model = AsyncMock()
    shared_generate = AsyncMock(return_value=shared_result)
    monkeypatch.setattr(report_service, "tenant_transaction", transaction)
    monkeypatch.setattr(
        report_service, "build_report_context", AsyncMock(return_value=context)
    )
    monkeypatch.setattr(
        report_service.repository, "latest_report", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        report_service.shared_market_brief, "get_or_generate", shared_generate
    )
    monkeypatch.setattr(report_service, "chat_completion", model)
    monkeypatch.setattr(report_service, "_persist_generation", persist)

    result = await report_service.generate_report(
        object(),
        TenantContext("user-1", "tenant-1", tenant_role="OWNER"),
        Settings(_env_file=None),
        "POST_MARKET",
    )

    assert result == {"id": "report-shared"}
    shared_generate.assert_awaited_once()
    model.assert_not_awaited()
    assert captured["generation_mode"] == "NO_HOLDINGS_SHARED"
    assert captured["shared_brief_id"] == "brief-1"
    assert "添加自选" in captured["push_content"]


class _ContextConnection:
    async def fetchrow(self, _sql: str, _tenant_id: str):
        return None

    async def fetch(self, _sql: str, _tenant_id: str):
        return []


@pytest.mark.asyncio
async def test_holdings_context_reads_persisted_market_signal_without_provider_call(
    monkeypatch,
) -> None:
    async def summary(*_args, **_kwargs):
        return {"dailyPnl": "10.00", "dailyPnlRate": None}

    async def positions(*_args, **_kwargs):
        return [{"symbol": "600036", "quantity": "1"}]

    async def sentiment(_conn):
        return {
            "totalUp": 2000,
            "totalDown": 3000,
            "qualityStatus": "FRESH",
        }

    monkeypatch.setattr(report_service, "get_summary", summary)
    monkeypatch.setattr(report_service, "get_positions", positions)
    monkeypatch.setattr(
        report_service.market_service,
        "get_market_sentiment",
        sentiment,
    )
    monkeypatch.setattr(
        report_service.market_data,
        "get_pre_market_global_snapshot",
        AsyncMock(
            return_value={"usIndices": [], "a50Future": None, "economicEvents": []}
        ),
    )
    corporate_actions = AsyncMock(return_value=[])
    cutoff_rules = AsyncMock(return_value=[])
    monkeypatch.setattr(
        report_service.repository,
        "get_pre_market_corporate_actions",
        corporate_actions,
    )
    monkeypatch.setattr(
        report_service.repository,
        "get_pre_market_cutoff_rules",
        cutoff_rules,
    )

    context = await report_service.build_report_context(
        _ContextConnection(),
        "tenant-1",
        "PRE_MARKET",
    )

    assert context["positions"] == [
        {
            "symbol": "600036",
            "quantity": "1",
            "changePct": None,
            "changeQuality": "UNAVAILABLE",
            "changeSourceAsOf": None,
        }
    ]
    assert context["marketSentiment"]["totalDown"] == 3000
    assert context["preMarket"]["corporateActions"] == []
    assert context["preMarket"]["fundCutoffRules"] == []
    corporate_actions.assert_awaited_once()
    cutoff_rules.assert_awaited_once()


@pytest.mark.asyncio
async def test_fund_1430_context_reads_effective_cutoffs_for_held_funds(
    monkeypatch,
) -> None:
    async def summary(*_args, **_kwargs):
        return {"qualityStatus": "UNAVAILABLE"}

    async def positions(*_args, **_kwargs):
        return [
            {
                "instrumentId": "11111111-1111-1111-1111-111111111111",
                "symbol": "110011",
                "type": "场外基金",
                "quantity": "1",
            },
            {
                "instrumentId": "22222222-2222-2222-2222-222222222222",
                "symbol": "600036",
                "type": "A股",
                "quantity": "1",
            },
        ]

    monkeypatch.setattr(report_service, "get_summary", summary)
    monkeypatch.setattr(report_service, "get_positions", positions)
    monkeypatch.setattr(
        report_service.market_service,
        "get_market_sentiment",
        AsyncMock(return_value={"qualityStatus": "UNAVAILABLE"}),
    )
    cutoff_rules = AsyncMock(return_value=[{"symbol": "110011"}])
    fund_profiles = AsyncMock(
        return_value=[
            {
                "instrumentId": "11111111-1111-1111-1111-111111111111",
                "purchaseStatus": "OPEN",
                "redemptionStatus": "OPEN",
            }
        ]
    )
    monkeypatch.setattr(
        report_service.repository,
        "get_pre_market_cutoff_rules",
        cutoff_rules,
    )
    monkeypatch.setattr(
        report_service.repository,
        "get_pre_market_fund_profiles",
        fund_profiles,
    )
    fetch_equity_quotes = AsyncMock(
        side_effect=AssertionError("report request performed provider I/O")
    )
    monkeypatch.setattr(
        report_service.market_data, "fetch_equity_quotes", fetch_equity_quotes
    )

    context = await report_service.build_report_context(
        _ContextConnection(),
        "tenant-1",
        "FUND_1430",
    )

    assert context["fund1430"]["fundCutoffRules"] == [{"symbol": "110011"}]
    assert cutoff_rules.await_args.args[1] == ["11111111-1111-1111-1111-111111111111"]
    assert context["fund1430"] == {
        "fundCutoffRules": [{"symbol": "110011"}],
        "fundProfiles": [
            {
                "instrumentId": "11111111-1111-1111-1111-111111111111",
                "purchaseStatus": "OPEN",
                "redemptionStatus": "OPEN",
            }
        ],
    }
    fund_profiles.assert_awaited_once()
    fetch_equity_quotes.assert_not_awaited()


@pytest.mark.asyncio
async def test_fund_1430_context_adds_cached_fund_trend_for_current_estimate(
    monkeypatch,
) -> None:
    fund_id = "11111111-1111-1111-1111-111111111111"

    class FundContextConnection(_ContextConnection):
        async def fetch(self, _sql: str, _tenant_id: str):
            return [
                {
                    "instrument_id": fund_id,
                    "symbol": "110011",
                    "name": "易方达消费中",
                    "value": Decimal("1.0410"),
                    "lower_value": None,
                    "upper_value": None,
                    "quality_status": "ESTIMATED",
                    "as_of": date(2026, 9, 9),
                    "snapshot_id": None,
                    "method_version": "sina/fund-estimate/v1",
                    "metadata": {"confirmedNav": "1.0000"},
                }
            ]

    monkeypatch.setattr(
        report_service, "get_summary", AsyncMock(return_value={"qualityStatus": "FRESH"})
    )
    monkeypatch.setattr(
        report_service,
        "get_positions",
        AsyncMock(
            return_value=[
                {
                    "instrumentId": fund_id,
                    "symbol": "110011",
                    "type": "场外基金",
                    "quantity": "100",
                    "avgCost": "1.00",
                }
            ]
        ),
    )
    monkeypatch.setattr(
        report_service.market_service,
        "get_market_sentiment",
        AsyncMock(return_value={"qualityStatus": "FRESH"}),
    )
    resolve_trends = AsyncMock(
        return_value={
            fund_id: HoldingTrend(
                display="📈 连涨2天 (+3.00%)",
                previous_direction="UP",
                streak_direction="UP",
                streak_days=2,
                streak_change_pct=Decimal("3"),
                history_start_date=None,
                history_end_date=None,
                history_field_code="NAV",
                quality="FRESH",
            )
        }
    )
    monkeypatch.setattr(report_service.repository, "resolve_instrument_trends", resolve_trends)
    monkeypatch.setattr(
        report_service.repository,
        "get_pre_market_cutoff_rules",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        report_service.repository,
        "get_pre_market_fund_profiles",
        AsyncMock(return_value=[]),
    )

    context = await report_service.build_report_context(
        FundContextConnection(), "tenant-1", "FUND_1430"
    )

    assert context["fundEstimates"][0]["trendDisplay"] == "📈 连涨2天 (+3.00%)"
    assert resolve_trends.await_args.args[1] == [fund_id]
    assert resolve_trends.await_args.args[3] == {fund_id: Decimal("4.100")}
