"""Server-owned ingestion cursor, stored only on the owning job.

The acceptance marker distinguishes our state from legacy client metadata. Neither
client retry_count nor status-update metadata grants authority to advance a run.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.reading_index import EXECUTION_KEY, IngestionExecution
from app.infrastructure.messaging.durable_delivery import DeliveryLeaseLost
from app.infrastructure.models.knowledge import KnowledgeIngestionJob
from app.infrastructure.repositories.reading_indexes import require_source


def save_execution(job: KnowledgeIngestionJob, state: IngestionExecution) -> None:
    state = IngestionExecution.model_validate(state.model_dump())
    metadata = {
        **(job.metadata_json or {}),
        EXECUTION_KEY: state.model_dump(mode="json"),
    }
    if job.metadata_json != metadata:
        job.metadata_json = metadata


async def database_now(session: AsyncSession) -> datetime:
    return (await session.execute(text("SELECT clock_timestamp()"))).scalar_one()


def guard_generation(
    session: AsyncSession, job: KnowledgeIngestionJob, generation: int
) -> None:
    """Fence both explicit commits and ORM autoflush against concurrent retries.

    Listeners live for this consumer session, including its final Inbox commit. They
    must not be removed on handler return, which occurs BEFORE the runtime commits.
    """
    job_id = job.id
    session.info["ingestion_fence"] = (job_id, generation)

    def check(sync_session, *unused):
        row = sync_session.execute(
            text(
                "SELECT metadata_json FROM knowledge_ingestion_job "
                "WHERE id=:id FOR UPDATE"
            ),
            {"id": job_id},
        ).scalar_one_or_none()
        if (
            row is None
            or (row.get(EXECUTION_KEY) or {}).get("generation") != generation
        ):
            raise DeliveryLeaseLost("ingestion retry generation changed")

    event.listen(session.sync_session, "before_flush", check)
    event.listen(session.sync_session, "before_commit", check)


async def assert_ingestion_current(session: AsyncSession) -> None:
    fence = session.info.get("ingestion_fence")
    if fence is None:
        return
    job_id, generation = fence
    job = await session.get(KnowledgeIngestionJob, job_id)
    if not job:
        raise DeliveryLeaseLost("index job no longer exists")
    await require_source(session, job)
    metadata = (
        await session.execute(
            text("SELECT metadata_json FROM knowledge_ingestion_job WHERE id=:id"),
            {"id": job_id},
        )
    ).scalar_one_or_none()
    if (
        metadata is None
        or (metadata.get(EXECUTION_KEY) or {}).get("generation") != generation
    ):
        raise DeliveryLeaseLost("ingestion retry generation changed")
