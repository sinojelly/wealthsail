"""Discover an explicit listed-ETF relationship from public product profiles.

This is third-party profile evidence. It does not infer an ETF from a fund name,
or promote a benchmark/index name into an exact tracking relationship.
"""

import asyncio
from contextlib import AsyncExitStack
from html.parser import HTMLParser
import re
from urllib.parse import urlsplit

import httpx

_PROFILE = "https://fund.eastmoney.com/"
_SEARCH = "https://searchapi.eastmoney.com/api/suggest/get"
_CODE = re.compile(r"[0-9]{6}")
_CHARSET = re.compile(rb"<meta\b[^>]*charset\s*=\s*[\"']?\s*([a-z0-9_-]+)", re.I)
_OWN_CODE = re.compile(r"\bfundCodeStr\s*=\s*[\"']([0-9]{6})[\"']")
_RELATION = re.compile(r"查看(?:相关|场内)ETF[>＞]?")
_HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": _PROFILE}


def _compact(value):
    return "".join(value.split())


class _Profile(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.depth = 0
        self.header_at = None
        self.info_at = None
        self.headers = 0
        self.header = []
        self.info = []
        self.in_code = False
        self.codes = []
        self.anchor = None
        self.links = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "div":
            self.depth += 1
            classes = attrs.get("class", "").split()
            if "fundDetail-tit" in classes:
                self.headers += 1
                self.header_at = self.depth
            if "infoOfFund" in classes:
                self.info_at = self.depth
        if self.header_at is not None:
            if tag == "span" and "ui-num" in attrs.get("class", "").split():
                self.in_code = True
            if tag == "a":
                self.anchor = [attrs.get("href", ""), []]

    def handle_endtag(self, tag):
        if tag == "span":
            self.in_code = False
        if tag == "a" and self.anchor is not None:
            self.links.append((self.anchor[0], _compact("".join(self.anchor[1]))))
            self.anchor = None
        if tag == "div":
            if self.header_at == self.depth:
                self.header_at = None
            if self.info_at == self.depth:
                self.info_at = None
            self.depth = max(0, self.depth - 1)

    def handle_data(self, data):
        if self.header_at is not None:
            if self.anchor is not None:
                self.anchor[1].append(data)
            else:
                self.header.append(data)
            if self.in_code:
                self.codes.append(data.strip())
        if self.info_at is not None:
            self.info.append(data.strip())


def _decode(content):
    if len(content) > 2_000_000:
        raise ValueError("profile too large")
    match = _CHARSET.search(content[:8192])
    encoding = match[1].decode("ascii").lower() if match else "utf-8"
    if encoding in {"gbk", "gb2312", "gb18030"}:
        encoding = "gb18030"
    elif encoding in {"utf8", "utf-8"}:
        encoding = "utf-8-sig"
    else:
        raise ValueError("unsupported profile encoding")
    return content.decode(encoding)


def _profile(content, code):
    text = _decode(content)
    page = _Profile()
    page.feed(text)
    if (
        page.headers != 1
        or page.codes != [code]
        or set(_OWN_CODE.findall(text)) != {code}
    ):
        raise ValueError("profile identity mismatch")
    title = _compact("".join(page.header))
    match = re.fullmatch(r"(.+?)\(" + code + r"\)", title)
    if match is None or len(match[1]) > 200 or "\ufffd" in match[1]:
        raise ValueError("invalid profile identity name")
    info = " ".join(value for value in page.info if value)
    kind = re.search(r"类型[:：]\s*([^\s|]+)", info)
    return page, match[1], kind[1] if kind else None


def _target_code(href):
    parsed = urlsplit(href)
    if (
        parsed.scheme not in {"http", "https"}
        or parsed.hostname != "fund.eastmoney.com"
        or parsed.username
        or parsed.password
        or parsed.port not in {None, 80, 443}
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("untrusted relationship URL")
    match = re.fullmatch(r"/([0-9]{6})\.html", parsed.path)
    if match is None:
        raise ValueError("relationship has no exact fund code")
    return match[1]


def _security(payload, code, name):
    table = payload.get("QuotationCodeTable") if isinstance(payload, dict) else None
    if (
        not isinstance(table, dict)
        or table.get("Status") != 0
        or not isinstance(table.get("Data"), list)
    ):
        raise ValueError("security search unavailable")
    exact = [
        item
        for item in table["Data"]
        if isinstance(item, dict) and item.get("Code") == code
    ]
    if len(exact) != 1:
        raise ValueError("security identity ambiguous")
    item = exact[0]
    market = item.get("MktNum")
    if (
        market not in {"0", "1"}
        or item.get("QuoteID") != f"{market}.{code}"
        or item.get("Classify") != "Fund"
        or str(item.get("SecurityType")) != "8"
        or not isinstance(item.get("Name"), str)
        or _compact(item["Name"]) != name
        or "ETF" not in name.upper()
        or "联接" in name
    ):
        raise ValueError("security identity mismatch")
    return ("SSE", "sh") if market == "1" else ("SZSE", "sz")


async def discover_reference_targets(fund_code, *, timeout=10, client=None):
    source_uri = (
        f"{_PROFILE}{fund_code}.html"
        if isinstance(fund_code, str) and _CODE.fullmatch(fund_code)
        else _PROFILE
    )

    def response(status, reason=None, *, targets=None, evidence=None):
        return {
            "status": status,
            "reasonCode": reason,
            "targets": targets or [],
            "sourceUri": source_uri,
            "sourceName": "天天基金产品档案",
            "evidence": evidence or {},
        }

    if not isinstance(fund_code, str) or not _CODE.fullmatch(fund_code):
        return response("RETRY", "INVALID_FUND_CODE")
    try:
        async with asyncio.timeout(timeout), AsyncExitStack() as stack:
            if client is None:
                client = await stack.enter_async_context(httpx.AsyncClient())

            async def fetch(uri, **kwargs):
                result = await client.get(
                    uri,
                    headers=_HEADERS,
                    timeout=timeout,
                    follow_redirects=False,
                    **kwargs,
                )
                result.raise_for_status()
                return result

            page, name, kind = _profile((await fetch(source_uri)).content, fund_code)
            relationships = [
                (href, label)
                for href, label in page.links
                if _RELATION.fullmatch(label)
            ]
            evidence = {
                "profileFundCode": fund_code,
                "profileFundName": name,
                "fundType": kind,
            }
            if not relationships:
                if kind is None:
                    return response("RETRY", "INCOMPLETE_PROFILE", evidence=evidence)
                active = (
                    kind.startswith("混合型-")
                    and "指数" not in kind
                    or kind in {"股票型", "股票型-普通股票"}
                )
                return response(
                    "NO_REFERENCE",
                    "ACTIVE_FUND" if active else "NO_EXACT_REFERENCE",
                    evidence=evidence,
                )
            if len(relationships) != 1:
                return response("RETRY", "AMBIGUOUS_RELATION", evidence=evidence)
            href, label = relationships[0]
            target = _target_code(href)
            if target == fund_code:
                return response("RETRY", "INVALID_RELATION", evidence=evidence)
            _, target_name, _ = _profile(
                (await fetch(f"{_PROFILE}{target}.html")).content, target
            )
            security = (
                await fetch(_SEARCH, params={"input": target, "type": "14"})
            ).json()
            market, prefix = _security(security, target, target_name)
            evidence.update(
                relationshipLabel=label,
                targetProfileUri=f"{_PROFILE}{target}.html",
                securitySourceUri=f"{_SEARCH}?input={target}&type=14",
                quoteId=f"{'1' if market == 'SSE' else '0'}.{target}",
            )
            return response(
                "READY",
                targets=[
                    {
                        "market": market,
                        "symbol": target,
                        "name": target_name,
                        "providerSymbol": prefix + target,
                        "relationKind": "TARGET_ETF",
                        "sourceUri": source_uri,
                        "mappingVersion": "eastmoney-profile-v1:explicit-etf-link",
                    }
                ],
                evidence=evidence,
            )
    except (TimeoutError, httpx.TimeoutException):
        return response("RETRY", "SOURCE_TIMEOUT")
    except httpx.HTTPError:
        return response("RETRY", "SOURCE_UNAVAILABLE")
    except (ValueError, TypeError, KeyError, UnicodeError):
        return response("RETRY", "INVALID_SOURCE_DATA")
