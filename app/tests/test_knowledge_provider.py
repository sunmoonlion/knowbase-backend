"""The adapter boundary is executable, not just a Protocol declaration."""

from __future__ import annotations

import ast
import asyncio
import hashlib
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest

from app.application.ports.knowledge_provider import (
    ParseStatus,
    ProviderError,
    ProviderProtocolError,
    ProviderTimeoutError,
)
from app.infrastructure.external import knowledge_provider as composition
from app.infrastructure.external.ragflow import RAGFlowClient, RAGFlowRetrievalResult
from app.infrastructure.external.ragflow_provider import (
    RAGFlowProvider,
    _document,
    normalize_retrieval,
)
from app.infrastructure.repositories import evidence_search as retrieval
from core.config import Settings


def settings():
    return Settings.model_validate(
        dict(
            RAGFLOW_API_BASE="https://provider.example.test/",
            RAGFLOW_API_KEY="test-only",
        )
    )


@pytest.mark.parametrize(
    "value,expected",
    [
        ("0", ParseStatus.NOT_STARTED),
        (1, ParseStatus.RUNNING),
        (2, ParseStatus.CANCELLED),
        ("3", ParseStatus.SUCCEEDED),
        (4, ParseStatus.FAILED),
        (5, ParseStatus.QUEUED),
        (" done ", ParseStatus.SUCCEEDED),
        ("new-state", ParseStatus.UNKNOWN),
        (None, ParseStatus.UNKNOWN),
    ],
)
def test_adapter_normalizes_vendor_parse_values(value, expected):
    document = _document({"id": "d", "dataset_id": "s", "name": "n", "run": value})
    assert document.parse_status is expected


@pytest.mark.parametrize("field", ["id", "dataset_id", "name"])
@pytest.mark.parametrize("bad", [None, "", 123])
def test_adapter_rejects_invalid_document_identity(field, bad):
    raw = {"id": "d", "dataset_id": "s", "name": "n"}
    raw[field] = bad
    with pytest.raises(ProviderProtocolError):
        _document(raw)


async def test_scope_digest_is_compatible_and_tenant_changes_are_visible():
    client = AsyncMock()
    client.get_tenant_models.return_value = {"tenant_id": "one"}
    adapter = RAGFlowProvider(settings(), client=client)
    assert (
        await adapter.scope()
        == hashlib.sha256(b"https://provider.example.test|one").hexdigest()
    )
    old = await adapter.scope()
    client.get_tenant_models.return_value = {"tenant_id": "two"}
    assert await adapter.scope() != old
    client.get_tenant_models.return_value = {}
    with pytest.raises(ProviderProtocolError):
        await adapter.scope()
    await adapter.close()
    client.close.assert_awaited_once()


def test_adapter_normalizes_retrieval_aliases_and_invalid_scores():
    result = normalize_retrieval(
        RAGFlowRetrievalResult(
            chunks=[
                {
                    "chunk_id": "c",
                    "doc_id": "d",
                    "dataset_id": "s",
                    "content_with_weight": " text ",
                    "score": "0.7",
                    "vector_similarity": float("nan"),
                    "term_similarity": 9,
                }
            ],
            total=3,
        )
    )
    chunk = result.chunks[0]
    assert (chunk.id, chunk.dataset_id, chunk.document_id, chunk.content) == (
        "c",
        "s",
        "d",
        "text",
    )
    assert (chunk.score, chunk.term_similarity, chunk.vector_similarity) == (0.7, 1, 0)
    assert result.total == 3


async def test_real_http_adapter_preserves_retrieval_filter_and_neutral_result():
    requests = []

    def handler(request):
        import json

        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "chunks": [
                        {
                            "id": "c",
                            "doc_id": "d",
                            "dataset_id": "s",
                            "content_with_weight": "hit",
                            "similarity": 0.9,
                        }
                    ],
                    "total": 1,
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = RAGFlowClient(settings(), client=http)
        adapter = RAGFlowProvider(settings(), client=client)
        result = await adapter.retrieve(
            question="q", dataset_ids=["s"], document_ids=["d"], top_k=2
        )
        assert result.chunks[0].content == "hit"
        assert requests[0]["dataset_ids"] == ["s"]
        assert requests[0]["document_ids"] == ["d"]
        await adapter.close()
        assert (
            not http.is_closed
        )  # Injected HTTP client's lifetime stays with its owner.


async def test_transport_timeout_is_a_neutral_provider_error():
    def handler(request):
        raise httpx.ReadTimeout("test", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        adapter = RAGFlowProvider(
            settings(), client=RAGFlowClient(settings(), client=http)
        )
        with pytest.raises(ProviderTimeoutError):
            await adapter.retrieve(
                question="q", dataset_ids=["s"], document_ids=["d"], top_k=1
            )


def test_composition_is_explicit_and_unknown_provider_fails_closed(monkeypatch):
    definition = composition.provider_definition(settings())
    assert definition.name == "ragflow" and definition.enabled
    assert not composition.provider_definition(Settings()).enabled
    monkeypatch.setattr(
        composition,
        "provider_definition",
        lambda _: replace(definition, name="uninstalled"),
    )
    with pytest.raises(ProviderProtocolError, match="unsupported"):
        composition.create_provider(settings())


def test_business_modules_do_not_import_vendor_client_or_wire_helpers():
    root = Path(__file__).resolve().parents[1]
    for name in (
        "infrastructure/messaging/provider_delivery",
        "infrastructure/messaging/index_delivery",
        "infrastructure/repositories/evidence_search",
        "infrastructure/repositories/reading_indexes",
    ):
        source = (root / f"app/{name}.py").read_text()
        tree = ast.parse(source)
        imports = [
            node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
        ]
        assert "app.infrastructure.external.ragflow" not in imports
        assert "app.infrastructure.external.ragflow_provider" not in imports
        for symbol in (
            "RAGFlowClient",
            "_normalise_run",
            "content_with_weight",
            "get_tenant_models",
            "ragflow_api_base",
        ):
            assert symbol not in source
    port = (root / "app/application/ports/knowledge_provider.py").read_text()
    assert "from app.infrastructure" not in port


async def test_ragflow_retrieval_uses_only_resolved_provider_bindings() -> None:
    import json
    from typing import Any

    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "chunks": [
                        {
                            "id": "chunk-1",
                            "dataset_id": "dataset-1",
                            "document_id": "document-1",
                            "content": "answer",
                        }
                    ],
                    "total": 1,
                },
            },
        )

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = RAGFlowClient(
        Settings.model_validate(
            dict(RAGFLOW_API_BASE="http://ragflow:9380", RAGFLOW_API_KEY="secret")
        ),
        client=http_client,
    )
    result = await client.retrieve(
        question="question",
        dataset_ids=["dataset-1"],
        document_ids=["document-1"],
        top_k=5,
    )
    await http_client.aclose()

    assert result.total == 1
    assert captured["dataset_ids"] == ["dataset-1"]
    assert captured["document_ids"] == ["document-1"]
    assert captured["question"] == "question"


@pytest.mark.parametrize(
    "error",
    [
        ProviderTimeoutError,
        ProviderProtocolError,
        ProviderError,
        asyncio.CancelledError,
    ],
)
async def test_retrieval_closes_port_and_preserves_error_boundary(monkeypatch, error):
    import json

    from app.domain.evidence_search import Lookup, Target

    config = settings().model_copy(
        update={
            "ingestion_dataset_bindings": json.dumps(
                dict(default=dict(dataset_id="verified", dataset_name="approved"))
            )
        }
    )
    monkeypatch.setattr(retrieval, "get_settings", lambda: config)
    client = AsyncMock()
    client.retrieve.side_effect = error()
    monkeypatch.setattr(retrieval, "create_provider", lambda *args, **kwargs: client)
    with pytest.raises(error):
        await retrieval._retrieve(
            Lookup(uuid4(), "question", 1, 1, []), {"doc": Mock(spec=Target)}
        )
    client.close.assert_awaited_once()
