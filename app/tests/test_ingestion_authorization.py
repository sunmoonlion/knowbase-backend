"""B5 policy unit/HTTP/DB tests; provider calls are injected, DB is real."""

from __future__ import annotations

import json

import pytest
from test_durable_delivery_db import db as db
from test_durable_delivery_db import sql
from test_knowledge_delivery_db import (
    Provider,
    authorized_settings,
    configure,
    message,
    submit,
)

from app.application.errors.exceptions import ForbiddenError
from app.application.ports.knowledge_provider import ProviderIngestionResult
from app.infrastructure.messaging import index_delivery as service
from app.infrastructure.messaging import provider_delivery as provider
from app.infrastructure.messaging.delivery_handlers import get_delivery_handlers
from app.infrastructure.messaging.durable_tasks import DurableTasks
from app.infrastructure.models.knowledge import KnowledgeIngestionJob
from app.infrastructure.repositories.reading_indexes import (
    SNAPSHOT_KEY,
    binding_snapshot,
    require_job_binding,
    resolve_binding,
)
from core.config import Settings


@pytest.fixture(autouse=True)
def policy(monkeypatch):
    monkeypatch.setattr(service, "get_settings", authorized_settings)


@pytest.mark.parametrize(
    "raw",
    [
        "[]",
        "null",
        "not json",
        '{"x":{}}',
        '{"x":{"dataset_id":"id","dataset_name":"name","extra":true}}',
        '{"x":{"dataset_id":"../id","dataset_name":"name"}}',
        '{"X":{"dataset_id":"id","dataset_name":"name"}}',
        '{"x":{"dataset_id":"id","dataset_name":" name"}}',
        '{"x":{"dataset_id":"id","dataset_name":"name"},"x":{}}',
        '{"x":{"dataset_id":"id","dataset_id":"other","dataset_name":"name"}}',
        '{"x":{"dataset_id":"id","dataset_name":"name"},"y":{"dataset_id":"id","dataset_name":"name"}}',
    ],
)
def test_malformed_policy_fails_at_settings_construction(raw):
    with pytest.raises(ValueError):
        Settings.model_validate(dict(INGESTION_DATASET_BINDINGS=raw))


def test_empty_policy_cannot_authorize_an_index():
    settings = Settings.model_validate(dict(INGESTION_DATASET_BINDINGS="{}"))
    with pytest.raises(ForbiddenError):
        resolve_binding(settings, "market-news")


async def test_unbound_target_cannot_send_or_contact_provider(db, monkeypatch):
    monkeypatch.setattr(
        service,
        "get_settings",
        lambda: Settings.model_validate(dict(INGESTION_DATASET_BINDINGS="{}")),
    )
    await submit(db)
    assert (
        await sql(
            db, "SELECT count(*) FROM knowledge_ingestion_job WHERE status='paused'"
        )
        == 2
    )
    assert await sql(db, "SELECT count(*) FROM outbox_message") == 0
    assert await sql(db, "SELECT count(*) FROM knowledge_provider_operation") == 0


@pytest.mark.parametrize("change", ["remove", "id", "endpoint"])
async def test_worker_rechecks_revocation_and_rebinding_before_any_work(
    db, monkeypatch, change
):
    fake = Provider()
    configure(monkeypatch, fake)
    await submit(db)
    old = service.get_settings()
    fields = {}
    if change == "remove":
        fields["ingestion_dataset_bindings"] = "{}"
    elif change == "id":
        fields["ingestion_dataset_bindings"] = json.dumps(
            {"default": {"dataset_id": "new-id", "dataset_name": "market-news"}}
        )
    else:
        fields["ragflow_api_base"] = "https://different.example.test"
    monkeypatch.setattr(service, "get_settings", lambda: old.model_copy(update=fields))

    async def forbidden(*args, **kwargs):
        raise AssertionError("artifact/provider access preceded policy check")

    monkeypatch.setattr(provider, "prepare_artifact", forbidden)
    with pytest.raises(ForbiddenError):
        await DurableTasks(db, handlers=get_delivery_handlers()).consume(
            await message(db)
        )
    assert fake.creates == fake.uploads == fake.parses == 0
    assert (
        await sql(
            db,
            "SELECT status FROM knowledge_ingestion_job WHERE profile_key='evidence'",
        )
        == "accepted"
    )
    assert await sql(db, "SELECT count(*) FROM inbox_message") == 0
    assert await sql(db, "SELECT count(*) FROM knowledge_provider_operation") == 0


async def test_retry_cannot_bypass_revocation(db, monkeypatch):
    job_id = await submit(db)
    await sql(
        db,
        "UPDATE knowledge_ingestion_job SET status='failed' "
        "WHERE profile_key='evidence'",
    )
    monkeypatch.setattr(
        service,
        "get_settings",
        lambda: Settings.model_validate(dict(INGESTION_DATASET_BINDINGS="{}")),
    )
    with pytest.raises(ForbiddenError):
        async with db() as s:
            await service.retry_ingestion_job(s, ingestion_id=job_id, reason="removed")
    assert await sql(db, "SELECT count(*) FROM outbox_message") == 1
    assert (
        await sql(
            db,
            "SELECT status_history->-1->'metadata'->>'retry' "
            "FROM knowledge_ingestion_job "
            "WHERE profile_key='evidence'",
        )
        is None
    )


async def test_legacy_job_and_later_status_metadata_cannot_gain_authority(db):
    job_id = await submit(db)
    snapshot = binding_snapshot(authorized_settings(), "default", "evidence")
    history = [
        {"status": "accepted"},
        {"status": "accepted", "metadata": {SNAPSHOT_KEY: snapshot}},
    ]
    await sql(
        db,
        "UPDATE knowledge_ingestion_job SET status_history=CAST(:history AS jsonb)",
        history=json.dumps(history),
    )
    with pytest.raises(ForbiddenError):
        await DurableTasks(db, handlers=get_delivery_handlers()).consume(
            await message(db)
        )
    async with db() as s:
        job = await s.get(KnowledgeIngestionJob, job_id)
        with pytest.raises(ForbiddenError):
            require_job_binding(job, authorized_settings())


async def test_recovery_cannot_access_artifact_after_policy_revocation(db, monkeypatch):
    fake = Provider("upload")
    configure(monkeypatch, fake)
    await submit(db)
    with pytest.raises(provider.ProviderOutcomeUnknown):
        await DurableTasks(db, handlers=get_delivery_handlers()).consume(
            await message(db)
        )
    old = service.get_settings()
    revoked = old.model_copy(update={"ingestion_dataset_bindings": "{}"})

    async def forbidden(*args, **kwargs):
        raise AssertionError("revoked recovery fetched artifact")

    monkeypatch.setattr(provider, "prepare_artifact", forbidden)
    monkeypatch.setattr(service, "get_settings", lambda: revoked)
    with pytest.raises(ForbiddenError):
        await DurableTasks(db, handlers=get_delivery_handlers()).consume(
            await message(db)
        )
    assert fake.uploads == 1 and fake.parses == 0


async def test_same_name_wrong_id_does_not_upload_or_create(db, monkeypatch):
    fake = Provider()
    fake.datasets = [{"id": "wrong-id", "name": "market-news"}]
    configure(monkeypatch, fake)
    await submit(db)
    assert await DurableTasks(db, handlers=get_delivery_handlers()).consume(
        await message(db)
    )
    assert fake.creates == fake.uploads == fake.parses == 0
    assert (
        await sql(
            db,
            "SELECT count(indexed_document) FROM knowledge_ingestion_job",
        )
        == 0
    )


async def test_final_domain_binding_rejects_wrong_provider_id(db):
    job_id = await submit(db)
    async with db() as s:
        job = await s.get(KnowledgeIngestionJob, job_id)
        with pytest.raises(ForbiddenError):
            await service.complete_index(
                s,
                job=job,
                result=ProviderIngestionResult(
                    document_name="text",
                    chunk_count=None,
                    token_count=None,
                    provider="ragflow",
                    document_id="doc",
                    parse_status="DONE",
                    dataset_id="wrong",
                    dataset_name="market-news",
                ),
            )
    assert await sql(db, "SELECT count(*) FROM published_text") == 0


async def test_status_update_cannot_authorize_an_empty_legacy_history(db):
    job_id = await submit(db)
    await sql(db, "UPDATE knowledge_ingestion_job SET status_history='[]'::jsonb")
    async with db() as s:
        with pytest.raises(ForbiddenError):
            await service.update_ingestion_status(
                s,
                ingestion_id=job_id,
                status="accepted",
                last_error=None,
                metadata={
                    SNAPSHOT_KEY: binding_snapshot(
                        authorized_settings(), "default", "evidence"
                    )
                },
            )
    assert (
        await sql(
            db,
            "SELECT status_history "
            "FROM knowledge_ingestion_job "
            "WHERE profile_key='evidence'",
        )
        == []
    )
