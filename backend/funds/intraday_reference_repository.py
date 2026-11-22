"""Shared display facts and bounded refresh leases, separate from NAV/ledger."""

from datetime import datetime, time
import json
from uuid import UUID
from zoneinfo import ZoneInfo

_SHANGHAI = ZoneInfo("Asia/Shanghai")


def _cadence(now):
    clock = now.astimezone(_SHANGHAI).time()
    return 60 if time(15) <= clock < time(15, 5) else 30


def _metric(target):
    return (
        "INDEX_PRICE_RETURN"
        if target.get("relationKind") == "TRACKED_INDEX"
        else "ETF_MARKET_PRICE_RETURN"
    )


def _identities(targets):
    return sorted({(t["market"], t["symbol"], _metric(t)) for t in targets})


def _stamp(value):
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


async def read_targets(conn, codes, now):
    rows = await conn.fetch(
        """SELECT fund_code,relation_kind,target_market,target_symbol,target_name,
                  provider_symbol,source_uri,mapping_version
           FROM reference.fund_intraday_reference_links
           WHERE fund_market='FUND_CN' AND fund_code=ANY($1::text[])
             AND status='VERIFIED' AND verified_at<=$2
             AND effective_from<=$3 AND (effective_to IS NULL OR effective_to>=$3)
           ORDER BY CASE relation_kind WHEN 'SELF_LISTED_PRICE' THEN 0 WHEN 'TARGET_ETF' THEN 1 ELSE 2 END,
                    target_market,target_symbol""",
        sorted(set(codes)),
        now,
        now.date(),
    )
    index_rows = await conn.fetch(
        """SELECT DISTINCT f.fund_code,i.market,i.code,i.name,f.source_uri,
                    f.verified_at,f.effective_from
           FROM (
             SELECT market,fund_code,index_id,relationship_type,source_uri,
                    verified_at,effective_from,effective_to
             FROM reference.product_index_links
             UNION ALL
             SELECT c.market,c.fund_code,f.index_id,'TRACKS',f.source_uri,
                    f.verified_at,f.effective_from,f.effective_to
             FROM reference.fund_index_links f
             JOIN reference.research_fund_catalog c ON c.instrument_id=f.instrument_id
           ) f
           JOIN reference.research_indices i ON i.id=f.index_id
           WHERE f.market='FUND_CN' AND f.fund_code=ANY($1::text[])
             AND f.relationship_type IN ('TRACKS','ETF_LINK')
             AND f.verified_at<=$2 AND f.effective_from<=$3
             AND (f.effective_to IS NULL OR f.effective_to>=$3)
             AND i.market IN ('SSE','SZSE') AND i.code ~ '^[0-9]{6}$'
             AND f.source_uri ~ '^https://[^[:space:]]+$'
           ORDER BY f.fund_code,i.market,i.code""",
        sorted(set(codes)),
        now,
        now.date(),
    )
    result = {code: [] for code in sorted(set(codes))}
    for row in rows:
        result[row["fund_code"]].append(
            {
                "market": row["target_market"],
                "symbol": row["target_symbol"],
                "name": row["target_name"],
                "providerSymbol": row["provider_symbol"],
                "relationKind": row["relation_kind"],
                "sourceUri": row["source_uri"],
                "mappingVersion": row["mapping_version"],
            }
        )
    for row in index_rows:
        item = {
            "market": row["market"],
            "symbol": row["code"],
            "name": row["name"],
            "providerSymbol": ("sh" if row["market"] == "SSE" else "sz") + row["code"],
            "relationKind": "TRACKED_INDEX",
            "sourceUri": row["source_uri"],
            "mappingVersion": "verified-index-link:"
            + row["effective_from"].isoformat(),
        }
        if not any(
            t["market"] == item["market"] and t["symbol"] == item["symbol"]
            for t in result[row["fund_code"]]
        ):
            result[row["fund_code"]].append(item)
    return result


async def read_calendar(conn, now):
    row = await conn.fetchrow(
        """SELECT (
             SELECT c.is_trading_day FROM reference.market_calendar_confirmations c
             JOIN reference.trading_calendars b USING(market,calendar_date)
             WHERE c.market='SSE' AND c.calendar_date=$1
               AND c.is_trading_day=b.is_trading_day AND c.confirmed_at<=$2
           ) AS trading_day, (
             SELECT min(c.calendar_date) FROM reference.market_calendar_confirmations c
             JOIN reference.trading_calendars b USING(market,calendar_date)
             WHERE c.market='SSE' AND c.calendar_date>$1
               AND c.is_trading_day AND b.is_trading_day AND c.confirmed_at<=$2
           ) AS next_trading_date""",
        now.date(),
        now,
    )
    return row["trading_day"], row["next_trading_date"]


async def read_mapping_states(conn, codes):
    from backend.funds.reference_mapping_repository import read_states

    return await read_states(conn, codes)


async def read_quotes(conn, targets):
    if not targets:
        return {}
    identities = _identities(targets)
    rows = await conn.fetch(
        """SELECT DISTINCT ON(q.target_market,q.target_symbol) q.*
           FROM market.intraday_reference_quotes q
           JOIN unnest($1::text[],$2::text[],$3::text[]) t(market,symbol,metric)
             ON (q.target_market,q.target_symbol,q.metric_kind)=(t.market,t.symbol,t.metric)
           ORDER BY q.target_market,q.target_symbol,q.quote_as_of DESC NULLS LAST,q.fetched_at DESC""",
        [i[0] for i in identities],
        [i[1] for i in identities],
        [i[2] for i in identities],
    )
    return {
        (r["target_market"], r["target_symbol"]): json.loads(r["payload"])
        if isinstance(r["payload"], str)
        else dict(r["payload"])
        for r in rows
    }


async def read_states(conn, targets):
    if not targets:
        return {}
    identities = _identities(targets)
    rows = await conn.fetch(
        """SELECT s.* FROM market.intraday_reference_refresh_state s
           JOIN unnest($1::text[],$2::text[],$3::text[]) t(market,symbol,metric)
             ON (s.target_market,s.target_symbol,s.metric_kind)=(t.market,t.symbol,t.metric)""",
        [i[0] for i in identities],
        [i[1] for i in identities],
        [i[2] for i in identities],
    )
    return {
        (r["target_market"], r["target_symbol"]): {
            "leaseToken": str(r["lease_token"]) if r["lease_token"] else None,
            "leaseUntil": r["lease_until"],
            "nextRefreshAt": r["next_refresh_at"],
            "lastAttemptAt": r["last_attempt_at"],
            "failures": r["failures"],
            "errorCode": r["error_code"],
        }
        for r in rows
    }


async def claim_refresh(conn, targets, now):
    claimed = []
    unique = {(t["market"], t["symbol"], _metric(t)): t for t in targets}
    for identity, target in sorted(unique.items()):
        row = await conn.fetchrow(
            """INSERT INTO market.intraday_reference_refresh_state AS s
                 (target_market,target_symbol,metric_kind,lease_token,lease_until,next_refresh_at,last_attempt_at)
               VALUES($1,$2,$3,gen_random_uuid(),$4::timestamptz+INTERVAL '8 seconds',$4,$4)
               ON CONFLICT(target_market,target_symbol,metric_kind) DO UPDATE
               SET lease_token=gen_random_uuid(),lease_until=$4::timestamptz+INTERVAL '8 seconds',last_attempt_at=$4
               WHERE ((s.lease_until IS NULL AND s.next_refresh_at<=$4)
                  OR (s.lease_until<=$4))
                 AND (NOT $5::boolean OR s.last_attempt_at<=$4-INTERVAL '60 seconds')
               RETURNING lease_token""",
            *identity,
            now,
            _cadence(now) == 60,
        )
        if row:
            claimed.append({**target, "leaseToken": str(row["lease_token"])})
    return claimed


async def complete_refresh(conn, target, quote_or_none, now, error_code=None):
    token = target.get("leaseToken")
    if token is None:
        return False
    identity = target["market"], target["symbol"], _metric(target)
    row = await conn.fetchrow(
        """UPDATE market.intraday_reference_refresh_state
           SET lease_token=NULL,lease_until=NULL,last_attempt_at=$5,
               failures=CASE WHEN $6::boolean THEN 0 WHEN $9::boolean THEN failures+1 ELSE failures END,
               error_code=CASE WHEN $6::boolean THEN NULL ELSE $7 END,
               next_refresh_at=$5::timestamptz+CASE WHEN NOT $6::boolean AND $9::boolean AND failures>=2
                                      THEN INTERVAL '120 seconds' ELSE $8::integer*INTERVAL '1 second' END
           WHERE (target_market,target_symbol,metric_kind)=($1,$2,$3)
             AND lease_token=$4 AND lease_until>$5
           RETURNING target_symbol""",
        *identity,
        UUID(str(token)),
        now,
        quote_or_none is not None,
        error_code,
        _cadence(now),
        error_code != "BUDGET_EXHAUSTED",
    )
    if row is None:
        return False
    if quote_or_none is not None:
        quote_as_of = _stamp(
            quote_or_none.get("quoteAsOf") or quote_or_none.get("rawAsOf")
        )
        fetched = _stamp(quote_or_none.get("fetchedAt")) or now
        await conn.execute(
            """INSERT INTO market.intraday_reference_quotes AS q
                 (target_market,target_symbol,metric_kind,provider,quote_as_of,fetched_at,payload)
               VALUES($1,$2,$3,$4,$5,$6,$7::jsonb)
               ON CONFLICT(target_market,target_symbol,metric_kind,provider) DO UPDATE
               SET quote_as_of=EXCLUDED.quote_as_of,fetched_at=EXCLUDED.fetched_at,payload=EXCLUDED.payload
               WHERE (q.quote_as_of IS NULL OR EXCLUDED.quote_as_of>=q.quote_as_of)
                 AND EXCLUDED.fetched_at>=q.fetched_at""",
            *identity,
            quote_or_none["provider"],
            quote_as_of,
            fetched,
            json.dumps(quote_or_none, default=lambda value: value.isoformat()),
        )
    return True


async def consume_refresh_budget(conn, user_id, now):
    return await conn.fetchval(
        "SELECT market.consume_intraday_reference_budget($1,$2)",
        UUID(str(user_id)),
        now,
    )


async def claim_provider_slot(conn, now):
    row = await conn.fetchrow(
        """WITH available AS (
             SELECT slot FROM market.intraday_reference_provider_slots
             WHERE lease_until IS NULL OR lease_until<=$1
             ORDER BY slot FOR UPDATE SKIP LOCKED LIMIT 1
           )
           UPDATE market.intraday_reference_provider_slots s
           SET lease_token=gen_random_uuid(),lease_until=$1::timestamptz+INTERVAL '8 seconds'
           FROM available a WHERE s.slot=a.slot
           RETURNING s.slot,s.lease_token""",
        now,
    )
    return {"slot": row["slot"], "leaseToken": str(row["lease_token"])} if row else None


async def release_provider_slot(conn, slot):
    row = await conn.fetchrow(
        """UPDATE market.intraday_reference_provider_slots
           SET lease_token=NULL,lease_until=NULL
           WHERE slot=$1 AND lease_token=$2 RETURNING slot""",
        slot["slot"],
        UUID(str(slot["leaseToken"])),
    )
    return row is not None
