"""Only a verified publication can finish the worker journal."""

import pytest
from test_knowledge_delivery_db import (
    db as db,
)
from test_knowledge_delivery_db import (
    ingestion_policy as ingestion_policy,
)
from test_knowledge_delivery_db import (
    service,
    sql,
    submit,
)

from app.application.errors.exceptions import ConcurrencyConflictError
from app.infrastructure.models.knowledge import KnowledgeIngestionJob


async def mark(session, job_id, status):
    return await service.update_ingestion_status(
        session,
        ingestion_id=job_id,
        status=status,
        metadata={},
        last_error=None,
    )


@pytest.mark.asyncio
async def test_success_corresponds_to_an_indexed_version(db, ingestion_policy):
    job_id = await submit(db)
    async with db() as session:
        with pytest.raises(ConcurrencyConflictError, match="indexed version"):
            await mark(session, job_id, "succeeded")
    status = await sql(
        db, "SELECT status FROM knowledge_ingestion_job WHERE profile_key='evidence'"
    )
    versions = await sql(
        db,
        "SELECT count(indexed_document) FROM knowledge_ingestion_job",
    )
    assert status == "accepted" and versions == 0


@pytest.mark.asyncio
async def test_nonterminal_state_has_no_completion_timestamp(db, ingestion_policy):
    job_id = await submit(db)
    async with db() as session:
        await mark(session, job_id, "failed")
        await mark(session, job_id, "running")
    assert await sql(
        db,
        "SELECT completed_at IS NULL "
        "FROM knowledge_ingestion_job "
        "WHERE profile_key='evidence'",
    )


@pytest.mark.asyncio
async def test_concurrent_status_notes_both_remain_in_journal(db, ingestion_policy):
    job_id = await submit(db)
    async with db() as left, db() as right:
        # Each operator has already loaded the same accepted job.
        first = await left.get(KnowledgeIngestionJob, job_id)
        second = await right.get(KnowledgeIngestionJob, job_id)
        assert first and second
        assert first.status == second.status == "accepted"
        for session, note in [(left, "one"), (right, "two")]:
            await service.update_ingestion_status(
                session,
                ingestion_id=job_id,
                status="running",
                metadata={"note": note},
                last_error=None,
            )
    async with db() as session:
        row = await session.get(KnowledgeIngestionJob, job_id)
        assert row
        notes = [entry.get("metadata", {}).get("note") for entry in row.status_history]
    assert {"one", "two"} <= set(notes)
