from __future__ import annotations

import httpx
import pytest

from app.application.ports.knowledge_provider import (
    ProviderParseCancelledError,
    ProviderParseError,
)
from app.application.services.knowledge_ingestion_service import (
    classify_ingestion_error,
)
from app.infrastructure.external.ragflow import (
    RAGFlowClient,
    RAGFlowConfigCheck,
    RAGFlowError,
    check_ragflow_config,
)
from app.infrastructure.messaging.celery_producer import CeleryProducer
from app.interfaces.endpoints.knowledge_routes import (
    check_ragflow_config as get_ragflow_config_check,
)
from core.config import Settings


def test_database_url_uses_asyncpg_with_driver_ssl_policy() -> None:
    settings = Settings(
        database_url=(
            "postgresql://knowbase:secret@postgresql:5432/knowbase"
            "?sslmode=require&connect_timeout=10"
        )
    )

    assert settings.database_url == (
        "postgresql+asyncpg://knowbase:secret@postgresql:5432/knowbase"
        "?ssl=require&connect_timeout=10"
    )


def test_ragflow_enabled_requires_base_and_key() -> None:
    assert not Settings.model_validate(
        dict(RAGFLOW_API_BASE="http://ragflow:9380")
    ).ragflow_enabled
    assert not Settings.model_validate(dict(RAGFLOW_API_KEY="token")).ragflow_enabled
    assert Settings.model_validate(
        dict(RAGFLOW_API_BASE="http://ragflow:9380", RAGFLOW_API_KEY="token")
    ).ragflow_enabled


async def test_ragflow_client_wraps_http_errors() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"code": 503, "message": "unavailable"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    ragflow = RAGFlowClient(
        Settings.model_validate(
            dict(RAGFLOW_API_BASE="http://ragflow:9380", RAGFLOW_API_KEY="token")
        ),
        client=client,
    )

    with pytest.raises(RAGFlowError, match="RAGFlow HTTP request failed"):
        await ragflow.list_datasets()

    await client.aclose()


def test_celery_delivery_options_use_platform_queue(monkeypatch) -> None:
    monkeypatch.setenv("CELERY_QUEUE", "knowbase.admin.default")
    from core.config import get_settings

    get_settings.cache_clear()
    options = CeleryProducer()._delivery_options()

    assert options == {
        "queue": "knowbase.admin.default",
        "exchange": "knowbase.admin.default",
        "routing_key": "knowbase.admin.default",
    }
    get_settings.cache_clear()


def test_classify_ingestion_error_marks_ragflow_config_error() -> None:
    status, metadata = classify_ingestion_error(
        RAGFlowError("No default embedding model is set.")
    )

    assert status == "ragflow_config_error"
    assert metadata == {"error_type": "ragflow_config_error"}


def test_classify_ingestion_error_marks_external_ragflow_error() -> None:
    status, metadata = classify_ingestion_error(RAGFlowError("upstream unavailable"))

    assert status == "external_api_error"
    assert metadata == {"error_type": "external_api_error"}


def test_classify_ingestion_error_marks_explicit_parse_failure() -> None:
    status, metadata = classify_ingestion_error(
        ProviderParseError("embedding provider returned a transient TLS failure")
    )

    assert status == "ragflow_parse_failed"
    assert metadata == {"error_type": "ragflow_parse_failed"}


async def test_ragflow_config_check_reports_missing_default_embedding() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/api/v1/datasets":
            return httpx.Response(200, json={"code": 0, "data": []})
        if request.method == "GET" and request.url.path == "/api/v1/users/me/models":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "tenant_id": "tenant-1",
                        "name": "tenant",
                        "llm_id": "chat-model",
                    },
                },
            )
        return httpx.Response(404, json={"code": 404, "message": "unexpected"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    class TestRAGFlowClient(RAGFlowClient):
        def __init__(self, settings: Settings) -> None:
            super().__init__(settings, client=client)

    import app.infrastructure.external.ragflow as ragflow_module

    original_client = ragflow_module.RAGFlowClient
    ragflow_module.RAGFlowClient = TestRAGFlowClient
    try:
        result = await check_ragflow_config(
            Settings.model_validate(
                dict(RAGFLOW_API_BASE="http://ragflow:9380", RAGFLOW_API_KEY="token")
            )
        )
    finally:
        ragflow_module.RAGFlowClient = original_client
        await client.aclose()

    assert result.enabled
    assert result.reachable
    assert not result.has_default_embedding
    assert result.issues == ["RAGFlow tenant has no default embedding model"]
    assert result.details["dataset_list_accessible"] is True
    assert result.details["tenant_id"] == "tenant-1"


async def test_service_ragflow_config_check_masks_secret(monkeypatch) -> None:
    async def fake_check(settings: Settings) -> RAGFlowConfigCheck:
        return RAGFlowConfigCheck(
            enabled=True,
            reachable=True,
            has_default_embedding=True,
            issues=[],
            details={"api_key_configured": True, "tenant_id": "tenant-1"},
        )

    monkeypatch.setattr(
        "app.interfaces.endpoints.knowledge_routes.probe_ragflow",
        fake_check,
    )

    result = await get_ragflow_config_check()

    assert result["ready"] is True
    assert result["details"] == {"api_key_configured": True, "tenant_id": "tenant-1"}
    assert "api_key" not in result["details"]


@pytest.mark.anyio
async def test_cancelled_parse_is_retryable_but_distinguishable() -> None:
    status, metadata = classify_ingestion_error(
        ProviderParseCancelledError("cancelled by operator")
    )
    assert status == "ragflow_parse_failed"
    # 但 error_type 要能区分：取消多为运维动作，排查方向与解析失败不同
    assert metadata["error_type"] == "ragflow_parse_cancelled"
