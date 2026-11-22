"""Fetch only the listed ETF and index symbols configured for fund references."""

import asyncio
import re
from collections.abc import Sequence
from contextlib import AsyncExitStack
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, localcontext
from zoneinfo import ZoneInfo

import httpx

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_URL = "https://hq.sinajs.cn/list="
_SOURCE_URL = "https://quotes.sina.cn/hs/company/quotes/view/"
_HEADERS = {"Referer": "https://finance.sina.com.cn/", "User-Agent": "Mozilla/5.0"}
_PREFIX = {"SSE": "sh", "SZSE": "sz"}
_METRIC = {
    "TARGET_ETF": "ETF_MARKET_PRICE_RETURN",
    "SELF_LISTED_PRICE": "ETF_MARKET_PRICE_RETURN",
    "TRACKED_INDEX": "INDEX_PRICE_RETURN",
}
_QUOTE_ROW = re.compile(r'var\s+hq_str_((?:sh|sz)[0-9]{6})\s*=\s*"([^"]*)";?')
_CODE = re.compile(r"[0-9]{6}")
_PRICE = re.compile(r"[0-9]{1,12}(?:\.[0-9]{1,8})?")
_QUOTE_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}")
_MAX_SOURCE_CLOCK_SKEW = timedelta(seconds=5)


def _requested_targets(targets: Sequence[dict]) -> dict[str, dict]:
    requested: dict[str, dict] = {}
    for target in targets:
        market_prefix = _PREFIX.get(target.get("market"))
        symbol = target.get("symbol")
        provider_symbol = target.get("providerSymbol")
        if (
            market_prefix is not None
            and isinstance(symbol, str)
            and _CODE.fullmatch(symbol)
            and provider_symbol == f"{market_prefix}{symbol}"
            and target.get("relationKind") in _METRIC
        ):
            requested.setdefault(provider_symbol, target)
    return requested


def _price(raw: str) -> Decimal | None:
    if not _PRICE.fullmatch(raw):
        return None
    value = Decimal(raw)
    return value if value > 0 else None


def _quote_time(
    date_text: str, time_text: str, received_at: datetime
) -> datetime | None:
    source = f"{date_text}T{time_text}"
    if not _QUOTE_TIME.fullmatch(source):
        return None
    try:
        as_of = datetime.fromisoformat(source).replace(tzinfo=_SHANGHAI)
    except ValueError:
        return None
    if (
        as_of.date() > received_at.date()
        or as_of > received_at + _MAX_SOURCE_CLOCK_SKEW
    ):
        return None
    if as_of.hour == as_of.minute == as_of.second == 0:
        return None
    return as_of


def parse_sina_quotes(
    payload: str | bytes, targets: Sequence[dict], received_at: datetime
) -> list[dict]:
    """Parse Sina's dated CN quote rows, preserving the provider's timestamp."""
    if received_at.utcoffset() is None:
        return []
    received_at = received_at.astimezone(_SHANGHAI)
    raw = (
        payload.decode("gbk", errors="replace")
        if isinstance(payload, bytes)
        else payload
    )
    requested = _requested_targets(targets)
    quotes: dict[str, dict] = {}
    for line in raw.splitlines():
        row = _QUOTE_ROW.fullmatch(line.strip())
        if row is None:
            continue
        provider_symbol, body = row.groups()
        target = requested.get(provider_symbol)
        fields = body.split(",")
        if target is None or len(fields) < 32 or not fields[0].strip():
            continue

        baseline, price = _price(fields[2]), _price(fields[3])
        as_of = _quote_time(fields[30], fields[31], received_at)
        if baseline is None or price is None or as_of is None:
            continue
        as_of_text = as_of.isoformat()
        if (
            provider_symbol in quotes
            and as_of_text <= quotes[provider_symbol]["quoteAsOf"]
        ):
            continue
        with localcontext(prec=32):
            change = ((price - baseline) / baseline * 100).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
        relation_kind = target["relationKind"]
        quotes[provider_symbol] = {
            "market": target["market"],
            "symbol": target["symbol"],
            "name": target["name"],
            "relationKind": relation_kind,
            "metricKind": _METRIC[relation_kind],
            "changePct": str(change if change else change.copy_abs()),
            "price": format(price, "f"),
            "previousReferencePrice": format(baseline, "f"),
            "baselineKind": "EXCHANGE_PREVIOUS_CLOSE",
            "quoteAsOf": as_of_text,
            # The provider sends a clock value, with no verified snapshot/trade semantics.
            "timestampKind": "UNKNOWN_TIME",
            "fetchedAt": received_at.isoformat(),
            "provider": "sina/hq",
            "providerName": "新浪财经",
            "sourceUri": f"{_SOURCE_URL}{provider_symbol}",
            "closeConfirmed": False,
            "usableForTrading": False,
        }

    return list(quotes.values())


async def fetch_reference_quotes(
    targets: Sequence[dict],
    *,
    timeout: float = 3.5,
    client: httpx.AsyncClient | None = None,
) -> list[dict]:
    """Request the configured symbols in one batch, within one network deadline."""
    requested = _requested_targets(targets)
    if not requested:
        return []
    url = _URL + ",".join(requested)
    try:
        async with asyncio.timeout(timeout), AsyncExitStack() as stack:
            if client is None:
                client = await stack.enter_async_context(httpx.AsyncClient())
            response = await client.get(
                url, headers=_HEADERS, timeout=timeout, follow_redirects=False
            )
            received_at = datetime.now(_SHANGHAI)
            response.raise_for_status()
    except (TimeoutError, httpx.HTTPError):
        return []
    return parse_sina_quotes(response.content, list(requested.values()), received_at)
