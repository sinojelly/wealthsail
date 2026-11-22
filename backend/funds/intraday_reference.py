"""Public display references, separate from confirmed NAV and research triggers."""

import asyncio
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
import logging
import re
from weakref import WeakKeyDictionary
from zoneinfo import ZoneInfo

from backend.common.database import tenant_transaction
from backend.config import get_settings
from backend.dependencies import now_shanghai
from backend.errors import RateLimitedError, ValidationError_
from backend.funds import intraday_reference_repository as repository
from backend.funds.intraday_reference_policy import quote_quality, session_state

logger = logging.getLogger("wealthsail.intraday_reference")
SHANGHAI = ZoneInfo("Asia/Shanghai")
_slots = WeakKeyDictionary()
_priority = {"SELF_LISTED_PRICE": 0, "TARGET_ETF": 1, "TRACKED_INDEX": 2}


def _source_enabled():
    return get_settings().fund_intraday_reference_source == "sina_pilot"


def _source_gate(batch):
    if not _source_enabled():
        for item in batch["items"]:
            if item["mapping"] is not None:
                item.update(
                    refreshAllowed=False,
                    refreshStatus="UNAVAILABLE",
                    nextRefreshAt=None,
                )
                item["reasonCodes"].append("SOURCE_NOT_ACCEPTED")
    return batch


def _key(target):
    return target["market"], target["symbol"]


def _stamp(value):
    if value is None:
        return None
    try:
        parsed = (
            value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
        )
        return (
            parsed.replace(tzinfo=SHANGHAI)
            if parsed.tzinfo is None
            else parsed.astimezone(SHANGHAI)
        )
    except (TypeError, ValueError):
        return None


def _codes(values):
    if not 1 <= len(values) <= 32 or any(
        not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code)
        for code in values
    ):
        raise ValidationError_("每次请提交 1–32 个六位基金代码。")
    return list(dict.fromkeys(values))


def _targets(by_code):
    unique = {}
    for targets in by_code.values():
        for target in targets:
            unique.setdefault(_key(target), target)
    return list(unique.values())


def _valid_quote(value, target):
    if not isinstance(value, dict) or (
        value.get("market"),
        value.get("symbol"),
    ) != _key(target):
        return False
    try:
        return all(
            Decimal(str(value[field])).is_finite() and Decimal(str(value[field])) > 0
            for field in ("price", "previousReferencePrice")
        )
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return False


async def _read(pool, ctx, codes, now):
    async with tenant_transaction(pool, ctx.user_id, ctx.tenant_id) as conn:
        by_code = await repository.read_targets(conn, codes, now)
        trading_day, next_day = await repository.read_calendar(conn, now)
        targets = _targets(by_code)
        quotes = await repository.read_quotes(conn, targets)
        states = await repository.read_states(conn, targets)
        mapping_states = await repository.read_mapping_states(conn, codes)
    return (
        by_code,
        quotes,
        states,
        session_state(now, trading_day, next_trading_date=next_day),
        mapping_states,
    )


def _present(codes, by_code, quotes, states, session, mapping_states, now):
    items = []
    for code in codes:
        targets = sorted(
            by_code.get(code, []),
            key=lambda target: _priority.get(target.get("relationKind"), 99),
        )
        reasons = []
        lookup = mapping_states.get(code)
        if lookup is None:
            mapping_lookup = {
                "status": "READY" if targets else "NOT_REQUESTED",
                "refreshAllowed": not bool(targets),
                "nextCheckAt": None,
                "reasonCode": None,
            }
        else:
            pending = lookup["status"] == "PENDING"
            lease_until = _stamp(lookup.get("leaseUntil"))
            running = (
                lookup["status"] == "RUNNING"
                and lease_until is not None
                and lease_until > now
            )
            next_check = _stamp(lookup.get("nextCheckAt"))
            mapping_lookup = {
                "status": "FETCHING"
                if running
                else "RETRY"
                if lookup["status"] == "RUNNING"
                else lookup["status"],
                "refreshAllowed": not pending
                and not running
                and (next_check is None or next_check <= now),
                "nextCheckAt": (lease_until if running else next_check).isoformat()
                if (lease_until if running else next_check)
                else None,
                "reasonCode": lookup.get("reasonCode"),
            }
        if not targets:
            items.append(
                {
                    "fundCode": code,
                    "fundMarket": "FUND_CN",
                    "mapping": None,
                    "reference": None,
                    "refreshAllowed": False,
                    "refreshStatus": "UNAVAILABLE",
                    "nextRefreshAt": None,
                    "reasonCodes": ["NO_MAPPING"],
                    "mappingLookup": mapping_lookup,
                }
            )
            continue
        candidates = []
        for target in targets:
            value = quotes.get(_key(target))
            if _valid_quote(value, target):
                quality = quote_quality(value, now, session)
                if quality != "UNAVAILABLE":
                    candidates.append((target, value, quality))
        preferred = next(
            (
                candidate
                for candidate in candidates
                if candidate[2]
                in {
                    "FRESH",
                    "DELAYED",
                    "LAST_TRADE",
                    "UNKNOWN_TIME",
                    "BREAK",
                    "CLOSED_REFERENCE",
                    "CLOSE_CONFIRMED",
                }
            ),
            candidates[0] if candidates else None,
        )
        target = preferred[0] if preferred else targets[0]
        reference = None
        if preferred:
            _, value, quality = preferred
            reference = {
                **value,
                "relationKind": target["relationKind"],
                "market": target["market"],
                "symbol": target["symbol"],
                "name": target["name"],
                "metricKind": "INDEX_PRICE_RETURN"
                if target["relationKind"] == "TRACKED_INDEX"
                else "ETF_MARKET_PRICE_RETURN",
                "quality": quality,
                "closeConfirmed": bool(value.get("closeConfirmed")),
                "usableForTrading": False,
            }
            if quality != "FRESH":
                reasons.append(quality)
            if target["relationKind"] == "TRACKED_INDEX" and any(
                t["relationKind"] == "TARGET_ETF" for t in targets
            ):
                reasons.append("ETF_UNAVAILABLE_INDEX_REFERENCE")
        else:
            reasons.append("NO_QUOTE")

        target_states = [states.get(_key(t), {}) for t in targets]
        inflight = any(
            (_stamp(s.get("leaseUntil")) or now) > now for s in target_states
        )
        cooldown = any(
            int(s.get("failures") or 0) >= 3
            and (_stamp(s.get("nextRefreshAt")) or now) > now
            for s in target_states
        )
        next_times = []
        refresh_seconds = 60 if session["marketSession"] == "CLOSE_CONFIRMATION" else 30
        for t, state in zip(targets, target_states):
            next_time = _stamp(state.get("nextRefreshAt"))
            attempted = _stamp(state.get("lastAttemptAt"))
            if refresh_seconds == 60 and attempted:
                next_time = max(
                    next_time or attempted, attempted + timedelta(seconds=60)
                )
            cached = quotes.get(_key(t))
            if cached:
                fetched = _stamp(cached.get("fetchedAt"))
                if fetched:
                    next_time = max(
                        next_time or fetched,
                        fetched + timedelta(seconds=refresh_seconds),
                    )
            next_times.append(next_time or now)
            if state.get("errorCode"):
                reasons.append(state["errorCode"])
        next_time = min(next_times)
        allowed = bool(session["refreshAllowed"]) and not inflight and next_time <= now
        if not session["refreshAllowed"]:
            reasons.append(session["marketSession"])
        status = "IN_PROGRESS" if inflight else "COOLDOWN" if cooldown else "IDLE"
        items.append(
            {
                "fundCode": code,
                "fundMarket": "FUND_CN",
                "mapping": {
                    field: target.get(field)
                    for field in (
                        "relationKind",
                        "market",
                        "symbol",
                        "name",
                        "sourceUri",
                        "mappingVersion",
                    )
                },
                "reference": reference,
                "refreshAllowed": allowed,
                "refreshStatus": status,
                "nextRefreshAt": next_time.isoformat()
                if session["refreshAllowed"]
                else None,
                "reasonCodes": list(dict.fromkeys(reasons)),
                "mappingLookup": mapping_lookup,
            }
        )
    return {
        "serverNow": now.isoformat(),
        "marketSession": session["marketSession"],
        "marketTradeDate": session.get("marketTradeDate"),
        "nextSessionAt": session.get("nextSessionAt"),
        "items": items,
    }


async def read_references(pool, ctx, codes, now):
    codes = _codes(codes)
    return _source_gate(_present(codes, *(await _read(pool, ctx, codes, now)), now))


async def request_reference_mappings(pool, ctx, codes, now):
    """Queue public product metadata; source collection stays Worker-only."""
    from backend.funds.reference_mapping_repository import enqueue

    codes = _codes(codes)
    async with tenant_transaction(pool, ctx.user_id, ctx.tenant_id) as conn:
        if not await repository.consume_refresh_budget(conn, ctx.user_id, now):
            raise RateLimitedError("参考对象检查较频繁，请稍后再试。")
        await enqueue(conn, codes, now)
    return await read_references(pool, ctx, codes, now)


async def refresh_references(pool, ctx, codes, now, *, loader=None, now_provider=None):
    codes = _codes(codes)
    async with tenant_transaction(pool, ctx.user_id, ctx.tenant_id) as conn:
        if not await repository.consume_refresh_budget(conn, ctx.user_id, now):
            raise RateLimitedError("盘中参考刷新较频繁，请稍后再试。")
    by_code, quotes, states, session, mapping_states = await _read(
        pool, ctx, codes, now
    )
    targets = _targets(by_code)
    if not session["refreshAllowed"] or not targets or not _source_enabled():
        return _source_gate(
            _present(codes, by_code, quotes, states, session, mapping_states, now)
        )
    async with tenant_transaction(pool, ctx.user_id, ctx.tenant_id) as conn:
        claimed = await repository.claim_refresh(conn, targets, now)
    if not claimed:
        return await read_references(pool, ctx, codes, now)
    if loader is None:
        from backend.integrations.intraday_reference_quotes import (
            fetch_reference_quotes,
        )

        loader = fetch_reference_quotes
    current_time = now_provider or now_shanghai
    loop = asyncio.get_running_loop()
    semaphore = _slots.setdefault(loop, asyncio.Semaphore(2))
    error = None
    values = []
    provider_slot = None
    try:
        async with asyncio.timeout(4):
            async with semaphore:
                while provider_slot is None:
                    async with tenant_transaction(
                        pool, ctx.user_id, ctx.tenant_id
                    ) as conn:
                        provider_slot = await repository.claim_provider_slot(
                            conn, current_time()
                        )
                    if provider_slot is None:
                        await asyncio.sleep(0.1)
                values = await loader(claimed, timeout=3.5)
    except (
        Exception
    ) as exc:  # Provider failure cannot replace the last successful fact.
        error = (
            ("BUDGET_EXHAUSTED" if provider_slot is None else "PROVIDER_TIMEOUT")
            if isinstance(exc, TimeoutError)
            else "PROVIDER_UNAVAILABLE"
        )
        logger.warning(
            "reference provider failed error_class=%s count=%s",
            type(exc).__name__,
            len(claimed),
        )
    finally:
        if provider_slot is not None:
            async with tenant_transaction(pool, ctx.user_id, ctx.tenant_id) as conn:
                await repository.release_provider_slot(conn, provider_slot)
    completed_at = current_time()
    found = {
        _key(value): value
        for value in values
        if isinstance(value, dict) and "market" in value and "symbol" in value
    }
    async with tenant_transaction(pool, ctx.user_id, ctx.tenant_id) as conn:
        for target in claimed:
            value = found.get(_key(target))
            if not _valid_quote(value, target):
                value = None
            await repository.complete_refresh(
                conn,
                target,
                value,
                completed_at,
                error_code=error or (None if value else "PROVIDER_UNAVAILABLE"),
            )
    return await read_references(pool, ctx, codes, completed_at)
