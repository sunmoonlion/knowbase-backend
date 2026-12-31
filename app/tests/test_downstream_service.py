from __future__ import annotations

import httpx
import pytest
from pydantic_settings import SettingsConfigDict

from app.application.errors.exceptions import BadRequestError
from app.infrastructure.external.downstream_service import DownstreamServiceClient
from core.config import Settings


class IsolatedSettings(Settings):
    model_config = SettingsConfigDict(env_file=None)


class FakeServiceOidc:
    def __init__(self) -> None:
        self.calls: list[dict[str, str]] = []

    async def exchange_client_credentials(self, **values: str):
        self.calls.append(values)
        return {"access_token": "server-only-token", "expires_in": 300}


def settings() -> Settings:
    return IsolatedSettings(
        env="test",
        downstream_base_url="http://research-backend:8000",
        downstream_client_id="tpl-service",
        downstream_client_secret="test-only-secret",
        downstream_scope="research:runs:read",
        downstream_allowed_path_prefixes="/api/internal/v1",
    )


@pytest.mark.asyncio
async def test_downstream_uses_service_identity_and_route_allowlist() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"contract_version": 1})

    oidc = FakeServiceOidc()
    client = DownstreamServiceClient(
        settings(),
        oidc_client=oidc,  # type: ignore[arg-type]
        transport=httpx.MockTransport(handler),
    )
    result = await client.request_json(
        "GET", "/api/internal/v1/runs/1", operation_id="op-downstream-1"
    )
    assert result == {"contract_version": 1}
    assert oidc.calls[0]["client_id"] == "tpl-service"
    assert requests[0].headers["authorization"] == "Bearer server-only-token"
    assert requests[0].headers["x-operation-id"] == "op-downstream-1"

    with pytest.raises(BadRequestError, match="not allowed"):
        await client.request_json(
            "GET", "/api/admin/v1/secrets", operation_id="op-downstream-2"
        )


def test_downstream_configuration_is_complete_and_origin_only() -> None:
    with pytest.raises(ValueError, match="missing"):
        IsolatedSettings(
            downstream_base_url="http://research-backend:8000"
        ).require_downstream_identity()
    with pytest.raises(ValueError, match="origin"):
        IsolatedSettings(
            downstream_base_url="http://research-backend:8000/api",
            downstream_client_id="client",
            downstream_client_secret="secret",
            downstream_scope="scope",
        ).require_downstream_identity()


@pytest.mark.asyncio
async def test_organization_order_requires_runtime_url_and_worker_identity(monkeypatch):
    from uuid import uuid4

    from app.application.errors.exceptions import ServiceUnavailableError
    from app.domain.organization_delivery import ORDERS
    from app.infrastructure.external import organization_turn, relation_client

    current = settings()
    monkeypatch.setattr(relation_client, "get_settings", lambda: current)
    origin = "https://bench.svc.cluster.local/api/internal/v1/knowbot-runtime"
    monkeypatch.setenv("KNOWBENCH_INTERNAL_URL", origin)
    relation_client.service_client.cache_clear()
    try:
        with pytest.raises(ServiceUnavailableError):
            organization_turn.orders()
        for key, value in {
            "CLIENT_ID": "fixture-worker",
            "CLIENT_SECRET": "test-only-secret",
            "DISCOVERY_URL": current.casdoor_discovery_endpoint,
            "BACKCHANNEL_ENDPOINT": "https://id.svc.cluster.local",
            "SCOPE": "knowbench:library-organize",
        }.items():
            monkeypatch.setenv("KNOWBENCH_LIBRARY_ORGANIZE_SERVICE_" + key, value)
        orders = organization_turn.orders()
        requested = []
        op = uuid4()

        def remote(request: httpx.Request):
            requested.append(
                (request.method, str(request.url), request.headers["X-Operation-ID"])
            )
            return httpx.Response(503)

        monkeypatch.setattr(orders, "_oidc", FakeServiceOidc())
        monkeypatch.setattr(orders, "_transport", httpx.MockTransport(remote))
        with pytest.raises(ServiceUnavailableError):
            await organization_turn.lookup(op)
        with pytest.raises(BadRequestError):
            await orders.request_json("POST", ORDERS + "/quote", operation_id=str(op))
        assert requested == [
            ("GET", origin + f"/library-organization/orders/{op}", str(op))
        ]
        relation_client.service_client.cache_clear()
        monkeypatch.setenv("KNOWBENCH_INTERNAL_URL", origin + "-other")
        with pytest.raises(ServiceUnavailableError):
            organization_turn.orders()
    finally:
        relation_client.service_client.cache_clear()
