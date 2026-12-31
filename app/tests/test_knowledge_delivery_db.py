"""Real DB transactions and simulated provider response-loss/fencing faults."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import uuid
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import event
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_user_runs_db import ALICE, World

from app.application.errors.exceptions import ForbiddenError
from app.application.ports.knowledge_provider import ProviderDataset
from app.infrastructure.external.ragflow import RAGFlowClient, RAGFlowError
from app.infrastructure.external.ragflow_provider import RAGFlowProvider
from app.infrastructure.messaging import index_delivery as service
from app.infrastructure.messaging import provider_delivery as provider
from app.infrastructure.messaging.delivery_handlers import get_delivery_handlers
from app.infrastructure.messaging.durable_delivery import DeliveryLeaseLost
from app.infrastructure.messaging.durable_tasks import DurableTasks
from app.infrastructure.models.knowledge import (
    KnowledgeIngestionJob,
    KnowledgeProviderOperation,
)
from app.infrastructure.repositories import reading_indexes as indexes
from core.config import Settings

CONTENT = b"# durable knowledge"
ROOT = Path(__file__).resolve().parents[1]


def authorized_settings(**kwargs):
    kwargs.setdefault("RAGFLOW_API_BASE", "https://provider.example.test")
    kwargs.setdefault("RAGFLOW_API_KEY", "test-only")
    return Settings.model_validate(
        dict(
            INGESTION_DATASET_BINDINGS=json.dumps(
                {
                    "default": {
                        "dataset_id": "dataset-1",
                        "dataset_name": "market-news",
                    },
                    "different": {
                        "dataset_id": "dataset-2",
                        "dataset_name": "different",
                    },
                }
            ),
            **kwargs,
        )
    )


@pytest.fixture(autouse=True)
def ingestion_policy(monkeypatch):
    monkeypatch.setattr(service, "get_settings", authorized_settings)


async def submit(db):
    world = World(db)
    material, _ = await world.upload(ALICE, "article.txt", CONTENT, process=True)
    [order] = await world.runs.pending_processing("knowfeed")
    grant = await world.runs.issue_processing("knowfeed", order)
    with patch.object(indexes, "get_settings", service.get_settings):
        await world.runs.write_rendition(
            "knowfeed", grant.id, "text", order.rule, CONTENT
        )
    value = await sql(
        db,
        "SELECT id "
        "FROM knowledge_ingestion_job "
        "WHERE profile_key='evidence' AND source_document_id=:material",
        material=uuid.UUID(material.id),
    )
    assert isinstance(value, uuid.UUID)
    return value


class Provider(RAGFlowClient):
    def __init__(self, fault=None):
        self.fault = fault
        self.datasets = [{"id": "dataset-1", "name": "market-news"}]
        self.documents = []
        self.creates = self.uploads = self.parses = 0
        self.hide_upload = False
        self.bytes_valid = True

    async def close(self):
        pass

    async def get_tenant_models(self):
        return {"tenant_id": "test-tenant"}

    async def find_datasets(self, name):
        return [dict(d) for d in self.datasets if d["name"] == name]

    async def create_dataset(self, name):
        self.creates += 1
        result = {"id": "dataset-1", "name": name}
        self.datasets.append(result)
        self.lose("dataset")
        return dict(result)

    async def find_documents(self, dataset_id, filename):
        return (
            []
            if self.hide_upload
            else [
                dict(d)
                for d in self.documents
                if d["dataset_id"] == dataset_id and d["name"] == filename
            ]
        )

    async def upload_document(self, dataset_id, artifact):
        self.uploads += 1
        result = {
            "id": "document-1",
            "dataset_id": dataset_id,
            "name": artifact.filename,
            "run": "UNSTART",
        }
        self.documents.append(result)
        self.lose("upload")
        return dict(result)

    async def get_document(self, dataset_id, document_id):
        return dict(next(d for d in self.documents if d["id"] == document_id))

    async def verify_document_content(self, dataset_id, document_id, *, size, sha256):
        assert size == len(CONTENT)
        assert sha256 == hashlib.sha256(CONTENT).hexdigest()
        if not self.bytes_valid:
            raise RAGFlowError("remote document content does not match source version")

    async def parse_document(self, dataset_id, document_id):
        self.parses += 1
        self.documents[0]["run"] = "DONE"
        self.lose("parse")

    def lose(self, phase):
        if self.fault == phase:
            self.fault = None
            raise RAGFlowError("response lost after provider committed")


def configure(monkeypatch, fake):
    settings = authorized_settings(
        RAGFLOW_API_BASE="https://provider.example.test",
        RAGFLOW_API_KEY="test-only",
        RAGFLOW_PARSE_TIMEOUT_SECONDS=1,
    )
    monkeypatch.setattr(service, "get_settings", lambda: settings)
    monkeypatch.setattr(
        provider,
        "create_provider",
        lambda settings: RAGFlowProvider(settings, client=fake),
    )


async def message(db):
    value = await sql(
        db, "SELECT id FROM outbox_message WHERE topic='knowledge.ingest.v1'"
    )
    assert isinstance(value, uuid.UUID)
    return value


async def test_concurrent_acceptance_and_changed_intent(db):
    job_id = await submit(db)
    async with db() as session:
        job = await session.get(KnowledgeIngestionJob, job_id)
        reading = job.source_document_version_id
        assert job.reading_basis is not None
        job.reading_basis = {**job.reading_basis, "rule": "forged"}
        with pytest.raises(ForbiddenError):
            await indexes.require_source(session, job)

    async def duplicate():
        async with db() as session, session.begin():
            await indexes.record_indexes(session, reading, service.get_settings())

    await asyncio.gather(*(duplicate() for _ in range(5)))
    assert await sql(db, "SELECT count(*) FROM knowledge_ingestion_job") == 2
    assert await sql(db, "SELECT count(*) FROM outbox_message") == 1


@pytest.mark.parametrize(
    "field,value", [("name", "another-version.md"), ("dataset_id", "another-dataset")]
)
async def test_lookup_cannot_claim_an_unrelated_document(db, monkeypatch, field, value):
    fake = Provider("upload")
    configure(monkeypatch, fake)
    await submit(db)
    runner = DurableTasks(db, handlers=get_delivery_handlers())
    mid = await message(db)
    with pytest.raises(provider.ProviderOutcomeUnknown):
        await runner.consume(mid)
    fake.documents[0][field] = value
    with pytest.raises(provider.ProviderOutcomeUnknown):
        await runner.consume(mid)
    assert fake.uploads == 1 and fake.parses == 0
    assert (
        await sql(
            db,
            "SELECT count(indexed_document) FROM knowledge_ingestion_job",
        )
        == 0
    )


async def test_migration_backfills_only_inflight_and_preserves_unknowns(db):
    filename = ROOT / "alembic/versions/20260911_0006_durable_delivery.py"
    spec = importlib.util.spec_from_file_location(
        "knowledge_delivery_migration", filename
    )
    assert spec and spec.loader
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    async def run(direction):
        def invoke(connection):
            with Operations.context(MigrationContext.configure(connection)):
                getattr(migration, direction)()

        async with db.kw["bind"].begin() as connection:
            await connection.run_sync(invoke)

    await run("downgrade")
    jobs = []
    async with db() as session:
        for status in ("accepted", "running", "succeeded"):
            job = KnowledgeIngestionJob(
                source_app="knowfeed-app",
                profile_key="markdown",
                source_document_id=uuid.uuid4(),
                source_document_version_id=uuid.uuid4(),
                target_dataset="market-news",
                idempotency_key=str(uuid.uuid4()),
                status=status,
            )
            session.add(job)
            jobs.append(job)
        await session.commit()
    await run("upgrade")
    assert await sql(db, "SELECT count(*) FROM outbox_message") == 2
    assert await sql(db, "SELECT count(*) FROM knowledge_provider_operation") == 1
    assert (
        await sql(db, "SELECT operation_key FROM knowledge_provider_operation")
        == f"upload:{indexes.upload_identity(jobs[1])}"
    )
    assert (
        await sql(db, "SELECT state FROM knowledge_provider_operation")
        == "legacy_unknown"
    )
    with pytest.raises(RuntimeError, match="drain Knowledge"):
        await run("downgrade")


@pytest.mark.parametrize("missing", [True, False])
async def test_acceptance_and_command_roll_back_together(db, monkeypatch, missing):
    async def fail(*args, **kwargs):
        raise RuntimeError("command insert failed")

    info = db.kw["info"]
    if missing:
        monkeypatch.delitem(info, "task_delivery")
    else:
        monkeypatch.setitem(
            info, "task_delivery", replace(info["task_delivery"], enqueue=fail)
        )
    expected = (
        "Missing transaction delivery port" if missing else "command insert failed"
    )
    with pytest.raises(RuntimeError, match=expected):
        await submit(db)
    assert await sql(db, "SELECT count(*) FROM outbox_message") == 0
    assert await sql(db, "SELECT count(*) FROM knowledge_ingestion_job") == 0


@pytest.mark.parametrize("fault", ["upload", "parse"])
async def test_response_loss_recovers_without_repeating_remote_write(
    db, monkeypatch, fault
):
    fake = Provider(fault)
    configure(monkeypatch, fake)
    await submit(db)
    runtime = DurableTasks(db, handlers=get_delivery_handlers())
    mid = await message(db)
    with pytest.raises(provider.ProviderOutcomeUnknown):
        await runtime.consume(mid)
    assert await sql(db, "SELECT count(*) FROM inbox_message") == 0
    assert await runtime.consume(mid)
    assert not await runtime.consume(mid)
    assert (fake.creates, fake.uploads, fake.parses) == (0, 1, 1)
    assert (
        await sql(
            db,
            "SELECT status FROM knowledge_ingestion_job WHERE profile_key='evidence'",
        )
        == "succeeded"
    )
    assert (
        await sql(
            db,
            "SELECT count(indexed_document) FROM knowledge_ingestion_job",
        )
        == 1
    )
    assert (
        await sql(
            db,
            "SELECT count(*) FROM knowledge_provider_operation WHERE state='confirmed'",
        )
        == 3
    )


async def test_missing_unknown_receipt_never_triggers_another_upload(db, monkeypatch):
    fake = Provider("upload")
    configure(monkeypatch, fake)
    await submit(db)
    runtime = DurableTasks(db, handlers=get_delivery_handlers())
    mid = await message(db)
    with pytest.raises(provider.ProviderOutcomeUnknown):
        await runtime.consume(mid)
    fake.hide_upload = True
    for _ in range(3):
        with pytest.raises(provider.ProviderOutcomeUnknown):
            await runtime.consume(mid)
    assert fake.uploads == 1
    assert await sql(db, "SELECT count(*) FROM inbox_message") == 0


async def test_new_retry_generation_cannot_bypass_unknown_parse(db, monkeypatch):
    fake = Provider("parse")
    configure(monkeypatch, fake)
    job_id = await submit(db)
    runtime = DurableTasks(db, handlers=get_delivery_handlers())
    with pytest.raises(provider.ProviderOutcomeUnknown):
        await runtime.consume(await message(db))
    fake.documents[0]["run"] = "UNSTART"
    with pytest.raises(ValueError, match="cannot be retried"):
        async with db() as session:
            await service.retry_ingestion_job(
                session, ingestion_id=job_id, reason="stale"
            )
    # Even a forged failure cannot turn an unknown operation into a new one.
    await sql(
        db,
        "UPDATE knowledge_ingestion_job SET status='failed' "
        "WHERE profile_key='evidence'",
    )
    with pytest.raises(provider.ProviderOutcomeUnknown):
        async with db() as session:
            await service.retry_ingestion_job(
                session, ingestion_id=job_id, reason="forged"
            )
    assert await sql(db, "SELECT count(*) FROM outbox_message") == 1
    assert fake.parses == fake.uploads == 1
    assert await sql(db, "SELECT count(*) FROM inbox_message") == 0


async def test_remote_content_mismatch_does_not_confirm_upload(db, monkeypatch):
    fake = Provider()
    fake.bytes_valid = False
    configure(monkeypatch, fake)
    await submit(db)
    runtime = DurableTasks(db, handlers=get_delivery_handlers())
    assert await runtime.consume(await message(db))
    assert (
        await sql(
            db,
            "SELECT count(indexed_document) FROM knowledge_ingestion_job",
        )
        == 0
    )
    assert (
        await sql(
            db,
            "SELECT state FROM knowledge_provider_operation "
            "WHERE operation_key LIKE 'upload:%'",
        )
        == "executing"
    )
    assert fake.parses == 0


async def test_lost_upload_receipt_commit_is_recovered_without_reupload(
    db, monkeypatch
):
    fake = Provider()
    configure(monkeypatch, fake)
    await submit(db)
    real_confirm = provider.confirm
    fired = False

    async def crash(session, key, receipt):
        nonlocal fired
        if key.startswith("upload:") and not fired:
            fired = True

            def reject(sync_session):
                raise DeliveryLeaseLost(
                    "simulated lease revocation before receipt commit"
                )

            event.listen(session.sync_session, "before_commit", reject)
            try:
                await real_confirm(session, key, receipt)
            finally:
                event.remove(session.sync_session, "before_commit", reject)
        else:
            await real_confirm(session, key, receipt)

    monkeypatch.setattr(provider, "confirm", crash)
    runtime = DurableTasks(db, handlers=get_delivery_handlers())
    mid = await message(db)
    with pytest.raises(DeliveryLeaseLost):
        await runtime.consume(mid)
    assert (
        await sql(
            db,
            "SELECT state FROM knowledge_provider_operation "
            "WHERE operation_key LIKE 'upload:%'",
        )
        == "executing"
    )
    assert await runtime.consume(mid)
    assert fake.uploads == 1


async def test_missing_dataset_is_not_created_by_ingestion(db, monkeypatch):
    fake = Provider()
    fake.datasets = []
    configure(monkeypatch, fake)
    await submit(db)
    runtime = DurableTasks(db, handlers=get_delivery_handlers())
    assert await runtime.consume(await message(db))
    assert fake.creates == fake.uploads == fake.parses == 0
    assert (
        await sql(
            db,
            "SELECT status FROM knowledge_ingestion_job WHERE profile_key='evidence'",
        )
        == "external_api_error"
    )


async def test_legacy_unknown_upload_is_blocked_before_provider_calls(db, monkeypatch):
    fake = Provider()
    configure(monkeypatch, fake)
    job_id = await submit(db)
    async with db() as session:
        job = await session.get(KnowledgeIngestionJob, job_id)
        assert job is not None
        session.add(
            KnowledgeProviderOperation(
                operation_key=f"upload:{indexes.upload_identity(job)}",
                intent={"migration": "20260911_0006"},
                state="legacy_unknown",
                receipt={},
            )
        )
        await session.commit()
    with pytest.raises(provider.ProviderOutcomeUnknown):
        await DurableTasks(db, handlers=get_delivery_handlers()).consume(
            await message(db)
        )
    assert fake.creates == fake.uploads == fake.parses == 0


async def test_expired_worker_cannot_write_receipt_after_replacement_completes(
    db, monkeypatch
):
    started, resume = asyncio.Event(), asyncio.Event()

    class DelayedProvider(Provider):
        async def upload_document(self, dataset_id, artifact):
            result = await super().upload_document(dataset_id, artifact)
            started.set()
            await resume.wait()
            return result

    fake = DelayedProvider()
    configure(monkeypatch, fake)
    await submit(db)
    runtime = DurableTasks(db, handlers=get_delivery_handlers())
    mid = await message(db)
    old = asyncio.create_task(runtime.consume(mid))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        await sql(
            db,
            "UPDATE outbox_execution "
            "SET expires_at=clock_timestamp()-interval '1 second'",
        )
        assert await runtime.consume(mid)
    finally:
        resume.set()
    with pytest.raises(DeliveryLeaseLost):
        await old
    assert (fake.creates, fake.uploads, fake.parses) == (0, 1, 1)
    assert (
        await sql(
            db,
            "SELECT status FROM knowledge_ingestion_job WHERE profile_key='evidence'",
        )
        == "succeeded"
    )
    assert await sql(db, "SELECT count(*) FROM inbox_message") == 1


async def test_concurrent_dataset_requests_only_confirm_existing_target(db):
    fake = Provider()

    async def request():
        async with db() as session:
            return await provider.dataset(
                session,
                RAGFlowProvider(authorized_settings(), client=fake),
                "default",
                "scope",
                authorized_settings(),
            )

    results = await asyncio.gather(
        *(request() for _ in range(5)), return_exceptions=True
    )
    assert all(
        isinstance(result, (ProviderDataset, provider.ProviderOutcomeUnknown))
        for result in results
    )
    assert (await request()).id == "dataset-1"
    assert fake.creates == 0


async def test_retry_and_command_failure_restore_original_terminal_state(
    db, monkeypatch
):
    job_id = await submit(db)
    await sql(
        db,
        "UPDATE knowledge_ingestion_job SET status='failed' "
        "WHERE profile_key='evidence'",
    )

    async def fail(*args, **kwargs):
        raise RuntimeError("queue unavailable")

    info = db.kw["info"]
    monkeypatch.setitem(
        info, "task_delivery", replace(info["task_delivery"], enqueue=fail)
    )
    with pytest.raises(RuntimeError):
        async with db() as session:
            await service.retry_ingestion_job(
                session, ingestion_id=job_id, reason="failure"
            )
    assert (
        await sql(
            db,
            "SELECT status FROM knowledge_ingestion_job WHERE profile_key='evidence'",
        )
        == "failed"
    )
    assert (
        await sql(
            db,
            "SELECT status_history->-1->'metadata'->>'retry' "
            "FROM knowledge_ingestion_job "
            "WHERE profile_key='evidence'",
        )
        is None
    )
    assert await sql(db, "SELECT count(*) FROM outbox_message") == 1


async def test_new_binding_has_its_own_verified_receipt(db):
    import json

    from app.infrastructure.messaging.provider_delivery import dataset

    def index(identifier, name):
        fake = Provider()
        fake.datasets = [{"id": identifier, "name": name}]
        return RAGFlowProvider(authorized_settings(), client=fake)

    key = "default"
    settings = authorized_settings()
    async with db() as session:
        old = await dataset(
            session, index("dataset-1", "market-news"), key, "tenant", settings
        )
    assert old.id == "dataset-1"
    bindings = {key: {"dataset_id": "new-id", "dataset_name": key}}
    rebound = settings.model_copy(
        update={"ingestion_dataset_bindings": json.dumps(bindings)}
    )
    async with db() as session:
        actual = await dataset(
            session, index("new-id", "default"), key, "tenant", rebound
        )
        assert actual.id == "new-id"
