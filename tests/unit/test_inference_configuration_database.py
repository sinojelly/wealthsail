"""Exercise the real CAS, RLS and encrypted revisions on disposable PostgreSQL."""

import asyncio
from base64 import b64encode
import os
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import asyncpg
import pytest

from backend.common.database import tenant_transaction
from backend.common.tenancy import TenantContext
from backend.config import Settings
from backend.inference import configuration as config


def _isolated_dsn() -> str:
    dsn = os.environ.get("INFERENCE_TEST_DATABASE_URL", "")
    if not dsn:
        pytest.skip("disposable inference PostgreSQL is not configured")
    parsed = urlsplit(dsn)
    if (
        parsed.scheme not in {"postgres", "postgresql"}
        or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
        or parsed.port is None or parsed.username != "postgres"
        or parsed.path != "/inference_isolated_test" or parsed.query or parsed.fragment
    ):
        raise ValueError("inference tests require explicit loopback postgres/inference_isolated_test")
    return dsn


async def _member(pool, tenant_id=None, role="OWNER"):
    user_id = uuid4()
    async with pool.acquire() as conn:
        if tenant_id is None:
            tenant_id = uuid4()
            await conn.execute(
                "INSERT INTO identity.tenants (id,name) VALUES ($1,'isolated inference test')", tenant_id
            )
        await conn.execute(
            "INSERT INTO identity.profiles (id,nickname) VALUES ($1,'isolated inference test')", user_id
        )
        await conn.execute(
            "INSERT INTO identity.tenant_members (tenant_id,user_id,role) VALUES ($1,$2,$3)",
            tenant_id, user_id, role,
        )
    return TenantContext(str(user_id), str(tenant_id), tenant_role=role)


def _settings():
    return Settings(
        _env_file=None, codex_path="fixture-codex",
        ai_credential_encryption_key=b64encode(b"K" * 32).decode(),
    )


def _openai(revision, *, key=None):
    return config.ConfigurationUpdate(
        mode="API_KEY", providerCode="openai", modelId="gpt-4.1-mini",
        params={"maxOutputTokens": 120}, expectedBindingRevision=revision,
        credentialAction="REPLACE" if key else "KEEP", apiKey=key,
    )


@pytest.mark.asyncio
async def test_switch_and_rotate_preserve_route_ownership_and_old_snapshots():
    async with asyncpg.create_pool(_isolated_dsn(), min_size=1, max_size=4) as pool:
        owner, another_tenant = await _member(pool), await _member(pool)
        peer = await _member(pool, UUID(owner.tenant_id), "VIEWER")
        scope = config.Scope.personal(owner)
        settings = _settings()
        initial = await config.resolve_personal_route(pool, owner, settings)
        assert initial.mode == "CODEX_CLI"

        credential = "test-api-key-for-owner"
        created = await config.save_configuration(
            pool, owner, settings, scope, _openai(0, key=credential), request_id="config-fixture"
        )
        assert created["bindingRevision"] == 1
        assert created["effectiveRoute"]["mode"] == "API_KEY"
        assert created["configuredProfile"]["hasCredential"] is True
        assert credential not in repr(created)
        first = await config.resolve_personal_route(pool, owner, settings)
        assert (first.provider_code, first.model_id, first.credential) == (
            "openai", "gpt-4.1-mini", credential,
        )
        async with pool.acquire() as conn:
            token = await conn.fetchval(
                "SELECT ciphertext FROM research.ai_inference_credentials WHERE tenant_id=$1",
                UUID(owner.tenant_id),
            )
            assert credential.encode() not in token
        for principal in (peer, another_tenant):
            assert (await config.resolve_personal_route(pool, principal, settings)).mode == "CODEX_CLI"
            async with tenant_transaction(pool, principal.user_id, principal.tenant_id) as conn:
                assert await conn.fetchval(
                    "SELECT count(*) FROM research.ai_inference_credentials WHERE tenant_id=$1",
                    UUID(owner.tenant_id),
                ) == 0

        second_key = "test-replacement-credential"
        await config.save_configuration(
            pool, owner, settings, scope, _openai(1, key=second_key), request_id="config-rotation"
        )
        assert first.credential == credential
        current = await config.resolve_personal_route(pool, owner, settings)
        assert current.credential == second_key
        with pytest.raises(config.RouteError, match="已更新") as changed:
            await config.resolve_personal_route(pool, owner, settings, first.route_version)
        assert changed.value.code == "AI_ROUTE_CHANGED"

        cleared = await config.save_configuration(
            pool, owner, settings, scope, config.ConfigurationUpdate(
                mode="CODEX_CLI", expectedBindingRevision=2, credentialAction="CLEAR"
            ), request_id="config-clear",
        )
        assert cleared["effectiveRoute"]["mode"] == "CODEX_CLI"
        assert cleared["configuredProfile"] is None
        async with pool.acquire() as conn:
            assert await conn.fetchval(
                "SELECT count(*) FROM research.ai_inference_credentials WHERE tenant_id=$1 AND revoked_at IS NULL",
                UUID(owner.tenant_id),
            ) == 0


@pytest.mark.asyncio
async def test_concurrent_first_save_creates_only_the_winning_profile_revision():
    async with asyncpg.create_pool(_isolated_dsn(), min_size=1, max_size=4) as pool:
        user = await _member(pool)
        scope = config.Scope.personal(user)
        results = await asyncio.gather(
            config.save_configuration(
                pool, user, _settings(), scope, _openai(0, key="fixture-a"), request_id="concurrent-a"
            ),
            config.save_configuration(
                pool, user, _settings(), scope, _openai(0, key="fixture-b"), request_id="concurrent-b"
            ),
            return_exceptions=True,
        )
        winner = next(result for result in results if isinstance(result, dict))
        conflict = next(result for result in results if isinstance(result, Exception))
        assert winner["bindingRevision"] == 1
        assert isinstance(conflict, config.RouteError)
        assert conflict.code == "AI_ROUTE_CHANGED"
        async with pool.acquire() as conn:
            assert await conn.fetchval(
                "SELECT count(*) FROM research.ai_inference_profiles WHERE tenant_id=$1",
                UUID(user.tenant_id),
            ) == 1


@pytest.mark.asyncio
async def test_tenant_binding_and_report_egress_require_current_admin_and_do_not_change_personal_route():
    async with asyncpg.create_pool(_isolated_dsn(), min_size=1, max_size=4) as pool:
        owner = await _member(pool)
        member = await _member(pool, UUID(owner.tenant_id), "VIEWER")
        settings = _settings()
        await config.save_configuration(
            pool, owner, settings, config.Scope.tenant(owner),
            _openai(0, key="test-tenant-route"), request_id="scope-fixture",
        )
        assert (await config.resolve_personal_route(pool, owner, settings)).mode == "CODEX_CLI"
        tenant_route = await config.resolve_tenant_route(pool, owner, settings)
        assert tenant_route.credential == "test-tenant-route"
        assert await config.private_context_allowed(pool, member, "openai") is False
        update = config.EgressUpdate(
            providerCode="openai", expectedPolicyRevision=0, allowPrivateContext=True
        )
        with pytest.raises(config.AppError) as denied:
            await config.save_egress_policy(pool, member, update, request_id="egress-denied")
        assert denied.value.http_status == 403
        saved = await config.save_egress_policy(pool, owner, update, request_id="egress-permitted")
        assert saved["policyRevision"] == 1
        changed_route = await config.resolve_tenant_route(pool, owner, settings)
        assert changed_route.route_version != tenant_route.route_version
        assert await config.private_context_allowed(pool, member, "openai")
        assert await config.private_context_allowed(pool, member, "deepseek") is False
        with pytest.raises(config.RouteError) as stale:
            await config.save_egress_policy(pool, owner, update, request_id="egress-stale")
        assert stale.value.http_status == 409


@pytest.mark.asyncio
async def test_revoked_member_cannot_get_a_cli_route_for_a_hidden_api_binding():
    async with asyncpg.create_pool(_isolated_dsn(), min_size=1, max_size=4) as pool:
        user = await _member(pool)
        await config.save_configuration(
            pool, user, _settings(), config.Scope.personal(user),
            _openai(0, key="test-removed-member"), request_id="member-removed",
        )
        async with pool.acquire() as conn:
            await conn.execute(
                "DELETE FROM identity.tenant_members WHERE tenant_id=$1 AND user_id=$2",
                UUID(user.tenant_id), UUID(user.user_id),
            )
        with pytest.raises(config.AppError) as denied:
            await config.resolve_personal_route(pool, user, _settings())
        assert denied.value.http_status == 403
