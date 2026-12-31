from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.outbox import OutboxEvent
from app.application.errors.exceptions import ConcurrencyConflictError, ForbiddenError
from app.application.ports.delivery import delivery_for
from app.application.ports.knowledge_provider import (
    ProviderError,
    ProviderIngestionResult,
    ProviderOutcomeUnknown,
)
from app.application.services.knowledge_ingestion_service import (
    RETRYABLE,
    TERMINAL_STATUSES,
    classify_ingestion_error,
)
from app.domain.reading_index import (
    EXECUTION_KEY,
    IngestionExecution,
    status_entry,
)
from app.infrastructure.external.knowledge_provider import provider_definition
from app.infrastructure.messaging.provider_delivery import (
    index_web_text,
    ingest_with_receipts,
)
from app.infrastructure.models.knowledge import (
    KnowledgeIngestionJob,
    KnowledgeProviderOperation,
)
from app.infrastructure.repositories.index_execution import (
    database_now,
    guard_generation,
    save_execution,
)
from app.infrastructure.repositories.reading_indexes import (
    SNAPSHOT_KEY,
    enqueue_ingestion,
    execution_state,
    require_job_binding,
    require_source,
    upload_identity,
)
from core.config import get_settings

RAGFLOW_PROCESSOR_NAME = "ragflow-ingestion-worker"


async def update_ingestion_status(
    session: AsyncSession,
    *,
    ingestion_id: uuid.UUID,
    status: str,
    last_error: str | None,
    metadata: dict[str, object],
    commit: bool = True,
) -> KnowledgeIngestionJob:
    if SNAPSHOT_KEY in metadata or EXECUTION_KEY in metadata:
        raise ForbiddenError(
            "status updates cannot set an ingestion binding or execution state"
        )
    job = await session.get(KnowledgeIngestionJob, ingestion_id)
    if job is None:
        raise ValueError(f"ingestion job not found: {ingestion_id}")
    await session.refresh(job, ["status_history", "completed_at"], with_for_update=True)
    if status == "succeeded":
        raise ConcurrencyConflictError(
            "an indexed version must be published with its verified receipt",
            code="index_version_required",
        )
    history = list(job.status_history or [])
    history.append(status_entry(status, last_error=last_error, metadata=metadata))
    job.status = status
    job.last_error = last_error
    job.status_history = history
    job.completed_at = datetime.now(UTC) if status in TERMINAL_STATUSES else None

    if commit:
        await session.commit()
        await session.refresh(job)
    return job


async def complete_index(
    session: AsyncSession,
    *,
    job: KnowledgeIngestionJob,
    result: ProviderIngestionResult,
) -> KnowledgeIngestionJob:
    """Commit the domain identity, provider binding and terminal job atomically."""

    settings = get_settings()
    await require_source(session, job, lock=True)
    expected = (
        "elasticsearch"
        if job.profile_key == "web"
        else provider_definition(settings).name
    )
    if (
        result.provider != expected
        or not result.document_id
        or result.parse_status != "DONE"
    ):
        raise ForbiddenError("provider result does not match configured provider")
    binding = require_job_binding(job, settings)
    if (
        result.dataset_id != binding.dataset_id
        or result.dataset_name != binding.dataset_name
    ):
        raise ForbiddenError("provider result does not match ingestion binding")
    if not re.fullmatch(r"[0-9a-f]{64}", job.content_hash or ""):
        raise ConcurrencyConflictError(
            "verified content hash required before indexing",
            code="content_hash_missing",
        )
    await session.refresh(job, ["status_history"], with_for_update=True)
    now = datetime.now(UTC)

    job.indexed_dataset = result.dataset_id
    job.indexed_document = result.document_id

    history = list(job.status_history or [])
    history.append(
        status_entry(
            "succeeded",
            metadata={"processor": result.provider, **result.metadata},
        )
    )
    job.status = "succeeded"
    job.last_error = None
    job.status_history = history
    job.completed_at = now
    return job


async def unresolved(session: AsyncSession, job: KnowledgeIngestionJob) -> bool:
    identity = upload_identity(job)
    uncertain = await session.scalar(
        select(KnowledgeProviderOperation.operation_key)
        .where(
            KnowledgeProviderOperation.operation_key.contains(str(identity)),
            KnowledgeProviderOperation.state.in_(
                ("unknown", "executing", "legacy_unknown")
            ),
        )
        .limit(1)
    )
    return uncertain is not None


async def retry_ingestion_job(
    session: AsyncSession, *, ingestion_id: uuid.UUID, reason: str
) -> KnowledgeIngestionJob:
    job = await session.get(
        KnowledgeIngestionJob,
        ingestion_id,
        with_for_update=True,
        populate_existing=True,
    )
    if job is None:
        raise ValueError("ingestion job not found")
    if job.status not in RETRYABLE:
        raise ValueError(f"ingestion job cannot be retried: {job.status}")
    require_job_binding(job, get_settings())
    await require_source(session, job, lock=True)
    if await unresolved(session, job):
        raise ProviderOutcomeUnknown("check the original operation first")
    previous = execution_state(job)
    generation = previous.generation + 1
    job.status_history = [
        *job.status_history,
        status_entry(
            "accepted",
            metadata={
                "retry": True,
                "attempt": generation,
                "from_status": job.status,
                "reason": reason,
            },
        ),
    ]
    job.status = "accepted"
    job.last_error = None
    job.completed_at = None
    save_execution(
        job, IngestionExecution(generation=generation, upload=previous.upload)
    )
    await enqueue_ingestion(session, job, get_settings())
    return job


async def process_ingestion_job(
    session: AsyncSession, *, ingestion_id: uuid.UUID, generation: int, step: int
) -> KnowledgeIngestionJob:
    if "delivery_lease" not in session.info:
        raise RuntimeError("ingestion requires the durable consumer lease")
    job = await session.get(KnowledgeIngestionJob, ingestion_id)
    if job is None:
        raise ValueError(f"ingestion job not found: {ingestion_id}")
    if (
        session.info["delivery_lease"].resource_key
        != f"knowledge.ingest.v1:{upload_identity(job)}"
    ):
        raise ValueError("ingestion command resource does not match the job")
    if job.status in TERMINAL_STATUSES or job.status == "paused":
        return job

    state = execution_state(job)
    if generation < state.generation or (
        generation == state.generation and step < state.step
    ):
        return job  # Acknowledge obsolete messages, never mutate the current attempt.
    if generation != state.generation or step != state.step:
        raise ValueError("ingestion command is ahead of the persisted execution cursor")
    guard_generation(session, job, generation)

    settings = get_settings()
    await require_source(session, job)
    require_job_binding(job, settings)
    web = job.profile_key == "web"
    processor = "elasticsearch" if web else RAGFLOW_PROCESSOR_NAME
    if job.status != "running" and job.status != "reconciliation_required":
        job = await update_ingestion_status(
            session,
            ingestion_id=job.id,
            status="running",
            last_error=None,
            metadata={"processor": processor},
        )
    try:
        result = (
            await index_web_text(session, job, settings)
            if web
            else await ingest_with_receipts(session, job=job, settings=settings)
        )
    except ProviderOutcomeUnknown:
        if job.status != "reconciliation_required":
            await update_ingestion_status(
                session,
                ingestion_id=job.id,
                status="reconciliation_required",
                last_error="provider_outcome_unknown",
                metadata={
                    "processor": processor,
                    "error_type": "provider_outcome_unknown",
                },
            )
        raise
    except (ProviderError, OSError) as exc:
        if await unresolved(session, job):
            failure_status = "reconciliation_required"
            details = {"error_type": "provider_outcome_unknown"}
        else:
            failure_status, details = classify_ingestion_error(exc)
        return await update_ingestion_status(
            session,
            ingestion_id=job.id,
            status=failure_status,
            last_error=details["error_type"],
            metadata={"processor": processor, **details},
            commit=False,
        )
    if result is None:
        return await _schedule_parse_poll(session, job)
    return await complete_index(session, job=job, result=result)


async def _schedule_parse_poll(
    session: AsyncSession, job: KnowledgeIngestionJob
) -> KnowledgeIngestionJob:
    """Transport failures must propagate, not become acknowledged provider errors."""
    state = execution_state(job)
    now = await database_now(session)
    if state.deadline is None:
        raise RuntimeError("parse scheduling requires a persisted deadline")
    if now >= state.deadline:
        return await update_ingestion_status(
            session,
            ingestion_id=job.id,
            status="reconciliation_required",
            last_error="parse_unobserved",
            metadata={
                "processor": RAGFLOW_PROCESSOR_NAME,
                "error_type": "parse_unobserved",
            },
            commit=False,
        )
    delay = min(60, state.interval * 2 ** min(state.step, 16))
    when = min(state.deadline, now + timedelta(seconds=delay))
    return await _next_observation(session, job, state, when)


async def verify_index(
    session: AsyncSession,
    job: KnowledgeIngestionJob,
    *,
    operation: uuid.UUID,
    reason: str,
) -> KnowledgeIngestionJob:
    """Keep the original provider keys, upload receipt and generation."""
    if job.status != "reconciliation_required":
        raise ValueError("index does not require verification")
    settings = get_settings()
    require_job_binding(job, settings)
    await require_source(session, job, lock=True)
    state = execution_state(job)
    now = await database_now(session)
    deadline = state.deadline
    if deadline is not None and deadline <= now:
        deadline = now + timedelta(
            seconds=provider_definition(settings).parse_timeout_seconds
        )
    following = state.model_copy(
        update={"verification": operation, "deadline": deadline}
    )
    job.status = "running"
    job.last_error = None
    job.status_history = [
        *job.status_history,
        status_entry(
            "running",
            metadata={
                "verification": str(operation),
                "reason": reason,
                "attempt": state.generation,
            },
        ),
    ]
    return await _next_observation(session, job, following, now)


async def _next_observation(
    session: AsyncSession,
    job: KnowledgeIngestionJob,
    state: IngestionExecution,
    when: datetime,
) -> KnowledgeIngestionJob:
    following = state.model_copy(update={"step": state.step + 1, "ready_at": when})
    save_execution(job, following)
    await delivery_for(session).enqueue(
        session,
        OutboxEvent(
            topic="knowledge.ingest.v1",
            aggregate_key=str(upload_identity(job)),
            payload={
                "ingestion_id": str(job.id),
                "generation": state.generation,
                "step": following.step,
            },
            deduplication_key=f"knowledge:poll:{job.id}:{state.generation}:{following.step}",
            not_before=when,
        ),
    )
    return job  # Runtime commits cursor + successor + Inbox together.
