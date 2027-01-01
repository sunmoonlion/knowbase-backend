"""Pin the issued document before losing local text. Never delete a dataset."""

import hashlib
from collections.abc import Callable
from uuid import UUID

from pydantic import BaseModel, ConfigDict
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import AppException, ForbiddenError
from app.application.ports.knowledge_provider import (
    ProviderDataset,
    ProviderDocumentAbsent,
    ProviderProtocolError,
)
from app.domain.reading_index import IndexSource, Purpose
from app.domain.semantic_catalog import fingerprint
from app.domain.user_readings import text_digest
from app.infrastructure.external import knowledge_provider, web_index
from app.infrastructure.models.knowledge import (
    KnowledgeIngestionJob,
    KnowledgeProviderOperation,
)
from app.infrastructure.repositories import reading_indexes as indexes
from app.infrastructure.repositories.reading_content import body


class Document(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    purpose: Purpose
    reading: UUID
    digest: str
    size: int
    stamp: str
    revision: str | None = None


def stamp(job: KnowledgeIngestionJob, op: KnowledgeProviderOperation) -> str:
    return fingerprint(
        [
            job.reading_basis,
            job.indexed_dataset,
            job.indexed_document,
            op.operation_key,
            op.state,
            op.intent,
            op.receipt,
        ]
    )


async def journal(db: AsyncSession, job: KnowledgeIngestionJob):
    method = "web" if job.profile_key == "web" else "upload"
    return await db.get(
        KnowledgeProviderOperation, f"{method}:{indexes.upload_identity(job)}"
    )


async def pin(db: AsyncSession, key: UUID, edition: UUID) -> str | None:
    job = await db.get(KnowledgeIngestionJob, key, with_for_update=True)
    if not job:
        raise AppException("index_changed", 409)
    src = indexes.validated_source(job, IndexSource.model_validate(job.reading_basis))
    op = await journal(db, job)
    if src.version != edition or job.status in (
        "running",
        "legacy_binding_missing",
        "reconciliation_required",
    ):
        raise AppException("index_changed", 409)
    if (
        (op is None or op.state == "intent")
        and job.status in ("paused", "accepted", "failed")
        and not job.indexed_document
    ):
        # The source is withdrawn. This reservation never reached provider dispatch.
        return None
    content = await body(db, src.reading)
    if (
        not op
        or op.state != "confirmed"
        or not content
        or text_digest(content) != src.digest
    ):
        raise AppException("index_unconfirmed", 409)
    data = content.body.encode()
    return Document(
        purpose="web" if job.profile_key == "web" else "evidence",
        reading=src.reading,
        size=len(data),
        digest=hashlib.sha256(data).hexdigest(),
        stamp=stamp(job, op),
    ).model_dump_json()


async def verify_all(db: AsyncSession, record: UUID, edition: UUID) -> None:
    rows = await db.execute(
        text("""
        SELECT operation,source,tag FROM disposal_step WHERE record=:key
          AND edition=:v AND part='index' AND state<>'released'
          ORDER BY operation FOR UPDATE
    """),
        dict(key=record, v=edition),
    )
    for row in rows:
        verified = await check(db, row.source, edition, row.tag)
        if not verified:
            raise ProviderProtocolError("No original indexed document")
        if verified != row.tag:
            await db.execute(
                text("""
                UPDATE disposal_step SET tag=:tag WHERE operation=:op
            """),
                dict(op=row.operation, tag=verified),
            )


async def check(
    db: AsyncSession,
    key: UUID,
    edition: UUID,
    tag: str | None,
    *,
    before_erase: Callable[[], None] | None = None,
) -> str | None:
    if not tag:
        raise ProviderProtocolError("Missing document receipt")
    doc = Document.model_validate_json(tag)
    settings = indexes.get_settings()
    job = await db.get(KnowledgeIngestionJob, key)
    if not job:
        raise ProviderProtocolError("Missing ingestion")
    op = await journal(db, job)
    try:
        binding = indexes.require_job_binding(job, settings)
        src = indexes.validated_source(
            job, IndexSource.model_validate(job.reading_basis)
        )
    except ForbiddenError as exc:
        raise ProviderProtocolError("Index binding changed") from exc
    if (
        not op
        or src.version != edition
        or src.reading != doc.reading
        or job.profile_key != doc.purpose
        or stamp(job, op) != doc.stamp
        or job.indexed_dataset not in (None, binding.dataset_id)
    ):
        raise ProviderProtocolError("Document receipt changed")
    if doc.purpose == "web":
        expected = {
            "index": binding.dataset_id,
            "reading": str(doc.reading),
            "digest": doc.digest,
        }
        if (
            op.intent != expected
            or op.receipt != expected
            or job.indexed_document not in (None, str(doc.reading))
        ):
            raise ProviderProtocolError("Unexpected web index receipt")
        async with web_index.web_index(settings, writer=True) as client:
            if before_erase:
                if not doc.revision:
                    raise ProviderProtocolError("Unverified web revision")
                before_erase()
                await web_index.erase(client, doc.reading, doc.revision)
                return None
            rev = await web_index.revision(client, doc.reading, doc.digest)
            if rev is None:
                return None
            if doc.revision and doc.revision != rev:
                raise ProviderProtocolError("Indexed revision changed")
            return doc.model_copy(update={"revision": rev}).model_dump_json()
    client = knowledge_provider.create_provider(settings)
    try:
        scope = await client.scope()
        dataset = binding.dataset_id
        name = binding.dataset_name
        matches = await client.find_datasets(name)
        document = op.receipt.get("document_id")
        filename = indexes.document_name(job, doc.digest)
        if (
            matches != [ProviderDataset(dataset, name)]
            or not isinstance(document, str)
            or not document
            or job.indexed_document not in (None, document)
            or op.intent != indexes.upload_intent(job, scope, dataset, doc.digest)
            or op.receipt
            != {
                "dataset_id": dataset,
                "document_id": document,
                "filename": filename,
                "sha256": doc.digest,
            }
        ):
            raise ProviderProtocolError("Unexpected evidence receipt")
        try:
            observed = await client.get_document(dataset, document)
        except ProviderDocumentAbsent:
            return None
        if (observed.id, observed.dataset_id, observed.name) != (
            document,
            dataset,
            filename,
        ):
            raise ProviderProtocolError("Evidence document changed")
        await client.verify_document_content(
            dataset, document, size=doc.size, sha256=doc.digest
        )
        if before_erase:
            before_erase()
            await client.erase_document(dataset, document)
        return tag
    finally:
        await client.close()
