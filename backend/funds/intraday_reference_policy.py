"""Shanghai session and source-time rules for fund reference quotes."""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_OPEN = time(9, 30)
_LUNCH_START = time(11, 30)
_LUNCH_END = time(13)
_CLOSING_AUCTION = time(14, 57)
_CLOSE = time(15)
_CONFIRMATION_END = time(15, 5)
_MAX_SOURCE_AGE = timedelta(seconds=90)
_SOURCE_CLOCK_TOLERANCE = timedelta(seconds=5)


def session_state(
    now: datetime, trading_day: bool | None, *, next_trading_date: date | None = None
) -> dict:
    """Resolve the session from the caller's confirmed calendar for today."""
    local_now = now.astimezone(_SHANGHAI)
    today = local_now.date()
    clock = local_now.time()
    next_session = None
    if next_trading_date is not None and next_trading_date > today:
        next_session = datetime.combine(next_trading_date, _OPEN, _SHANGHAI).isoformat()

    if trading_day is None:
        session = "CALENDAR_UNKNOWN"
    elif not trading_day:
        session = "NON_TRADING_DAY"
    elif clock < _OPEN:
        session = "PRE_OPEN"
        next_session = datetime.combine(today, _OPEN, _SHANGHAI).isoformat()
    elif clock < _LUNCH_START:
        session = "CONTINUOUS"
    elif clock < _LUNCH_END:
        session = "LUNCH_BREAK"
        next_session = datetime.combine(today, _LUNCH_END, _SHANGHAI).isoformat()
    elif clock < _CLOSING_AUCTION:
        session = "CONTINUOUS"
    elif clock < _CLOSE:
        session = "CLOSING_AUCTION"
    elif clock < _CONFIRMATION_END:
        session = "CLOSE_CONFIRMATION"
    else:
        session = "CLOSED"

    refreshing = session in {"CONTINUOUS", "CLOSING_AUCTION", "CLOSE_CONFIRMATION"}
    return {
        "marketSession": session,
        "refreshAllowed": refreshing,
        "nextSessionAt": None if refreshing else next_session,
        "marketTradeDate": today.isoformat() if trading_day else None,
    }


def _source_time(quote: dict) -> datetime | None:
    value = quote.get("quoteAsOf")
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime) or value.utcoffset() is None:
        return None
    return value.astimezone(_SHANGHAI)


def quote_quality(quote: dict | None, now: datetime, session: dict) -> str:
    """Classify a reference using its source timestamp and explicit close evidence."""
    if quote is None:
        return "UNAVAILABLE"
    as_of = _source_time(quote)
    if as_of is None:
        return "UNKNOWN_TIME"
    local_now = now.astimezone(_SHANGHAI)
    age = local_now - as_of
    if as_of.date() > local_now.date() or age < -_SOURCE_CLOCK_TOLERANCE:
        return "STALE"

    market_session = session["marketSession"]
    current_trade_date = as_of.date().isoformat() == session["marketTradeDate"]
    if market_session == "NON_TRADING_DAY" or (
        market_session in {"PRE_OPEN", "CLOSED"} and as_of.date() < local_now.date()
    ):
        return "CLOSED_REFERENCE"
    if not current_trade_date:
        return "STALE"
    if market_session in {"CLOSE_CONFIRMATION", "CLOSED"}:
        return (
            "CLOSE_CONFIRMED"
            if quote.get("closeConfirmed") is True
            else "CLOSE_UNCONFIRMED"
        )

    source_clock = as_of.time()
    morning = _OPEN <= source_clock <= _LUNCH_START
    if market_session == "LUNCH_BREAK" and morning:
        return "BREAK"
    if market_session not in {"CONTINUOUS", "CLOSING_AUCTION"}:
        return "STALE"
    if not (morning or _LUNCH_END <= source_clock <= _CLOSE):
        return "STALE"

    declared_delay = quote.get("declaredDelaySeconds")
    if type(declared_delay) is int and declared_delay > 0:
        if age.total_seconds() <= declared_delay + _MAX_SOURCE_AGE.total_seconds():
            return "DELAYED"
        return "STALE"
    if age > _MAX_SOURCE_AGE:
        return "STALE"
    timestamp_kind = quote.get("timestampKind")
    if timestamp_kind == "SOURCE_SNAPSHOT":
        return "FRESH"
    if timestamp_kind == "LAST_TRADE":
        return "LAST_TRADE"
    return "UNKNOWN_TIME"
