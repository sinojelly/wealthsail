"""Forward-only PostgreSQL migration runner with checksum and target guard.

Usage:
  MIGRATION_DATABASE_URL=... python scripts/migrate.py \
      --environment production --confirm-target db.example:5432/wealthsail

Development seeds are intentionally outside ``migrations/`` and can never be
selected by this command.

Recovery after all migrations committed but final verification failed:
  MIGRATION_DATABASE_URL=... python scripts/migrate.py \\
      --environment production --confirm-target db.example:5432/wealthsail \\
      --readback-only

This mode takes the migration lock, requires an exact existing ledger, and
checks the schema in a read-only transaction. It never applies migration SQL
or changes the ledger, and cannot be combined with drift reconciliation.

Checksum drift reconciliation (rare, deliberate):
  --reconcile-drift 054
  MIGRATION_DATABASE_URL=... python scripts/migrate.py \
      --environment development --confirm-target ... --reconcile-drift 054

Use this only when an already-applied migration file had to be corrected after
the fact (bug fix) and the corrected file is idempotent, or its data effects
are covered by a later migration.  Reconciliation only rewrites the recorded
``checksum_sha256``/``filename`` in the ledger — it never re-executes SQL — so
the run continues into the not-yet-applied migrations that restore the data.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import ipaddress
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import asyncpg

ROOT = Path(__file__).resolve().parents[1]
MIGRATION_PATTERN = re.compile(r"^(\d{3})_[a-zA-Z0-9_.-]+\.sql$")
LOCK_KEY = 853_271_904
# These published files may already be in a migration ledger. Execute their
# bodies inside the runner transaction while keeping the source checksums.
PUBLISHED_AI_WRAPPERS = {
    113: "cc9cdcb209f37830e8f7352b9684e0c46b368567524f3852506d414ffad3ff5b",
    114: "ec9cacf0fa048e395b42ca10e6d0b58352de389af7d8e6c60648e4ebad590a6c",
}


@dataclass(frozen=True)
class Migration:
    version: int
    path: Path
    checksum: str
    sql: str


def discover_migrations(directory: Path) -> list[Path]:
    paths = [
        path
        for path in directory.iterdir()
        if path.is_file() and MIGRATION_PATTERN.fullmatch(path.name)
    ]
    return sorted(paths, key=lambda path: (int(path.name[:3]), path.name))


def safe_target_name(dsn: str) -> str:
    parsed = urlsplit(dsn)
    if not parsed.hostname or not parsed.path.strip("/"):
        raise ValueError("MIGRATION_DATABASE_URL must include host and database")
    host = parsed.hostname
    if parsed.port:
        host = f"{host}:{parsed.port}"
    return f"{host}/{parsed.path.strip('/')}"


def is_loopback_database(dsn: str) -> bool:
    """Return whether the DSN hostname is an explicit loopback target.

    This check is based on the parsed hostname rather than the redacted display
    string so adding a port cannot bypass the production migration guard.
    """

    hostname = (urlsplit(dsn).hostname or "").lower()
    if hostname == "localhost":
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def load_migrations(directory: Path) -> list[Migration]:
    result: list[Migration] = []
    seen: set[int] = set()
    for path in discover_migrations(directory):
        version = int(path.name[:3])
        if version in seen:
            raise RuntimeError(f"duplicate migration version: {version:03d}")
        seen.add(version)
        sql = path.read_text(encoding="utf-8")
        checksum = hashlib.sha256(sql.encode("utf-8")).hexdigest()
        if PUBLISHED_AI_WRAPPERS.get(version) == checksum:
            sql = sql.removeprefix("BEGIN;").rstrip().removesuffix("COMMIT;").strip()
        result.append(Migration(version, path, checksum, sql))
    if not result:
        raise RuntimeError("no migrations found")
    return result


async def _ensure_ledger(conn: asyncpg.Connection) -> None:
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS public.wealthsail_schema_migrations (
            version INTEGER PRIMARY KEY,
            filename TEXT NOT NULL,
            checksum_sha256 CHAR(64) NOT NULL,
            applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )


def _watchlist_policy_has_required_ownership(
    expression: str | None, roles: tuple[str, ...]
) -> bool:
    """Accept only the normalized ownership equality for a watchlist policy."""

    normalized = re.sub(r"\s+", "", (expression or "").lower())
    normalized = normalized.replace("::text", "").replace("(", "").replace(")", "")
    if roles == ("authenticated",):
        return normalized == "user_id=auth.uid"
    if roles == ("wealthsail_api",):
        return normalized == "user_id=nullifcurrent_setting'app.user_id',true,''::uuid"
    return False


def _report_policy_has_required_audience(
    table_name: str, expression: str | None, roles: tuple[str, ...]
) -> bool:
    """Accept only the four audience-scoped report SELECT predicates."""

    policy_expression = (expression or "").lower().replace('"', "")
    policy_expression = re.sub(r"::(?:text|name)\b", "", policy_expression)
    normalized = policy_expression
    normalized = re.sub(r"[\s()]", "", normalized)

    if table_name not in ("reports", "report_items"):
        return False

    if roles == ("authenticated",):
        actor_guard = "current_user='authenticated'and"
        actor_id = "auth.uid"
        membership = f"{actor_guard}identity.is_tenant_membertenant_idand"
    elif roles == ("wealthsail_api",):
        actor_id = "nullifcurrent_setting'app.user_id',true,''::uuid"
        membership = (
            "existsselect1fromidentity.tenant_membersaudience_memberwhere"
            f"audience_member.tenant_id={table_name}.tenant_idand"
            f"audience_member.user_id={actor_id}and"
            "audience_member.status='active'and"
        )
    else:
        return False

    if table_name == "reports":
        expected = f"{membership}audience_user_idisnulloraudience_user_id={actor_id}"
    elif table_name == "report_items":
        expected = (
            f"{membership}existsselect1fromreporting.reportsparent_reportwhere"
            "parent_report.tenant_id=report_items.tenant_idand"
            "parent_report.id=report_items.report_idand"
            "parent_report.audience_user_idisnullor"
            f"parent_report.audience_user_id={actor_id}"
        )
    required_or_depth = 1 if table_name == "reports" else 2
    return (
        normalized == expected
        and _boolean_operator_depth(policy_expression, "or") >= required_or_depth
    )


def _boolean_operator_depth(expression: str, operator: str) -> int:
    """Return the minimum nesting depth of an SQL boolean operator."""

    value = expression.strip()
    while value.startswith("(") and value.endswith(")"):
        depth = 0
        quote = False
        encloses_expression = True
        index = 0
        while index < len(value):
            char = value[index]
            if char == "'":
                if quote and index + 1 < len(value) and value[index + 1] == "'":
                    index += 2
                    continue
                quote = not quote
            elif not quote:
                if char == "(":
                    depth += 1
                elif char == ")":
                    depth -= 1
                    if depth == 0 and index != len(value) - 1:
                        encloses_expression = False
                        break
            index += 1
        if not encloses_expression or depth != 0:
            break
        value = value[1:-1].strip()

    depths: list[int] = []
    depth = 0
    quote = False
    index = 0
    while index < len(value):
        char = value[index]
        if char == "'":
            if quote and index + 1 < len(value) and value[index + 1] == "'":
                index += 2
                continue
            quote = not quote
        elif not quote:
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
            elif value.startswith(operator, index):
                before = value[index - 1] if index else " "
                after_index = index + len(operator)
                after = value[after_index] if after_index < len(value) else " "
                if not (before.isalnum() or before == "_") and not (
                    after.isalnum() or after == "_"
                ):
                    depths.append(depth)
                    index = after_index
                    continue
        index += 1
    return min(depths, default=-1)


def _shared_pre_market_trigger_is_canonical(
    trigger: Mapping[str, object] | None,
) -> bool:
    """Require one unconditional trigger whose function can only reject."""

    if trigger is None:
        return False
    compact_source = re.sub(r"[\s()]", "", str(trigger.get("prosrc") or "").lower())
    return (
        trigger.get("tgenabled") == "O"
        and trigger.get("tgtype") == 27
        and trigger.get("tgqual") is None
        and trigger.get("function_schema") == "reporting"
        and trigger.get("function_name") == "protect_shared_pre_market_brief"
        and trigger.get("return_type") == "trigger"
        and trigger.get("language_name") == "plpgsql"
        and trigger.get("provolatile") == "v"
        and trigger.get("prosecdef") is False
        and trigger.get("pronargs") == 0
        and trigger.get("proconfig") == ["search_path=reporting, pg_catalog"]
        and compact_source
        == "beginraiseexception'sharedpre-marketbriefsareappend-only';end;"
    )


def _acl_matches_allowlist(
    actual: set[tuple[str, str, str, bool]],
    allowed: set[tuple[str, str, str, bool]],
) -> bool:
    """Reject missing grants and every grant to an unlisted role."""

    return actual == allowed


def _shared_pre_market_json_constraints_are_canonical(
    constraints: Mapping[str, object],
) -> bool:
    """Require both named JSON fields to accept objects only."""

    expected = {
        "shared_pre_market_briefs_draft_check": ("checkjsonb_typeofdraft='object'"),
        "shared_pre_market_briefs_source_context_check": (
            "checkjsonb_typeofsource_context='object'"
        ),
    }
    actual = {}
    for name in expected:
        definition = str(constraints.get(name) or "").lower().replace('"', "")
        definition = re.sub(r"::text\b", "", definition)
        actual[name] = re.sub(r"[\s()]", "", definition)
    return actual == expected


def _reporting_relation_owners_are_safe(
    schema_owner: str | None,
    relation_owners: Mapping[str, str],
) -> bool:
    """Require every protected relation to share a non-runtime schema owner."""

    forbidden_owners = {
        "public",
        "anon",
        "authenticated",
        "authenticator",
        "service_role",
        "wealthsail_api",
        "wealthsail_worker",
        "wealthsail_api_login",
        "wealthsail_worker_login",
        "supabase_auth_admin",
        "supabase_storage_admin",
        "supabase_functions_admin",
        "dashboard_user",
    }
    required_relations = {
        "reports",
        "report_items",
        "shared_pre_market_briefs",
    }
    if schema_owner is None or schema_owner.lower() in forbidden_owners:
        return False
    return set(relation_owners) == required_relations and all(
        owner == schema_owner and owner.lower() not in forbidden_owners
        for owner in relation_owners.values()
    )


async def _readback(conn: asyncpg.Connection) -> None:
    roles = await conn.fetch(
        """
        SELECT rolname, rolcanlogin, rolinherit, rolbypassrls
          FROM pg_roles
         WHERE rolname IN ('wealthsail_api','wealthsail_worker')
        """
    )
    role_map = {row["rolname"]: row for row in roles}
    if set(role_map) != {"wealthsail_api", "wealthsail_worker"} or any(
        row["rolcanlogin"] for row in roles
    ):
        raise RuntimeError(
            "runtime group roles are missing or unexpectedly LOGIN-enabled"
        )
    worker_role = role_map["wealthsail_worker"]
    if worker_role["rolinherit"] or not worker_role["rolbypassrls"]:
        raise RuntimeError("worker role must be NOINHERIT BYPASSRLS")
    if not await conn.fetchval(
        "SELECT pg_has_role('wealthsail_worker','wealthsail_api','MEMBER')"
    ):
        raise RuntimeError("worker cannot explicitly SET ROLE wealthsail_api")

    pre_market_tables = (
        "market.corporate_actions",
        "reference.instrument_cutoff_rules",
        "reference.fund_profiles",
    )
    pre_market_reference_boundary: dict[str, bool] = {}
    for table in pre_market_tables:
        safe_name = table.replace(".", "_")
        for role in ("wealthsail_api", "wealthsail_worker", "authenticated"):
            pre_market_reference_boundary[f"{role}_{safe_name}_read"] = bool(
                await conn.fetchval(
                    "SELECT has_table_privilege($1, $2, $3)",
                    role,
                    table,
                    "SELECT",
                )
            )
        for role in ("wealthsail_api", "wealthsail_worker"):
            for privilege in ("INSERT", "UPDATE", "DELETE", "TRUNCATE"):
                pre_market_reference_boundary[
                    f"{role}_{safe_name}_{privilege.lower()}"
                ] = bool(
                    await conn.fetchval(
                        "SELECT has_table_privilege($1, $2, $3)",
                        role,
                        table,
                        privilege,
                    )
                )
    public_pre_market_read = bool(
        await conn.fetchval(
            """
            SELECT EXISTS (
                SELECT 1
                  FROM pg_class relation
                  JOIN pg_namespace namespace ON namespace.oid = relation.relnamespace
                  CROSS JOIN LATERAL aclexplode(
                      COALESCE(relation.relacl, acldefault('r', relation.relowner))
                  ) privilege
                 WHERE (namespace.nspname, relation.relname) IN (
                           ('market', 'corporate_actions'),
                           ('reference', 'instrument_cutoff_rules'),
                           ('reference', 'fund_profiles')
                       )
                   AND privilege.grantee = 0
                   AND privilege.privilege_type = 'SELECT'
            )
            """
        )
    )
    api_reads = all(
        pre_market_reference_boundary[f"wealthsail_api_{table.replace('.', '_')}_read"]
        for table in pre_market_tables
    )
    forbidden_effective_privileges = any(
        allowed
        for name, allowed in pre_market_reference_boundary.items()
        if not name.startswith("wealthsail_api_") or not name.endswith("_read")
    )
    if not api_reads or public_pre_market_read or forbidden_effective_privileges:
        raise RuntimeError("pre-market reference read boundary is missing or unsafe")

    # 061 keeps the Worker on a single audited SECURITY DEFINER path: it may
    # refresh provider-backed fund states, but never receives table-write
    # privileges over the reference facts read by reports.
    fund_subscription_function = (
        "reference.upsert_fund_profile_status("
        "uuid,text,text,date,text,jsonb,timestamp with time zone)"
    )
    fund_subscription_security = await conn.fetchrow(
        """
        SELECT procedure.prosecdef,
               COALESCE(procedure.proconfig, ARRAY[]::TEXT[]) AS proconfig
          FROM pg_proc procedure
          JOIN pg_namespace namespace ON namespace.oid = procedure.pronamespace
         WHERE namespace.nspname = 'reference'
           AND procedure.proname = 'upsert_fund_profile_status'
           AND pg_get_function_identity_arguments(procedure.oid) =
               'p_instrument_id uuid, p_purchase_status text, '
               'p_redemption_status text, p_effective_from date, '
               'p_source_ref text, p_source_metadata jsonb, '
               'p_retrieved_at timestamp with time zone'
        """
    )
    fund_subscription_privileges = {
        "worker_can_execute": bool(
            await conn.fetchval(
                "SELECT has_function_privilege($1, $2, 'EXECUTE')",
                "wealthsail_worker",
                fund_subscription_function,
            )
        ),
        "api_cannot_execute": not bool(
            await conn.fetchval(
                "SELECT has_function_privilege($1, $2, 'EXECUTE')",
                "wealthsail_api",
                fund_subscription_function,
            )
        ),
        "browser_cannot_execute": not bool(
            await conn.fetchval(
                "SELECT has_function_privilege($1, $2, 'EXECUTE')",
                "authenticated",
                fund_subscription_function,
            )
        ),
    }
    for role in ("wealthsail_api", "wealthsail_worker", "authenticated"):
        for privilege in ("INSERT", "UPDATE", "DELETE", "TRUNCATE"):
            fund_subscription_privileges[
                f"{role}_cannot_{privilege.lower()}"
            ] = not bool(
                await conn.fetchval(
                    "SELECT has_table_privilege($1, $2, $3)",
                    role,
                    "reference.fund_profiles",
                    privilege,
                )
            )
    if (
        fund_subscription_security is None
        or not fund_subscription_security["prosecdef"]
        or "search_path=reference, pg_catalog"
        not in fund_subscription_security["proconfig"]
        or not all(fund_subscription_privileges.values())
    ):
        raise RuntimeError(
            "fund subscription status write boundary is missing or unsafe"
        )

    # 063 makes the industry-standard 15:00 deadline explicit and governed:
    # every current OTC fund has a durable DEFAULT rule, and a definer trigger
    # applies the same baseline to future OTC instruments.  Manual rules with
    # a later effective date may override the baseline for QDII/special funds.
    default_fund_cutoff_source = await conn.fetchval(
        """
        SELECT EXISTS (
            SELECT 1
              FROM reference.data_sources
             WHERE name = 'WEALTHSAIL_DEFAULT_FUND_CUTOFF'
               AND source_type = 'MARKET_DATA'
               AND status = 'ACTIVE'
        )
        """
    )
    missing_default_fund_cutoffs = await conn.fetchval(
        """
        SELECT count(*)
          FROM reference.instruments instrument
         WHERE instrument.asset_type = 'OFF_EXCHANGE_FUND'
           AND NOT EXISTS (
               SELECT 1
                 FROM reference.instrument_cutoff_rules rule
                 JOIN reference.data_sources source ON source.id = rule.source_id
                WHERE rule.instrument_id = instrument.id
                  AND rule.sales_channel = 'DEFAULT'
                  AND rule.cutoff_time = TIME '15:00'
                  AND rule.timezone = 'Asia/Shanghai'
                  AND rule.effective_from = DATE '1970-01-01'
                  AND source.name = 'WEALTHSAIL_DEFAULT_FUND_CUTOFF'
                  AND source.status = 'ACTIVE'
           )
        """
    )
    default_fund_cutoff_trigger = await conn.fetchval(
        """
        SELECT EXISTS (
            SELECT 1
              FROM pg_trigger trigger
              JOIN pg_class relation ON relation.oid = trigger.tgrelid
              JOIN pg_namespace namespace ON namespace.oid = relation.relnamespace
             WHERE trigger.tgname = 'seed_default_off_exchange_fund_cutoff_trigger'
               AND namespace.nspname = 'reference'
               AND relation.relname = 'instruments'
               AND NOT trigger.tgisinternal
        )
        """
    )
    purchase_status_constraint = await conn.fetchval(
        """
        SELECT pg_get_constraintdef(catalog_constraint.oid)
          FROM pg_constraint catalog_constraint
          JOIN pg_class relation ON relation.oid = catalog_constraint.conrelid
          JOIN pg_namespace namespace ON namespace.oid = relation.relnamespace
         WHERE namespace.nspname = 'reference'
           AND relation.relname = 'fund_profiles'
           AND catalog_constraint.conname = 'fund_profiles_purchase_status_check'
        """
    )
    if (
        not default_fund_cutoff_source
        or int(missing_default_fund_cutoffs or 0) != 0
        or not default_fund_cutoff_trigger
        or not purchase_status_constraint
        or "LIMITED" not in purchase_status_constraint
    ):
        raise RuntimeError("default fund cutoff contract is missing or unsafe")

    fund_nav_range_columns = {
        row["column_name"]
        for row in await conn.fetch(
            """
            SELECT column_name
              FROM information_schema.columns
             WHERE table_schema = 'reference'
               AND table_name = 'fund_nav_ranges'
            """
        )
    }
    fund_nav_range_function = (
        "reference.upsert_fund_nav_range("
        "text,text,text,numeric,date,numeric,date,numeric,date,"
        "numeric,numeric,numeric,date,text)"
    )
    fund_nav_range_security = await conn.fetchrow(
        """
        SELECT procedure.prosecdef,
               COALESCE(procedure.proconfig, ARRAY[]::TEXT[]) AS proconfig
          FROM pg_proc procedure
          JOIN pg_namespace namespace ON namespace.oid = procedure.pronamespace
         WHERE namespace.nspname = 'reference'
           AND procedure.proname = 'upsert_fund_nav_range'
           AND pg_get_function_identity_arguments(procedure.oid) =
               'p_fund_code text, p_fund_name text, p_fund_type text, '
               'p_latest_nav numeric, p_latest_nav_date date, '
               'p_highest_nav numeric, p_highest_nav_date date, '
               'p_lowest_nav numeric, p_lowest_nav_date date, '
               'p_drawdown_from_high numeric, p_rise_from_low numeric, '
               'p_current_percentile numeric, p_inception_date date, '
               'p_data_source text'
        """
    )
    fund_nav_range_privileges = {
        "api_can_read": bool(
            await conn.fetchval(
                "SELECT has_table_privilege($1, $2, 'SELECT')",
                "wealthsail_api",
                "reference.fund_nav_ranges",
            )
        ),
        "worker_can_execute": bool(
            await conn.fetchval(
                "SELECT has_function_privilege($1, $2, 'EXECUTE')",
                "wealthsail_worker",
                fund_nav_range_function,
            )
        ),
        "api_cannot_execute": not bool(
            await conn.fetchval(
                "SELECT has_function_privilege($1, $2, 'EXECUTE')",
                "wealthsail_api",
                fund_nav_range_function,
            )
        ),
        "browser_cannot_execute": not bool(
            await conn.fetchval(
                "SELECT has_function_privilege($1, $2, 'EXECUTE')",
                "authenticated",
                fund_nav_range_function,
            )
        ),
    }
    for role in ("wealthsail_api", "wealthsail_worker", "authenticated"):
        for privilege in ("INSERT", "UPDATE", "DELETE", "TRUNCATE"):
            fund_nav_range_privileges[f"{role}_cannot_{privilege.lower()}"] = not bool(
                await conn.fetchval(
                    "SELECT has_table_privilege($1, $2, $3)",
                    role,
                    "reference.fund_nav_ranges",
                    privilege,
                )
            )
    required_fund_nav_range_columns = {
        "fund_code",
        "fund_name",
        "fund_type",
        "latest_nav",
        "latest_nav_date",
        "highest_nav",
        "highest_nav_date",
        "lowest_nav",
        "lowest_nav_date",
        "drawdown_from_high",
        "rise_from_low",
        "current_percentile",
        "inception_date",
        "data_source",
        "updated_at",
    }
    if (
        fund_nav_range_columns != required_fund_nav_range_columns
        or fund_nav_range_security is None
        or not fund_nav_range_security["prosecdef"]
        or "search_path=reference, pg_catalog"
        not in fund_nav_range_security["proconfig"]
        or not all(fund_nav_range_privileges.values())
    ):
        raise RuntimeError("fund_nav_ranges cache boundary is missing or unsafe")

    corporate_action_columns = {
        row["column_name"]: row
        for row in await conn.fetch(
            """
            SELECT column_name, is_nullable
              FROM information_schema.columns
             WHERE table_schema = 'market'
               AND table_name = 'corporate_actions'
               AND column_name IN (
                   'action_date', 'summary', 'source_event_id', 'source_ref',
                   'quality_status', 'verified_by'
               )
            """
        )
    }
    corporate_action_unique = await conn.fetchval(
        """
        SELECT pg_get_constraintdef(catalog_constraint.oid)
          FROM pg_constraint catalog_constraint
          JOIN pg_class relation ON relation.oid = catalog_constraint.conrelid
          JOIN pg_namespace namespace ON namespace.oid = relation.relnamespace
         WHERE namespace.nspname = 'market'
           AND relation.relname = 'corporate_actions'
           AND catalog_constraint.conname =
               'corporate_actions_source_event_id_revision_key'
        """
    )
    corporate_action_sources = {
        row["name"]
        for row in await conn.fetch(
            """
            SELECT name
              FROM reference.data_sources
             WHERE name = ANY($1::TEXT[])
               AND source_type = 'MARKET_DATA'
               AND status = 'ACTIVE'
            """,
            [
                "MANUAL_CORPORATE_ACTIONS",
                "AKSHARE_CORPORATE_ACTIONS",
                "AKSHARE_FUND_DIVIDEND_ACTIONS",
                "BAOSTOCK_CORPORATE_ACTIONS",
            ],
        )
    }
    corporate_action_quality_constraint = await conn.fetchval(
        """
        SELECT pg_get_constraintdef(catalog_constraint.oid)
          FROM pg_constraint catalog_constraint
          JOIN pg_class relation ON relation.oid = catalog_constraint.conrelid
          JOIN pg_namespace namespace ON namespace.oid = relation.relnamespace
         WHERE namespace.nspname = 'market'
           AND relation.relname = 'corporate_actions'
           AND catalog_constraint.conname = 'corporate_actions_quality_status_check'
        """
    )
    corporate_action_type_constraint = await conn.fetchval(
        """
        SELECT pg_get_constraintdef(catalog_constraint.oid)
          FROM pg_constraint catalog_constraint
          JOIN pg_class relation ON relation.oid = catalog_constraint.conrelid
          JOIN pg_namespace namespace ON namespace.oid = relation.relnamespace
         WHERE namespace.nspname = 'market'
           AND relation.relname = 'corporate_actions'
           AND catalog_constraint.conname = 'corporate_actions_action_type_check'
        """
    )
    required_corporate_action_columns = {
        "action_date",
        "summary",
        "source_event_id",
        "source_ref",
        "quality_status",
        "verified_by",
    }
    required_not_null_columns = {
        "action_date",
        "summary",
        "source_event_id",
        "quality_status",
        "verified_by",
    }
    if (
        set(corporate_action_columns) != required_corporate_action_columns
        or any(
            corporate_action_columns[name]["is_nullable"] != "NO"
            for name in required_not_null_columns
        )
        or corporate_action_unique != "UNIQUE (source_event_id, revision)"
        or corporate_action_sources
        != {
            "MANUAL_CORPORATE_ACTIONS",
            "AKSHARE_CORPORATE_ACTIONS",
            "AKSHARE_FUND_DIVIDEND_ACTIONS",
            "BAOSTOCK_CORPORATE_ACTIONS",
        }
        or not corporate_action_quality_constraint
        or not corporate_action_type_constraint
        or "FUND_DIVIDEND" not in corporate_action_type_constraint
        or any(
            value not in corporate_action_quality_constraint
            for value in ("FRESH", "STALE", "UNAVAILABLE", "CONFLICT")
        )
    ):
        raise RuntimeError("corporate action ingestion contract is missing or unsafe")

    corporate_action_sync_function = (
        "market.upsert_corporate_action_sync("
        "uuid,text,date,date,date,jsonb,text,text,text,text[])"
    )
    corporate_action_sync_security = await conn.fetchrow(
        """
        SELECT procedure.prosecdef,
               COALESCE(procedure.proconfig, ARRAY[]::TEXT[]) AS proconfig
          FROM pg_proc procedure
          JOIN pg_namespace namespace ON namespace.oid = procedure.pronamespace
         WHERE namespace.nspname = 'market'
           AND procedure.proname = 'upsert_corporate_action_sync'
           AND pg_get_function_identity_arguments(procedure.oid) =
               'p_instrument_id uuid, p_action_type text, p_action_date date, '
               'p_record_date date, p_pay_date date, p_params jsonb, '
               'p_source_event_id text, p_source_ref text, '
               'p_quality_status text, p_verified_by text[]'
        """
    )
    worker_can_sync_corporate_actions = bool(
        await conn.fetchval(
            "SELECT has_function_privilege($1, $2, 'EXECUTE')",
            "wealthsail_worker",
            corporate_action_sync_function,
        )
    )
    api_can_sync_corporate_actions = bool(
        await conn.fetchval(
            "SELECT has_function_privilege($1, $2, 'EXECUTE')",
            "wealthsail_api",
            corporate_action_sync_function,
        )
    )
    if (
        corporate_action_sync_security is None
        or not corporate_action_sync_security["prosecdef"]
        or "search_path=market, reference, pg_catalog"
        not in corporate_action_sync_security["proconfig"]
        or not worker_can_sync_corporate_actions
        or api_can_sync_corporate_actions
    ):
        raise RuntimeError(
            "corporate action multi-source contract is missing or unsafe"
        )

    corporate_action_sync_reads = (
        "ledger.position_snapshots",
        "reference.instruments",
        "reference.instrument_aliases",
    )
    if not all(
        [
            await conn.fetchval(
                "SELECT has_table_privilege($1, $2, 'SELECT')",
                "wealthsail_worker",
                relation,
            )
            for relation in corporate_action_sync_reads
        ]
    ):
        raise RuntimeError("corporate action sync read grants are missing or unsafe")

    trend_cache_columns = {
        row["column_name"]
        for row in await conn.fetch(
            """
            SELECT column_name
              FROM information_schema.columns
             WHERE table_schema = 'market'
               AND table_name = 'instrument_trend_snapshots'
               AND column_name IN (
                   'instrument_id', 'trade_date', 'previous_direction',
                   'streak_direction', 'streak_days', 'streak_change_pct',
                   'history_start_date', 'history_end_date', 'history_field_code',
                   'quality_status', 'method_version', 'computed_at'
               )
            """
        )
    }
    trend_cache_unique = await conn.fetchval(
        """
        SELECT pg_get_constraintdef(catalog_constraint.oid)
          FROM pg_constraint catalog_constraint
          JOIN pg_class relation ON relation.oid = catalog_constraint.conrelid
          JOIN pg_namespace namespace ON namespace.oid = relation.relnamespace
         WHERE namespace.nspname = 'market'
           AND relation.relname = 'instrument_trend_snapshots'
           AND catalog_constraint.contype = 'u'
           AND pg_get_constraintdef(catalog_constraint.oid) =
               'UNIQUE (instrument_id, trade_date)'
        """
    )
    trend_cache_function = (
        "market.upsert_instrument_trend_snapshot("
        "uuid,date,text,text,integer,numeric,date,date,text,text,text)"
    )
    trend_cache_security = await conn.fetchrow(
        """
        SELECT procedure.prosecdef,
               COALESCE(procedure.proconfig, ARRAY[]::TEXT[]) AS proconfig
          FROM pg_proc procedure
          JOIN pg_namespace namespace ON namespace.oid = procedure.pronamespace
         WHERE namespace.nspname = 'market'
           AND procedure.proname = 'upsert_instrument_trend_snapshot'
           AND pg_get_function_identity_arguments(procedure.oid) =
               'p_instrument_id uuid, p_trade_date date, '
               'p_previous_direction text, p_streak_direction text, '
               'p_streak_days integer, p_streak_change_pct numeric, '
               'p_history_start_date date, p_history_end_date date, '
               'p_history_field_code text, p_quality_status text, '
               'p_method_version text'
        """
    )
    trend_cache_roles = ("wealthsail_api", "wealthsail_worker")
    trend_cache_can_read = all(
        [
            await conn.fetchval(
                "SELECT has_table_privilege($1, $2, 'SELECT')",
                role,
                "market.instrument_trend_snapshots",
            )
            for role in trend_cache_roles
        ]
    )
    trend_cache_can_execute = all(
        [
            await conn.fetchval(
                "SELECT has_function_privilege($1, $2, 'EXECUTE')",
                role,
                trend_cache_function,
            )
            for role in trend_cache_roles
        ]
    )
    trend_cache_has_direct_write = any(
        [
            await conn.fetchval(
                "SELECT has_table_privilege($1, $2, $3)",
                role,
                "market.instrument_trend_snapshots",
                privilege,
            )
            for role in (*trend_cache_roles, "authenticated")
            for privilege in ("INSERT", "UPDATE", "DELETE", "TRUNCATE")
        ]
    )
    required_trend_cache_columns = {
        "instrument_id",
        "trade_date",
        "previous_direction",
        "streak_direction",
        "streak_days",
        "streak_change_pct",
        "history_start_date",
        "history_end_date",
        "history_field_code",
        "quality_status",
        "method_version",
        "computed_at",
    }
    if (
        trend_cache_columns != required_trend_cache_columns
        or trend_cache_unique != "UNIQUE (instrument_id, trade_date)"
        or trend_cache_security is None
        or not trend_cache_security["prosecdef"]
        or "search_path=pg_catalog, market, reference"
        not in trend_cache_security["proconfig"]
        or not trend_cache_can_read
        or not trend_cache_can_execute
        or trend_cache_has_direct_write
    ):
        raise RuntimeError(
            "pre-market holding trend cache contract is missing or unsafe"
        )

    exposed_writes = await conn.fetchval(
        """
        SELECT COUNT(*)
          FROM information_schema.role_table_grants
         WHERE grantee='authenticated'
           AND privilege_type IN ('INSERT','UPDATE','DELETE')
           AND table_schema IN ('reporting','workflow','audit')
        """
    )
    if exposed_writes:
        raise RuntimeError("authenticated still has system-fact write grants")

    demo_users = await conn.fetchval(
        """
        SELECT COUNT(*) FROM identity.profiles
         WHERE lower(email) IN ('zhangming@example.com','lihua@example.com','wangfang@example.com')
           AND password_hash IS NOT NULL
        """
    )
    if demo_users:
        raise RuntimeError("production migration readback found login-ready demo users")

    projection_columns = {
        row["column_name"]
        for row in await conn.fetch(
            """
            SELECT column_name
              FROM information_schema.columns
             WHERE table_schema='ledger'
               AND table_name='account_nav_snapshots'
               AND column_name IN ('known_value','known_market_value')
            """
        )
    }
    if projection_columns != {"known_value"}:
        raise RuntimeError(
            "account NAV projection uses an incompatible known-value column"
        )

    tiantian_columns = {
        "portfolio_import_items": {
            "tenant_id",
            "batch_id",
            "candidate_holding_started_on",
            "holding_start_status",
            "holding_start_method",
            "holding_start_confidence",
            "holding_start_reasons",
            "user_holding_started_on",
        },
        "portfolio_source_bindings": {
            "tenant_id",
            "account_id",
            "provider_code",
            "external_account_key",
            "status",
            "created_by_batch_id",
        },
        "portfolio_import_source_records": {
            "tenant_id",
            "batch_id",
            "record_type",
            "external_record_id",
            "normalized_payload",
            "content_hash",
        },
        "portfolio_source_transactions": {
            "tenant_id",
            "source_binding_id",
            "source_import_batch_id",
            "external_transaction_id",
            "business_type",
            "source_payload",
        },
        "position_period_metrics": {
            "tenant_id",
            "account_id",
            "instrument_id",
            "source_binding_id",
            "holding_started_on",
            "holding_start_method",
            "holding_start_confidence",
            "period_high_nav",
            "period_low_nav",
            "range_position_pct",
            "calculation_status",
        },
    }
    tiantian_rows = await conn.fetch(
        """
        SELECT table_name, column_name
          FROM information_schema.columns
         WHERE table_schema='ledger'
           AND table_name = ANY($1::text[])
        """,
        list(tiantian_columns),
    )
    actual_columns: dict[str, set[str]] = {
        table_name: set() for table_name in tiantian_columns
    }
    for row in tiantian_rows:
        actual_columns[row["table_name"]].add(row["column_name"])
    missing_columns = {
        table_name: sorted(required - actual_columns[table_name])
        for table_name, required in tiantian_columns.items()
        if required - actual_columns[table_name]
    }
    if missing_columns:
        raise RuntimeError(f"Tiantian import schema columns missing: {missing_columns}")

    terminal_columns = {
        row["column_name"]
        for row in await conn.fetch(
            """
            SELECT column_name
              FROM information_schema.columns
             WHERE table_schema='ledger'
               AND table_name='portfolio_import_batches'
               AND column_name IN (
                   'terminal_command_type','terminal_idempotency_key',
                   'terminal_content_hash','terminal_reason',
                   'supersedes_batch_id'
               )
            """
        )
    }
    if terminal_columns != {
        "terminal_command_type",
        "terminal_idempotency_key",
        "terminal_content_hash",
        "terminal_reason",
        "supersedes_batch_id",
    }:
        raise RuntimeError("Tiantian terminal command idempotency columns missing")

    draft_governance_constraints = {
        row["conname"]
        for row in await conn.fetch(
            """
            SELECT conname
              FROM pg_constraint
             WHERE conrelid='ledger.portfolio_import_batches'::regclass
               AND conname = ANY($1::text[])
            """,
            [
                "portfolio_import_batches_terminal_reason_check",
                "fk_portfolio_import_batches_supersedes",
            ],
        )
    }
    required_draft_governance_constraints = {
        "portfolio_import_batches_terminal_reason_check",
        "fk_portfolio_import_batches_supersedes",
    }
    if draft_governance_constraints != required_draft_governance_constraints:
        raise RuntimeError("Tiantian import draft-governance constraints missing")

    rls_tables = {
        row["relname"]
        for row in await conn.fetch(
            """
            SELECT c.relname
              FROM pg_class c
              JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE n.nspname='ledger'
               AND c.relname = ANY($1::text[])
               AND c.relrowsecurity
               AND c.relforcerowsecurity
            """,
            list(tiantian_columns),
        )
    }
    if rls_tables != set(tiantian_columns):
        raise RuntimeError(
            "Tiantian import tables missing ENABLE/FORCE RLS: "
            + ", ".join(sorted(set(tiantian_columns) - rls_tables))
        )

    contract_definitions = "\n".join(
        row["definition"]
        for row in await conn.fetch(
            """
            SELECT pg_get_constraintdef(c.oid) AS definition
              FROM pg_constraint c
              JOIN pg_class t ON t.oid = c.conrelid
              JOIN pg_namespace n ON n.oid = t.relnamespace
             WHERE n.nspname IN ('ledger','workflow')
               AND t.relname IN (
                   'portfolio_import_batches','portfolio_import_items',
                   'portfolio_source_bindings','portfolio_import_source_records',
                   'portfolio_source_transactions','position_period_metrics','job_runs'
               )
            """
        )
    )
    for token in (
        "TIANTIAN_FUND_ZIP",
        "POSITION_SNAPSHOT",
        "FUND_NAV_BACKFILL",
        "POSITION_PERIOD_METRICS_REBUILD",
        "PORTFOLIO_ACTIVITY_ESTIMATE",
    ):
        if token not in contract_definitions:
            raise RuntimeError(
                f"Tiantian import database constraint missing token: {token}"
            )

    required_triggers = {
        "protect_portfolio_source_bindings_trigger",
        "protect_portfolio_import_source_records_trigger",
        "protect_portfolio_source_transactions_trigger",
        "protect_portfolio_import_batches_trigger",
    }
    actual_triggers = {
        row["tgname"]
        for row in await conn.fetch(
            """
            SELECT tgname
              FROM pg_trigger
             WHERE NOT tgisinternal
               AND tgname = ANY($1::text[])
            """,
            list(required_triggers),
        )
    }
    if actual_triggers != required_triggers:
        raise RuntimeError(
            "Tiantian import integrity triggers missing: "
            + ", ".join(sorted(required_triggers - actual_triggers))
        )

    tiantian_privileges = {
        "api_binding_select": await conn.fetchval(
            "SELECT has_table_privilege('wealthsail_api',"
            "'ledger.portfolio_source_bindings','SELECT')"
        ),
        "api_binding_insert": await conn.fetchval(
            "SELECT has_table_privilege('wealthsail_api',"
            "'ledger.portfolio_source_bindings','INSERT')"
        ),
        "api_source_record_insert": await conn.fetchval(
            "SELECT has_table_privilege('wealthsail_api',"
            "'ledger.portfolio_import_source_records','INSERT')"
        ),
        "api_source_transaction_insert": await conn.fetchval(
            "SELECT has_table_privilege('wealthsail_api',"
            "'ledger.portfolio_source_transactions','INSERT')"
        ),
        "api_metrics_select": await conn.fetchval(
            "SELECT has_table_privilege('wealthsail_api',"
            "'ledger.position_period_metrics','SELECT')"
        ),
        "api_terminal_command_update": await conn.fetchval(
            """
            SELECT has_column_privilege(
                'wealthsail_api','ledger.portfolio_import_batches',
                'terminal_content_hash','UPDATE'
            )
            """
        ),
        "api_import_terminal_reason_update": await conn.fetchval(
            """
            SELECT has_column_privilege(
                'wealthsail_api','ledger.portfolio_import_batches',
                'terminal_reason','UPDATE'
            )
            """
        ),
        "api_holding_start_decision_update": await conn.fetchval(
            """
            SELECT has_column_privilege(
                'wealthsail_api','ledger.portfolio_import_items',
                'user_holding_started_on','UPDATE'
            )
            """
        ),
        "worker_source_transaction_select": await conn.fetchval(
            "SELECT has_table_privilege('wealthsail_worker',"
            "'ledger.portfolio_source_transactions','SELECT')"
        ),
        "worker_source_binding_select": await conn.fetchval(
            "SELECT has_table_privilege('wealthsail_worker',"
            "'ledger.portfolio_source_bindings','SELECT')"
        ),
        "worker_import_batch_select": await conn.fetchval(
            "SELECT has_table_privilege('wealthsail_worker',"
            "'ledger.portfolio_import_batches','SELECT')"
        ),
        "worker_import_item_select": await conn.fetchval(
            "SELECT has_table_privilege('wealthsail_worker',"
            "'ledger.portfolio_import_items','SELECT')"
        ),
        "worker_metrics_insert": await conn.fetchval(
            "SELECT has_table_privilege('wealthsail_worker',"
            "'ledger.position_period_metrics','INSERT')"
        ),
        "worker_metrics_update": await conn.fetchval(
            "SELECT has_table_privilege('wealthsail_worker',"
            "'ledger.position_period_metrics','UPDATE')"
        ),
    }
    missing_tiantian_privileges = [
        name for name, allowed in tiantian_privileges.items() if not allowed
    ]
    if missing_tiantian_privileges:
        raise RuntimeError(
            "Tiantian import runtime privileges missing: "
            + ", ".join(missing_tiantian_privileges)
        )

    # The API only needs these columns to correlate a Tiantian import batch
    # with its latest durable data task.  A table-wide SELECT would expose
    # worker lease, retry and error details that are not part of the API
    # contract, so readback rejects both missing columns and an over-broad
    # table grant.
    job_status_columns = (
        "id",
        "tenant_id",
        "status",
        "job_type",
        "payload",
        "available_at",
    )
    missing_job_status_columns = [
        column
        for column in job_status_columns
        if not await conn.fetchval(
            "SELECT has_column_privilege("
            "'wealthsail_api','workflow.job_runs',$1,'SELECT')",
            column,
        )
    ]
    broad_job_status_select = await conn.fetchval(
        "SELECT has_table_privilege('wealthsail_api','workflow.job_runs','SELECT')"
    )
    if missing_job_status_columns or broad_job_status_select:
        details = ", ".join(missing_job_status_columns) or "table-wide SELECT"
        raise RuntimeError(
            "Tiantian job status column privileges missing or too broad: " + details
        )

    job_status_policy = await conn.fetchrow(
        """
        SELECT qual
          FROM pg_policies
         WHERE schemaname='workflow'
           AND tablename='job_runs'
           AND policyname='job_runs_api_select'
           AND cmd='SELECT'
           AND 'wealthsail_api' = ANY(roles)
        """
    )
    if job_status_policy is None or "identity.is_tenant_member" not in str(
        job_status_policy["qual"] or ""
    ):
        raise RuntimeError("Tiantian job status SELECT policy is missing or too broad")

    import_item_update_policy = await conn.fetchrow(
        """
        SELECT qual, with_check
          FROM pg_policies
         WHERE schemaname='ledger'
           AND tablename='portfolio_import_items'
           AND policyname='domain_api_update'
           AND cmd='UPDATE'
           AND 'wealthsail_api' = ANY(roles)
        """
    )
    required_update_policy_tokens = (
        "identity.has_tenant_role",
        "portfolio_import_batches",
        "status = 'DRAFT'",
    )
    if import_item_update_policy is None or any(
        token not in str(import_item_update_policy[field] or "")
        for field in ("qual", "with_check")
        for token in required_update_policy_tokens
    ):
        raise RuntimeError(
            "portfolio import item UPDATE policy is missing or too broad"
        )

    browser_import_writes = await conn.fetchval(
        """
        SELECT COUNT(*)
          FROM information_schema.role_table_grants
         WHERE grantee='authenticated'
           AND privilege_type IN ('INSERT','UPDATE','DELETE')
           AND table_schema='ledger'
           AND table_name IN (
               'portfolio_source_bindings','portfolio_import_source_records',
               'portfolio_source_transactions','position_period_metrics'
           )
        """
    )
    if browser_import_writes:
        raise RuntimeError("authenticated has direct writes to Tiantian import tables")

    auth_version_column = await conn.fetchval(
        """
        SELECT COUNT(*)
        FROM information_schema.columns
        WHERE table_schema='identity' AND table_name='profiles'
          AND column_name='auth_version' AND is_nullable='NO'
        """
    )
    if auth_version_column != 1:
        raise RuntimeError("identity.profiles.auth_version is missing or nullable")

    password_reset_rls = await conn.fetchrow(
        """
        SELECT c.relrowsecurity, c.relforcerowsecurity
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname='identity' AND c.relname='password_reset_tokens'
        """
    )
    if not password_reset_rls or not all(password_reset_rls.values()):
        raise RuntimeError("password reset tokens are missing ENABLE/FORCE RLS")

    forbidden_l1_functions = await conn.fetchval(
        """
        SELECT COUNT(*)
        FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname='identity'
          AND p.proname IN ('register_with_tenant','create_tenant')
        """
    )
    if forbidden_l1_functions:
        raise RuntimeError("L1-prohibited self-registration RPCs are still installed")

    reset_function = await conn.fetchrow(
        """
        SELECT p.prosecdef, pg_get_functiondef(p.oid) AS definition
        FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname='identity' AND p.proname='reset_password'
          AND pg_get_function_identity_arguments(p.oid)=
              'p_token_hash text, p_new_password_hash text'
        """
    )
    if (
        not reset_function
        or not reset_function["prosecdef"]
        or "auth_version = auth_version + 1" not in reset_function["definition"]
    ):
        raise RuntimeError("reset_password does not rotate the access-token version")

    reset_privileges = {
        "api": await conn.fetchval(
            "SELECT has_function_privilege('wealthsail_api',"
            "'identity.reset_password(text,text)','EXECUTE')"
        ),
        "public": await conn.fetchval(
            """
            SELECT EXISTS (
                SELECT 1 FROM information_schema.routine_privileges
                WHERE routine_schema='identity'
                  AND routine_name='reset_password'
                  AND grantee='PUBLIC'
                  AND privilege_type='EXECUTE'
            )
            """
        ),
        "authenticated": await conn.fetchval(
            "SELECT has_function_privilege('authenticated',"
            "'identity.reset_password(text,text)','EXECUTE')"
        ),
    }
    if (
        not reset_privileges["api"]
        or reset_privileges["public"]
        or reset_privileges["authenticated"]
    ):
        raise RuntimeError("reset_password EXECUTE privileges are not least-privileged")

    confirmation_constraints = "\n".join(
        row["definition"]
        for row in await conn.fetch(
            """
            SELECT pg_get_constraintdef(c.oid) AS definition
            FROM pg_constraint c
            WHERE c.conrelid='ledger.trade_fills'::regclass
              AND c.conname='fk_trade_fills_confirmed_by_tenant'
            """
        )
    )
    if not all(
        token in confirmation_constraints
        for token in ("tenant_id", "confirmed_by", "tenant_members")
    ):
        raise RuntimeError("trade fill confirmation actor is not tenant-bound")

    unique_event_link = await conn.fetchval(
        """
        SELECT COUNT(*)
        FROM pg_index index_entry
        JOIN pg_class relation ON relation.oid = index_entry.indexrelid
        WHERE relation.relname='uq_trade_fills_ledger_event'
          AND index_entry.indisunique AND index_entry.indisvalid
        """
    )
    if unique_event_link != 1:
        raise RuntimeError("trade fill ledger-event uniqueness index is missing")

    confirmation_policy = await conn.fetchval(
        """
        SELECT with_check
        FROM pg_policies
        WHERE schemaname='ledger' AND tablename='trade_fills'
          AND policyname='domain_api_update'
        """
    )
    if (
        not confirmation_policy
        or "confirmed_by = auth.uid()" not in confirmation_policy
    ):
        raise RuntimeError("trade fill confirmation policy does not bind auth.uid()")

    replay_table = await conn.fetchval(
        "SELECT to_regclass('workflow.wecom_callback_claims') IS NOT NULL"
    )
    replay_function = await conn.fetchval(
        """
        SELECT COUNT(*)
        FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname='workflow'
          AND p.proname='claim_wecom_callback'
          AND p.prosecdef
        """
    )
    if not replay_table or replay_function != 1:
        raise RuntimeError("WeCom callback replay guard is missing")

    market_hot_table = await conn.fetchval(
        "SELECT to_regclass('market.market_hot_snapshots') IS NOT NULL"
    )
    if not market_hot_table:
        raise RuntimeError("Worker-owned market-hot read model is missing")

    ownership_tables = {
        row["table_name"]: (row["relrowsecurity"], row["relforcerowsecurity"])
        for row in await conn.fetch(
            """
            SELECT c.relname AS table_name,
                   c.relrowsecurity, c.relforcerowsecurity
              FROM pg_class c
              JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE n.nspname = 'identity'
               AND c.relname = ANY($1::text[])
            """,
            ["platform_roles", "user_preferences", "account_members"],
        )
    }
    if set(ownership_tables) != {
        "platform_roles",
        "user_preferences",
        "account_members",
    } or any(not all(flags) for flags in ownership_tables.values()):
        raise RuntimeError(
            "tenant user account ownership tables or forced RLS are missing"
        )

    account_ownership_scope = await conn.fetchval(
        """
        SELECT COUNT(*)
          FROM information_schema.columns
         WHERE table_schema='identity' AND table_name='accounts'
           AND column_name='ownership_scope' AND is_nullable='NO'
        """
    )
    if account_ownership_scope != 1:
        raise RuntimeError("identity.accounts ownership_scope is missing or nullable")

    invitation_contract = "\n".join(
        row["definition"]
        for row in await conn.fetch(
            """
            SELECT pg_get_constraintdef(c.oid) AS definition
              FROM pg_constraint c
             WHERE c.conrelid='identity.invitations'::regclass
               AND c.conname IN (
                   'invitations_purpose_check',
                   'invitations_role_check',
                   'invitations_purpose_shape_check'
               )
            """
        )
    )
    if not all(
        token in invitation_contract
        for token in ("JOIN_TENANT", "CREATE_PERSONAL_TENANT", "OWNER")
    ):
        raise RuntimeError("personal tenant invitation shape constraints are missing")

    default_tenant_fk = await conn.fetchval(
        """
        SELECT COUNT(*)
          FROM pg_constraint c
         WHERE c.conrelid='identity.user_preferences'::regclass
           AND c.contype='f'
           AND c.confrelid='identity.tenant_members'::regclass
        """
    )
    if default_tenant_fk != 1:
        raise RuntimeError("default tenant preference is not membership-bound")

    report_subscription_columns = (
        "pre_market_report_enabled",
        "intraday_report_enabled",
        "fund_1430_report_enabled",
        "post_market_report_enabled",
    )
    subscription_columns = {
        row["column_name"]: (row["is_nullable"], row["column_default"])
        for row in await conn.fetch(
            """
            SELECT column_name, is_nullable, column_default
              FROM information_schema.columns
             WHERE table_schema='identity'
               AND table_name='user_preferences'
               AND column_name = ANY($1::text[])
            """,
            list(report_subscription_columns),
        )
    }
    subscription_privileges = {
        (role, privilege): bool(
            await conn.fetchval(
                "SELECT has_table_privilege($1, $2, $3)",
                role,
                "identity.user_preferences",
                privilege,
            )
        )
        for role in ("wealthsail_api", "authenticated", "public")
        for privilege in ("SELECT", "INSERT", "UPDATE")
    }
    subscription_shape_valid = set(subscription_columns) == set(
        report_subscription_columns
    ) and all(
        nullable == "NO" and str(default).lower() in {"true", "true::boolean"}
        for nullable, default in subscription_columns.values()
    )
    subscription_privileges_valid = (
        subscription_privileges[("wealthsail_api", "SELECT")]
        and subscription_privileges[("wealthsail_api", "INSERT")]
        and subscription_privileges[("wealthsail_api", "UPDATE")]
        and not any(
            allowed
            for (role, _privilege), allowed in subscription_privileges.items()
            if role != "wealthsail_api"
        )
    )
    if not subscription_shape_valid or not subscription_privileges_valid:
        raise RuntimeError(
            "report subscription preference boundary is missing or unsafe"
        )

    watchlist_columns = {
        row["column_name"]
        for row in await conn.fetch(
            """
            SELECT column_name
              FROM information_schema.columns
             WHERE table_schema='identity'
               AND table_name='watchlist'
            """
        )
    }
    watchlist_primary_key = await conn.fetchval(
        """
        SELECT array_agg(attribute.attname ORDER BY key_column.ordinality)
          FROM pg_constraint catalog_constraint
          JOIN LATERAL unnest(catalog_constraint.conkey) WITH ORDINALITY AS key_column(attnum, ordinality)
            ON TRUE
          JOIN pg_attribute attribute
            ON attribute.attrelid = catalog_constraint.conrelid
           AND attribute.attnum = key_column.attnum
         WHERE catalog_constraint.conrelid='identity.watchlist'::regclass
           AND catalog_constraint.contype='p'
        """
    )
    watchlist_rls_enabled = await conn.fetchval(
        """
        SELECT relrowsecurity
          FROM pg_class
         WHERE oid='identity.watchlist'::regclass
        """
    )
    watchlist_policies = {
        row["policyname"]: (
            row["cmd"],
            tuple(row["roles"]),
            row["qual"],
            row["with_check"],
        )
        for row in await conn.fetch(
            """
            SELECT policyname, cmd, roles, qual, with_check
              FROM pg_policies
             WHERE schemaname='identity'
               AND tablename='watchlist'
            """
        )
    }
    required_watchlist_policies = {
        "watchlist_self_select": ("SELECT", ("authenticated",), "qual"),
        "watchlist_self_insert": ("INSERT", ("authenticated",), "with_check"),
        "watchlist_self_delete": ("DELETE", ("authenticated",), "qual"),
        "watchlist_domain_api_select": ("SELECT", ("wealthsail_api",), "qual"),
        "watchlist_domain_api_insert": ("INSERT", ("wealthsail_api",), "with_check"),
        "watchlist_domain_api_delete": ("DELETE", ("wealthsail_api",), "qual"),
    }
    watchlist_policies_valid = set(watchlist_policies) == set(
        required_watchlist_policies
    )
    for name, (command, roles, expression_field) in required_watchlist_policies.items():
        policy = watchlist_policies.get(name)
        if policy is None:
            continue
        actual_command, actual_roles, qual, with_check = policy
        expression = qual if expression_field == "qual" else with_check
        watchlist_policies_valid = watchlist_policies_valid and (
            actual_command == command
            and actual_roles == roles
            and _watchlist_policy_has_required_ownership(
                str(expression or ""), actual_roles
            )
        )
    watchlist_privileges = {
        (role, privilege): bool(
            await conn.fetchval(
                "SELECT has_table_privilege($1, $2, $3)",
                role,
                "identity.watchlist",
                privilege,
            )
        )
        for role in ("wealthsail_api", "authenticated", "public")
        for privilege in ("SELECT", "INSERT", "DELETE", "UPDATE")
    }
    watchlist_privileges_valid = (
        all(
            watchlist_privileges[("wealthsail_api", privilege)]
            for privilege in ("SELECT", "INSERT", "DELETE")
        )
        and not watchlist_privileges[("wealthsail_api", "UPDATE")]
        and not any(
            allowed
            for (role, _privilege), allowed in watchlist_privileges.items()
            if role in ("authenticated", "public")
        )
    )
    if (
        watchlist_columns
        != {"user_id", "symbol", "asset_name", "asset_type", "added_at"}
        or watchlist_primary_key != ["user_id", "symbol"]
        or not watchlist_rls_enabled
        or not watchlist_policies_valid
        or not watchlist_privileges_valid
    ):
        raise RuntimeError("watchlist ownership boundary is missing or unsafe")

    split_report_columns = {
        row["column_name"]: (
            row["data_type"],
            row["is_nullable"],
            row["column_default"],
        )
        for row in await conn.fetch(
            """
            SELECT column_name, data_type, is_nullable, column_default
              FROM information_schema.columns
             WHERE table_schema='reporting'
               AND table_name='reports'
               AND column_name IN ('report_variant', 'audience_user_id')
            """
        )
    }
    split_report_constraints = {
        row["conname"]: (
            row["contype"],
            row["convalidated"],
            row["definition"],
        )
        for row in await conn.fetch(
            """
            SELECT conname, contype::text AS contype, convalidated,
                   pg_get_constraintdef(oid) AS definition
              FROM pg_constraint
             WHERE conrelid='reporting.reports'::regclass
               AND conname IN (
                   'reports_report_variant_check',
                   'reports_variant_audience_check',
                   'fk_reports_audience_profile',
                   'fk_reports_tenant_audience'
               )
            """
        )
    }
    variant_constraint = split_report_constraints.get("reports_report_variant_check")
    variant_audience_constraint = split_report_constraints.get(
        "reports_variant_audience_check"
    )
    audience_profile_constraint = split_report_constraints.get(
        "fk_reports_audience_profile"
    )
    audience_constraint = split_report_constraints.get("fk_reports_tenant_audience")

    def compact_contract(value: object) -> str:
        compact = str(value or "").lower().replace('"', "")
        compact = re.sub(r"::text\b", "", compact)
        return re.sub(r"[\s()]", "", compact)

    expected_variant_check = (
        "checkreport_variant=anyarray["
        "'standard','pre_market_macro','pre_market_personalized','intraday_alert']"
    )
    expected_audience_fk = (
        "foreignkeytenant_id,audience_user_idreferences"
        "identity.tenant_memberstenant_id,user_idondeleterestrict"
    )
    expected_audience_profile_fk = (
        "foreignkeyaudience_user_idreferencesidentity.profilesidondeleterestrict"
    )
    expected_variant_audience_check = (
        "checkreport_variant='standard'andaudience_user_idisnullor"
        "report_variant='pre_market_macro'andaudience_user_idisnullor"
        "report_variant='pre_market_personalized'and"
        "audience_user_idisnotnullor"
        "report_variant='intraday_alert'andaudience_user_idisnotnull"
    )
    old_report_uniqueness_exists = await conn.fetchval(
        """
        SELECT EXISTS (
            SELECT 1
              FROM pg_constraint
             WHERE conrelid='reporting.reports'::regclass
               AND conname=
                   'reports_tenant_id_trade_date_report_session_version_key'
        )
        """
    )
    report_variant_index = await conn.fetchval(
        """
        SELECT pg_get_indexdef(indexrelid)
          FROM pg_index
         WHERE indrelid='reporting.reports'::regclass
           AND indexrelid=
               to_regclass('reporting.uq_reports_variant_audience_version')
           AND indisunique
           AND indisvalid
        """
    )
    expected_report_variant_index = (
        "createuniqueindexuq_reports_variant_audience_versionon"
        "reporting.reportsusingbtreetenant_id,trade_date,report_session,"
        "report_variant,coalesceaudience_user_id,"
        "'00000000-0000-0000-0000-000000000000'::uuid,version"
    )
    split_report_shape_valid = (
        set(split_report_columns) == {"report_variant", "audience_user_id"}
        and split_report_columns["report_variant"][0:2] == ("text", "NO")
        and "standard" in str(split_report_columns["report_variant"][2] or "").lower()
        and split_report_columns["audience_user_id"][0:2] == ("uuid", "YES")
        and variant_constraint is not None
        and variant_constraint[0:2] == ("c", True)
        and compact_contract(variant_constraint[2]) == expected_variant_check
        and variant_audience_constraint is not None
        and variant_audience_constraint[0:2] == ("c", True)
        and compact_contract(variant_audience_constraint[2])
        == expected_variant_audience_check
        and audience_profile_constraint is not None
        and audience_profile_constraint[0:2] == ("f", True)
        and compact_contract(audience_profile_constraint[2])
        == expected_audience_profile_fk
        and audience_constraint is not None
        and audience_constraint[0:2] == ("f", True)
        and compact_contract(audience_constraint[2]) == expected_audience_fk
        and not old_report_uniqueness_exists
        and compact_contract(report_variant_index) == expected_report_variant_index
    )

    report_select_policies = {
        (row["tablename"], row["policyname"]): (
            tuple(row["roles"]),
            row["qual"],
        )
        for row in await conn.fetch(
            """
            SELECT tablename, policyname, roles, qual
              FROM pg_policies
             WHERE schemaname='reporting'
               AND tablename IN ('reports', 'report_items')
               AND cmd='SELECT'
            """
        )
    }
    required_report_select_policies = {
        ("reports", "reports_audience_select"): ("authenticated",),
        ("reports", "reports_audience_api_select"): ("wealthsail_api",),
        ("report_items", "report_items_audience_select"): ("authenticated",),
        ("report_items", "report_items_audience_api_select"): ("wealthsail_api",),
    }
    report_select_policies_valid = set(report_select_policies) == set(
        required_report_select_policies
    )
    for key, expected_roles in required_report_select_policies.items():
        actual = report_select_policies.get(key)
        if actual is None:
            continue
        actual_roles, expression = actual
        report_select_policies_valid = report_select_policies_valid and (
            actual_roles == expected_roles
            and _report_policy_has_required_audience(
                key[0], str(expression or ""), actual_roles
            )
        )

    reporting_schema_owner = await conn.fetchval(
        """
        SELECT pg_get_userbyid(namespace.nspowner)
          FROM pg_namespace namespace
         WHERE namespace.nspname='reporting'
        """
    )
    reporting_relation_owners = {
        row["relation_name"]: row["relation_owner"]
        for row in await conn.fetch(
            """
            SELECT relation.relname AS relation_name,
                   pg_get_userbyid(relation.relowner) AS relation_owner
              FROM pg_class relation
              JOIN pg_namespace namespace
                ON namespace.oid=relation.relnamespace
             WHERE namespace.nspname='reporting'
               AND relation.relname IN (
                   'reports', 'report_items', 'shared_pre_market_briefs'
               )
            """
        )
    }
    if not _reporting_relation_owners_are_safe(
        str(reporting_schema_owner) if reporting_schema_owner is not None else None,
        reporting_relation_owners,
    ):
        raise RuntimeError("reporting relation owner boundary is missing or unsafe")

    reporting_runtime_acl = {
        (
            row["table_name"],
            row["grantee"],
            row["privilege_type"],
            bool(row["is_grantable"]),
        )
        for row in await conn.fetch(
            """
            SELECT relation.relname AS table_name,
                   CASE
                       WHEN privilege.grantee=0 THEN 'PUBLIC'
                       ELSE grantee.rolname
                   END AS grantee,
                   privilege.privilege_type,
                   privilege.is_grantable
              FROM pg_class relation
              JOIN pg_namespace namespace
                ON namespace.oid=relation.relnamespace
              CROSS JOIN LATERAL aclexplode(
                  COALESCE(relation.relacl, acldefault('r', relation.relowner))
              ) privilege
              LEFT JOIN pg_roles grantee ON grantee.oid=privilege.grantee
             WHERE namespace.nspname='reporting'
               AND relation.relname IN (
                   'reports', 'report_items', 'shared_pre_market_briefs'
               )
               AND privilege.grantee <> relation.relowner
            """
        )
    }
    allowed_report_acl = {
        (table_name, role, privilege, False)
        for role, privileges in (
            ("authenticated", ("SELECT",)),
            ("wealthsail_api", ("SELECT", "INSERT")),
        )
        for table_name in ("reports", "report_items")
        for privilege in privileges
    }
    actual_report_acl = {
        grant
        for grant in reporting_runtime_acl
        if grant[0] in ("reports", "report_items")
    }
    if (
        not split_report_shape_valid
        or not report_select_policies_valid
        or not _acl_matches_allowlist(actual_report_acl, allowed_report_acl)
    ):
        raise RuntimeError("split pre-market report boundary is missing or unsafe")

    shared_pre_market_columns = {
        row["column_name"]: (
            row["data_type"],
            row["is_nullable"],
            row["character_maximum_length"],
        )
        for row in await conn.fetch(
            """
            SELECT column_name, data_type, is_nullable,
                   character_maximum_length
              FROM information_schema.columns
             WHERE table_schema='reporting'
               AND table_name='shared_pre_market_briefs'
            """
        )
    }
    shared_pre_market_constraints = {
        row["conname"]: row["definition"]
        for row in await conn.fetch(
            """
            SELECT conname, pg_get_constraintdef(oid) AS definition
              FROM pg_constraint
             WHERE conrelid=
                   to_regclass('reporting.shared_pre_market_briefs')
            """
        )
    }
    shared_pre_market_trigger = await conn.fetchrow(
        """
        SELECT trigger.tgenabled::text AS tgenabled,
               trigger.tgtype,
               pg_get_expr(trigger.tgqual, trigger.tgrelid) AS tgqual,
               function_namespace.nspname AS function_schema,
               proc.proname AS function_name,
               format_type(proc.prorettype, NULL) AS return_type,
               language.lanname AS language_name,
               proc.provolatile::text AS provolatile,
               proc.prosecdef,
               proc.pronargs,
               proc.proconfig,
               proc.prosrc
          FROM pg_trigger trigger
          JOIN pg_proc proc ON proc.oid=trigger.tgfoid
          JOIN pg_namespace function_namespace
            ON function_namespace.oid=proc.pronamespace
          JOIN pg_language language ON language.oid=proc.prolang
         WHERE trigger.tgrelid=
               to_regclass('reporting.shared_pre_market_briefs')
           AND trigger.tgname='protect_shared_pre_market_briefs_trigger'
           AND NOT trigger.tgisinternal
        """
    )
    allowed_shared_pre_market_acl = {
        ("shared_pre_market_briefs", role, privilege, False)
        for role in ("wealthsail_api", "wealthsail_worker")
        for privilege in ("SELECT", "INSERT")
    }
    actual_shared_pre_market_acl = {
        grant
        for grant in reporting_runtime_acl
        if grant[0] == "shared_pre_market_briefs"
    }
    shared_pre_market_privileges_valid = _acl_matches_allowlist(
        actual_shared_pre_market_acl, allowed_shared_pre_market_acl
    )
    expected_shared_pre_market_columns = {
        "id",
        "trade_date",
        "draft",
        "source_context",
        "context_hash",
        "quality_status",
        "generated_at",
        "created_at",
    }
    cache_contract = " ".join(shared_pre_market_constraints.values()).lower()
    shared_pre_market_shape_valid = (
        set(shared_pre_market_columns) == expected_shared_pre_market_columns
        and shared_pre_market_columns["draft"][0:2] == ("jsonb", "NO")
        and shared_pre_market_columns["source_context"][0:2] == ("jsonb", "NO")
        and _shared_pre_market_json_constraints_are_canonical(
            shared_pre_market_constraints
        )
        and shared_pre_market_columns["context_hash"] == ("character", "NO", 64)
        and shared_pre_market_columns["quality_status"][0:2] == ("text", "NO")
        and shared_pre_market_columns["generated_at"][0:2]
        == ("timestamp with time zone", "NO")
        and shared_pre_market_constraints.get("shared_pre_market_briefs_trade_date_key")
        == "UNIQUE (trade_date)"
        and "^[0-9a-f]{64}$" in cache_contract
        and all(
            token in cache_contract
            for token in ("fresh", "estimated", "stale", "unavailable")
        )
    )
    shared_pre_market_trigger_valid = _shared_pre_market_trigger_is_canonical(
        shared_pre_market_trigger
    )
    if (
        not shared_pre_market_shape_valid
        or not shared_pre_market_trigger_valid
        or not shared_pre_market_privileges_valid
    ):
        raise RuntimeError(
            "shared pre-market brief cache boundary is missing or unsafe"
        )

    browser_ownership_writes = await conn.fetchval(
        """
        SELECT COUNT(*)
          FROM information_schema.role_table_grants
         WHERE grantee='authenticated'
           AND table_schema='identity'
           AND table_name IN (
               'platform_roles', 'user_preferences', 'account_members'
           )
           AND privilege_type IN ('INSERT', 'UPDATE', 'DELETE')
        """
    )
    if browser_ownership_writes:
        raise RuntimeError("identity ownership tables expose browser writes")

    tenant_name_policy = await conn.fetchrow(
        """
        SELECT roles, qual, with_check
          FROM pg_policies
         WHERE schemaname='identity'
           AND tablename='tenants'
           AND policyname='domain_api_tenant_owner_update'
           AND cmd='UPDATE'
        """
    )
    tenant_name_policy_text = (
        " ".join(
            (
                str(tenant_name_policy["qual"] or ""),
                str(tenant_name_policy["with_check"] or ""),
            )
        )
        if tenant_name_policy
        else ""
    )
    if (
        tenant_name_policy is None
        or "wealthsail_api" not in tenant_name_policy["roles"]
        or "has_tenant_role" not in tenant_name_policy_text
        or "OWNER" not in tenant_name_policy_text
    ):
        raise RuntimeError("tenant name update policy is missing or not owner-scoped")

    tenant_name_privileges = {
        "api_name": await conn.fetchval(
            "SELECT has_column_privilege('wealthsail_api','identity.tenants','name','UPDATE')"
        ),
        "api_updated_at": await conn.fetchval(
            "SELECT has_column_privilege('wealthsail_api','identity.tenants','updated_at','UPDATE')"
        ),
        "api_status_denied": not await conn.fetchval(
            "SELECT has_column_privilege('wealthsail_api','identity.tenants','status','UPDATE')"
        ),
        "api_currency_denied": not await conn.fetchval(
            "SELECT has_column_privilege('wealthsail_api','identity.tenants','base_currency','UPDATE')"
        ),
        "browser_name_denied": not await conn.fetchval(
            "SELECT has_column_privilege('authenticated','identity.tenants','name','UPDATE')"
        ),
    }
    invalid_tenant_name_privileges = [
        name for name, allowed in tenant_name_privileges.items() if not allowed
    ]
    if invalid_tenant_name_privileges:
        raise RuntimeError(
            "tenant name column privileges are missing or too broad: "
            + ", ".join(invalid_tenant_name_privileges)
        )

    platform_invitation_function = await conn.fetchrow(
        """
        SELECT p.prosecdef,
               COALESCE(
                   p.proconfig @> ARRAY['search_path=identity, pg_temp'], false
               ) AS fixed_search_path,
               has_function_privilege(
                   'wealthsail_api',
                   'identity.create_personal_tenant_invitation(uuid,text,text,text,timestamptz)',
                   'EXECUTE'
               ) AS api_can_execute,
               has_function_privilege(
                   'authenticated',
                   'identity.create_personal_tenant_invitation(uuid,text,text,text,timestamptz)',
                   'EXECUTE'
               ) AS browser_can_execute,
               has_function_privilege(
                   'wealthsail_api',
                   'identity.is_platform_admin(uuid)',
                   'EXECUTE'
               ) AS api_can_probe_platform_roles
          FROM pg_proc p
         WHERE p.oid =
               'identity.create_personal_tenant_invitation(uuid,text,text,text,timestamptz)'::regprocedure
        """
    )
    if (
        platform_invitation_function is None
        or not platform_invitation_function["prosecdef"]
        or not platform_invitation_function["fixed_search_path"]
        or not platform_invitation_function["api_can_execute"]
        or platform_invitation_function["browser_can_execute"]
        or platform_invitation_function["api_can_probe_platform_roles"]
    ):
        raise RuntimeError(
            "platform personal-tenant invitation privilege boundary is invalid"
        )

    personal_tenant_acceptance = await conn.fetchrow(
        """
        SELECT p.prosecdef,
               pg_get_functiondef(p.oid) AS definition,
               has_table_privilege(
                   pg_get_userbyid(p.proowner), 'workflow.jobs', 'INSERT'
               ) AS function_owner_can_insert,
               has_table_privilege(
                   'wealthsail_api', 'workflow.jobs', 'INSERT'
               ) AS api_can_insert_jobs,
               has_table_privilege(
                   'authenticated', 'workflow.jobs', 'INSERT'
               ) AS browser_can_insert_jobs
          FROM pg_proc p
         WHERE p.oid =
               'identity.accept_invitation(text,text,text,text)'::regprocedure
        """
    )
    required_personal_schedule_tokens = (
        "IF v_inv.purpose = 'CREATE_PERSONAL_TENANT' THEN",
        "INSERT INTO workflow.jobs",
        "'PRE_MARKET'",
        "'INTRADAY'",
        "'FUND_1430'",
        "'POST_MARKET'",
    )
    if personal_tenant_acceptance is None:
        raise RuntimeError(
            "personal tenant report schedule initialization is missing or unsafe: "
            "function_missing=true"
        )
    personal_schedule_definition = str(personal_tenant_acceptance["definition"] or "")
    missing_personal_schedule_tokens = [
        token
        for token in required_personal_schedule_tokens
        if token not in personal_schedule_definition
    ]
    invalid_personal_schedule_contracts = []
    if not personal_tenant_acceptance["prosecdef"]:
        invalid_personal_schedule_contracts.append("security_definer=false")
    if not personal_tenant_acceptance["function_owner_can_insert"]:
        invalid_personal_schedule_contracts.append("function_owner_can_insert=false")
    if personal_tenant_acceptance["api_can_insert_jobs"]:
        invalid_personal_schedule_contracts.append("api_can_insert_jobs=true")
    if personal_tenant_acceptance["browser_can_insert_jobs"]:
        invalid_personal_schedule_contracts.append("browser_can_insert_jobs=true")
    if missing_personal_schedule_tokens:
        invalid_personal_schedule_contracts.append(
            "missing_definition_tokens=" + repr(missing_personal_schedule_tokens)
        )
    if invalid_personal_schedule_contracts:
        raise RuntimeError(
            "personal tenant report schedule initialization is missing or unsafe: "
            + ", ".join(invalid_personal_schedule_contracts)
        )

    report_job_session_constraint = await conn.fetchval(
        """
        SELECT pg_get_constraintdef(c.oid)
          FROM pg_constraint c
         WHERE c.conrelid = 'workflow.jobs'::regclass
           AND c.conname = 'uq_jobs_tenant_report_session'
           AND c.contype = 'u'
           AND c.convalidated
        """
    )
    if report_job_session_constraint != "UNIQUE (tenant_id, report_session)":
        raise RuntimeError(
            "report job session uniqueness constraint is missing or unsafe"
        )

    shared_market_brief_boundary = await conn.fetchrow(
        """
        WITH boundary AS (
            SELECT to_regclass('reporting.shared_market_briefs') AS relation_id
        )
        SELECT relation_id IS NOT NULL AS table_exists,
               CASE WHEN relation_id IS NOT NULL THEN has_table_privilege(
                   'wealthsail_api', relation_id, 'SELECT'
               ) ELSE FALSE END AS api_can_select,
               CASE WHEN relation_id IS NOT NULL THEN has_table_privilege(
                   'wealthsail_api', relation_id, 'INSERT'
               ) ELSE FALSE END AS api_can_insert,
               CASE WHEN relation_id IS NOT NULL THEN has_table_privilege(
                   'wealthsail_worker', relation_id, 'SELECT'
               ) ELSE FALSE END AS worker_can_select,
               CASE WHEN relation_id IS NOT NULL THEN has_table_privilege(
                   'wealthsail_worker', relation_id, 'INSERT'
               ) ELSE FALSE END AS worker_can_insert,
               CASE WHEN relation_id IS NOT NULL THEN NOT has_table_privilege(
                   'wealthsail_api', relation_id, 'UPDATE'
               ) ELSE FALSE END AS api_cannot_update,
               CASE WHEN relation_id IS NOT NULL THEN NOT has_table_privilege(
                   'wealthsail_api', relation_id, 'DELETE'
               ) ELSE FALSE END AS api_cannot_delete,
               CASE WHEN relation_id IS NOT NULL THEN NOT has_table_privilege(
                   'wealthsail_worker', relation_id, 'UPDATE'
               ) ELSE FALSE END AS worker_cannot_update,
               CASE WHEN relation_id IS NOT NULL THEN NOT has_table_privilege(
                   'wealthsail_worker', relation_id, 'DELETE'
               ) ELSE FALSE END AS worker_cannot_delete,
               CASE WHEN relation_id IS NOT NULL THEN NOT has_table_privilege(
                   'authenticated', relation_id, 'SELECT'
               ) ELSE FALSE END AS browser_cannot_select,
               CASE WHEN relation_id IS NOT NULL THEN NOT has_table_privilege(
                   'authenticated', relation_id, 'INSERT'
               ) ELSE FALSE END AS browser_cannot_insert,
               EXISTS (
                   SELECT 1 FROM pg_trigger
                    WHERE tgrelid = relation_id
                      AND tgname = 'protect_shared_market_briefs_trigger'
                      AND NOT tgisinternal
               ) AS append_only_trigger_exists
          FROM boundary
        """
    )
    if shared_market_brief_boundary is None or not all(
        shared_market_brief_boundary.values()
    ):
        raise RuntimeError("shared market brief cache boundary is missing or unsafe")

    data_source_type_contract = await conn.fetchval(
        """
        SELECT pg_get_constraintdef(c.oid)
          FROM pg_constraint c
         WHERE c.conrelid='reference.data_sources'::regclass
           AND c.conname='data_sources_source_type_check'
        """
    )
    fund_nav_source_drift = await conn.fetchval(
        """
        SELECT COUNT(*)
          FROM reference.data_sources
         WHERE name IN ('TiantianFund-EastMoney', 'WealthSail-Fund-Estimator')
           AND source_type <> 'FUND_NAV'
        """
    )
    if (
        not data_source_type_contract
        or "FUND_NAV" not in data_source_type_contract
        or "PUBLIC_API" in data_source_type_contract
        or fund_nav_source_drift
    ):
        raise RuntimeError("fund NAV data source type alignment is missing")

    holding_start_boundary = await conn.fetchrow(
        """
        WITH boundary AS (
            SELECT to_regclass(
                'ledger.position_holding_start_decisions'
            ) AS relation_id
        )
        SELECT relation_id IS NOT NULL AS table_exists,
               COALESCE((
                   SELECT relrowsecurity AND relforcerowsecurity
                     FROM pg_class WHERE oid = relation_id
               ), FALSE) AS forced_rls_exists,
               EXISTS (
                   SELECT 1 FROM pg_trigger
                    WHERE tgrelid = relation_id
                      AND tgname = 'protect_holding_start_decisions_trigger'
                      AND NOT tgisinternal
               ) AS append_only_trigger_exists,
               CASE WHEN relation_id IS NOT NULL THEN has_table_privilege(
                   'wealthsail_api', relation_id, 'INSERT'
               ) ELSE FALSE END AS api_can_insert_holding_start_decision,
               CASE WHEN relation_id IS NOT NULL THEN has_table_privilege(
                   'wealthsail_api', relation_id, 'UPDATE'
               ) ELSE TRUE END AS api_can_update_holding_start_decision,
               CASE WHEN relation_id IS NOT NULL THEN has_table_privilege(
                   'wealthsail_api', relation_id, 'DELETE'
               ) ELSE TRUE END AS api_can_delete_holding_start_decision,
               CASE WHEN relation_id IS NOT NULL THEN has_table_privilege(
                   'authenticated', relation_id, 'SELECT'
               ) ELSE TRUE END AS browser_can_read_holding_start_decision,
               CASE WHEN relation_id IS NOT NULL THEN has_table_privilege(
                   'wealthsail_worker', relation_id, 'SELECT'
               ) ELSE FALSE END AS worker_can_read_holding_start_decision,
               EXISTS (
                   SELECT 1 FROM pg_policies
                    WHERE schemaname = 'ledger'
                      AND tablename = 'position_holding_start_decisions'
                      AND policyname = 'holding_start_decisions_api_select'
                      AND cmd = 'SELECT'
                      AND roles = ARRAY['wealthsail_api']::name[]
               ) AS api_select_policy_exists,
               EXISTS (
                   SELECT 1 FROM pg_policies
                    WHERE schemaname = 'ledger'
                      AND tablename = 'position_holding_start_decisions'
                      AND policyname = 'holding_start_decisions_api_insert'
                      AND cmd = 'INSERT'
                      AND roles = ARRAY['wealthsail_api']::name[]
               ) AS api_insert_policy_exists
          FROM boundary
        """
    )
    if (
        holding_start_boundary is None
        or not holding_start_boundary["table_exists"]
        or not holding_start_boundary["forced_rls_exists"]
        or not holding_start_boundary["append_only_trigger_exists"]
        or not holding_start_boundary["api_can_insert_holding_start_decision"]
        or holding_start_boundary["api_can_update_holding_start_decision"]
        or holding_start_boundary["api_can_delete_holding_start_decision"]
        or holding_start_boundary["browser_can_read_holding_start_decision"]
        or not holding_start_boundary["worker_can_read_holding_start_decision"]
        or not holding_start_boundary["api_select_policy_exists"]
        or not holding_start_boundary["api_insert_policy_exists"]
    ):
        raise RuntimeError(
            "post-import holding-start decision boundary is missing or unsafe"
        )

    worker_projection_boundary = await conn.fetchrow(
        """
        SELECT has_table_privilege(
                   'wealthsail_worker', 'identity.accounts', 'SELECT'
               ) AS worker_can_read_accounts,
               has_table_privilege(
                   'wealthsail_worker', 'ledger.position_snapshots', 'INSERT'
               ) AS worker_can_insert_positions,
               has_table_privilege(
                   'wealthsail_worker', 'ledger.position_snapshots', 'DELETE'
               ) AS worker_can_delete_positions,
               has_column_privilege(
                   'wealthsail_worker', 'ledger.position_snapshots',
                   'market_price', 'UPDATE'
               ) AS worker_can_update_position_prices,
               NOT has_column_privilege(
                   'wealthsail_worker', 'ledger.position_snapshots',
                   'quantity', 'UPDATE'
               ) AS worker_cannot_update_position_facts,
               has_table_privilege(
                   'wealthsail_worker', 'ledger.account_nav_snapshots', 'INSERT'
               ) AS worker_can_insert_account_nav,
               has_column_privilege(
                   'wealthsail_worker', 'ledger.account_nav_snapshots',
                   'known_value', 'UPDATE'
               ) AS worker_can_update_account_nav,
               NOT has_column_privilege(
                   'wealthsail_worker', 'ledger.account_nav_snapshots',
                   'tenant_id', 'UPDATE'
               ) AS worker_cannot_reassign_account_nav,
               EXISTS (
                   SELECT 1 FROM information_schema.columns
                    WHERE table_schema = 'ledger'
                      AND table_name = 'position_holding_start_decisions'
                      AND column_name = 'recalculation_required'
                      AND data_type = 'boolean'
                      AND is_nullable = 'NO'
                      AND column_default ILIKE '%true%'
               ) AS confirmation_mode_exists,
               EXISTS (
                   SELECT 1 FROM information_schema.columns
                    WHERE table_schema = 'ledger'
                      AND table_name = 'position_holding_start_decisions'
                      AND column_name = 'previous_started_on'
                      AND data_type = 'date'
                      AND is_nullable = 'YES'
               ) AS previous_start_exists
        """
    )
    if (
        worker_projection_boundary is None
        or not worker_projection_boundary["worker_can_read_accounts"]
        or not worker_projection_boundary["worker_can_insert_positions"]
        or not worker_projection_boundary["worker_can_delete_positions"]
        or not worker_projection_boundary["worker_can_update_position_prices"]
        or not worker_projection_boundary["worker_cannot_update_position_facts"]
        or not worker_projection_boundary["worker_can_insert_account_nav"]
        or not worker_projection_boundary["worker_can_update_account_nav"]
        or not worker_projection_boundary["worker_cannot_reassign_account_nav"]
        or not worker_projection_boundary["confirmation_mode_exists"]
        or not worker_projection_boundary["previous_start_exists"]
    ):
        raise RuntimeError(
            "worker valuation projection or holding confirmation boundary is missing"
        )

    performance_baseline_boundary = await conn.fetchrow(
        """
        WITH boundary AS (
            SELECT to_regclass(
                'ledger.account_performance_baselines'
            ) AS relation_id
        )
        SELECT relation_id IS NOT NULL AS table_exists,
               COALESCE((
                   SELECT relrowsecurity AND relforcerowsecurity
                     FROM pg_class WHERE oid = relation_id
               ), FALSE) AS forced_rls_exists,
               EXISTS (
                   SELECT 1 FROM pg_trigger
                    WHERE tgrelid = 'ledger.account_nav_snapshots'::regclass
                      AND tgname =
                          'initialize_account_performance_baseline_trigger'
                      AND NOT tgisinternal
               ) AS initialize_account_performance_baseline_trigger,
               EXISTS (
                   SELECT 1 FROM pg_trigger
                    WHERE tgrelid = relation_id
                      AND tgname =
                          'protect_account_performance_baselines_trigger'
                      AND NOT tgisinternal
               ) AS append_only_trigger_exists,
               CASE WHEN relation_id IS NOT NULL THEN has_table_privilege(
                   'wealthsail_api', relation_id, 'SELECT'
               ) ELSE FALSE END AS api_can_read_performance_baselines,
               CASE WHEN relation_id IS NOT NULL THEN has_table_privilege(
                   'wealthsail_api', relation_id, 'INSERT'
               ) ELSE FALSE END AS api_can_insert_performance_baselines,
               CASE WHEN relation_id IS NOT NULL THEN NOT has_table_privilege(
                   'wealthsail_api', relation_id, 'UPDATE'
               ) ELSE FALSE END AS api_cannot_update_performance_baselines,
               CASE WHEN relation_id IS NOT NULL THEN NOT has_table_privilege(
                   'authenticated', relation_id, 'SELECT'
               ) ELSE FALSE END AS browser_cannot_read_performance_baselines,
               CASE WHEN relation_id IS NOT NULL THEN NOT has_table_privilege(
                   'wealthsail_worker', relation_id, 'INSERT'
               ) ELSE FALSE END AS worker_cannot_insert_performance_baselines,
               EXISTS (
                   SELECT 1 FROM pg_policies
                    WHERE schemaname = 'ledger'
                      AND tablename = 'account_performance_baselines'
                      AND policyname = 'performance_baselines_api_select'
                      AND cmd = 'SELECT'
                      AND roles = ARRAY['wealthsail_api']::name[]
               ) AS api_select_policy_exists,
               EXISTS (
                   SELECT 1 FROM pg_policies
                    WHERE schemaname = 'ledger'
                      AND tablename = 'account_performance_baselines'
                      AND policyname = 'performance_baselines_api_insert'
                      AND cmd = 'INSERT'
                      AND roles = ARRAY['wealthsail_api']::name[]
               ) AS api_insert_policy_exists
          FROM boundary
        """
    )
    if (
        performance_baseline_boundary is None
        or not performance_baseline_boundary["table_exists"]
        or not performance_baseline_boundary["forced_rls_exists"]
        or not performance_baseline_boundary[
            "initialize_account_performance_baseline_trigger"
        ]
        or not performance_baseline_boundary["append_only_trigger_exists"]
        or not performance_baseline_boundary["api_can_read_performance_baselines"]
        or not performance_baseline_boundary["api_can_insert_performance_baselines"]
        or not performance_baseline_boundary["api_cannot_update_performance_baselines"]
        or not performance_baseline_boundary[
            "browser_cannot_read_performance_baselines"
        ]
        or not performance_baseline_boundary[
            "worker_cannot_insert_performance_baselines"
        ]
        or not performance_baseline_boundary["api_select_policy_exists"]
        or not performance_baseline_boundary["api_insert_policy_exists"]
    ):
        raise RuntimeError("account performance baseline boundary is missing or unsafe")

    privilege_checks = {
        "worker_snapshot_insert": await conn.fetchval(
            "SELECT has_table_privilege('wealthsail_worker','market.source_snapshots','INSERT')"
        ),
        "worker_observation_insert": await conn.fetchval(
            "SELECT has_table_privilege('wealthsail_worker','market.market_observations','INSERT')"
        ),
        "api_projection_delete": await conn.fetchval(
            "SELECT has_table_privilege('wealthsail_api','ledger.position_snapshots','DELETE')"
        ),
        "api_known_value_update": await conn.fetchval(
            """
            SELECT has_column_privilege(
                'wealthsail_api','ledger.account_nav_snapshots','known_value','UPDATE'
            )
            """
        ),
        "api_market_hot_select": await conn.fetchval(
            "SELECT has_table_privilege('wealthsail_api',"
            "'market.market_hot_snapshots','SELECT')"
        ),
        "worker_market_hot_insert": await conn.fetchval(
            "SELECT has_table_privilege('wealthsail_worker',"
            "'market.market_hot_snapshots','INSERT')"
        ),
        "api_outbox_select": await conn.fetchval(
            "SELECT has_any_column_privilege('wealthsail_api',"
            "'workflow.outbox','SELECT')"
        ),
        "browser_market_hot_select": not await conn.fetchval(
            "SELECT has_table_privilege('authenticated',"
            "'market.market_hot_snapshots','SELECT')"
        ),
    }
    missing = [name for name, allowed in privilege_checks.items() if not allowed]
    if missing:
        raise RuntimeError(f"runtime role privileges missing: {', '.join(missing)}")

    daily_tables = (
        "research.daily_research_runs",
        "research.daily_research_results",
        "market.fund_research_nav_histories",
        "market.fund_nav_chart_histories",
    )
    for table in daily_tables:
        if not await conn.fetchval("SELECT to_regclass($1)", table):
            raise RuntimeError("daily research boundary is missing or unsafe")
        for role in ("wealthsail_api", "wealthsail_worker", "authenticated"):
            for privilege in (
                "SELECT",
                "INSERT",
                "UPDATE",
                "DELETE",
                "TRUNCATE",
                "REFERENCES",
                "TRIGGER",
            ):
                expected = (
                    privilege == "SELECT"
                    and role != "authenticated"
                    or (role == "wealthsail_worker" and privilege == "INSERT")
                )
                actual = await conn.fetchval(
                    "SELECT has_table_privilege($1,$2,$3)", role, table, privilege
                )
                if actual != expected:
                    raise RuntimeError("daily research boundary is missing or unsafe")
        if await conn.fetchval(
            "SELECT EXISTS(SELECT 1 FROM pg_class c,aclexplode(c.relacl) a WHERE c.oid=$1::regclass AND a.grantee=0)",
            table,
        ):
            raise RuntimeError("daily research boundary is missing or unsafe")
    if await conn.fetchval(
        "SELECT EXISTS(SELECT 1 FROM public.wealthsail_schema_migrations WHERE version=98)"
    ):
        safe_industry_metadata = await conn.fetchval(
            """SELECT EXISTS(SELECT 1 FROM information_schema.columns
            WHERE table_schema='research' AND table_name='daily_research_results'
              AND column_name='failure_industry_codes' AND is_nullable='YES'
              AND data_type='ARRAY' AND udt_name='_text') AND
            (SELECT count(*)=2 FROM pg_constraint
             WHERE conrelid='research.daily_research_results'::regclass AND convalidated
               AND conname IN ('daily_research_failure_industry_codes_check',
                               'daily_research_ready_industry_codes_check'))"""
        )
        if not safe_industry_metadata:
            raise RuntimeError("daily research industry diagnostic boundary is missing or unsafe")
    if await conn.fetchval(
        "SELECT EXISTS(SELECT 1 FROM public.wealthsail_schema_migrations WHERE version=99)"
    ):
        for table in ("research.research_validation_artifacts", "research.research_validation_records"):
            if not await conn.fetchval(
                "SELECT relrowsecurity AND relforcerowsecurity FROM pg_class WHERE oid=to_regclass($1)", table
            ):
                raise RuntimeError("research acceptance RLS boundary is missing or unsafe")
            for role in ("wealthsail_api", "wealthsail_worker", "authenticated"):
                for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"):
                    expected = role == "wealthsail_worker" and privilege in {"SELECT", "INSERT"}
                    if await conn.fetchval("SELECT has_table_privilege($1,$2,$3)", role, table, privilege) != expected:
                        raise RuntimeError("research acceptance raw privilege boundary is missing or unsafe")
            if await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM pg_class c,aclexplode(c.relacl) a WHERE c.oid=$1::regclass AND a.grantee=0)", table
            ):
                raise RuntimeError("research acceptance exposes PUBLIC privileges")
        for column, allowed in (("summary", True), ("outcome", False)):
            if await conn.fetchval(
                "SELECT has_column_privilege('wealthsail_api','research.research_validation_records',$1,'SELECT')", column
            ) != allowed:
                raise RuntimeError("research acceptance summary projection is missing or unsafe")
        for function in ("research.read_validation_artifacts_admin(uuid,boolean)", "research.read_validation_outcome_admin(uuid)"):
            for role in ("wealthsail_api", "wealthsail_worker", "authenticated"):
                if await conn.fetchval("SELECT has_function_privilege($1,$2,'EXECUTE')", role, function) != (role == "wealthsail_api"):
                    raise RuntimeError("research acceptance administrator function grant is unsafe")
            if not await conn.fetchval(
                "SELECT prosecdef AND 'search_path=pg_catalog'=ANY(proconfig) FROM pg_proc WHERE oid=$1::regprocedure", function
            ):
                raise RuntimeError("research acceptance administrator function is missing or unsafe")
    if await conn.fetchval(
        "SELECT EXISTS(SELECT 1 FROM public.wealthsail_schema_migrations WHERE version=100)"
    ):
        for table in ("research.research_validation_archive_queue", "research.research_validation_replay_attempts"):
            if not await conn.fetchval("SELECT relrowsecurity AND relforcerowsecurity FROM pg_class WHERE oid=to_regclass($1)", table):
                raise RuntimeError("research acceptance recovery RLS boundary is missing or unsafe")
            for role in ("wealthsail_api", "wealthsail_worker", "authenticated"):
                for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"):
                    expected = (table.endswith("archive_queue") and role == "wealthsail_worker" and privilege in {"SELECT", "INSERT"}) or (table.endswith("replay_attempts") and role == "wealthsail_api" and privilege == "SELECT")
                    if await conn.fetchval("SELECT has_table_privilege($1,$2,$3)", role, table, privilege) != expected:
                        raise RuntimeError("research acceptance recovery privilege boundary is missing or unsafe")
            if await conn.fetchval("SELECT EXISTS(SELECT 1 FROM pg_class c,aclexplode(c.relacl) a WHERE c.oid=$1::regclass AND a.grantee=0)", table):
                raise RuntimeError("research acceptance recovery exposes PUBLIC privileges")
        for role, column, privilege, allowed in (
            ("wealthsail_api", "frozen_bundle", "SELECT", False),
            ("wealthsail_api", "safe_summary", "SELECT", True),
            ("wealthsail_worker", "frozen_bundle", "UPDATE", False),
            ("wealthsail_worker", "safe_summary", "UPDATE", False),
            ("wealthsail_worker", "status", "UPDATE", True),
        ):
            if await conn.fetchval("SELECT has_column_privilege($1,'research.research_validation_archive_queue',$2,$3)", role, column, privilege) != allowed:
                raise RuntimeError("research acceptance frozen recovery projection is missing or unsafe")
        for function in ("research.read_validation_archive_outcome_admin(uuid)", "research.reserve_validation_replay(uuid,uuid,text)", "research.finish_validation_replay(uuid,text,uuid,text)"):
            for role in ("wealthsail_api", "wealthsail_worker", "authenticated"):
                if await conn.fetchval("SELECT has_function_privilege($1,$2,'EXECUTE')", role, function) != (role == "wealthsail_api"):
                    raise RuntimeError("research acceptance replay function grant is unsafe")
            if not await conn.fetchval("SELECT prosecdef AND 'search_path=pg_catalog'=ANY(proconfig) FROM pg_proc WHERE oid=$1::regprocedure", function):
                raise RuntimeError("research acceptance replay function is missing or unsafe")
    if await conn.fetchval("SELECT EXISTS(SELECT 1 FROM public.wealthsail_schema_migrations WHERE version=101)"):
        for table in ("research.research_history_repair_derivations", "research.research_history_repair_events", "research.research_history_repair_attempts"):
            if not await conn.fetchval("SELECT relrowsecurity AND relforcerowsecurity FROM pg_class WHERE oid=to_regclass($1)", table):
                raise RuntimeError("history repair RLS boundary is missing or unsafe")
            for role in ("wealthsail_api", "wealthsail_worker", "authenticated"):
                for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"):
                    if await conn.fetchval("SELECT has_any_column_privilege($1,$2,$3)", role, table, privilege) if privilege in {"SELECT", "INSERT", "UPDATE", "REFERENCES"} else await conn.fetchval("SELECT has_table_privilege($1,$2,$3)", role, table, privilege):
                        raise RuntimeError("history repair runtime privilege boundary is unsafe")
            if await conn.fetchval("SELECT EXISTS(SELECT 1 FROM pg_class c,aclexplode(c.relacl) a WHERE c.oid=$1::regclass AND a.grantee=0)", table):
                raise RuntimeError("history repair exposes PUBLIC privileges")
        for function in ("research.history_repair_source_admin(uuid)", "research.try_history_repair_locks(uuid)", "research.reserve_history_repair(uuid,uuid,text)", "research.finish_history_repair_failure(uuid,text)", "research.save_history_repair(uuid,jsonb,jsonb,text)", "research.read_history_repair(uuid,boolean)", "research.list_history_repairs(uuid,boolean,integer)", "research.record_history_repair_event(uuid,uuid,text)"):
            for role in ("wealthsail_api", "wealthsail_worker", "authenticated"):
                if await conn.fetchval("SELECT has_function_privilege($1,$2,'EXECUTE')", role, function) != (role == "wealthsail_api"):
                    raise RuntimeError("history repair function grant is unsafe")
            if not await conn.fetchval("SELECT prosecdef AND 'search_path=pg_catalog'=ANY(proconfig) FROM pg_proc WHERE oid=$1::regprocedure", function):
                raise RuntimeError("history repair function is missing or unsafe")
        for role in ("wealthsail_api", "wealthsail_worker", "authenticated"):
            if await conn.fetchval("SELECT has_function_privilege($1,'research.validation_combined_budget(uuid,uuid)','EXECUTE')", role):
                raise RuntimeError("history repair combined budget exposes private metadata")
    if await conn.fetchval("SELECT EXISTS(SELECT 1 FROM public.wealthsail_schema_migrations WHERE version=102)"):
        for table in ("research.research_topic_snapshots", "research.research_topic_entries"):
            if not await conn.fetchval("SELECT relrowsecurity AND relforcerowsecurity FROM pg_class WHERE oid=to_regclass($1)", table):
                raise RuntimeError("research topic RLS boundary is missing or unsafe")
            for role in ("wealthsail_api", "wealthsail_worker", "authenticated"):
                for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"):
                    observed = await conn.fetchval("SELECT has_any_column_privilege($1,$2,$3)", role, table, privilege) if privilege in {"SELECT", "INSERT", "UPDATE", "REFERENCES"} else await conn.fetchval("SELECT has_table_privilege($1,$2,$3)", role, table, privilege)
                    if observed != (privilege == "SELECT" and role != "authenticated"):
                        raise RuntimeError("research topic runtime privilege boundary is unsafe")
            if await conn.fetchval("SELECT EXISTS(SELECT 1 FROM pg_class c,aclexplode(c.relacl) a WHERE c.oid=$1::regclass AND a.grantee=0)", table):
                raise RuntimeError("research topic exposes PUBLIC privileges")
        function = "research.save_topic_registry(uuid,jsonb)"
        for role in ("wealthsail_api", "wealthsail_worker", "authenticated"):
            if await conn.fetchval("SELECT has_function_privilege($1,$2,'EXECUTE')", role, function) != (role == "wealthsail_worker"):
                raise RuntimeError("research topic writer grant is unsafe")
        if not await conn.fetchval("SELECT prosecdef AND 'search_path=pg_catalog'=ANY(proconfig) FROM pg_proc WHERE oid=$1::regprocedure", function):
            raise RuntimeError("research topic writer is missing or unsafe")
    nav_job_constraint = await conn.fetchval(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid='workflow.job_runs'::regclass AND conname='job_runs_job_type_check'"
    )
    if (
        not nav_job_constraint
        or "FUND_UNIT_NAV_HISTORY_FETCH" not in nav_job_constraint
    ):
        raise RuntimeError("fund NAV chart job contract is missing or unsafe")
    # 085 replaces daily_research_runs_slot_date_key with a scheduled-only index.
    for table, constraint in (
        ("research.daily_research_results", "daily_research_results_pkey"),
    ):
        if not await conn.fetchval(
            "SELECT EXISTS(SELECT 1 FROM pg_constraint WHERE conrelid=$1::regclass AND conname=$2 AND contype IN ('p','u'))",
            table,
            constraint,
        ):
            raise RuntimeError("daily research boundary is missing or unsafe")

    for table, index, column, mode in (
        (
            "research.daily_research_runs",
            "daily_research_scheduled_slot",
            "slot_date",
            "SCHEDULED",
        ),
        (
            "research.daily_research_runs",
            "daily_research_debug_request",
            "debug_request_id",
            "DEBUG",
        ),
        (
            "market.alpha_public_batches",
            "alpha_public_scheduled_slot",
            "run_date",
            "SCHEDULED",
        ),
        (
            "market.alpha_public_batches",
            "alpha_public_debug_request",
            "debug_request_id",
            "DEBUG",
        ),
    ):
        row = await conn.fetchrow(
            """SELECT i.indisunique,pg_get_indexdef(i.indexrelid) AS definition,
            pg_get_expr(i.indpred,i.indrelid) AS predicate
            FROM pg_index i WHERE i.indrelid=$1::regclass AND i.indexrelid=to_regclass($2)""",
            table,
            table.split(".")[0] + "." + index,
        )
        if (
            not row
            or not row["indisunique"]
            or f"({column})" not in row["definition"]
            or row["predicate"] != f"(run_mode = '{mode}'::text)"
        ):
            raise RuntimeError(
                "debug research slot identity boundary is missing or unsafe"
            )
    for constraint in (
        "daily_research_mode_request",
        "daily_research_debug_source_required",
        "daily_research_debug_source_identity",
    ):
        if not await conn.fetchval(
            "SELECT EXISTS(SELECT 1 FROM pg_constraint WHERE conrelid='research.daily_research_runs'::regclass AND conname=$1 AND convalidated)",
            constraint,
        ):
            raise RuntimeError(
                "debug research source identity boundary is missing or unsafe"
            )
    queue_table = "research.daily_research_refresh_requests"
    safe = await conn.fetchval(
        """SELECT c.relrowsecurity AND c.relforcerowsecurity AND
        EXISTS(SELECT 1 FROM pg_policies p WHERE p.schemaname='research' AND p.tablename='daily_research_refresh_requests'
          AND p.cmd='SELECT' AND p.qual LIKE '%uid()%' AND p.qual LIKE '%OWNER%' AND p.qual LIKE '%ADMIN%') AND
        EXISTS(SELECT 1 FROM pg_policies p WHERE p.schemaname='research' AND p.tablename='daily_research_refresh_requests'
          AND p.cmd='INSERT' AND p.with_check LIKE '%uid()%' AND p.with_check LIKE '%QUEUED%')
        FROM pg_class c WHERE c.oid=to_regclass($1)""",
        queue_table,
    )
    if not safe:
        raise RuntimeError("debug research request RLS boundary is missing or unsafe")
    queue_columns = await conn.fetch(
        "SELECT attname FROM pg_attribute WHERE attrelid=$1::regclass AND attnum>0 AND NOT attisdropped",
        queue_table,
    )
    insert_columns = {"tenant_id", "user_id", "command_key", "requested_at"}
    # 097 adds an explicit immutable request mode while retaining legacy DEBUG
    # defaults. Continue rejecting every other new API/Worker INSERT privilege.
    if any(column["attname"] == "request_mode" for column in queue_columns):
        insert_columns.add("request_mode")
    # 105 adds only Worker phase telemetry; API UPDATE remains forbidden.
    update_columns = {
        "status",
        "started_at",
        "completed_at",
        "batch_id",
        "report_run_id",
        "error_class",
        "execution_stage",
        "stage_updated_at",
    }
    for role in ("wealthsail_api", "wealthsail_worker", "authenticated"):
        for privilege in ("SELECT", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"):
            if await conn.fetchval(
                "SELECT has_table_privilege($1,$2,$3)", role, queue_table, privilege
            ) != (privilege == "SELECT" and role != "authenticated"):
                raise RuntimeError(
                    "debug research request privilege boundary is missing or unsafe"
                )
        for column in queue_columns:
            for privilege, allowed_columns in (
                ("INSERT", insert_columns),
                ("UPDATE", update_columns),
            ):
                expected = column["attname"] in allowed_columns and (
                    role != "authenticated"
                    if privilege == "INSERT"
                    else role == "wealthsail_worker"
                )
                if (
                    await conn.fetchval(
                        "SELECT has_column_privilege($1,$2,$3,$4)",
                        role,
                        queue_table,
                        column["attname"],
                        privilege,
                    )
                    != expected
                ):
                    raise RuntimeError(
                        "debug research request column boundary is missing or unsafe"
                    )
    if await conn.fetchval(
        "SELECT EXISTS(SELECT 1 FROM pg_class c,aclexplode(c.relacl) a WHERE c.oid=$1::regclass AND a.grantee=0)",
        queue_table,
    ):
        raise RuntimeError("debug research request exposes PUBLIC privileges")
    command_table = "research.daily_research_refresh_commands"
    for column in ("id", "status"):
        if not await conn.fetchval(
            "SELECT has_column_privilege('wealthsail_worker','identity.tenants',$1,'SELECT')",
            column,
        ):
            raise RuntimeError("debug research tenant status read boundary is missing")
    for column in ("id", "email"):
        if not await conn.fetchval(
            "SELECT has_column_privilege('wealthsail_worker','identity.profiles',$1,'SELECT')",
            column,
        ):
            raise RuntimeError("debug research local operator read boundary is missing")
    if await conn.fetchval(
        "SELECT has_column_privilege('wealthsail_worker','identity.profiles','password_hash','SELECT')"
    ):
        raise RuntimeError("debug research worker must not read password hashes")
    if not await conn.fetchval(
        """SELECT c.relrowsecurity AND c.relforcerowsecurity AND
        EXISTS(SELECT 1 FROM pg_policies p WHERE p.schemaname='research' AND p.tablename='daily_research_refresh_commands'
          AND p.cmd='SELECT' AND p.qual LIKE '%uid()%' AND p.qual LIKE '%OWNER%' AND p.qual LIKE '%ADMIN%')
        FROM pg_class c WHERE c.oid=to_regclass($1)""",
        command_table,
    ):
        raise RuntimeError("debug research command RLS boundary is missing or unsafe")
    for role in ("wealthsail_api", "wealthsail_worker", "authenticated"):
        for privilege in (
            "SELECT",
            "INSERT",
            "UPDATE",
            "DELETE",
            "TRUNCATE",
            "REFERENCES",
            "TRIGGER",
        ):
            if await conn.fetchval(
                "SELECT has_table_privilege($1,$2,$3)", role, command_table, privilege
            ) != (role != "authenticated" and privilege in {"SELECT", "INSERT"}):
                raise RuntimeError(
                    "debug research command privilege boundary is missing or unsafe"
                )
    if await conn.fetchval(
        "SELECT EXISTS(SELECT 1 FROM pg_class c,aclexplode(c.relacl) a WHERE c.oid=$1::regclass AND a.grantee=0)",
        command_table,
    ):
        raise RuntimeError("debug research command exposes PUBLIC privileges")

    for name in (
        "study_tracks",
        "study_versions",
        "study_checks",
        "study_notes",
        "study_trade_links",
    ):
        table = f"research.{name}"
        safe = await conn.fetchval(
            """SELECT c.relrowsecurity AND c.relforcerowsecurity AND
            EXISTS(SELECT 1 FROM pg_policies p WHERE p.schemaname='research' AND p.tablename=$1
                AND p.cmd='SELECT' AND p.qual LIKE '%uid()%')
            FROM pg_class c WHERE c.oid=to_regclass($2)""",
            name,
            table,
        )
        if not safe:
            raise RuntimeError("study actor boundary is missing or unsafe")
        for role in ("wealthsail_api", "wealthsail_worker", "authenticated"):
            for privilege in (
                "SELECT",
                "INSERT",
                "UPDATE",
                "DELETE",
                "TRUNCATE",
                "REFERENCES",
                "TRIGGER",
            ):
                expected = (
                    role != "authenticated"
                    and privilege == "SELECT"
                    or (
                        privilege == "INSERT"
                        and (
                            role == "wealthsail_api"
                            or role == "wealthsail_worker"
                            and name == "study_checks"
                        )
                    )
                )
                if (
                    await conn.fetchval(
                        "SELECT has_table_privilege($1,$2,$3)", role, table, privilege
                    )
                    != expected
                ):
                    raise RuntimeError("study actor boundary is missing or unsafe")
        if name != "study_tracks" and not await conn.fetchval(
            "SELECT EXISTS(SELECT 1 FROM pg_trigger WHERE tgrelid=$1::regclass AND tgname='study_immutable' AND NOT tgisinternal)",
            table,
        ):
            raise RuntimeError("study immutable history boundary is missing or unsafe")
    for column in (
        "enabled",
        "generation",
        "updated_at",
        "title",
        "scope",
        "origin_key",
    ):
        if await conn.fetchval(
            "SELECT has_column_privilege('wealthsail_api','research.study_tracks',$1,'UPDATE')",
            column,
        ) != (column in {"enabled", "generation", "updated_at"}):
            raise RuntimeError("study head boundary is missing or unsafe")

    universe_table = "reference.discovery_fund_universe"
    if not await conn.fetchval("SELECT to_regclass($1)", universe_table):
        raise RuntimeError("discovery industry universe is missing or unsafe")
    for role in ("wealthsail_api", "wealthsail_worker", "authenticated"):
        for privilege in (
            "SELECT",
            "INSERT",
            "UPDATE",
            "DELETE",
            "TRUNCATE",
            "REFERENCES",
            "TRIGGER",
        ):
            if await conn.fetchval(
                "SELECT has_table_privilege($1,$2,$3)", role, universe_table, privilege
            ) != (role != "authenticated" and privilege == "SELECT"):
                raise RuntimeError("discovery industry universe is missing or unsafe")
        if await conn.fetchval(
            "SELECT has_any_column_privilege($1,$2,'INSERT') OR has_any_column_privilege($1,$2,'UPDATE') OR has_any_column_privilege($1,$2,'REFERENCES')",
            role,
            universe_table,
        ):
            raise RuntimeError("discovery industry universe is missing or unsafe")
    if await conn.fetchval(
        "SELECT has_any_column_privilege('authenticated',$1,'SELECT')",
        universe_table,
    ):
        raise RuntimeError("discovery industry universe is missing or unsafe")
    if await conn.fetchval(
        "SELECT EXISTS(SELECT 1 FROM pg_class c,aclexplode(c.relacl) a WHERE c.oid=$1::regclass AND a.grantee=0)",
        universe_table,
    ) or not await conn.fetchval(
        "SELECT EXISTS(SELECT 1 FROM pg_constraint WHERE conrelid=$1::regclass AND contype='p' AND convalidated)",
        universe_table,
    ):
        raise RuntimeError("discovery industry universe is missing or unsafe")

    if await conn.fetchval(
        "SELECT EXISTS(SELECT 1 FROM public.wealthsail_schema_migrations WHERE version=104)"
    ):
        await _readback_opportunity_fund_cache(conn)
    if await conn.fetchval(
        "SELECT EXISTS(SELECT 1 FROM public.wealthsail_schema_migrations WHERE version=105)"
    ):
        await _readback_research_queue_control(conn)
    if await conn.fetchval(
        "SELECT EXISTS(SELECT 1 FROM public.wealthsail_schema_migrations WHERE version=106)"
    ):
        await _readback_local_research_recovery(conn)
    if await conn.fetchval(
        "SELECT EXISTS(SELECT 1 FROM public.wealthsail_schema_migrations WHERE version=108)"
    ):
        await _readback_sanitized_research_recovery(conn)

    seed_versions = await conn.fetchval(
        "SELECT COUNT(*) FROM public.wealthsail_schema_migrations WHERE version IN (6,10)"
    )
    if seed_versions:
        raise RuntimeError("development seed entered the production migration ledger")


async def _readback_research_checks(
    conn: asyncpg.Connection, table: str, expected: Mapping[str, str], boundary: str
) -> None:
    """Read validated CHECK definitions, preserving their boolean grouping."""
    actual = {
        row["conname"]: re.sub(r"\s+", "", row["definition"]).replace("::text", "")
        for row in await conn.fetch(
            """SELECT conname, pg_get_constraintdef(oid) AS definition
            FROM pg_constraint WHERE conrelid=to_regclass($1)
            AND contype='c' AND convalidated""",
            table,
        )
    }
    if any(
        actual.get(name) != re.sub(r"\s+", "", definition)
        for name, definition in expected.items()
    ):
        raise RuntimeError(f"{boundary} constraints are missing or unsafe")


async def _readback_research_control_function(
    conn: asyncpg.Connection,
    function: str,
    table: str,
    execute_roles: tuple[str, ...],
    boundary: str,
) -> None:
    safe = await conn.fetchval(
        """SELECT p.prosecdef AND p.proconfig=ARRAY['search_path=pg_catalog']
        AND p.proowner=c.relowner
        AND p.proowner NOT IN (SELECT oid FROM pg_roles WHERE rolname IN (
          'authenticated','wealthsail_api','wealthsail_worker',
          'wealthsail_api_login','wealthsail_worker_login'))
        AND NOT EXISTS(
          SELECT 1 FROM aclexplode(COALESCE(p.proacl,acldefault('f',p.proowner))) a
          LEFT JOIN pg_roles r ON r.oid=a.grantee
          WHERE a.grantee<>p.proowner AND
            (a.grantee=0 OR r.rolname::text<>ALL($3::text[]) OR a.is_grantable))
        FROM pg_proc p JOIN pg_class c ON c.oid=to_regclass($2)
        WHERE p.oid=to_regprocedure($1)""",
        function,
        table,
        list(execute_roles),
    )
    if not safe:
        raise RuntimeError(f"{boundary} function boundary is missing or unsafe")
    for role in ("wealthsail_api", "wealthsail_worker", "authenticated"):
        if await conn.fetchval(
            "SELECT has_function_privilege($1,$2,'EXECUTE')",
            role,
            function,
        ) != (role in execute_roles):
            raise RuntimeError(f"{boundary} function boundary is missing or unsafe")


async def _readback_research_owner_policy(
    conn: asyncpg.Connection, table: str, policy: str, command: str
) -> None:
    """FORCE RLS owner helpers need their exact migration-owned policy."""
    safe = await conn.fetchval(
        """SELECT p.polpermissive AND p.polroles=ARRAY[c.relowner]
        AND p.polcmd::text=$3 AND pg_get_expr(p.polqual,p.polrelid)='true'
        AND pg_get_expr(p.polwithcheck,p.polrelid) IS NOT DISTINCT FROM $4::text
        FROM pg_policy p JOIN pg_class c ON c.oid=p.polrelid
        WHERE c.oid=to_regclass($1) AND p.polname=$2""",
        table,
        policy,
        command,
        "true" if command == "*" else None,
    )
    if not safe:
        raise RuntimeError(f"research owner policy boundary is missing or unsafe: {policy}")


async def _readback_research_queue_control(conn: asyncpg.Connection) -> None:
    table = "research.daily_research_refresh_requests"
    for policy_table, policy in (
        (table, "research_refresh_control_owner"),
        ("research.daily_research_model_guards", "research_guard_control_owner"),
    ):
        await _readback_research_owner_policy(conn, policy_table, policy, "*")
    await _readback_research_checks(
        conn,
        table,
        {
            "research_refresh_status": """CHECK ((status = ANY (ARRAY[
              'QUEUED', 'RUNNING', 'READY', 'FAILED', 'UNCERTAIN', 'CANCELLED', 'EXPIRED'])))""",
            "research_refresh_state_shape": """CHECK (
              (((status = 'QUEUED') AND (started_at IS NULL) AND (completed_at IS NULL))
              OR ((status = 'RUNNING') AND (started_at IS NOT NULL) AND (completed_at IS NULL))
              OR ((status = ANY (ARRAY['READY', 'FAILED', 'UNCERTAIN'])) AND (completed_at IS NOT NULL))
              OR ((status = ANY (ARRAY['CANCELLED', 'EXPIRED'])) AND (started_at IS NULL)
                AND (completed_at IS NOT NULL) AND (batch_id IS NULL)
                AND (report_run_id IS NULL) AND (error_class IS NOT NULL))))""",
            "daily_research_refresh_requests_execution_stage_check": """CHECK (
              (execution_stage = ANY (ARRAY['COLLECTING', 'WAITING_MODEL_SLOT',
              'MODEL_RUNNING', 'VERIFYING_OUTPUT', 'REPORT_VALIDATION', 'PERSISTING'])))""",
            "research_refresh_stage_shape": """CHECK (
              (((execution_stage IS NULL) AND (stage_updated_at IS NULL))
              OR ((execution_stage IS NOT NULL) AND (stage_updated_at IS NOT NULL)
                AND (started_at IS NOT NULL) AND (stage_updated_at >= started_at))))""",
        },
        "research queue control",
    )
    for function, roles in (
        ("research.research_refresh_control_actor(uuid,uuid,boolean)", ()),
        (
            "research.expire_queued_research_refresh(uuid,uuid,timestamptz)",
            ("wealthsail_api", "wealthsail_worker"),
        ),
        (
            "research.cancel_queued_research_refresh(uuid,uuid,uuid,timestamptz)",
            ("wealthsail_api", "wealthsail_worker"),
        ),
        (
            "research.research_refresh_queue_observation(uuid,uuid,uuid,timestamptz)",
            ("wealthsail_api", "wealthsail_worker"),
        ),
    ):
        await _readback_research_control_function(
            conn, function, table, roles, "research queue control"
        )


async def _readback_sanitized_research_recovery(conn: asyncpg.Connection) -> None:
    table = "research.daily_research_report_recoveries"
    boundary = "sanitized research recovery"
    await _readback_research_control_function(
        conn,
        "research.publish_sanitized_daily_report(uuid,jsonb,text,text,timestamptz)",
        table,
        ("wealthsail_worker",),
        boundary,
    )
    for role in ("wealthsail_worker", "wealthsail_api", "authenticated"):
        for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"):
            expected = role == "wealthsail_worker" and privilege == "SELECT"
            column_privilege = privilege in {"SELECT", "INSERT", "UPDATE", "REFERENCES"}
            query = (
                "SELECT has_any_column_privilege($1,$2,$3)" if column_privilege
                else "SELECT has_table_privilege($1,$2,$3)"
            )
            if await conn.fetchval(query, role, table, privilege) != expected:
                raise RuntimeError(f"{boundary} privileges are missing or unsafe")
    if await conn.fetchval(
        "SELECT EXISTS(SELECT 1 FROM pg_class c,aclexplode(c.relacl) a WHERE c.oid=$1::regclass AND a.grantee=0)",
        table,
    ):
        raise RuntimeError(f"{boundary} exposes PUBLIC privileges")


async def _readback_local_research_recovery(conn: asyncpg.Connection) -> None:
    guards = "research.daily_research_model_guards"
    audit = "research.local_research_recovery_audit"
    await _readback_research_owner_policy(
        conn, audit, "local_research_recovery_owner_cutoff", "r"
    )
    await _readback_research_checks(
        conn,
        guards,
        {
            "daily_research_model_guards_exit_evidence_check": """CHECK (
              ((exit_evidence IS NULL) OR (jsonb_typeof(exit_evidence) = 'object')))""",
            "daily_research_model_guards_release_proof_check": """CHECK (
              ((release_proof IS NULL) OR ((jsonb_typeof(release_proof) = 'object')
              AND (release_proof ? 'kind') AND ((release_proof ->> 'kind') = ANY
              (ARRAY['LOCAL_WINDOWS_JOB', 'LOCAL_WINDOWS_REBOOT', 'REMOTE_RUNNER'])))))""",
        },
        "local research guard boundary",
    )
    await _readback_research_checks(
        conn,
        audit,
        {
            "local_research_recovery_audit_guard_snapshot_check": """CHECK (
              (guard_snapshot ~ '^[0-9a-f]{64}$'))""",
            "local_research_recovery_audit_check": "CHECK ((released_at > acquired_at))",
            "local_research_recovery_audit_check1": """CHECK (
              ((queue_cutoff_at >= acquired_at) AND (queue_cutoff_at <= released_at)))""",
            "local_research_recovery_audit_expired_queued_check": "CHECK ((expired_queued >= 0))",
            "local_research_recovery_audit_proof_check": """CHECK (
              ((jsonb_typeof(proof) = 'object') AND (proof ? 'kind')
              AND ((proof ->> 'kind') = 'LOCAL_WINDOWS_REBOOT')
              AND (NOT (proof ? 'exitConfirmed'))))""",
        },
        "local research recovery audit boundary",
    )
    for table, allowed_update, boundary in (
        (
            guards,
            {"released_at", "exit_evidence", "release_proof"},
            "local research guard",
        ),
        (
            audit,
            set(),
            "local research recovery audit",
        ),
    ):
        if not await conn.fetchval(
            "SELECT relrowsecurity AND relforcerowsecurity FROM pg_class WHERE oid=to_regclass($1)",
            table,
        ):
            raise RuntimeError(f"{boundary} boundary is missing or unsafe")
        columns = await conn.fetch(
            "SELECT attname FROM pg_attribute WHERE attrelid=$1::regclass AND attnum>0 AND NOT attisdropped",
            table,
        )
        for role in ("wealthsail_api", "wealthsail_worker", "authenticated"):
            for privilege in (
                "SELECT",
                "INSERT",
                "DELETE",
                "TRUNCATE",
                "REFERENCES",
                "TRIGGER",
            ):
                expected = role == "wealthsail_worker" and privilege in {
                    "SELECT",
                    "INSERT",
                }
                query = (
                    "SELECT has_any_column_privilege($1,$2,$3)"
                    if not expected and privilege in {"SELECT", "INSERT", "REFERENCES"}
                    else "SELECT has_table_privilege($1,$2,$3)"
                )
                if await conn.fetchval(query, role, table, privilege) != expected:
                    raise RuntimeError(f"{boundary} boundary is missing or unsafe")
            for column in columns:
                expected = (
                    role == "wealthsail_worker" and column["attname"] in allowed_update
                )
                if (
                    await conn.fetchval(
                        "SELECT has_column_privilege($1,$2,$3,'UPDATE')",
                        role,
                        table,
                        column["attname"],
                    )
                    != expected
                ):
                    raise RuntimeError(f"{boundary} boundary is missing or unsafe")
        if await conn.fetchval(
            """SELECT EXISTS(SELECT 1 FROM pg_class c
            CROSS JOIN LATERAL aclexplode(c.relacl) a
            LEFT JOIN pg_roles r ON r.oid=a.grantee
            WHERE c.oid=$1::regclass AND a.grantee<>c.relowner
              AND (r.rolname IS DISTINCT FROM 'wealthsail_worker' OR a.is_grantable))
            OR EXISTS(SELECT 1 FROM pg_attribute col JOIN pg_class c ON c.oid=col.attrelid
            CROSS JOIN LATERAL aclexplode(col.attacl) a
            LEFT JOIN pg_roles r ON r.oid=a.grantee
            WHERE c.oid=$1::regclass AND a.grantee<>c.relowner
              AND (r.rolname IS DISTINCT FROM 'wealthsail_worker' OR a.is_grantable))""",
            table,
        ):
            raise RuntimeError(f"{boundary} boundary is missing or unsafe")
    await _readback_research_control_function(
        conn,
        "research.lock_local_research_maintenance()",
        guards,
        ("wealthsail_worker",),
        "local research maintenance",
    )


async def _readback_opportunity_fund_cache(conn: asyncpg.Connection) -> None:
    """A deploy must retain the cache's tenant scope and worker-only mutations."""
    table = "research.opportunity_fund_cache"
    if not await conn.fetchval(
        "SELECT relrowsecurity AND relforcerowsecurity FROM pg_class WHERE oid=to_regclass($1)", table
    ):
        raise RuntimeError("opportunity fund cache RLS is missing or unsafe")
    if not await conn.fetchval(
        """SELECT EXISTS(SELECT 1 FROM pg_policies WHERE schemaname='research'
        AND tablename='opportunity_fund_cache' AND policyname='opportunity_cache_member'
        AND cmd='SELECT' AND roles=ARRAY['wealthsail_api']::name[]
        AND qual LIKE '%research_topic_snapshots%')"""
    ):
        raise RuntimeError("opportunity fund cache member scope is missing or unsafe")
    for role in ("wealthsail_api", "wealthsail_worker", "authenticated"):
        for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"):
            expected = role == "wealthsail_worker" and privilege in {"SELECT", "INSERT", "UPDATE"}
            if await conn.fetchval("SELECT has_table_privilege($1,$2,$3)", role, table, privilege) != expected:
                raise RuntimeError("opportunity fund cache grants are missing or unsafe")
        if role != "wealthsail_worker" and await conn.fetchval(
            "SELECT has_any_column_privilege($1,$2,'INSERT') OR has_any_column_privilege($1,$2,'UPDATE') OR has_any_column_privilege($1,$2,'REFERENCES')",
            role, table,
        ):
            raise RuntimeError("opportunity fund cache column grants are unsafe")
    for column in ("candidates", "status", "snapshot_id", "content_digest", "catalog_revision"):
        if not await conn.fetchval("SELECT has_column_privilege('wealthsail_api',$1,$2,'SELECT')", table, column):
            raise RuntimeError("opportunity fund cache reader grants are missing")
    for column in ("lease_token", "lease_expires_at"):
        if await conn.fetchval("SELECT has_column_privilege('wealthsail_api',$1,$2,'SELECT')", table, column):
            raise RuntimeError("opportunity fund cache lease grants are unsafe")
    if await conn.fetchval(
        "SELECT EXISTS(SELECT 1 FROM pg_class c,aclexplode(c.relacl) a WHERE c.oid=$1::regclass AND a.grantee=0)", table
    ):
        raise RuntimeError("opportunity fund cache public grants are unsafe")
    for source in ("fund_master", "research_indices", "product_index_links", "fund_index_links", "instruments", "instrument_aliases"):
        if not await conn.fetchval(
            """SELECT EXISTS(SELECT 1 FROM pg_trigger WHERE tgrelid=to_regclass($1)
            AND tgname='opportunity_catalog_revision' AND tgenabled<>'D'
            AND tgfoid='reference.advance_opportunity_fund_catalog_revision()'::regprocedure)""",
            "reference." + source,
        ):
            raise RuntimeError("opportunity fund cache catalog revision trigger is missing or unsafe")
    if not await conn.fetchval(
        """SELECT EXISTS(SELECT 1 FROM pg_trigger WHERE tgrelid=$1::regclass
        AND tgname='validate_opportunity_fund_cache' AND tgenabled<>'D'
        AND tgfoid='research.validate_opportunity_fund_cache()'::regprocedure)""", table,
    ):
        raise RuntimeError("opportunity fund cache snapshot guard is missing or unsafe")
    for index in ("reference.idx_fund_master_name_trgm", "reference.research_indices_name_trgm"):
        if not await conn.fetchval(
            "SELECT indisvalid AND indisready FROM pg_index WHERE indexrelid=to_regclass($1)", index,
        ):
            raise RuntimeError("opportunity fund cache search index is missing or unsafe")


async def migrate(
    dsn: str,
    migrations: list[Migration],
    *,
    dry_run: bool,
    reconcile_drift: int | None = None,
    readback_only: bool = False,
) -> None:
    if readback_only and (dry_run or reconcile_drift is not None):
        raise ValueError("readback-only cannot use dry-run or reconcile-drift")
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute("SELECT pg_advisory_lock($1)", LOCK_KEY)
        if readback_only:
            # Recheck after taking the same lock as normal upgrades. A shell
            # preflight alone cannot prevent a later ledger change from
            # causing a recovery command to apply SQL unexpectedly.
            async with conn.transaction(isolation="repeatable_read", readonly=True):
                if not await conn.fetchval(
                    "SELECT to_regclass('public.wealthsail_schema_migrations')"
                ):
                    raise RuntimeError("readback-only migration ledger is missing")
                applied = {
                    row["version"]: row
                    for row in await conn.fetch(
                        "SELECT version, filename, checksum_sha256 FROM public.wealthsail_schema_migrations"
                    )
                }
                expected_versions = {migration.version for migration in migrations}
                unknown = sorted(applied.keys() - expected_versions)
                missing = sorted(expected_versions - applied.keys())
                if unknown:
                    raise RuntimeError(f"readback-only ledger contains unknown migrations: {unknown}")
                if missing:
                    raise RuntimeError(f"readback-only ledger is missing migrations: {missing}")
                for migration in migrations:
                    previous = applied[migration.version]
                    if previous["filename"] != migration.path.name:
                        raise RuntimeError(f"filename drift at migration {migration.version:03d}: {migration.path.name}")
                    if previous["checksum_sha256"].strip() != migration.checksum:
                        raise RuntimeError(f"checksum drift at migration {migration.version:03d}: {migration.path.name}")
                for migration in migrations:
                    print(f"SKIP {migration.path.name} (already applied)")
                await _readback(conn)
            print(
                "READBACK OK: roles, RLS, runtime grants, Tiantian import/status, "
                "identity session, tenant governance and trade-integrity contracts"
            )
            return
        await _ensure_ledger(conn)
        applied = {
            row["version"]: row
            for row in await conn.fetch(
                "SELECT version, filename, checksum_sha256 FROM public.wealthsail_schema_migrations"
            )
        }
        for migration in migrations:
            previous = applied.get(migration.version)
            if previous:
                if previous["checksum_sha256"].strip() != migration.checksum:
                    if reconcile_drift == migration.version:
                        print(
                            f"RECONCILE {migration.path.name}: ledger "
                            f"sha256={previous['checksum_sha256'][:12]} -> file "
                            f"sha256={migration.checksum[:12]} (ledger only, SQL not re-executed)"
                        )
                        async with conn.transaction():
                            await conn.execute(
                                """
                                UPDATE public.wealthsail_schema_migrations
                                   SET filename = $2, checksum_sha256 = $3
                                 WHERE version = $1
                                """,
                                migration.version,
                                migration.path.name,
                                migration.checksum,
                            )
                        print(f"SKIP {migration.path.name} (reconciled)")
                        continue
                    raise RuntimeError(
                        f"checksum drift at migration {migration.version:03d}: {migration.path.name}"
                    )
                print(f"SKIP {migration.path.name} (already applied)")
                continue
            if dry_run:
                print(f"PLAN {migration.path.name} sha256={migration.checksum[:12]}")
                continue
            async with conn.transaction():
                await conn.execute(migration.sql)
                await conn.execute(
                    """
                    INSERT INTO public.wealthsail_schema_migrations
                        (version, filename, checksum_sha256)
                    VALUES ($1,$2,$3)
                    """,
                    migration.version,
                    migration.path.name,
                    migration.checksum,
                )
            print(f"APPLIED {migration.path.name}")
        if not dry_run:
            await _readback(conn)
            print(
                "READBACK OK: roles, RLS, runtime grants, Tiantian import/status, "
                "identity session, tenant governance and trade-integrity contracts"
            )
    finally:
        try:
            await conn.execute("SELECT pg_advisory_unlock($1)", LOCK_KEY)
        finally:
            await conn.close()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--environment", required=True, choices=("development", "staging", "production")
    )
    parser.add_argument(
        "--confirm-target",
        required=True,
        help="Exact host[:port]/database printed by this command",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument(
        "--readback-only",
        action="store_true",
        help="Require an exact existing migration ledger and run readback in a read-only transaction; never apply SQL or reconcile drift",
    )
    parser.add_argument(
        "--reconcile-drift",
        type=int,
        metavar="VERSION",
        help=(
            "One-time recovery: trust the CURRENT file content for this already-"
            "applied migration version and rewrite its ledger checksum WITHOUT "
            "re-executing SQL. Only use when the file was corrected after apply "
            "and the corrected content is idempotent or covered by a later "
            "migration. Drift on any other version still fails the run."
        ),
    )
    args = parser.parse_args()
    if args.readback_only and args.reconcile_drift is not None:
        parser.error("--readback-only cannot be combined with --reconcile-drift")
    return args


def main() -> None:
    args = parse_args()
    dsn = os.environ.get("MIGRATION_DATABASE_URL", "").strip()
    if not dsn:
        raise SystemExit("MIGRATION_DATABASE_URL is required; no default is allowed")
    target = safe_target_name(dsn)
    if args.confirm_target != target:
        raise SystemExit(
            f"target confirmation mismatch; expected --confirm-target {target}"
        )
    if args.environment == "production" and is_loopback_database(dsn):
        raise SystemExit("production environment cannot target a loopback database")
    target_line = f"TARGET environment={args.environment} database={target} dry_run={args.dry_run}"
    if args.reconcile_drift is not None:
        target_line += f" reconcile_drift={args.reconcile_drift:03d}"
    if args.readback_only:
        target_line += " readback_only=True"
    print(target_line)
    asyncio.run(
        migrate(
            dsn,
            load_migrations(ROOT / "migrations"),
            dry_run=args.dry_run,
            reconcile_drift=args.reconcile_drift,
            readback_only=args.readback_only,
        )
    )


if __name__ == "__main__":
    main()
