"""Durable public product lookup, with Worker-only evidence/mapping writes."""

from datetime import timedelta
import json
import re
from uuid import UUID


async def read_states(conn, codes):
    rows = await conn.fetch(
        "SELECT * FROM reference.fund_reference_mapping_jobs WHERE fund_code=ANY($1::text[])",
        sorted(set(codes)),
    )
    return {
        r["fund_code"]: {
            "status": r["status"],
            "nextCheckAt": r["next_check_at"],
            "leaseUntil": r["lease_until"],
            "reasonCode": r["reason_code"],
        }
        for r in rows
    }


async def enqueue(conn, codes, now, *, authorize=True):
    codes = sorted(set(codes))
    if not codes:
        return
    if authorize:
        await conn.execute(
            "SELECT reference.request_fund_reference_mappings($1,$2)", codes, now
        )
        return
    await conn.executemany(
        """INSERT INTO reference.fund_reference_mapping_jobs AS j(fund_code,next_check_at,updated_at)
           VALUES($1,$2,$2) ON CONFLICT(fund_code) DO UPDATE
           SET status='PENDING',next_check_at=$2,updated_at=$2
           WHERE j.next_check_at<=$2 AND (j.lease_until IS NULL OR j.lease_until<=$2)""",
        [(code, now) for code in codes],
    )


async def claim(conn, now):
    row = await conn.fetchrow(
        """WITH candidate AS (
             SELECT fund_code FROM reference.fund_reference_mapping_jobs
             WHERE (status<>'RUNNING' AND next_check_at<=$1)
                OR (status='RUNNING' AND lease_until<=$1)
             ORDER BY next_check_at,fund_code FOR UPDATE SKIP LOCKED LIMIT 1
           ) UPDATE reference.fund_reference_mapping_jobs j
           SET status='RUNNING',lease_token=gen_random_uuid(),
               lease_until=$1::timestamptz+INTERVAL '30 seconds',last_attempt_at=$1,updated_at=$1
           FROM candidate c WHERE j.fund_code=c.fund_code RETURNING j.fund_code,j.lease_token""",
        now,
    )
    return (
        {"fundCode": row["fund_code"], "leaseToken": str(row["lease_token"])}
        if row
        else None
    )


def _valid_targets(code, result):
    targets = result.get("targets")
    if not isinstance(targets, list) or not 1 <= len(targets) <= 2:
        return False
    for t in targets:
        if not isinstance(t, dict):
            return False
        prefix = {"SSE": "sh", "SZSE": "sz"}.get(t.get("market"))
        symbol = t.get("symbol", "")
        if not (
            prefix
            and isinstance(symbol, str)
            and re.fullmatch(r"[0-9]{6}", symbol)
            and t.get("providerSymbol") == prefix + symbol
            and t.get("relationKind")
            in {"TARGET_ETF", "TRACKED_INDEX", "SELF_LISTED_PRICE"}
            and isinstance(t.get("name"), str)
            and 1 <= len(t["name"].strip()) <= 200
            and t.get("sourceUri") == f"https://fund.eastmoney.com/{code}.html"
            and str(t.get("mappingVersion", "")).startswith("eastmoney-profile-v1:")
        ):
            return False
    return True


async def complete(conn, lease, result, now):
    code = lease["fundCode"]
    status = result.get("status")
    if status not in {"READY", "NO_REFERENCE", "RETRY"} or (
        status == "READY" and not _valid_targets(code, result)
    ):
        result = {"status": "RETRY", "reasonCode": "INVALID_MAPPING", "evidence": {}}
        status = "RETRY"
    delay = {
        "READY": timedelta(days=30),
        "NO_REFERENCE": timedelta(days=7),
        "RETRY": timedelta(minutes=15),
    }[status]
    row = await conn.fetchrow(
        """UPDATE reference.fund_reference_mapping_jobs
           SET status=$3,next_check_at=$4,reason_code=$5,source_uri=$6,source_name=$7,
               evidence=$8::jsonb,lease_token=NULL,lease_until=NULL,updated_at=$9
           WHERE fund_code=$1 AND lease_token=$2 AND lease_until>$9 RETURNING fund_code""",
        code,
        UUID(lease["leaseToken"]),
        status,
        now + delay,
        result.get("reasonCode"),
        result.get("sourceUri"),
        result.get("sourceName"),
        json.dumps(result.get("evidence") or {}, ensure_ascii=False),
        now,
    )
    if not row:
        return False
    if status in {"READY", "NO_REFERENCE"}:
        # Preserve manually verified disclosure mappings, including the seed.
        await conn.execute(
            """UPDATE reference.fund_intraday_reference_links SET status='DISABLED'
               WHERE fund_code=$1 AND mapping_version LIKE 'eastmoney-profile-v1:%'""",
            code,
        )
    if status == "READY":
        for t in result["targets"]:
            await conn.execute(
                """INSERT INTO reference.fund_intraday_reference_links
                     (fund_code,relation_kind,target_market,target_symbol,target_name,provider_symbol,
                      source_uri,mapping_version,effective_from,effective_to,verified_at,status)
                   VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,'VERIFIED')
                   ON CONFLICT(fund_market,fund_code,relation_kind,target_market,target_symbol,effective_from)
                   DO UPDATE SET status='VERIFIED',effective_to=EXCLUDED.effective_to,verified_at=EXCLUDED.verified_at
                   WHERE fund_intraday_reference_links.mapping_version LIKE 'eastmoney-profile-v1:%'""",
                code,
                t["relationKind"],
                t["market"],
                t["symbol"],
                t["name"],
                t["providerSymbol"],
                t["sourceUri"],
                t["mappingVersion"],
                now.date(),
                (now + delay).date(),
                now,
            )
    return True
