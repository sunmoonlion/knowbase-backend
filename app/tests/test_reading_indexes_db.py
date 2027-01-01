"""Only a current approved text can supply the two retrieval indexes."""

import asyncio
from uuid import UUID

import httpx
import pytest
from disposal_support import restrict
from fastapi import FastAPI
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_knowledge_delivery_db import (
    Provider,
    authorized_settings,
    configure,
    message,
    submit,
)
from test_user_runs_db import ALICE
from test_user_runs_db import world as world

from app.application.errors.exceptions import ForbiddenError
from app.infrastructure.messaging import index_delivery as service
from app.infrastructure.messaging import provider_delivery
from app.infrastructure.messaging.delivery_handlers import get_delivery_handlers
from app.infrastructure.messaging.durable_tasks import DurableTasks
from app.infrastructure.repositories import reading_indexes as indexes
from app.infrastructure.storage.postgres import get_db_session
from app.interfaces.errors.exception_handlers import register_exception_handlers
from app.interfaces.http.middleware.auth import require_knowbase_admin
from app.interfaces.http.routes import router
from core.config import Settings


async def test_only_approved_text_produces_one_job_per_search_scope(world, db):
    material, _ = await world.upload(ALICE, "note.txt", b"blue sky", process=True)
    [order] = await world.runs.pending_processing("knowfeed")
    assert order.material_id == material.id and order.kind == "text"
    grant = await world.runs.issue_processing("knowfeed", order)

    async def finish():
        return await world.runs.write_rendition(
            "knowfeed", grant.id, "text", order.rule, b"blue sky"
        )

    first = await finish()
    assert await finish() == first
    assert await sql(db, "SELECT count(*) FROM approved_reading WHERE current") == 1
    assert await sql(db, "SELECT count(*) FROM knowledge_ingestion_job") == 2
    assert await sql(db, "SELECT count(*) FROM reading_attempt") == 1


async def test_arbitrary_artifact_cannot_dispatch_a_formal_index(db):
    app = FastAPI()
    app.include_router(router, prefix="/api")
    register_exception_handlers(app)

    async def session():
        async with db() as s:
            yield s

    app.dependency_overrides[get_db_session] = session
    app.dependency_overrides[require_knowbase_admin] = lambda: ALICE

    original = "00000000-0000-4000-8000-000000000011"
    payload = dict(
        contract_version=1,
        operation="upsert",
        source_app="knowfeed-app",
        distribution_id=original,
        source_document_id=original,
        source_document_version_id=original,
        artifact=dict(
            artifact_type="clean_markdown",
            uri="s3://development-knowfeed-originals/knowfeed/original/doc/clean.md",
            storage_version="version-1",
            sha256="a" * 64,
            size_bytes=7,
            content_type="text/markdown",
        ),
        dataset_key="market-news",
        idempotency_key="legacy",
        correlation_id=original,
        document=dict(
            title="example", canonical_url="https://example.test", content_hash="b" * 64
        ),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://knowbase"
    ) as browser:
        # Mount the real route tree. A denial from a leftover handler is not removal.
        old = await browser.post(
            "/api/internal/v1/knowledge/retrievals",
            json={"query": "price", "dataset_keys": ["default"]},
        )
        citation = await browser.get(f"/api/web/v1/citations/{original}/source")
        assert (
            old.status_code,
            citation.status_code,
            await sql(db, "SELECT count(*) FROM user_data_read"),
        ) == (404, 404, 0)
        assert not any(
            "knowledge/retrievals" in p or "/citations/" in p or "/ingestions" in p
            for p in app.openapi()["paths"]
        )
        for name in (
            "retrieved_citation",
            "knowledge_document_version",
            "knowledge_document",
        ):
            assert await sql(db, "SELECT to_regclass(:name)", name=name) is None
        for path in (
            "/api/knowledge/ingestions",
            "/api/internal/v1/knowledge/ingestions",
            *(
                f"/api/knowledge/ingestions/{original}/{action}"
                for action in ("status", "dispatch", "retry")
            ),
        ):
            response = await browser.post(
                path, json=payload if path.endswith("ingestions") else {"force": True}
            )
            assert response.status_code == 404
    assert (
        await sql(db, "SELECT count(*) FROM knowledge_ingestion_job"),
        await sql(db, "SELECT count(*) FROM outbox_message"),
    ) == (0, 0)


async def test_disabled_during_provider_read_cannot_publish_a_searchable_document(
    db, world, monkeypatch
):
    class Delayed(Provider):
        async def get_document(self, dataset_id, document_id):
            document = await super().get_document(dataset_id, document_id)
            if document["run"] == "DONE":
                material = await sql(db, "SELECT item_id FROM user_data_version")
                await restrict(db, world.lib, material)
            return document

    fake = Delayed()
    configure(monkeypatch, fake)
    await submit(db)
    runner = DurableTasks(db, handlers=get_delivery_handlers())
    mid = await message(db)
    with pytest.raises(ForbiddenError):
        await runner.consume(mid)
    assert (
        await sql(
            db,
            "SELECT count(indexed_document) FROM knowledge_ingestion_job",
        )
        == 0
    )
    assert await sql(db, "SELECT count(*) FROM published_text") == 0
    assert await sql(db, "SELECT count(*) FROM indexable_text") == 0
    assert fake.uploads == fake.parses == 1


async def test_web_unknown_create_checks_original_key_only(db, monkeypatch):
    settings = Settings(
        web_index_url="https://search.test",
        web_index_name="originals",
        web_index_id="one",
        web_index_write_key="trial",
    )
    monkeypatch.setattr(service, "get_settings", lambda: settings)
    observed = None
    creates = 0
    visible = False

    async def handler(request):
        nonlocal observed, creates
        path = request.url.path
        if path.endswith("_settings"):
            return httpx.Response(
                200, json={"originals": {"settings": {"index": {"uuid": "one"}}}}
            )
        reading = path.split("/")[-1]
        assert UUID(reading)
        if request.method == "PUT":
            import json

            creates += 1
            observed = json.loads(request.content)
            raise httpx.ReadTimeout("lost")
        assert request.method == "GET"
        return httpx.Response(
            200 if visible else 404,
            json={
                "_id": reading,
                "found": visible,
                "_source": observed if visible else None,
            },
        )

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: client(transport=httpx.MockTransport(handler), **kw),
    )
    await submit(db)
    worker = DurableTasks(db, handlers=get_delivery_handlers())
    mid = await message(db)
    for _ in range(2):
        with pytest.raises(provider_delivery.ProviderOutcomeUnknown):
            await worker.consume(mid)
    assert creates == 1
    assert (
        await sql(
            db,
            "SELECT count(indexed_document) FROM knowledge_ingestion_job",
        )
        == 0
    )
    visible = True
    assert await worker.consume(mid)
    assert not await worker.consume(mid)
    assert creates == 1
    assert (
        await sql(
            db,
            "SELECT count(indexed_document) FROM knowledge_ingestion_job",
        )
        == 1
    )
    assert await sql(db, "SELECT count(*) FROM outbox_message") == 1


async def test_initially_unbound_can_start_once_and_unknown_is_never_requeued(
    db, monkeypatch
):
    monkeypatch.setattr(service, "get_settings", lambda: Settings())
    await submit(db)
    assert await sql(db, "SELECT count(*) FROM outbox_message") == 0

    async def collect():
        async with db() as session, session.begin():
            return await indexes.collect_missing(session, authorized_settings())

    await asyncio.gather(*(collect() for _ in range(4)))
    assert await sql(db, "SELECT count(*) FROM outbox_message") == 1
    assert (
        await sql(
            db, "SELECT count(*) FROM knowledge_ingestion_job WHERE status='paused'"
        )
        == 1
    )
    fake = Provider("upload")
    configure(monkeypatch, fake)
    with pytest.raises(provider_delivery.ProviderOutcomeUnknown):
        await DurableTasks(db, handlers=get_delivery_handlers()).consume(
            await message(db)
        )
    assert await collect() == 0
    assert await sql(db, "SELECT count(*) FROM outbox_message") == 1
    assert fake.uploads == 1 and fake.parses == 0
