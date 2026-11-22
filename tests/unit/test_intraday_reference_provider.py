import asyncio
from datetime import datetime

import httpx
import pytest

from backend.integrations.intraday_reference_quotes import (
    fetch_reference_quotes,
    parse_sina_quotes,
)

ETF = {
    "market": "SZSE",
    "symbol": "159206",
    "name": "卫星ETF永赢",
    "providerSymbol": "sz159206",
    "relationKind": "TARGET_ETF",
    "sourceUri": "https://mapping.example/etf",
    "mappingVersion": "test-v1",
}
INDEX = {
    "market": "SSE",
    "symbol": "000300",
    "name": "沪深300",
    "providerSymbol": "sh000300",
    "relationKind": "TRACKED_INDEX",
    "sourceUri": "https://mapping.example/index",
    "mappingVersion": "test-v1",
}
ETF_RAW = (
    'var hq_str_sz159206="卫星ETF永赢,1.241,1.250,1.234,1.250,1.227,1.233,1.234,'
    "25600100,31472321.0,6200,1.233,15900,1.232,28300,1.231,109900,1.230,"
    "18900,1.229,101700,1.234,500,1.235,182500,1.236,3000,1.237,1800,1.238,"
    '2026-11-20,10:32:15,00,";'
)
INDEX_RAW = (
    'var hq_str_sh000300="沪深300,3910.5774,3922.0448,3887.2256,3925.0898,3881.3105,0,0,'
    "305235991,441702735122,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,"
    '2026-11-20,10:32:15,00,";'
)
RECEIVED_AT = datetime.fromisoformat("2026-11-20T10:32:16+08:00")


def test_parse_sina_quotes_keeps_price_baseline_source_and_receipt_times():
    [quote] = parse_sina_quotes(ETF_RAW.encode("gbk"), [ETF], RECEIVED_AT)

    assert quote == {
        "market": "SZSE",
        "symbol": "159206",
        "name": "卫星ETF永赢",
        "relationKind": "TARGET_ETF",
        "metricKind": "ETF_MARKET_PRICE_RETURN",
        "changePct": "-1.28",
        "price": "1.234",
        "previousReferencePrice": "1.250",
        "baselineKind": "EXCHANGE_PREVIOUS_CLOSE",
        "quoteAsOf": "2026-11-20T10:32:15+08:00",
        "timestampKind": "UNKNOWN_TIME",
        "fetchedAt": "2026-11-20T10:32:16+08:00",
        "provider": "sina/hq",
        "providerName": "新浪财经",
        "sourceUri": "https://quotes.sina.cn/hs/company/quotes/view/sz159206",
        "closeConfirmed": False,
        "usableForTrading": False,
    }


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("1.250,1.234", "0,1.234"),
        ("1.250,1.234", ",1.234"),
        ("1.250,1.234", "1.250,0"),
        ("1.250,1.234", "Infinity,1.234"),
        ("1.250,1.234", "1.250,NaN"),
        ("1.250,1.234", "1.250,1e10000000"),
        ("sz159206", "sh159206"),
        ("sz159206", "sz159207"),
        ("10:32:15", "10:32:22"),
        ("10:32:15", ""),
        ("2026-11-20", "2026-02-30"),
        ("10:32:15", "00:00:00"),
    ],
)
def test_parse_sina_quotes_rejects_invalid_identity_price_or_time(old, new):
    assert parse_sina_quotes(ETF_RAW.replace(old, new), [ETF], RECEIVED_AT) == []


def test_parse_sina_quotes_uses_explicit_market_and_index_relation():
    wrong_market = INDEX_RAW.replace("sh000300", "sz000300")
    [quote] = parse_sina_quotes(f"{wrong_market}\n{INDEX_RAW}", [INDEX], RECEIVED_AT)

    assert (
        quote["market"],
        quote["symbol"],
        quote["metricKind"],
        quote["changePct"],
    ) == ("SSE", "000300", "INDEX_PRICE_RETURN", "-0.89")
    assert (
        quote["sourceUri"] == "https://quotes.sina.cn/hs/company/quotes/view/sh000300"
    )


def test_parse_sina_quotes_rejects_provider_symbol_mismatched_with_target_market():
    assert parse_sina_quotes(ETF_RAW, [{**ETF, "market": "SSE"}], RECEIVED_AT) == []


def test_parse_sina_quotes_does_not_infer_close_from_source_time():
    [quote] = parse_sina_quotes(
        ETF_RAW.replace("10:32:15", "15:00:00"),
        [ETF],
        datetime.fromisoformat("2026-11-20T15:04:16+08:00"),
    )

    assert quote["closeConfirmed"] is False


def test_parse_sina_quotes_keeps_newest_eligible_source_time_in_batch():
    earlier = ETF_RAW.replace("10:32:15", "10:32:10").replace("1.234", "1.230")
    later = ETF_RAW.replace("10:32:15", "10:32:21")

    [quote] = parse_sina_quotes(f"{ETF_RAW}\n{later}\n{earlier}", [ETF], RECEIVED_AT)

    assert quote["quoteAsOf"] == "2026-11-20T10:32:21+08:00"
    assert quote["price"] == "1.234"


@pytest.mark.asyncio
async def test_fetch_reference_quotes_batches_explicit_symbols_with_partial_results():
    count = 0

    def transport(request):
        nonlocal count
        count += 1
        assert str(request.url) == "https://hq.sinajs.cn/list=sz159206,sh000300"
        assert request.headers["Referer"] == "https://finance.sina.com.cn/"
        payload = (
            ETF_RAW.replace("2026-11-20", "2000-01-03") + '\nvar hq_str_sh000300="";'
        )
        return httpx.Response(200, content=payload.encode("gbk"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        quotes = await fetch_reference_quotes(
            [ETF, {**ETF}, INDEX, {**ETF, "providerSymbol": "sz159206,sh600000"}],
            client=client,
        )

    assert count == 1
    assert [quote["symbol"] for quote in quotes] == ["159206"]


@pytest.mark.asyncio
async def test_fetch_reference_quotes_maps_http_failure_to_missing_quotes():
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: httpx.Response(403))
    ) as client:
        assert await fetch_reference_quotes([ETF], client=client) == []


@pytest.mark.asyncio
async def test_fetch_reference_quotes_applies_total_deadline_to_network_call():
    cancelled = asyncio.Event()

    async def transport(_request):
        try:
            await asyncio.sleep(3)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        assert await fetch_reference_quotes([ETF], timeout=0.03, client=client) == []

    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_fetch_reference_quotes_skips_request_when_all_targets_are_invalid():
    def transport(_request):
        pytest.fail("An invalid target must never trigger a provider request")

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        assert (
            await fetch_reference_quotes(
                [{**ETF, "providerSymbol": "159206"}], client=client
            )
            == []
        )
