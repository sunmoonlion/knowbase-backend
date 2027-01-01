"""Validate both the index destination and the original authority to derive it."""

from __future__ import annotations

import hashlib
import uuid
from uuid import UUID

from sqlalchemy import column, func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.outbox import OutboxEvent
from app.application.errors.exceptions import ForbiddenError
from app.application.ports.delivery import delivery_for
from app.application.ports.knowledge_provider import ProviderError
from app.domain.library_reader import ReadWindow, covered_text
from app.domain.library_search import ListedEntry
from app.domain.reading_index import (
    EXECUTION_KEY,
    EXECUTION_MARKER,
    IndexSource,
    IndexStatus,
    IngestionExecution,
    Purpose,
    status_entry,
    unavailable_index,
)
from app.domain.user_data import UserDataError, conflict, not_found, refused
from app.domain.user_readings import Page, TextReading, text_digest
from app.infrastructure.external.knowledge_provider import provider_definition
from app.infrastructure.external.web_index import contains
from app.infrastructure.models.knowledge import (
    KnowledgeIngestionJob,
)
from app.infrastructure.models.user_data import (
    UserDataHolding,
    UserDataRead,
    UserDataVersion,
)
from app.infrastructure.repositories.reading_content import body
from core.config import Settings, get_settings
from core.ingestion_policy import DatasetBinding, parse_bindings

SNAPSHOT_KEY = "ingestion_binding_v1"


def resolve_binding(settings: Settings, dataset_key: str | None) -> DatasetBinding:
    binding = parse_bindings(settings.ingestion_dataset_bindings).get(dataset_key or "")
    if binding is None:
        raise ForbiddenError(
            "ingestion dataset is not authorized", code="ingestion_dataset_denied"
        )
    return binding


def binding_snapshot(
    settings: Settings, dataset_key: str | None, purpose: str
) -> dict[str, str]:
    if (
        purpose == "web"
        and settings.web_index_url
        and settings.web_index_id
        and settings.web_index_name
    ):
        binding = DatasetBinding(settings.web_index_id, settings.web_index_name)
        fingerprint = hashlib.sha256(settings.web_index_url.encode()).hexdigest()
    elif purpose == "evidence" and provider_definition(settings).enabled:
        binding = resolve_binding(settings, dataset_key)
        fingerprint = provider_definition(settings).endpoint_fingerprint
    else:
        raise ForbiddenError("index is unavailable", code="index_unavailable")
    return dict(
        dataset_key=dataset_key or "",
        dataset_id=binding.dataset_id,
        dataset_name=binding.dataset_name,
        provider_base_sha256=fingerprint,
        purpose=purpose,
    )


def require_job_binding(
    job: KnowledgeIngestionJob, settings: Settings
) -> DatasetBinding:
    expected = binding_snapshot(settings, job.target_dataset, job.profile_key)
    # Metadata and later journal entries cannot confer execution authority.
    history = job.status_history or [{}]
    first = history[0]
    if (
        len(history) > 1
        and first.get("status") == "paused"
        and first.get("metadata") == unbound()
    ):
        first = history[1]
    snapshot = first.get("metadata", {}).get(SNAPSHOT_KEY)
    if first.get("status") != "accepted" or snapshot != expected:
        raise ForbiddenError(
            "ingestion binding is missing or changed", code="ingestion_binding_changed"
        )
    return DatasetBinding(expected["dataset_id"], expected["dataset_name"])


async def approved_source(
    session: AsyncSession, reading: UUID, *, lock: bool = False
) -> IndexSource | None:
    row = (
        (
            await session.execute(
                text(
                    "SELECT * FROM indexable_text WHERE reading=:id"
                    + (" FOR SHARE" if lock else "")
                ),
                dict(id=reading),
            )
        )
        .mappings()
        .one_or_none()
    )
    source = IndexSource.model_validate(row) if row else None
    if lock and source and source.basis:
        # The permission is an EXISTS subquery in the view. Lock it explicitly.
        active = await session.scalar(
            text("""
            SELECT id FROM user_data_use
             WHERE id=:id AND withdrawn_at IS NULL FOR SHARE
        """),
            dict(id=source.basis),
        )
        if not active:
            source = None
    return source


async def require_source(
    session: AsyncSession, job: KnowledgeIngestionJob, *, lock: bool = False
) -> IndexSource:
    source = await approved_source(session, job.source_document_version_id, lock=lock)
    return validated_source(job, source)


def validated_source(
    job: KnowledgeIngestionJob, source: IndexSource | None
) -> IndexSource:
    if (
        not source
        or job.source_app != "knowbase"
        or job.profile_key not in ("web", "evidence")
        or job.source_document_version_id != source.reading
        or job.target_dataset != ("web" if job.profile_key == "web" else "default")
        or job.source_document_id != source.material
        or job.content_hash != source.digest
        or job.idempotency_key != source.key(job.profile_key)
        or job.reading_basis != source.model_dump(mode="json")
    ):
        raise ForbiddenError(
            "index source is not authorized", code="index_source_changed"
        )
    return source


async def ready_text(
    session: AsyncSession, version: UUID, purpose: Purpose, *, lock: bool = False
) -> tuple[IndexSource, str]:
    """Require both the recorded publication and the original binding."""
    stmt = (
        select(KnowledgeIngestionJob, column("dataset"), column("document"))
        .from_statement(
            text(
                """
        SELECT j.*,p.dataset,p.document FROM published_text p
        JOIN knowledge_ingestion_job j ON j.id=p.job
        WHERE p.version=:version AND p.purpose=:purpose
        """
                + (" FOR SHARE" if lock else "")
            )
        )
        .execution_options(populate_existing=True)
    )
    row = (
        await session.execute(stmt, dict(version=version, purpose=purpose))
    ).one_or_none()
    if row:
        task = row[0]
        try:
            source = await require_source(session, task, lock=lock)
            binding = require_job_binding(task, get_settings())
        except ForbiddenError:
            raise unavailable_index() from None
        if source.version == version and row.dataset == binding.dataset_id:
            return source, row.document
    raise unavailable_index()


async def progress(
    session: AsyncSession, version: UUID, reading: UUID
) -> dict[Purpose, IndexStatus]:
    result: dict[Purpose, IndexStatus] = {
        "web": "unavailable",
        "evidence": "unavailable",
    }
    jobs = (
        await session.execute(
            text("""
        SELECT j.profile_key,j.status FROM knowledge_ingestion_job j
        JOIN indexable_text i ON i.reading=j.source_document_version_id
        WHERE j.source_app='knowbase' AND i.reading=:reading AND i.version=:version
    """),
            dict(version=version, reading=reading),
        )
    ).all()
    for kind, state in jobs:
        if kind not in result or state == "paused":
            continue
        if state == "succeeded":
            try:
                source, _ = await ready_text(session, version, kind)
            except UserDataError as exc:
                if exc.code != "index_unavailable":
                    raise
            else:
                if source.reading == reading:
                    result[kind] = "ready"
        elif state in {"accepted", "running"}:
            result[kind] = "pending"
        elif state == "reconciliation_required":
            result[kind] = "unconfirmed"
        else:
            result[kind] = "failed"
    return result


async def web_match(
    session: AsyncSession,
    entry: ListedEntry,
    reader: str,
    query: ReadWindow,
    content: bytes | TextReading | list[Page],
) -> tuple[UUID, bool]:
    from app.infrastructure.repositories.library_search import listed_versions

    key = query.search_id
    if not key or not query.term:
        raise refused("search_id_required", "supply the search term and its identifier")
    if not await session.scalar(
        select(func.pg_try_advisory_xact_lock(func.hashtextextended(str(key), 0)))
    ) or await session.get(UserDataRead, key):
        raise conflict("search_already_requested", "check the existing search")
    if not (
        await session.execute(
            listed_versions(reader, entry.version.version_no).where(
                UserDataHolding.id == UUID(entry.holding.id),
                UserDataVersion.id == UUID(entry.version.id),
            )
        )
    ).first():
        raise not_found()
    source, _ = await ready_text(session, UUID(entry.version.id), "web")
    pin = query.rendition
    if (
        pin
        and pin.kind == "text"
        and (pin.rendition_no != source.edition or pin.sha256 != source.digest)
    ):
        raise unavailable_index()
    approved = await body(session, source.reading)
    if (
        not approved
        or text_digest(approved) != source.digest
        or not covered_text(content, approved.body)
    ):
        raise unavailable_index()
    try:
        matched = await contains(
            get_settings(),
            source.reading,
            hashlib.sha256(approved.body.encode()).hexdigest(),
            query.term,
        )
    except ProviderError:
        raise unavailable_index() from None
    return source.reading, matched


async def approved_content(session: AsyncSession, job: KnowledgeIngestionJob) -> str:
    source = await require_source(session, job)
    content = await body(session, source.reading)
    if not content or text_digest(content) != source.digest:
        raise ForbiddenError(
            "approved content does not match", code="index_source_changed"
        )
    return content.body


def execution_state(job: KnowledgeIngestionJob) -> IngestionExecution:
    first = (job.status_history or [{}])[0]
    if (first.get("metadata") or {}).get(EXECUTION_KEY) != EXECUTION_MARKER:
        raise ForbiddenError(
            "legacy ingestion execution requires explicit investigation"
        )
    return IngestionExecution.model_validate(
        (job.metadata_json or {}).get(EXECUTION_KEY)
    )


def upload_identity(job: KnowledgeIngestionJob) -> uuid.UUID:
    return uuid.uuid5(
        uuid.NAMESPACE_URL,
        f"knowledge-upload:{job.source_app}:{job.source_document_version_id}:"
        f"{job.target_dataset or 'default'}",
    )


def document_name(job: KnowledgeIngestionJob, digest: str) -> str:
    return f"knowledge-{upload_identity(job).hex}-{digest}.txt"


def upload_intent(
    job: KnowledgeIngestionJob, scope: str, dataset_id: str, digest: str
) -> dict:
    return {
        "provider_scope": scope,
        "dataset_id": dataset_id,
        "source_app": job.source_app,
        "source_version": str(job.source_document_version_id),
        "reading_basis": job.reading_basis,
        "sha256": digest,
        "filename": document_name(job, digest),
    }


def unbound() -> dict:
    return {EXECUTION_KEY: EXECUTION_MARKER, SNAPSHOT_KEY: None}


async def record_indexes(
    session: AsyncSession, reading: uuid.UUID, settings: Settings | None = None
) -> None:
    source = await approved_source(session, reading)
    if source is None:
        return
    settings = settings or get_settings()
    purposes: tuple[Purpose, ...] = ("web", "evidence")
    for purpose in purposes:
        target = "web" if purpose == "web" else "default"
        try:
            snapshot = binding_snapshot(settings, target, purpose)
        except ForbiddenError:
            snapshot = None
        state = "accepted" if snapshot else "paused"
        metadata = {EXECUTION_KEY: EXECUTION_MARKER, SNAPSHOT_KEY: snapshot}
        result = await session.scalar(
            insert(KnowledgeIngestionJob)
            .values(
                source_app="knowbase",
                source_document_id=source.material,
                source_document_version_id=reading,
                target_dataset=target,
                profile_key=purpose,
                idempotency_key=source.key(purpose),
                content_hash=source.digest,
                reading_basis=source.model_dump(mode="json"),
                metadata_json={
                    EXECUTION_KEY: IngestionExecution().model_dump(mode="json")
                },
                status=state,
                status_history=[status_entry(state, metadata=metadata)],
            )
            .on_conflict_do_nothing(index_elements=["idempotency_key"])
            .returning(KnowledgeIngestionJob)
        )
        if not snapshot:
            continue
        if not result:
            # Only the original unbound reservation can receive its first binding.
            result = await session.scalar(
                select(KnowledgeIngestionJob)
                .where(
                    KnowledgeIngestionJob.idempotency_key == source.key(purpose),
                    KnowledgeIngestionJob.status == "paused",
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if not result:
                continue
            if (
                len(result.status_history) != 1
                or result.status_history[0].get("status") != "paused"
                or result.status_history[0].get("metadata") != unbound()
                or execution_state(result) != IngestionExecution()
            ):
                raise ForbiddenError("index reservation is not pristine")
            await require_source(session, result, lock=True)
            result.status = "accepted"
            result.status_history = [
                *result.status_history,
                status_entry("accepted", metadata=metadata),
            ]
        await enqueue_ingestion(session, result, settings)


async def enqueue_ingestion(
    session: AsyncSession, job: KnowledgeIngestionJob, settings: Settings
) -> None:
    require_job_binding(job, settings)
    generation = execution_state(job).generation
    await delivery_for(session).enqueue(
        session,
        OutboxEvent(
            topic="knowledge.ingest.v1",
            aggregate_key=str(upload_identity(job)),
            payload={"ingestion_id": str(job.id), "generation": generation, "step": 0},
            deduplication_key=f"knowbase:ingest:{job.id}:{generation}",
        ),
    )


async def collect_missing(session: AsyncSession, settings: Settings) -> int:
    """Catch up approved texts after installation or restoration of a target."""
    # A broker hint may have been lost even after a verified upload. Only the
    # unacknowledged current cursor can open an intake case. It cannot requeue itself.
    await session.execute(
        text("""
        UPDATE knowledge_ingestion_job j
           SET status='reconciliation_required',last_error='delivery_unobserved',
               updated_at=clock_timestamp(),
               status_history=status_history||jsonb_build_array(jsonb_build_object(
                 'status','reconciliation_required','at',clock_timestamp(),
                 'last_error','delivery_unobserved'))
          FROM outbox_dead_letter dead JOIN outbox_message m ON m.id=dead.message_id
         WHERE dead.replayed_at IS NULL AND m.topic='knowledge.ingest.v1'
           AND j.source_app='knowbase' AND j.status IN ('accepted','running')
           AND j.id::text=m.payload->>'ingestion_id'
           AND j.metadata_json->CAST(:cursor AS text)->'generation'
               =m.payload->'generation'
           AND j.metadata_json->CAST(:cursor AS text)->'step'=m.payload->'step'
           AND NOT EXISTS(SELECT FROM inbox_message i WHERE i.message_id=m.id
                            AND i.consumer=m.topic)
           AND NOT EXISTS(SELECT FROM outbox_execution e
                           WHERE e.resource_key=m.topic||':'||m.aggregate_key
                             AND e.expires_at>clock_timestamp())
    """),
        dict(cursor=EXECUTION_KEY),
    )
    enabled = []
    for target, purpose in (("web", "web"), ("default", "evidence")):
        try:
            binding_snapshot(settings, target, purpose)
        except ForbiddenError:
            continue
        enabled.append(purpose)
    if not enabled:
        return 0
    readings = await session.scalars(
        text("""
        SELECT DISTINCT i.reading
          FROM indexable_text i CROSS JOIN (VALUES ('web'),('evidence')) p(purpose)
          LEFT JOIN knowledge_ingestion_job j
            ON j.source_app='knowbase' AND j.source_document_version_id=i.reading
           AND j.profile_key=p.purpose
         WHERE p.purpose=ANY(CAST(:enabled AS text[]))
           AND (j.id IS NULL OR j.status='paused')
           AND NOT EXISTS (
             SELECT FROM knowledge_ingestion_job old
              WHERE old.source_document_version_id IN (i.reading,i.version)
                AND old.source_app<>'knowbase')
         ORDER BY i.reading LIMIT 32
    """),
        dict(enabled=enabled),
    )
    batch = readings.all()
    for reading in batch:
        await record_indexes(session, reading, settings)
    return len(batch)
