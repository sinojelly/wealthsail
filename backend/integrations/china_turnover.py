"""Complete, dated A-share snapshots; source clocks never imply final settlement."""

import asyncio
from contextlib import AsyncExitStack
from datetime import datetime, time, timedelta
from decimal import Decimal, InvalidOperation
import math
import re
from zoneinfo import ZoneInfo

import httpx

METHOD = "turnover/eastmoney-sh-sz-bj-close-reference-v1"
URI = "https://quote.eastmoney.com/center/gridlist.html#hs_a_board"
_URL = "https://82.push2.eastmoney.com/api/qt/clist/get"
_ZONE = ZoneInfo("Asia/Shanghai")
_MARKETS = {
    "SSE": (1, re.compile(r"(?:600|601|603|605|688|689)\d{3}")),
    "SZSE": (0, re.compile(r"(?:000|001|002|003|300|301)\d{3}")),
    "BSE": (0, re.compile(r"(?:4[03]|8[2378]|92)\d{4}")),
}


def turnover_record(rows, total, now):
    """Reject missing pages/markets, mixed dates, stale amounts and ambiguous identity."""
    now = now.astimezone(_ZONE)
    if type(total) is not int or not 4500 <= total <= 10000 or len(rows) != total:
        raise ValueError("incomplete A-share universe")
    seen, dates, source_times = set(), set(), []
    counts = dict.fromkeys(_MARKETS, 0)
    dated_counts = dict.fromkeys(_MARKETS, 0)
    amount = Decimal(0)
    zero_volume_rows = 0
    for row in rows:
        symbol = row.get("f12")
        identity = next(
            (
                name
                for name, (market, pattern) in _MARKETS.items()
                if isinstance(symbol, str)
                and pattern.fullmatch(symbol)
                and row.get("f13") == market
            ),
            None,
        )
        if identity is None or symbol in seen:
            raise ValueError("duplicate or unverified market identity")
        try:
            volume = Decimal(str(row.get("f5")))
            zero_volume = (
                not isinstance(row.get("f5"), bool)
                and volume.is_finite()
                and volume == 0
            )
        except (InvalidOperation, ValueError, TypeError):
            zero_volume = False
        try:
            raw_amount = row.get("f6")
            value = (
                Decimal(0)
                if zero_volume and raw_amount in {None, "-", ""}
                else Decimal(str(raw_amount))
            )
            if not value.is_finite() or value < 0 or zero_volume and value != 0:
                raise ValueError("conflicting volume or amount")
            if zero_volume:
                seen.add(symbol)
                counts[identity] += 1
                zero_volume_rows += 1
                continue
            epoch = row["f124"]
            if (
                isinstance(epoch, bool)
                or not isinstance(epoch, (int, float))
                or not math.isfinite(epoch)
            ):
                raise ValueError("invalid source timestamp")
            stamp = datetime.fromtimestamp(epoch, _ZONE)
        except (KeyError, ValueError, InvalidOperation, OverflowError, OSError) as exc:
            raise ValueError("missing turnover amount or source clock") from exc
        if not value.is_finite() or value < 0 or stamp > now + timedelta(seconds=5):
            raise ValueError("invalid amount or future source clock")
        # Halted/zero-trade securities can retain an older last-trade clock.
        # Only an explicit numeric zero is safe to retain for identity coverage;
        # a missing amount or a positive old-date amount is never repaired.
        seen.add(symbol)
        counts[identity] += 1
        if value == 0:
            continue
        if (
            stamp.weekday() >= 5
            or now.date() - stamp.date() > timedelta(days=10)
            or stamp.time() < time(15)
            or stamp.time() > time(17)
        ):
            raise ValueError("unusable close-reference sample")
        dates.add(stamp.date())
        source_times.append(stamp)
        dated_counts[identity] += 1
        amount += value
    if (
        len(dates) != 1
        or min(counts["SSE"], counts["SZSE"]) < 1000
        or counts["BSE"] < 150
        or min(dated_counts.values()) == 0
        or amount <= 0
    ):
        raise ValueError("mixed source dates or incomplete three-exchange coverage")
    day = next(iter(dates))
    if day == now.date() and now.time() < time(15, 30):
        raise ValueError("close-reference collection starts after 15:30")
    return {
        "code": "CN_A_TURNOVER",
        "referenceDate": day.isoformat(),
        "frequency": "DAILY",
        "value": str((amount / Decimal(100000000)).quantize(Decimal("0.01"))),
        "unit": "亿元",
        "sourceUri": URI,
        "sourceName": "东方财富沪深京 A 股全量快照（收盘参考）",
        "methodVersion": METHOD,
        "retrievedAt": now.isoformat(),
        "availableAt": now.isoformat(),
        "publishedAt": None,
        "timeBasis": "RETRIEVAL_ONLY",
        "metadata": {
            "definitionKey": "SSE_SZSE_BSE_A_SHARES",
            "definitionVersion": METHOD,
            "scope": "SSE_SZSE_BSE_A_SHARES",
            "sourceAsOf": max(source_times).isoformat(),
            "sourceTimeStart": min(source_times).isoformat(),
            "closeConfirmed": False,
            "timestampKind": "SOURCE_TIME_UNVERIFIED",
            "exchangeCounts": counts,
            "sampleCount": total,
            "zeroVolumeRows": zero_volume_rows,
        },
    }


async def fetch_turnover_snapshot(now, *, client=None, timeout=30):
    """One bounded full-universe query, not one query per page viewer."""
    params = {
        "pz": 100,
        "po": 1,
        "np": 1,
        "fltt": 2,
        "invt": 2,
        "fid": "f12",
        "fs": "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048",
        "fields": "f2,f5,f6,f12,f13,f14,f124",
    }
    async with asyncio.timeout(timeout), AsyncExitStack() as stack:
        if client is None:
            client = await stack.enter_async_context(
                httpx.AsyncClient(follow_redirects=False)
            )
        slots = asyncio.Semaphore(4)

        async def page(number):
            async with slots:
                response = await client.get(
                    _URL,
                    params={**params, "pn": number},
                    timeout=8,
                    headers={
                        "Referer": "https://quote.eastmoney.com/",
                        "User-Agent": "Mozilla/5.0",
                    },
                )
                response.raise_for_status()
                if len(response.content) > 262144:
                    raise ValueError("turnover page exceeds bound")
                data = response.json().get("data")
                if (
                    not isinstance(data, dict)
                    or type(data.get("total")) is not int
                    or not isinstance(data.get("diff"), list)
                ):
                    raise ValueError("missing turnover page")
                return data

        first = await page(1)
        total = first["total"]
        if not 4500 <= total <= 10000 or not 1 <= len(first["diff"]) <= 100:
            raise ValueError("unexpected turnover universe")
        pages = await asyncio.gather(
            *(page(number) for number in range(2, math.ceil(total / 100) + 1))
        )
        if any(part["total"] != total for part in pages):
            raise ValueError("changing turnover universe")
        return turnover_record(
            [*first["diff"], *(row for part in pages for row in part["diff"])],
            total,
            now,
        )
