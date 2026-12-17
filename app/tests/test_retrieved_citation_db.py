import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
from test_knowledge_delivery_db import (
    Provider,
    configure,
    message,
    sql,
    submit,
)
from test_knowledge_delivery_db import (
    db as db,
)
from test_knowledge_delivery_db import (
    ingestion_policy as ingestion_policy,
)
from test_knowledge_retrieval import _principal, _request

from app.application.dto.retrieval import Citation
from app.application.ports.knowledge_provider import (
    ProviderChunk,
    ProviderDefinition,
    ProviderRetrievalResult,
)
from app.application.services import knowledge_retrieval_service as retrieval
from app.domain.security import Principal
from app.infrastructure.messaging.delivery_handlers import get_delivery_handlers
from app.infrastructure.messaging.durable_tasks import DurableTasks
from app.infrastructure.storage.postgres import get_db_session
from app.interfaces.http.middleware.auth import get_web_current_user
from app.main import app
from core.config import Settings


def principal() -> Principal:
    now = datetime.now(UTC)
    return Principal(
        actor_type="user",
        subject="web-user",
        issuer="https://identity.example.test",
        app="knowbase",
        surface="web",
        audience="tpl-web-client",
        actor_id=uuid.UUID("00000000-0000-4000-8000-000000000001"),
        roles=("member",),
        scopes=frozenset({"profile:read"}),
        authenticated_at=now,
        expires_at=now + timedelta(minutes=10),
        policy_version="knowbase-web-v2",
    )


async def test_follow_retrieved_citation_and_recheck_ownership_and_visibility(
    db, monkeypatch, ingestion_policy
):
    configure(monkeypatch, Provider())
    await submit(db)
    operation = await message(db)
    assert operation is not None
    await DurableTasks(db, handlers=get_delivery_handlers()).consume(operation)
    monkeypatch.setenv("RETRIEVAL_DATASET_ALLOWLIST", "market-news")
    config = Settings()
    monkeypatch.setattr(retrieval, "get_settings", lambda: config)
    monkeypatch.setattr(
        retrieval,
        "provider_definition",
        lambda _: ProviderDefinition("ragflow", True, "hash", 120, 1),
    )
    client = AsyncMock()
    chunk = ProviderChunk("chunk-1", "dataset-1", "document-1", "Verified excerpt", 0.9)
    client.retrieve.return_value = ProviderRetrievalResult([chunk], 1)
    monkeypatch.setattr(retrieval, "create_provider", lambda *a, **kw: client)
    viewer = principal()
    request = _request(filters={}, token_budget=100)
    assert viewer.actor_id
    request.security_context.actor_id = viewer.actor_id
    request.security_context.actor_type = "human"
    async with db() as session:
        result = await retrieval.retrieve_knowledge(
            session,
            request,
            service_principal=_principal(config.retrieval_auth_required_scope),
        )
    link = Citation.from_evidence(result.evidence[0]).source_href

    async def session_override():
        async with db() as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db_session, session_override)
    monkeypatch.setitem(app.dependency_overrides, get_web_current_user, lambda: viewer)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        follow_redirects=False,
    ) as browser:
        source = await browser.get(link)
        assert source.status_code == 200, source.text
        assert "location" not in source.headers
        assert source.json()["content"] == chunk.content
        assert source.json()["source_document_version_id"] == str(
            result.evidence[0].source_document_version_id
        )
        assert "no-store" in source.headers["cache-control"]
        monkeypatch.setitem(
            app.dependency_overrides,
            get_web_current_user,
            lambda: viewer.model_copy(update={"actor_id": uuid.uuid4()}),
        )
        assert (await browser.get(link)).status_code == 404
        monkeypatch.setitem(
            app.dependency_overrides, get_web_current_user, lambda: viewer
        )
        await sql(db, "UPDATE knowledge_document SET status='withdrawn'")
        assert (await browser.get(link)).status_code == 404
