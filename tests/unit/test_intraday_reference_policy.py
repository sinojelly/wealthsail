from datetime import date, datetime, timezone

import pytest

from backend.funds.intraday_reference_policy import quote_quality, session_state

DAY = "2026-11-20"
NEXT_DAY = date(2026, 11, 23)


def _shanghai(clock, day=DAY):
    return datetime.fromisoformat(f"{day}T{clock}+08:00")


@pytest.mark.parametrize(
    ("clock", "session", "refresh", "next_open"),
    [
        ("09:20:00", "PRE_OPEN", False, "2026-11-20T09:30:00+08:00"),
        ("09:30:00", "CONTINUOUS", True, None),
        ("11:29:59", "CONTINUOUS", True, None),
        ("11:30:00", "LUNCH_BREAK", False, "2026-11-20T13:00:00+08:00"),
        ("13:00:00", "CONTINUOUS", True, None),
        ("14:56:59", "CONTINUOUS", True, None),
        ("14:57:00", "CLOSING_AUCTION", True, None),
        ("15:00:00", "CLOSE_CONFIRMATION", True, None),
        ("15:04:59", "CLOSE_CONFIRMATION", True, None),
        ("15:05:00", "CLOSED", False, "2026-11-23T09:30:00+08:00"),
    ],
)
def test_session_boundaries_use_shanghai_time(clock, session, refresh, next_open):
    now = _shanghai(clock).astimezone(timezone.utc)

    assert session_state(now, True, next_trading_date=NEXT_DAY) == {
        "marketSession": session,
        "refreshAllowed": refresh,
        "nextSessionAt": next_open,
        "marketTradeDate": DAY,
    }


@pytest.mark.parametrize(
    ("day", "confirmed", "session", "next_open"),
    [
        ("2026-11-22", False, "NON_TRADING_DAY", "2026-11-23T09:30:00+08:00"),
        ("2026-11-20", False, "NON_TRADING_DAY", "2026-11-23T09:30:00+08:00"),
        ("2026-11-20", None, "CALENDAR_UNKNOWN", "2026-11-23T09:30:00+08:00"),
    ],
)
def test_session_uses_confirmed_calendar(day, confirmed, session, next_open):
    assert session_state(
        _shanghai("10:32:16", day), confirmed, next_trading_date=NEXT_DAY
    ) == {
        "marketSession": session,
        "refreshAllowed": False,
        "nextSessionAt": next_open,
        "marketTradeDate": None,
    }


@pytest.mark.parametrize(
    ("now", "source_time", "source_kind", "expected"),
    [
        ("10:33:45", "10:32:15", "SOURCE_SNAPSHOT", "FRESH"),
        ("10:33:46", "10:32:15", "SOURCE_SNAPSHOT", "STALE"),
        ("10:32:16", "10:32:15", "UNKNOWN_TIME", "UNKNOWN_TIME"),
        ("10:32:16", "10:32:15", "LAST_TRADE", "LAST_TRADE"),
        ("14:57:05", "14:56:59", "LAST_TRADE", "LAST_TRADE"),
        ("10:33:46", "10:32:15", "LAST_TRADE", "STALE"),
        ("10:32:16", "10:32:22", "SOURCE_SNAPSHOT", "STALE"),
        ("09:30:25", "09:29:59", "SOURCE_SNAPSHOT", "STALE"),
        ("13:00:25", "12:59:59", "SOURCE_SNAPSHOT", "STALE"),
        ("11:55:00", "11:30:00", "SOURCE_SNAPSHOT", "BREAK"),
        ("11:55:00", "11:00:00", "SOURCE_SNAPSHOT", "BREAK"),
        ("15:00:30", "14:59:58", "SOURCE_SNAPSHOT", "CLOSE_UNCONFIRMED"),
        ("15:05:00", "11:00:00", "SOURCE_SNAPSHOT", "CLOSE_UNCONFIRMED"),
    ],
)
def test_quality_depends_on_source_time_and_session(
    now, source_time, source_kind, expected
):
    now = _shanghai(now)
    quote = {
        "quoteAsOf": _shanghai(source_time).isoformat(),
        "timestampKind": source_kind,
        "fetchedAt": now.isoformat(),
        "closeConfirmed": False,
    }

    assert quote_quality(quote, now, session_state(now, True)) == expected


def test_prior_trading_day_cache_only_becomes_closed_reference_during_closure():
    quote = {
        "quoteAsOf": "2026-11-19T15:00:00+08:00",
        "timestampKind": "SOURCE_SNAPSHOT",
        "fetchedAt": "2026-11-20T10:00:00+08:00",
    }
    active = _shanghai("10:00:00")
    weekend = _shanghai("13:00:00", day="2026-11-22")

    assert quote_quality(quote, active, session_state(active, True)) == "STALE"
    assert (
        quote_quality(quote, weekend, session_state(weekend, False))
        == "CLOSED_REFERENCE"
    )


def test_confirmed_close_must_have_current_date_and_explicit_close_evidence():
    now = _shanghai("15:05:00")
    session = session_state(now, True)
    quote = {
        "quoteAsOf": "2026-11-20T15:00:00+08:00",
        "timestampKind": "SOURCE_SNAPSHOT",
    }

    assert quote_quality(quote, now, session) == "CLOSE_UNCONFIRMED"
    assert (
        quote_quality({**quote, "closeConfirmed": True}, now, session)
        == "CLOSE_CONFIRMED"
    )


def test_quote_with_declared_delay_stays_delayed():
    now = _shanghai("10:32:16")
    quote = {
        "quoteAsOf": "2026-11-20T10:32:15+08:00",
        "timestampKind": "SOURCE_SNAPSHOT",
        "declaredDelaySeconds": 60,
    }

    assert quote_quality(quote, now, session_state(now, True)) == "DELAYED"


def test_delayed_quote_is_current_relative_to_its_declared_delay():
    now = _shanghai("10:32:16")
    quote = {
        "quoteAsOf": "2026-11-20T10:17:15+08:00",
        "timestampKind": "SOURCE_SNAPSHOT",
        "declaredDelaySeconds": 900,
    }

    assert quote_quality(quote, now, session_state(now, True)) == "DELAYED"


@pytest.mark.parametrize("source", [None, "", "2026-11-20T10:32:15", "2026-11-20"])
def test_missing_timestamp_is_never_replaced_with_fetch_time(source):
    now = _shanghai("10:32:16")
    quote = {
        "quoteAsOf": source,
        "fetchedAt": now.isoformat(),
        "timestampKind": "SOURCE_SNAPSHOT",
    }

    assert quote_quality(quote, now, session_state(now, True)) == "UNKNOWN_TIME"
