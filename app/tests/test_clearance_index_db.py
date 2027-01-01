"""Exercise the two actual ingestion paths before a recorded erasure."""

import json
from datetime import timedelta
from uuid import UUID

import httpx
import pytest
from disposal_support import request_clear
from sqlalchemy import text
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_knowledge_delivery_db import CONTENT, Provider, authorized_settings
from test_user_runs_db import world as world

from app.application.ports.knowledge_provider import ProviderDocumentAbsent
from app.infrastructure.external import knowledge_provider
from app.infrastructure.external.ragflow_provider import RAGFlowProvider
from app.infrastructure.messaging import index_delivery, provider_delivery
from app.infrastructure.messaging.delivery_handlers import get_delivery_handlers
from app.infrastructure.messaging.durable_tasks import DurableTasks
from app.infrastructure.repositories import clearance_steps, reading_indexes

pytestmark = pytest.mark.asyncio


class Evidence(Provider):
    def __init__(self):
        super().__init__()
        self.deleted = []

    async def erase_document(self, dataset_id, document_id):
        self.deleted.append((dataset_id, document_id))
        self.documents.clear()
        raise TimeoutError

    async def get_document(self, dataset_id, document_id):
        if self.documents:
            return await super().get_document(dataset_id, document_id)
        raise ProviderDocumentAbsent()


class Web:
    def __init__(self):
        self.deleted = []
        self.doc = None

    async def handle(self, req):
        path = req.url.path
        assert path.startswith("/originals/")
        if path.endswith("_settings"):
            return httpx.Response(
                200, json={"originals": {"settings": {"index": {"uuid": "one"}}}}
            )
        key = path.split("/")[-1]
        assert UUID(key)
        if req.method == "PUT":
            self.doc = json.loads(req.content)
            return httpx.Response(201)
        if req.method == "DELETE":
            assert (
                req.url.params["if_seq_no"] == "3"
                and req.url.params["if_primary_term"] == "2"
            )
            self.deleted.append(key)
            self.doc = None
            return httpx.Response(200, json={"result": "deleted"})
        assert req.method == "GET"
        return httpx.Response(
            200 if self.doc else 404,
            json={
                "_id": key,
                "_seq_no": 3,
                "_primary_term": 2,
                "found": bool(self.doc),
                "_source": self.doc,
            },
        )


@pytest.mark.parametrize("change", ["unchanged", "body", "scope", "journal"])
async def test_both_indexes_require_individual_confirmations(
    world, db, monkeypatch, change
):
    settings = authorized_settings(
        web_index_url="https://search.test",
        web_index_name="originals",
        web_index_id="one",
        web_index_write_key="trial",
    )
    web, ev = Web(), Evidence()
    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: client(transport=httpx.MockTransport(web.handle), **kw),
    )
    monkeypatch.setattr(index_delivery, "get_settings", lambda: settings)
    monkeypatch.setattr(reading_indexes, "get_settings", lambda: settings)
    monkeypatch.setattr(
        provider_delivery,
        "create_provider",
        lambda settings: RAGFlowProvider(settings, client=ev),
    )
    monkeypatch.setattr(
        knowledge_provider, "create_provider", provider_delivery.create_provider
    )
    m, _ = await world.upload("alice", "article.txt", CONTENT, process=True)
    [order] = await world.runs.pending_processing("knowfeed")
    grant = await world.runs.issue_processing("knowfeed", order)
    r = await world.runs.write_rendition(
        "knowfeed", grant.id, "text", order.rule, CONTENT
    )
    worker = DurableTasks(db, handlers=get_delivery_handlers())
    async with db() as s:
        mids = list(
            await s.scalars(
                text("SELECT id FROM outbox_message WHERE topic='knowledge.ingest.v1'")
            )
        )
    assert len(mids) == 2
    for mid in mids:
        await worker.consume(mid)
    assert web.doc and ev.documents
    op = await request_clear(db, world, m)
    assert await sql(db, "SELECT count(*) FROM disposal_step WHERE part='index'") == 2
    if change == "body":
        web.doc["body"] = "replacement"
        ev.bytes_valid = False
    elif change == "scope":
        settings = settings.model_copy(
            update={"web_index_id": "new", "ragflow_api_base": "https://other.test"}
        )
    elif change == "journal":
        await sql(
            db,
            "UPDATE knowledge_provider_operation SET receipt='{}' "
            "WHERE operation_key NOT LIKE 'parse:%'",
        )
    at = world.lib.now()
    await clearance_steps.advance(db, world.objects, at)
    assert (
        await sql(db, "SELECT state FROM disposal_case WHERE id=:k", k=op.record)
        == "clearing"
    )
    if change != "unchanged":
        # A cross-domain contradiction blocks even the first irreversible write.
        assert await sql(db, "SELECT sum(attempts) FROM disposal_step") == 0
        assert len(world.objects.data) == 1
        assert await sql(db, "SELECT count(*) FROM user_data_text") == 1
    if change == "unchanged":
        assert (
            await sql(
                db,
                "SELECT count(*) FROM disposal_step WHERE state='unknown' "
                "AND part='index'",
            )
            == 1
        )
    for minute in (3, 6):
        await clearance_steps.advance(db, world.objects, at + timedelta(minutes=minute))
    assert ev.deleted == (
        [("dataset-1", "document-1")] if change == "unchanged" else []
    )
    assert web.deleted == ([str(r.id)] if change == "unchanged" else [])
    assert await sql(
        db, "SELECT state FROM disposal_case WHERE id=:k", k=op.record
    ) == ("cleared" if change == "unchanged" else "clearing")
    assert not await sql(db, "SELECT count(*) FROM published_text")
    assert ev.uploads == ev.parses == 1
