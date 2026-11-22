"""Shared close-reference collection independent of optional report schedules."""

import asyncio
from datetime import date, timedelta
from decimal import Decimal
import hashlib
import json
from uuid import uuid4

from backend.common.database import system_connection
from backend.dependencies import now_shanghai
from backend.integrations.china_turnover import METHOD, fetch_turnover_snapshot

_JOB = "CHINA_A_TURNOVER_REFERENCE"


async def claim_refresh(conn, now):
    async with conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", _JOB)
        recent = await conn.fetchval(
            """SELECT EXISTS(SELECT 1 FROM market.macro_evidence_attempts
               WHERE job_key=$1 AND recorded_at>$2::timestamptz-INTERVAL '1 hour')""",
            _JOB,
            now,
        )
        if recent:
            return None
        claim = {"id": uuid4(), "started_at": now}
        await conn.execute(
            """INSERT INTO market.macro_evidence_attempts(run_id,job_key,phase,started_at,recorded_at,lease_until,trigger,release_keys)
               VALUES($1,$2,'CLAIMED',$3,$3,$4,'REGULAR','[]'::jsonb)""",
            claim["id"],
            _JOB,
            now,
            now + timedelta(minutes=1),
        )
        return claim


async def finish_refresh(conn, claim, now, result):
    await conn.execute(
        """INSERT INTO market.macro_evidence_attempts(run_id,job_key,phase,started_at,recorded_at,trigger,release_keys,result)
           VALUES($1,$2,'FINISHED',$3,$4,'REGULAR','[]'::jsonb,$5::jsonb) ON CONFLICT DO NOTHING""",
        claim["id"],
        _JOB,
        claim.get("started_at", now),
        now,
        json.dumps(result, default=str),
    )


async def persist_record(conn, record, now):
    day = date.fromisoformat(record["referenceDate"])
    # Only a calendar-confirmed completed trading date can become chart evidence.
    if not await conn.fetchval(
        "SELECT is_trading_day FROM reference.trading_calendars WHERE market='SSE' AND calendar_date=$1",
        day,
    ):
        raise ValueError("trading date is not confirmed")
    digest = hashlib.sha256(
        json.dumps(
            {"value": record["value"], "metadata": record["metadata"]}, sort_keys=True
        ).encode()
    ).hexdigest()
    async with conn.transaction():
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext($1))", f"turnover:{day}"
        )
        previous = await conn.fetchrow(
            """SELECT revision,canonical_hash FROM market.opportunity_series_observations WHERE code='CN_A_TURNOVER'
               AND reference_date=$1 AND method_version=$2 ORDER BY revision DESC LIMIT 1""",
            day,
            METHOD,
        )
        if previous and previous["canonical_hash"] == digest:
            return
        await conn.execute(
            """INSERT INTO market.opportunity_series_observations
               (code,reference_date,frequency,value,unit,source_uri,source_name,retrieved_at,available_at,time_basis,method_version,metadata,canonical_hash,revision)
               VALUES('CN_A_TURNOVER',$1,'DAILY',$2,'亿元',$3,$4,$5,$5,'RETRIEVAL_ONLY',$6,$7::jsonb,$8,$9)""",
            day,
            Decimal(record["value"]),
            record["sourceUri"],
            record["sourceName"],
            now,
            METHOD,
            json.dumps(record["metadata"], ensure_ascii=False),
            digest,
            (previous["revision"] if previous else 0) + 1,
        )


async def sync_turnover_reference(pool, now, *, loader=None, now_provider=None):
    loader, clock = loader or fetch_turnover_snapshot, now_provider or now_shanghai
    async with system_connection(pool) as conn:
        claim = await claim_refresh(conn, now)
    if claim is None:
        return {"status": "SKIPPED"}
    result = {"status": "UNAVAILABLE"}
    try:
        async with asyncio.timeout(30):
            record = await loader(now, timeout=30)
        finished = max(now, clock())
        async with system_connection(pool) as conn:
            await persist_record(conn, record, finished)
        result = {
            "status": "COMPLETED",
            "referenceDate": record["referenceDate"],
            "closeConfirmed": False,
        }
    except Exception as exc:
        result["reason"] = type(exc).__name__
    finally:
        async with system_connection(pool) as conn:
            await finish_refresh(conn, claim, max(now, clock()), result)
    return result
