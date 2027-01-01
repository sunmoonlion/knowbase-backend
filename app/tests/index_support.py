"""Exercise approved texts through the outbox, simulating only the provider."""

from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable
from typing import Any

from test_durable_delivery_db import sql
from test_knowledge_delivery_db import Provider, configure, service

from app.infrastructure.external import knowledge_provider
from app.infrastructure.external.ragflow import RAGFlowRetrievalResult
from app.infrastructure.external.ragflow_provider import RAGFlowProvider
from app.infrastructure.messaging.delivery_handlers import get_delivery_handlers
from app.infrastructure.messaging.durable_tasks import DurableTasks
from app.infrastructure.repositories import evidence_search, reading_indexes


class SearchProvider(Provider):
    def __init__(self):
        super().__init__()
        self.data = {}
        self.calls = []
        self.during: Callable[[], Awaitable[None]] | None = None
        self.respond: Callable[[list[dict[str, Any]]], list[dict[str, Any]]] | None = (
            None
        )

    async def upload_document(self, dataset_id, artifact):
        result = await super().upload_document(dataset_id, artifact)
        key = result["id"] = self.documents[-1]["id"] = f"document-{self.uploads}"
        self.data[key] = artifact.content
        return result

    async def verify_document_content(self, dataset_id, document_id, *, size, sha256):
        content = self.data[document_id]
        assert len(content) == size and hashlib.sha256(content).hexdigest() == sha256

    async def parse_document(self, dataset_id, document_id):
        self.parses += 1
        next(d for d in self.documents if d["id"] == document_id)["run"] = "DONE"

    async def erase_document(self, dataset_id, document_id):
        assert document_id in self.data
        raise TimeoutError

    async def retrieve(self, *, question, dataset_ids, document_ids, top_k):
        self.calls.append((dataset_ids, document_ids, top_k))
        if self.during:
            await self.during()
        rows = [
            dict(
                id=str(i),
                dataset_id=dataset_ids[0],
                document_id=doc,
                similarity=0.7,
                content=self.data[doc].decode(),
            )
            for i, doc in enumerate(document_ids)
            if any(t in self.data[doc].decode() for t in question.split())
        ]
        if self.respond:
            rows = self.respond(rows)
        return RAGFlowRetrievalResult(chunks=rows, total=len(rows))


async def publish_indexes(db, monkeypatch):
    provider = SearchProvider()
    configure(monkeypatch, provider)
    monkeypatch.setattr(reading_indexes, "get_settings", service.get_settings)
    monkeypatch.setattr(evidence_search, "get_settings", service.get_settings)
    monkeypatch.setattr(
        evidence_search,
        "create_provider",
        lambda settings, **kw: RAGFlowProvider(settings, client=provider),
    )
    monkeypatch.setattr(
        knowledge_provider, "create_provider", evidence_search.create_provider
    )
    async with db() as session, session.begin():
        await reading_indexes.collect_missing(session, service.get_settings())
    runner = DurableTasks(db, handlers=get_delivery_handlers())
    keys = await sql(
        db,
        "SELECT array_agg(id ORDER BY id) FROM outbox_message "
        "WHERE topic='knowledge.ingest.v1'",
    )
    assert keys
    for key in keys:
        assert await runner.consume(key)
    published = await sql(
        db, "SELECT count(*) FROM published_text WHERE purpose='evidence'"
    )
    assert published == len(keys), await sql(
        db,
        """
         SELECT array_agg(concat_ws('/',profile_key,status,last_error))
           FROM knowledge_ingestion_job
    """,
    )
    return provider
