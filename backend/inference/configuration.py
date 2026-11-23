"""Versioned, scoped inference bindings and sealed provider credentials."""

from __future__ import annotations

from base64 import b64decode
from binascii import Error as Base64Error
from dataclasses import dataclass, field, replace
from hashlib import sha256
import json
from secrets import token_bytes
from typing import Any, Literal
from uuid import UUID

import asyncpg
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from backend.common.database import Pool, system_connection, tenant_transaction
from backend.common.tenancy import TenantContext
from backend.config import Settings
from backend.dependencies import write_audit
from backend.errors import AppError, ForbiddenError
from backend.integrations import codex_client

Mode = Literal["CODEX_CLI", "API_KEY"]
ScopeKind = Literal["PERSONAL", "TENANT"]


class RouteError(AppError):
    def __init__(self, code: str, message: str, *, status: int = 422) -> None:
        super().__init__(message, retryable=False)
        self.code = code
        self.http_status = status


@dataclass(frozen=True)
class Scope:
    tenant_id: str
    kind: ScopeKind
    scope_id: str

    @classmethod
    def personal(cls, ctx: TenantContext) -> Scope:
        return cls(ctx.tenant_id, "PERSONAL", ctx.user_id)

    @classmethod
    def tenant(cls, ctx: TenantContext) -> Scope:
        return cls(ctx.tenant_id, "TENANT", ctx.tenant_id)

    def db_args(self) -> tuple[UUID, ScopeKind, UUID]:
        return UUID(self.tenant_id), self.kind, UUID(self.scope_id)


@dataclass(frozen=True)
class Profile:
    revision: int
    provider_code: str
    model_id: str
    params: dict[str, Any]
    credential_revision: int
    sealed_credential: bytes | None = field(repr=False)
    has_credential: bool = True

    def public(self) -> dict[str, Any]:
        return {
            "profileRevision": self.revision,
            "providerCode": self.provider_code,
            "modelId": self.model_id,
            "params": self.params,
            "hasCredential": self.has_credential,
        }


@dataclass(frozen=True)
class Binding:
    revision: int = 0
    mode: Mode = "CODEX_CLI"
    profile: Profile | None = None
    egress_policy_revision: int = 0
    private_report_context_allowed: bool = False


@dataclass(frozen=True)
class ResolvedRoute:
    mode: Mode
    provider_code: str
    model_id: str | None
    params: dict[str, Any]
    route_version: str
    credential: str | None = field(default=None, repr=False)
    profile_revision: int | None = None
    status: str = "READY"
    private_report_context_allowed: bool = False

    def public(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "providerCode": self.provider_code,
            "modelId": self.model_id,
            "routeVersion": self.route_version,
            "profileRevision": self.profile_revision,
            "status": self.status,
        }


class ProfileInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Mode
    providerCode: str | None = Field(default=None, max_length=32)
    modelId: str | None = Field(default=None, max_length=120)
    params: dict[str, Any] = Field(default_factory=dict, max_length=16)
    credentialAction: Literal["KEEP", "REPLACE", "CLEAR"] = "KEEP"
    apiKey: SecretStr | None = Field(default=None, repr=False)


class ConfigurationUpdate(ProfileInput):
    expectedBindingRevision: int = Field(ge=0, le=2**63 - 2, strict=True)


def _encryption_key(settings: Settings) -> bytes | None:
    value = getattr(settings, "ai_credential_encryption_key", None)
    if value is None:
        return None
    try:
        key = b64decode(value.get_secret_value(), altchars=b"-_", validate=True)
    except (Base64Error, ValueError):
        return None
    return key if len(key) == 32 else None


def api_key_enabled(settings: Settings) -> bool:
    return _encryption_key(settings) is not None


def _credential_error() -> RouteError:
    return RouteError("AI_CREDENTIAL_UNAVAILABLE", "推理凭据不可用，请检查配置后重试", status=503)


def _aad(scope: Scope, provider: str, revision: int) -> bytes:
    # Provider code identifies an immutable official endpoint in the adapter registry.
    return json.dumps(
        ["wealthsail-ai:v1", scope.tenant_id, scope.kind, scope.scope_id, provider, revision],
        separators=(",", ":"),
    ).encode()


def seal_credential(
    settings: Settings, scope: Scope, provider: str, revision: int, credential: str
) -> bytes:
    key = _encryption_key(settings)
    if key is None:
        raise _credential_error()
    nonce = token_bytes(12)
    return nonce + AESGCM(key).encrypt(nonce, credential.encode(), _aad(scope, provider, revision))


def unseal_credential(
    settings: Settings, scope: Scope, provider: str, revision: int, payload: bytes
) -> str:
    key = _encryption_key(settings)
    if key is None:
        raise _credential_error()
    try:
        return AESGCM(key).decrypt(
            payload[:12], payload[12:], _aad(scope, provider, revision)
        ).decode()
    except (InvalidTag, ValueError):
        raise _credential_error() from None


def _route_version(*values: Any) -> str:
    return sha256(json.dumps(values, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def default_cli_route(
    settings: Settings, *, scope: Scope | None = None, binding_revision: int = 0
) -> ResolvedRoute:
    model = getattr(settings, "codex_model", None)
    scope_version = (scope.kind, scope.tenant_id, scope.scope_id) if scope else None
    return ResolvedRoute(
        "CODEX_CLI", "codex", model, {},
        _route_version(
            "codex-cli-v1", scope_version, binding_revision, model,
            getattr(settings, "codex_runner_url", ""),
            getattr(settings, "codex_path", None),
            getattr(settings, "codex_timeout_seconds", None),
            getattr(settings, "codex_chat_timeout_seconds", None),
        ),
        status="READY" if codex_client.is_configured(settings) else "UNAVAILABLE",
    )


def _describe_route(settings: Settings, scope: Scope, binding: Binding) -> ResolvedRoute:
    profile = binding.profile
    if binding.mode == "CODEX_CLI":
        return default_cli_route(settings, scope=scope, binding_revision=binding.revision)
    if profile is None:
        raise _credential_error()
    return ResolvedRoute(
        "API_KEY", profile.provider_code, profile.model_id, profile.params,
        _route_version(
            "api-key-v1", scope.kind, scope.tenant_id, scope.scope_id, binding.revision,
            profile.revision, profile.provider_code, profile.model_id,
            profile.params, profile.credential_revision, binding.egress_policy_revision,
        ),
        profile_revision=profile.revision,
        status="READY" if profile.has_credential and api_key_enabled(settings) else "UNAVAILABLE",
        private_report_context_allowed=binding.private_report_context_allowed,
    )


def public_configuration(settings: Settings, scope: Scope, binding: Binding) -> dict[str, Any]:
    return {
        "bindingRevision": binding.revision,
        "effectiveRoute": _describe_route(settings, scope, binding).public(),
        "configuredProfile": binding.profile.public() if binding.profile else None,
    }


async def _read_binding(conn: Any, scope: Scope, *, with_secret: bool = False) -> Binding:
    secret_column = ", c.ciphertext" if with_secret else ""
    row = await conn.fetchrow(
        f"""
        SELECT b.revision, b.mode, p.profile_revision, p.provider_code, p.model_id,
               p.params::text, p.credential_revision,
               c.credential_revision IS NOT NULL AND c.revoked_at IS NULL AS has_credential,
               COALESCE(e.revision,0) AS egress_policy_revision,
               COALESCE(e.allow_private_context,FALSE) AS private_report_context_allowed
               {secret_column}
          FROM research.ai_inference_bindings b
          LEFT JOIN research.ai_inference_profiles p
            ON (p.tenant_id, p.scope_kind, p.scope_id, p.profile_revision) =
               (b.tenant_id, b.scope_kind, b.scope_id, b.profile_revision)
          LEFT JOIN research.ai_inference_credentials c
            ON (c.tenant_id, c.scope_kind, c.scope_id, c.credential_revision) =
               (p.tenant_id, p.scope_kind, p.scope_id, p.credential_revision)
          LEFT JOIN research.ai_inference_egress_policies e
            ON (e.tenant_id,e.provider_code,e.purpose) = (p.tenant_id,p.provider_code,'REPORT')
         WHERE (b.tenant_id, b.scope_kind, b.scope_id) = ($1, $2, $3)
        """,
        *scope.db_args(),
    )
    if row is None:
        return Binding()
    profile = None
    if row["profile_revision"] is not None:
        profile = Profile(
            row["profile_revision"], row["provider_code"], row["model_id"],
            json.loads(row["params"]), row["credential_revision"],
            row["ciphertext"] if with_secret else None, row["has_credential"],
        )
    return Binding(
        row["revision"], row["mode"], profile,
        row["egress_policy_revision"], row["private_report_context_allowed"],
    )


async def _load_binding(
    pool: Pool, ctx: TenantContext, settings: Settings, scope: Scope,
    *, with_secret: bool = False, worker: bool = False,
) -> Binding:
    transaction = system_connection(pool) if worker else tenant_transaction(
        pool, ctx.user_id, ctx.tenant_id
    )
    try:
        async with transaction as conn:
            if not worker:
                await _scope_access(conn, ctx, scope)
            return await _read_binding(conn, scope, with_secret=with_secret)
    except asyncpg.UndefinedTableError:
        # Migration-free compatibility only for deployments that have never
        # enabled API credentials. A migrated API binding remains authoritative.
        if api_key_enabled(settings):
            raise RouteError("AI_CONFIGURATION_UNAVAILABLE", "推理配置数据库尚未升级", status=503) from None
        return Binding()


async def read_configuration(
    pool: Pool, ctx: TenantContext, settings: Settings, scope: Scope
) -> dict[str, Any]:
    binding = await _load_binding(pool, ctx, settings, scope)
    return public_configuration(settings, scope, binding)


def _assert_expected(route: ResolvedRoute, expected_version: str | None) -> None:
    if expected_version is not None and expected_version != route.route_version:
        raise RouteError("AI_ROUTE_CHANGED", "推理配置已更新，请刷新后重新提交", status=409)


def _credential_for_profile(settings: Settings, scope: Scope, profile: Profile | None) -> str:
    if not profile or not profile.has_credential or not profile.sealed_credential:
        raise _credential_error()
    return unseal_credential(
        settings, scope, profile.provider_code, profile.credential_revision, profile.sealed_credential
    )


async def _resolve(
    pool: Pool, ctx: TenantContext, settings: Settings, scope: Scope,
    expected_version: str | None, *, worker: bool = False
) -> ResolvedRoute:
    binding = await _load_binding(pool, ctx, settings, scope, with_secret=True, worker=worker)
    route = _describe_route(settings, scope, binding)
    _assert_expected(route, expected_version)
    if route.mode == "CODEX_CLI":
        return route
    return replace(route, credential=_credential_for_profile(settings, scope, binding.profile))


async def resolve_personal_route(
    pool: Pool, ctx: TenantContext, settings: Settings, expected_version: str | None = None
) -> ResolvedRoute:
    return await _resolve(pool, ctx, settings, Scope.personal(ctx), expected_version)


async def resolve_tenant_route(
    pool: Pool, ctx: TenantContext, settings: Settings, expected_version: str | None = None
) -> ResolvedRoute:
    """Read only the explicit tenant binding using an authorized worker pool."""
    return await _resolve(pool, ctx, settings, Scope.tenant(ctx), expected_version, worker=True)


def input_credential(body: ProfileInput) -> str | None:
    value = body.apiKey.get_secret_value() if body.apiKey else None
    if body.credentialAction != "REPLACE":
        if value is not None:
            raise RouteError("AI_PARAMS_INVALID", "仅在更换凭据时提交 API Key")
        return None
    if not value or len(value) > 1024 or any(not 33 <= ord(char) <= 126 for char in value):
        raise RouteError("AI_PARAMS_INVALID", "API Key 必须为非空可见 ASCII 字符")
    return value


def _validation_error() -> RouteError:
    return RouteError("AI_PARAMS_INVALID", "请检查推理方式、服务商和模型参数")


async def _scope_access(conn: Any, ctx: TenantContext, scope: Scope) -> None:
    if scope.kind == "TENANT":
        ctx.require_roles("OWNER", "ADMIN")
        allowed = await conn.fetchval(
            "SELECT identity.has_tenant_role($1, ARRAY['OWNER', 'ADMIN'])",
            UUID(scope.tenant_id),
        )
    else:
        allowed = await conn.fetchval("SELECT identity.is_tenant_member($1)", UUID(scope.tenant_id))
    if not allowed:
        raise ForbiddenError("没有该推理配置的访问权限")


async def _lock_binding(conn: Any, scope: Scope, expected_revision: int) -> Binding:
    args = scope.db_args()
    await conn.execute(
        """
        INSERT INTO research.ai_inference_bindings(tenant_id,scope_kind,scope_id,owner_user_id)
        VALUES ($1,$2,$3,$4)
        ON CONFLICT (tenant_id,scope_kind,scope_id) DO NOTHING
        """,
        *args, args[2] if scope.kind == "PERSONAL" else None,
    )
    current = await conn.fetchval(
        """
        SELECT revision FROM research.ai_inference_bindings
         WHERE (tenant_id,scope_kind,scope_id) = ($1,$2,$3)
         FOR UPDATE
        """,
        *args,
    )
    if current != expected_revision:
        raise RouteError("AI_ROUTE_CHANGED", "推理配置已更新，请刷新后保存", status=409)
    return await _read_binding(conn, scope)


async def _store_profile(
    conn: Any, settings: Settings, scope: Scope, body: ProfileInput, binding: Binding,
    new_credential: str | None,
) -> int | None:
    current = binding.profile
    if body.mode == "CODEX_CLI":
        if body.providerCode not in {None, "codex"} or body.modelId is not None or body.params or new_credential:
            raise _validation_error()
        if body.credentialAction != "CLEAR":
            return current.revision if current else None
        if current:
            await conn.execute(
                """
                UPDATE research.ai_inference_credentials SET revoked_at=statement_timestamp()
                 WHERE (tenant_id,scope_kind,scope_id) = ($1,$2,$3)
                   AND revoked_at IS NULL
                """,
                *scope.db_args(),
            )
        return None

    if not api_key_enabled(settings):
        raise _credential_error()
    if body.providerCode not in {"openai", "deepseek"} or not body.modelId or body.credentialAction == "CLEAR":
        raise _validation_error()
    from backend.inference import providers

    try:
        params = providers.validate_params(body.providerCode, body.modelId, body.params)
    except providers.ProviderError as exc:
        raise RouteError(exc.code, exc.message) from None
    revision = binding.revision + 1
    args = scope.db_args()
    if new_credential:
        credential_revision = revision
        await conn.execute(
            """
            INSERT INTO research.ai_inference_credentials
                (tenant_id,scope_kind,scope_id,credential_revision,provider_code,ciphertext)
            VALUES ($1,$2,$3,$4,$5,$6)
            """,
            *args, revision, body.providerCode,
            seal_credential(settings, scope, body.providerCode, revision, new_credential),
        )
    else:
        if current is None or not current.has_credential or current.provider_code != body.providerCode:
            raise RouteError("AI_CREDENTIAL_REQUIRED", "请填写所选服务商的 API Key")
        credential_revision = current.credential_revision
    await conn.execute(
        """
        INSERT INTO research.ai_inference_profiles
            (tenant_id,scope_kind,scope_id,profile_revision,provider_code,model_id,params,credential_revision)
        VALUES ($1,$2,$3,$4,$5,$6,$7,$8)
        """,
        *args, revision, body.providerCode, body.modelId,
        json.dumps(params, allow_nan=False), credential_revision,
    )
    return revision


async def save_configuration(
    pool: Pool, ctx: TenantContext, settings: Settings, scope: Scope,
    body: ConfigurationUpdate, *, request_id: str,
) -> dict[str, Any]:
    new_credential = input_credential(body)
    try:
        async with tenant_transaction(pool, ctx.user_id, ctx.tenant_id) as conn:
            await _scope_access(conn, ctx, scope)
            binding = await _lock_binding(conn, scope, body.expectedBindingRevision)
            profile_revision = await _store_profile(conn, settings, scope, body, binding, new_credential)
            await conn.execute(
                """
                UPDATE research.ai_inference_bindings
                   SET mode=$4, revision=revision+1, profile_revision=$5, updated_at=statement_timestamp()
                 WHERE (tenant_id,scope_kind,scope_id) = ($1,$2,$3)
                """,
                *scope.db_args(), body.mode, profile_revision,
            )
            await write_audit(
                conn, tenant_id=ctx.tenant_id, actor_type="USER", actor_id=ctx.user_id,
                action="UPDATE_AI_CONFIGURATION", resource_type="AI_CONFIGURATION",
                resource_id=scope.scope_id, correlation_id=request_id,
                details={"scope": scope.kind, "mode": body.mode, "revision": binding.revision + 1},
            )
            return public_configuration(settings, scope, await _read_binding(conn, scope))
    except asyncpg.UndefinedTableError:
        raise RouteError("AI_CONFIGURATION_UNAVAILABLE", "推理配置数据库尚未升级", status=503) from None


async def credential_for_probe(
    pool: Pool, ctx: TenantContext, settings: Settings, scope: Scope, body: ProfileInput
) -> str:
    if not api_key_enabled(settings):
        raise _credential_error()
    value = input_credential(body)
    if value is not None:
        async with tenant_transaction(pool, ctx.user_id, ctx.tenant_id) as conn:
            await _scope_access(conn, ctx, scope)
        return value
    binding = await _load_binding(pool, ctx, settings, scope, with_secret=True)
    profile = binding.profile
    if profile is None or profile.provider_code != body.providerCode:
        raise RouteError("AI_CREDENTIAL_REQUIRED", "请填写所选服务商的 API Key")
    return _credential_for_profile(settings, scope, profile)


class EgressUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    providerCode: Literal["openai", "deepseek"]
    purpose: Literal["REPORT"] = "REPORT"
    expectedPolicyRevision: int = Field(ge=0, le=2**63 - 2, strict=True)
    allowPrivateContext: bool = Field(strict=True)


async def _read_policy(conn: Any, ctx: TenantContext, provider_code: str, purpose: str) -> dict:
    row = await conn.fetchrow(
        """
        SELECT revision,allow_private_context FROM research.ai_inference_egress_policies
         WHERE tenant_id=$1 AND provider_code=$2 AND purpose=$3
        """,
        UUID(ctx.tenant_id), provider_code, purpose,
    )
    return {
        "providerCode": provider_code,
        "purpose": purpose,
        "policyRevision": row["revision"] if row else 0,
        "allowPrivateContext": row["allow_private_context"] if row else False,
    }


async def private_context_allowed(
    pool: Pool, ctx: TenantContext, provider_code: str, purpose: str = "REPORT"
) -> bool:
    try:
        async with tenant_transaction(pool, ctx.user_id, ctx.tenant_id) as conn:
            return (await _read_policy(conn, ctx, provider_code, purpose))["allowPrivateContext"]
    except asyncpg.UndefinedTableError:
        return False


async def read_egress_policies(pool: Pool, ctx: TenantContext) -> dict:
    try:
        async with tenant_transaction(pool, ctx.user_id, ctx.tenant_id) as conn:
            await _scope_access(conn, ctx, Scope.tenant(ctx))
            return {"policies": [
                await _read_policy(conn, ctx, provider, "REPORT")
                for provider in ("openai", "deepseek")
            ]}
    except asyncpg.UndefinedTableError:
        raise RouteError("AI_CONFIGURATION_UNAVAILABLE", "推理配置数据库尚未升级", status=503) from None


async def save_egress_policy(
    pool: Pool, ctx: TenantContext, body: EgressUpdate, *, request_id: str
) -> dict:
    try:
        async with tenant_transaction(pool, ctx.user_id, ctx.tenant_id) as conn:
            await _scope_access(conn, ctx, Scope.tenant(ctx))
            args = UUID(ctx.tenant_id), body.providerCode, body.purpose, body.allowPrivateContext
            if body.expectedPolicyRevision == 0:
                revision = await conn.fetchval(
                    """
                    INSERT INTO research.ai_inference_egress_policies
                        (tenant_id,provider_code,purpose,revision,allow_private_context)
                    VALUES ($1,$2,$3,1,$4)
                    ON CONFLICT (tenant_id,provider_code,purpose) DO NOTHING
                    RETURNING revision
                    """, *args,
                )
            else:
                revision = await conn.fetchval(
                    """
                    UPDATE research.ai_inference_egress_policies
                       SET allow_private_context=$4,revision=revision+1
                     WHERE tenant_id=$1 AND provider_code=$2 AND purpose=$3 AND revision=$5
                    RETURNING revision
                    """, *args, body.expectedPolicyRevision,
                )
            if revision is None:
                raise RouteError("AI_ROUTE_CHANGED", "外发策略已更新，请刷新后保存", status=409)
            await write_audit(
                conn, tenant_id=ctx.tenant_id, actor_type="USER", actor_id=ctx.user_id,
                action="UPDATE_AI_EGRESS_POLICY", resource_type="AI_CONFIGURATION",
                resource_id=ctx.tenant_id, correlation_id=request_id,
                details={
                    "providerCode": body.providerCode, "purpose": body.purpose,
                    "allowPrivateContext": body.allowPrivateContext, "revision": revision,
                },
            )
            return await _read_policy(conn, ctx, body.providerCode, body.purpose)
    except asyncpg.UndefinedTableError:
        raise RouteError("AI_CONFIGURATION_UNAVAILABLE", "推理配置数据库尚未升级", status=503) from None
