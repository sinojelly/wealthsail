"""The display-reference API keeps reads separate from bounded public refreshes."""

from fastapi.testclient import TestClient

from backend.common.tenancy import TenantContext
from backend.dependencies import get_pool, get_request_id, get_tenant_context
from backend.main import create_app


def client():
    app = create_app()
    app.dependency_overrides[get_pool] = lambda: object()
    app.dependency_overrides[get_request_id] = lambda: "intraday-reference-test"
    app.dependency_overrides[get_tenant_context] = lambda: TenantContext(
        "00000000-0000-0000-0000-000000000001",
        "00000000-0000-0000-0000-000000000002",
        tenant_role="VIEWER",
    )
    return TestClient(app, raise_server_exceptions=False)


def test_intraday_read_returns_public_reference_without_refresh(monkeypatch):
    from backend.funds import intraday_reference

    async def read(pool, ctx, codes, now):
        assert ctx.tenant_role == "VIEWER"
        assert codes == ["024194"]
        return {
            "items": [
                {
                    "fundCode": "024194",
                    "reference": {"changePct": "-1.28", "providerName": "新浪财经"},
                }
            ]
        }

    async def forbidden(*_args, **_kwargs):
        raise AssertionError("GET cannot refresh quotes")

    monkeypatch.setattr(intraday_reference, "read_references", read)
    monkeypatch.setattr(intraday_reference, "refresh_references", forbidden)
    response = client().get(
        "/api/v1/funds/intraday-references", params={"codes": "024194"}
    )
    assert response.status_code == 200
    assert (
        response.json()["data"]["items"][0]["reference"]["providerName"] == "新浪财经"
    )


def test_intraday_refresh_route_accepts_a_bounded_json_command():
    response = client().post(
        "/api/v1/funds/intraday-references/refresh", json={"fundCodes": []}
    )
    assert response.status_code == 400


def test_intraday_read_rejects_an_invalid_or_oversized_code_batch():
    for codes in ["bad", ",024194", ",".join(["024194"] * 33)]:
        response = client().get(
            "/api/v1/funds/intraday-references", params={"codes": codes}
        )
        assert response.status_code == 400


def test_viewer_can_refresh_and_cannot_supply_a_provider_url(monkeypatch):
    from backend.funds import intraday_reference

    async def refresh(pool, ctx, codes, now):
        assert ctx.tenant_role == "VIEWER"
        assert codes == ["024194", "024195"]
        return {"items": [{"fundCode": code, "reference": None} for code in codes]}

    monkeypatch.setattr(intraday_reference, "refresh_references", refresh)
    response = client().post(
        "/api/v1/funds/intraday-references/refresh",
        json={"fundCodes": ["024194", "024195"]},
    )
    assert response.status_code == 200
    assert len(response.json()["data"]["items"]) == 2
    for body in [
        {"fundCodes": ["024194"], "providerUrl": "https://example.invalid/"},
        {"fundCodes": ["024194"] * 33},
        {"fundCodes": [24194]},
        {"fundCodes": ["not-a-fund"]},
        {"fund_codes": ["024194"]},
    ]:
        assert (
            client()
            .post("/api/v1/funds/intraday-references/refresh", json=body)
            .status_code
            == 400
        )


def test_intraday_references_require_authentication():
    app = create_app()
    app.dependency_overrides[get_pool] = lambda: object()
    response = TestClient(app).get(
        "/api/v1/funds/intraday-references", params={"codes": "024194"}
    )
    assert response.status_code == 401


def test_refresh_reports_an_existing_shared_fetch_as_accepted(monkeypatch):
    from backend.funds import intraday_reference

    async def pending(*_args, **_kwargs):
        return {"items": [{"fundCode": "024194", "refreshStatus": "IN_PROGRESS"}]}

    monkeypatch.setattr(intraday_reference, "refresh_references", pending)
    response = client().post(
        "/api/v1/funds/intraday-references/refresh", json={"fundCodes": ["024194"]}
    )
    assert response.status_code == 202
    assert response.json()["data"]["items"][0]["refreshStatus"] == "IN_PROGRESS"


def test_viewer_can_enqueue_reference_lookup_independently_of_quote_collection(
    monkeypatch,
):
    from backend.funds import intraday_reference

    async def enqueue(pool, ctx, codes, now):
        assert ctx.tenant_role == "VIEWER" and codes == ["011035"]
        return {
            "items": [{"fundCode": "011035", "mappingLookup": {"status": "PENDING"}}]
        }

    monkeypatch.setattr(
        intraday_reference, "request_reference_mappings", enqueue, raising=False
    )
    response = client().post(
        "/api/v1/funds/intraday-references/mappings/refresh",
        json={"fundCodes": ["011035"]},
    )
    assert response.status_code == 202
    assert response.json()["data"]["items"][0]["mappingLookup"]["status"] == "PENDING"
