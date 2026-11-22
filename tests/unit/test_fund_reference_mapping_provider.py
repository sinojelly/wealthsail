"""Explicit product relationships and security identities, not name inference."""

import asyncio
import importlib.util

import httpx
import pytest


def profile(code, name, *, target=None, kind="指数型-股票", extra=""):
    link = (
        f'<a href="http://fund.eastmoney.com/{target}.html">查看相关ETF&gt;</a>'
        if target
        else ""
    )
    return f'''<!doctype html><html><head><meta charset="utf-8"><title>{name}({code})基金净值</title></head>
    <body><div class="fundDetail-header"><div class="fundDetail-tit"><div style="float:left">{name}<span>(</span><span class="ui-num">{code}</span></div>){link}</div></div>
    <div class="infoOfFund"><table><tr><td>类型：<a href="/HH_jzzzl.html">{kind}</a></td></tr></table></div>
    {extra}<script>var fundCodeStr = "{code}";</script></body></html>'''


def security(code="516150", name="稀土ETF嘉实", market="1", **changes):
    return {
        "QuotationCodeTable": {
            "Data": [
                {
                    "Code": code,
                    "Name": name,
                    "Classify": "Fund",
                    "SecurityType": "8",
                    "MktNum": market,
                    "QuoteID": market + "." + code,
                    **changes,
                }
            ],
            "Status": 0,
        }
    }


async def discover(handler, code="011035", timeout=1):
    assert importlib.util.find_spec("backend.integrations.fund_reference_mapping"), (
        "fund profile mapping provider is missing"
    )
    from backend.integrations.fund_reference_mapping import discover_reference_targets

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        return await discover_reference_targets(code, client=client, timeout=timeout)


def handler(source=None, target=None, quote=None, status=200):
    def respond(request):
        if request.url.host == "searchapi.eastmoney.com":
            assert request.url.params["type"] == "14"
            return httpx.Response(200, json=quote or security())
        body = target if request.url.path == "/516150.html" else source
        return httpx.Response(
            status,
            content=(body or "").encode("utf-8"),
            headers={"content-type": "text/html;charset=gb2312"},
        )

    return respond


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "target", "name", "market", "provider"),
    [
        ("011035", "516150", "稀土ETF嘉实", "1", "sh516150"),
        ("001629", "159998", "计算机ETF天弘", "0", "sz159998"),
    ],
)
async def test_explicit_title_relation_and_security_quote_id_resolve_both_markets(
    code, target, name, market, provider
):
    async def respond(request):
        if request.url.host == "searchapi.eastmoney.com":
            assert request.url.params["input"] == target
            return httpx.Response(200, json=security(target, name, market))
        page = (
            profile(target, name)
            if request.url.path == f"/{target}.html"
            else profile(code, "档案联接A", target=target)
        )
        return httpx.Response(
            200,
            content=page.encode(),
            headers={"content-type": "text/html;charset=gb2312"},
        )

    result = await discover(respond, code)
    assert result["status"] == "READY" and result["reasonCode"] is None
    [found] = result["targets"]
    assert found == {
        "market": "SSE" if market == "1" else "SZSE",
        "symbol": target,
        "name": name,
        "providerSymbol": provider,
        "relationKind": "TARGET_ETF",
        "sourceUri": f"https://fund.eastmoney.com/{code}.html",
        "mappingVersion": "eastmoney-profile-v1:explicit-etf-link",
    }
    assert result["sourceName"] == "天天基金产品档案"
    assert result["evidence"]["quoteId"] == market + "." + target


@pytest.mark.asyncio
async def test_recommended_etf_outside_own_title_cannot_become_product_relationship():
    page = profile(
        "000689",
        "主动混合A",
        kind="混合型-灵活",
        extra='<aside><a href="https://fund.eastmoney.com/516150.html">查看相关ETF&gt;</a></aside>',
    )
    result = await discover(handler(source=page), "000689")
    assert result["status"] == "NO_REFERENCE" and result["reasonCode"] == "ACTIVE_FUND"
    assert result["targets"] == []


@pytest.mark.asyncio
async def test_tracking_name_without_exact_index_identity_is_not_guessed():
    page = profile(
        "004854",
        "汽车指数A",
        extra="<p>跟踪标的：中证全指汽车指数；业绩比较基准：中证指数</p>",
    )
    result = await discover(handler(source=page), "004854")
    assert (
        result["status"] == "NO_REFERENCE"
        and result["reasonCode"] == "NO_EXACT_REFERENCE"
    )
    assert result["targets"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "edit",
    [
        lambda page: page.replace('class="ui-num">011035', 'class="ui-num">000689'),
        lambda page: page.replace('fundCodeStr = "011035"', 'fundCodeStr = "000689"'),
        lambda page: page.replace(
            "http://fund.eastmoney.com/516150.html", "https://evil.example/516150.html"
        ),
        lambda page: page.replace(
            "</a></div></div>",
            '</a><a href="https://fund.eastmoney.com/512400.html">查看相关ETF&gt;</a></div></div>',
        ),
        lambda page: "",
    ],
)
async def test_invalid_or_ambiguous_own_profile_is_retryable_not_negative_cached(edit):
    page = edit(profile("011035", "联接A", target="516150"))
    result = await discover(
        handler(source=page, target=profile("516150", "稀土ETF嘉实"))
    )
    assert result["status"] == "RETRY" and result["targets"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {"Code": "512400"},
        {"QuoteID": "0.516150"},
        {"MktNum": "116"},
        {"Classify": "Stock"},
        {"SecurityType": "1"},
        {"Name": "另一只ETF"},
    ],
)
async def test_target_security_must_match_exact_code_name_market_and_fund_category(
    changes,
):
    result = await discover(
        handler(
            source=profile("011035", "联接A", target="516150"),
            target=profile("516150", "稀土ETF嘉实"),
            quote=security(**changes),
        )
    )
    assert result["status"] == "RETRY" and result["targets"] == []


@pytest.mark.asyncio
async def test_target_page_for_another_fund_is_rejected_before_security_lookup():
    result = await discover(
        handler(
            source=profile("011035", "联接A", target="516150"),
            target=profile("512400", "有色ETF"),
        )
    )
    assert result["status"] == "RETRY" and result["targets"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [403, 404, 500])
async def test_unavailable_source_is_retryable_instead_of_permanent_no_reference(
    status,
):
    result = await discover(handler(status=status))
    assert result["status"] == "RETRY" and result["reasonCode"] == "SOURCE_UNAVAILABLE"


@pytest.mark.asyncio
async def test_combined_deadline_includes_all_three_network_requests():
    async def slow(request):
        await asyncio.sleep(0.03)
        return handler(
            source=profile("011035", "联接A", target="516150"),
            target=profile("516150", "稀土ETF嘉实"),
        )(request)

    result = await discover(slow, timeout=0.05)
    assert result["status"] == "RETRY" and result["reasonCode"] == "SOURCE_TIMEOUT"


@pytest.mark.asyncio
async def test_invalid_fund_code_does_not_start_external_lookup():
    def forbidden(_request):
        raise AssertionError("invalid code must not reach provider")

    result = await discover(forbidden, "not-code")
    assert result["status"] == "RETRY" and result["reasonCode"] == "INVALID_FUND_CODE"
