"""Route settings use authenticated ownership, optimistic locking and sealed keys."""

from base64 import b64encode
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from backend.common.tenancy import TenantContext
from backend.config import Settings
from backend.dependencies import get_pool, get_settings_dep, get_tenant_context


def _settings(*, sealed: bool = True):
    return Settings(
        _env_file=None,
        codex_model="production-approved-codex",
        **(
            {"ai_credential_encryption_key": SecretStr(b64encode(b"T" * 32).decode())}
            if sealed
            else {}
        ),
    )


def _context():
    return TenantContext(str(uuid4()), str(uuid4()))


def test_application_mounts_personal_inference_configuration():
    from backend import main

    app = main.create_app()
    app.dependency_overrides[get_pool] = lambda: object()
    app.dependency_overrides[get_tenant_context] = _context
    app.dependency_overrides[get_settings_dep] = lambda: _settings(sealed=False)
    response = TestClient(app).get("/api/v1/ai/catalog")
    assert response.status_code == 200
    assert response.json()["data"]["providers"][0]["providerCode"] == "codex"
    assert response.json()["data"]["apiKeyEnabled"] is False


@pytest.mark.asyncio
async def test_default_route_is_versioned_against_cli_configuration(monkeypatch):
    from backend.inference import configuration as config

    @asynccontextmanager
    async def tx(_pool, user, tenant):
        assert (user, tenant) == (actor.user_id, actor.tenant_id)
        yield object()

    actor = _context()
    monkeypatch.setattr(config, "tenant_transaction", tx)
    monkeypatch.setattr(config, "_scope_access", AsyncMock())
    monkeypatch.setattr(config, "_read_binding", AsyncMock(return_value=config.Binding()))
    route = await config.resolve_personal_route(object(), actor, _settings())
    assert route.public()["mode"] == "CODEX_CLI"
    assert route.model_id == "production-approved-codex"
    assert route.credential is None

    changed_settings = _settings().model_copy(update={"codex_model": "another-cli-model"})
    with pytest.raises(config.RouteError) as exc:
        await config.resolve_personal_route(
            object(), actor, changed_settings, expected_version=route.route_version
        )
    assert (exc.value.code, exc.value.http_status) == ("AI_ROUTE_CHANGED", 409)


def test_sealed_key_is_bound_to_tenant_user_provider_and_revision():
    from backend.inference import configuration as config

    scope = config.Scope.personal(_context())
    fixture_key = "private-fixture-credential"
    settings = _settings()
    payload = config.seal_credential(settings, scope, "openai", 1, fixture_key)
    assert fixture_key.encode() not in payload
    assert config.unseal_credential(settings, scope, "openai", 1, payload) == fixture_key
    for other_scope, provider, revision in [
        (config.Scope.personal(_context()), "openai", 1),
        (scope, "deepseek", 1),
        (scope, "openai", 2),
    ]:
        with pytest.raises(config.RouteError) as exc:
            config.unseal_credential(settings, other_scope, provider, revision, payload)
        assert exc.value.code == "AI_CREDENTIAL_UNAVAILABLE"


@pytest.mark.asyncio
async def test_stored_api_binding_cannot_switch_to_cli_when_key_unavailable(monkeypatch):
    from backend.inference import configuration as config

    actor = _context()
    profile = config.Profile(
        revision=4,
        provider_code="openai",
        model_id="configured-model",
        params={},
        credential_revision=3,
        sealed_credential=config.seal_credential(
            _settings(), config.Scope.personal(actor), "openai", 3, "fake-key"
        ),
    )

    @asynccontextmanager
    async def tx(*_args):
        yield object()

    monkeypatch.setattr(config, "tenant_transaction", tx)
    monkeypatch.setattr(config, "_scope_access", AsyncMock())
    monkeypatch.setattr(
        config, "_read_binding",
        AsyncMock(return_value=config.Binding(revision=4, mode="API_KEY", profile=profile)),
    )
    with pytest.raises(config.RouteError) as exc:
        await config.resolve_personal_route(object(), actor, _settings(sealed=False))
    assert exc.value.code == "AI_CREDENTIAL_UNAVAILABLE"


def test_public_config_hides_credentials_and_marks_inactive_profile():
    from backend.inference import configuration as config

    profile = config.Profile(1, "openai", "fixture-model", {}, 1, b"sealed-secret")
    binding = config.Binding(revision=2, mode="CODEX_CLI", profile=profile)
    public = config.public_configuration(_settings(), config.Scope.personal(_context()), binding)
    assert public["effectiveRoute"]["mode"] == "CODEX_CLI"
    assert public["configuredProfile"] == {
        "profileRevision": 1,
        "providerCode": "openai",
        "modelId": "fixture-model",
        "params": {},
        "hasCredential": True,
    }
    assert "sealed-secret" not in repr(profile) + repr(public)


def test_probe_requires_tenant_authentication():
    from backend import main

    app = main.create_app()
    app.dependency_overrides[get_pool] = lambda: SimpleNamespace()
    response = TestClient(app).post(
        "/api/v1/ai/me/probe", json={"mode": "CODEX_CLI", "credentialAction": "KEEP"}
    )
    assert response.status_code == 401


def test_cli_probe_returns_verified_status_without_shared_account_details(monkeypatch):
    from backend import main
    from backend.inference import api

    app = main.create_app()
    app.dependency_overrides[get_pool] = lambda: object()
    app.dependency_overrides[get_tenant_context] = _context
    app.dependency_overrides[get_settings_dep] = lambda: _settings().model_copy(
        update={"codex_path": "fixture-codex"}
    )
    monkeypatch.setattr(
        api.codex_client, "account",
        AsyncMock(return_value={
            "status": "UNAVAILABLE", "email": "private-account@example.test",
            "accountFingerprint": "internal-fingerprint",
        }),
    )
    response = TestClient(app).post("/api/v1/ai/me/probe", json={"mode": "CODEX_CLI"})
    assert response.status_code == 200
    assert response.json()["data"]["status"] == "UNAVAILABLE"
    assert "private-account" not in response.text and "internal-fingerprint" not in response.text
    assert response.json()["data"]["models"] == [
        {"id": "production-approved-codex", "label": "production-approved-codex"},
    ]
