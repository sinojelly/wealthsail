"""Live projection for completed A-share trading dates only."""

from datetime import timedelta
from decimal import Decimal
import json
import logging

from asyncpg import PostgresError

from backend.integrations.china_market_trends import (
    TURNOVER_CLOSE,
    TURNOVER_METHOD,
    TURNOVER_URI,
)
from backend.macro.market_repository import _day, _number, _stamp

logger = logging.getLogger("wealthsail.china_market_dashboard")


async def _optional(conn, loader, now):
    try:
        # A missing relation or grant must roll back only this optional read.
        async with conn.transaction():
            return await loader(conn, now)
    except PostgresError as exc:
        logger.warning("china_market_dashboard_unavailable sqlstate=%s", exc.sqlstate)
        return None


async def add_live_dashboard_series(conn, series, now):
    result = list(series)
    csi = next((row for row in result if row.get("code") == "CN_CSI300"), None)
    if not csi or csi.get("state") != "READY":
        local = await _optional(conn, read_csi300_fallback, now)
        if local and (not csi or (local["asOf"] or "") >= (csi.get("asOf") or "")):
            result = [row for row in result if row.get("code") != "CN_CSI300"] + [local]
    if turnover := await _optional(conn, read_turnover, now):
        result.append(turnover)
    return result


def csi300_series_benchmark(series, now):
    """Read the exact sourced, already-published close series used by the dashboard."""
    from backend.jobs.opportunity_market import relative_strength_benchmark
    from backend.macro.market_repository import SHANGHAI

    row = next((row for row in series if row.get("code") == "CN_CSI300"), None)
    if not row or row.get("state") not in {"READY", "STALE"}:
        return relative_strength_benchmark(None, now)
    source = row.get("sourceUri")
    if source not in {
        "https://quote.eastmoney.com/zs000300.html",
        "https://www.csindex.com.cn/zh-CN/indices/index-detail/000300",
    }:
        return relative_strength_benchmark(None, now)
    stamp = now.astimezone(SHANGHAI)
    closed_day = stamp.date() if stamp.hour >= 16 else stamp.date() - timedelta(days=1)
    points = []
    for point in row.get("history", []):
        day = _day(point.get("date"))
        price = _number(point.get("value"))
        retrieved = _stamp(point.get("retrievedAt"))
        available = _stamp(point.get("availableAt"))
        published_at = point.get("publishedAt")
        published = _stamp(published_at)
        if (
            point.get("state") != "OBSERVED"
            or point.get("sourceUri") != source
            or point.get("definitionVersion") != "PRICE_CLOSE"
            or point.get("unit") != "点"
            or day is None
            or day > closed_day
            or day.weekday() >= 5
            or not retrieved
            or not available
            or max(retrieved, available) > stamp
            or published_at is not None
            and (not published or published > stamp)
            or price is None
            or price <= 0
        ):
            continue
        points.append({"date": day.isoformat(), "close": str(price)})
    if not points or points[-1]["date"] != row.get("asOf"):
        return relative_strength_benchmark(None, now)
    return relative_strength_benchmark(
        {
            "dataQuality": "READY",
            "asOf": row["asOf"],
            "source": source,
            "retrievedAt": row.get("retrievedAt"),
            "availableAt": row.get("availableAt"),
            "publishedAt": row.get("publishedAt"),
            "points": points,
        },
        now,
    )


def newest_csi300_benchmark(saved, current):
    if not current or current.get("state") != "READY":
        return saved
    if (
        not isinstance(saved, dict)
        or saved.get("state") != "READY"
        or not isinstance(saved.get("points"), list)
        or not saved["points"]
    ):
        return current
    saved_day, current_day = _day(saved.get("asOf")), _day(current.get("asOf"))
    if saved_day is None or current_day and current_day > saved_day:
        return current
    if current_day == saved_day and len(current.get("points", [])) > len(
        saved.get("points", [])
    ):
        return current
    return saved


def dashboard_series(code, label, unit, points, source_name, now, *, method):
    latest = points[-1] if points else {}
    previous = points[-2]["value"] if len(points) >= 2 else None
    value = latest.get("value")
    day = _day(latest.get("date"))
    return {
        "code": code,
        "label": label,
        "frequency": "DAILY",
        "unit": unit,
        "value": value,
        "asOf": latest.get("date"),
        "state": "NOT_COLLECTED"
        if day is None
        else "STALE"
        if now.date() - day > timedelta(days=5)
        else "READY",
        "sourceUri": latest.get("sourceUri"),
        "sourceName": source_name,
        "publishedAt": None,
        "retrievedAt": latest.get("retrievedAt"),
        "availableAt": latest.get("availableAt"),
        "timeBasis": "RETRIEVAL_ONLY",
        "methodVersion": method,
        "history": points,
        "changes": {
            "previousValue": previous,
            "periodChange": value - previous if previous is not None else None,
            "change5Samples": None,
            "change20Samples": None,
            "changeUnit": unit,
            "median": None,
            "percentile": None,
            "sampleCount": len(points),
        },
    }


async def read_turnover(conn, now):
    rows = await conn.fetch(
        """SELECT s.trade_date,s.source_as_of,s.retrieved_at,s.turnover
        FROM market.market_sentiment s
        JOIN reference.trading_calendars day ON day.market='SSE'
          AND day.calendar_date=s.trade_date AND day.is_trading_day
        WHERE s.method_version=$1 AND s.source_name='AkShare-OpenSource'
          AND s.quality_status='FRESH' AND s.turnover>0
          AND s.trade_date BETWEEN $2 AND ($3::timestamptz AT TIME ZONE 'Asia/Shanghai')::date
          AND s.retrieved_at<=$3 AND s.source_as_of<=s.retrieved_at
          AND (s.source_as_of AT TIME ZONE 'Asia/Shanghai')::date=s.trade_date
          AND (s.source_as_of AT TIME ZONE 'Asia/Shanghai')::time >= $4::time
        ORDER BY s.trade_date""",
        TURNOVER_METHOD,
        now.date() - timedelta(days=740),
        now,
        TURNOVER_CLOSE,
    )
    points = []
    for row in rows:
        day, earned, retrieved, amount = (
            _day(row.get("trade_date")),
            _stamp(row.get("source_as_of")),
            _stamp(row.get("retrieved_at")),
            _number(row.get("turnover")),
        )
        if (
            day is not None
            and earned
            and retrieved
            and earned <= retrieved <= now
            and amount is not None
            and amount > 0
        ):
            points.append(
                {
                    "date": day.isoformat(),
                    "value": amount,
                    "state": "OBSERVED",
                    "sourceUri": TURNOVER_URI,
                    "sourceName": "东方财富沪深京 A 股已观测成交额",
                    "retrievedAt": retrieved.isoformat(),
                    "availableAt": retrieved.isoformat(),
                    "definitionVersion": TURNOVER_METHOD,
                    "unit": "亿元",
                }
            )
    from backend.integrations.china_turnover import METHOD as REFERENCE_METHOD, URI

    reference_rows = await conn.fetch(
        """SELECT DISTINCT ON(o.reference_date) o.*
           FROM market.opportunity_series_observations o
           JOIN reference.trading_calendars d ON d.market='SSE'
             AND d.calendar_date=o.reference_date AND d.is_trading_day
           WHERE o.code='CN_A_TURNOVER' AND o.method_version=$1 AND o.source_uri=$2
             AND o.retrieved_at<=$3 AND o.available_at<=$3
             AND o.reference_date>=($3::timestamptz AT TIME ZONE 'Asia/Shanghai')::date-740
           ORDER BY o.reference_date,o.revision DESC,o.retrieved_at DESC""",
        REFERENCE_METHOD,
        URI,
        now,
    )
    reference_points = []
    for row in reference_rows:
        raw = row.get("metadata", {})
        try:
            meta = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            continue
        day, amount, retrieved = (
            _day(row.get("reference_date")),
            _number(row.get("value")),
            _stamp(row.get("retrieved_at")),
        )
        source = _stamp(meta.get("sourceAsOf")) if isinstance(meta, dict) else None
        if (
            day is None
            or amount is None
            or amount <= 0
            or not retrieved
            or not source
            or source.date() != day
            or not source <= retrieved <= now
            or row.get("source_uri") != URI
            or meta.get("scope") != "SSE_SZSE_BSE_A_SHARES"
            or meta.get("closeConfirmed") is not False
        ):
            continue
        reference_points.append(
            {
                "date": day.isoformat(),
                "value": amount,
                "state": "OBSERVED",
                "sourceUri": URI,
                "sourceName": row["source_name"],
                "retrievedAt": retrieved.isoformat(),
                "availableAt": retrieved.isoformat(),
                "definitionVersion": REFERENCE_METHOD,
                "unit": "亿元",
            }
        )
    reference = reference_points and (
        not points or reference_points[-1]["date"] > points[-1]["date"]
    )
    selected = reference_points if reference else points
    result = dashboard_series(
        "CN_A_TURNOVER",
        "沪深京 A 股成交额（收盘参考）" if reference else "沪深京 A 股成交额",
        "亿元",
        selected,
        "东方财富沪深京 A 股全量快照（收盘参考）"
        if reference
        else "东方财富沪深京 A 股已观测成交额",
        now,
        method=REFERENCE_METHOD if reference else TURNOVER_METHOD,
    )
    attempt = await conn.fetchrow(
        """SELECT phase,result,recorded_at FROM market.macro_evidence_attempts
           WHERE job_key='CHINA_A_TURNOVER_REFERENCE' AND recorded_at<=$1
           ORDER BY recorded_at DESC,CASE WHEN phase='FINISHED' THEN 1 ELSE 0 END DESC,id DESC LIMIT 1""",
        now,
    )
    status, stamp, reason = "NOT_ATTEMPTED", None, None
    if attempt is not None:
        raw = attempt.get("result")
        try:
            details = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            details = None
        if isinstance(details, dict):
            status = details.get(
                "status",
                "IN_PROGRESS" if attempt.get("phase") == "CLAIMED" else "UNAVAILABLE",
            )
            stamp = _stamp(attempt.get("recorded_at"))
            reason = details.get("reason")
    result["collection"] = {
        "state": status,
        "attemptedAt": stamp.isoformat() if stamp else None,
        "nextRetryAt": (stamp + timedelta(hours=1)).isoformat() if stamp else None,
        "reason": reason,
    }
    return result


def csi300_fallback(result, now):
    """Reuse a local official CSI history when the worker quote is unavailable."""
    source = "https://www.csindex.com.cn/zh-CN/indices/index-detail/000300"
    retrieved = _stamp(result.get("retrievedAt"))
    available = _stamp(result.get("availableAt")) or retrieved
    if (
        not retrieved
        or not available
        or max(retrieved, available) > now
        or result.get("source") != source
        or result.get("trendQuality") != "READY"
    ):
        return None
    points = []
    cutoff = now.date() if now.hour >= 16 else now.date() - timedelta(days=1)
    for raw in result.get("points", []):
        if not isinstance(raw, dict):
            continue
        day, price = _day(raw.get("date")), _number(raw.get("close"))
        if (
            day is not None
            and cutoff - timedelta(days=740) <= day <= cutoff
            and price is not None
            and price > Decimal(0)
        ):
            points.append(
                {
                    "date": day.isoformat(),
                    "value": price,
                    "state": "OBSERVED",
                    "sourceUri": source,
                    "retrievedAt": retrieved.isoformat(),
                    "availableAt": available.isoformat(),
                    "unit": "点",
                    "definitionVersion": "PRICE_CLOSE",
                }
            )
    if not points or [p["date"] for p in points] != sorted({p["date"] for p in points}):
        return None
    return dashboard_series(
        "CN_CSI300",
        "沪深300",
        "点",
        points,
        "中证指数有限公司",
        now,
        method="csindex-retrieval-v1",
    )


async def read_csi300_fallback(conn, now):
    rows = await conn.fetch(
        """SELECT result,points,source_uri,retrieved_at,available_at
        FROM market.investment_analysis_snapshots
        WHERE subject_kind='index' AND subject_key='hs300'
          AND source_uri='https://www.csindex.com.cn/zh-CN/indices/index-detail/000300'
          AND retrieved_at<=$1 AND available_at<=$1
        ORDER BY retrieved_at DESC,id DESC LIMIT 1""",
        now,
    )
    if not rows:
        return None
    row = rows[0]
    try:
        result = (
            json.loads(row["result"])
            if isinstance(row["result"], str)
            else row["result"]
        )
        points = (
            json.loads(row["points"])
            if isinstance(row["points"], str)
            else row["points"]
        )
    except (ValueError, KeyError, TypeError):
        return None
    if not isinstance(result, dict) or not isinstance(points, list):
        return None
    return csi300_fallback(
        {
            **result,
            "points": points,
            "source": row["source_uri"],
            "retrievedAt": row["retrieved_at"],
            "availableAt": row["available_at"],
        },
        now,
    )
