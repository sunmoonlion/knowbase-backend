"""Recover provider receipts without repeating an unacknowledged remote write."""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from datetime import timedelta

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.ports.delivery import delivery_for
from app.application.ports.knowledge_provider import (
    ArtifactContent,
    KnowledgeProvider,
    ParseStatus,
    ProviderDataset,
    ProviderDocument,
    ProviderError,
    ProviderIngestionResult,
    ProviderOutcomeUnknown,
    ProviderParseCancelledError,
    ProviderParseError,
    ProviderProtocolError,
)
from app.application.services.ingestion_authorization import (
    require_job_binding,
    resolve_binding,
)
from app.application.services.ingestion_execution import (
    VerifiedUpload,
    assert_ingestion_current,
    database_now,
    execution_state,
    save_execution,
)
from app.infrastructure.external.artifact_content import resolve_artifact_content
from app.infrastructure.external.knowledge_provider import (
    create_provider,
    provider_definition,
)
from app.infrastructure.models.knowledge import (
    KnowledgeIngestionJob,
    KnowledgeProviderOperation,
)
from core.config import Settings


async def operation(
    session: AsyncSession, key: str, intent: dict
) -> KnowledgeProviderOperation:
    await session.execute(
        insert(KnowledgeProviderOperation)
        .values(
            operation_key=key,
            intent=intent,
            state="intent",
            receipt={},
        )
        .on_conflict_do_nothing(index_elements=["operation_key"])
    )
    row = (
        await session.execute(
            select(KnowledgeProviderOperation)
            .where(KnowledgeProviderOperation.operation_key == key)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    if row.state == "legacy_unknown":
        raise ProviderOutcomeUnknown(
            "legacy running ingestion requires receipt investigation"
        )
    if row.intent != intent:
        raise ProviderProtocolError("provider operation intent or tenant changed")
    await session.commit()
    return row


async def start(session: AsyncSession, key: str) -> bool:
    await delivery_for(session).check_lease(session)
    await assert_ingestion_current(session)
    claimed = (
        await session.execute(
            update(KnowledgeProviderOperation)
            .where(
                KnowledgeProviderOperation.operation_key == key,
                KnowledgeProviderOperation.state == "intent",
            )
            .values(state="executing")
            .returning(KnowledgeProviderOperation.operation_key)
        )
    ).scalar_one_or_none()
    await session.commit()  # Persist uncertainty BEFORE the network write.
    return claimed is not None


async def confirm(session: AsyncSession, key: str, receipt: dict) -> None:
    row = (
        await session.execute(
            select(KnowledgeProviderOperation)
            .where(KnowledgeProviderOperation.operation_key == key)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    if row.state == "confirmed" and row.receipt != receipt:
        raise ProviderProtocolError(
            "provider receipt conflicts with confirmed identity"
        )
    row.state, row.receipt = "confirmed", receipt
    await session.commit()  # Shared consumer guards fence every intermediate commit.


async def unknown(session: AsyncSession, key: str) -> None:
    await session.execute(
        update(KnowledgeProviderOperation)
        .where(
            KnowledgeProviderOperation.operation_key == key,
            KnowledgeProviderOperation.state == "executing",
        )
        .values(state="unknown")
    )
    await session.commit()


async def dataset(
    session: AsyncSession,
    client: KnowledgeProvider,
    name: str,
    scope: str,
    settings: Settings,
) -> ProviderDataset:
    binding = resolve_binding(settings, name)
    intent = {
        "name": name,
        "provider_scope": scope,
        "dataset_name": binding.dataset_name,
        "dataset_id": binding.dataset_id,
    }
    binding_digest = hashlib.sha256(
        json.dumps(intent, sort_keys=True).encode()
    ).hexdigest()
    key = f"dataset:{binding_digest}"
    await operation(session, key, intent)
    matches = await client.find_datasets(binding.dataset_name)
    if len(matches) > 1:
        raise ProviderOutcomeUnknown("multiple datasets match the intended identity")
    if not matches:
        raise ProviderProtocolError(
            "configured dataset is not accessible; "
            "provisioning is not a data-plane operation"
        )
    result = matches[0]
    if result.name != binding.dataset_name or result.id != binding.dataset_id:
        raise ProviderProtocolError("dataset receipt does not match intended identity")
    await confirm(session, key, {"id": result.id, "name": name})
    return result


async def uploaded_document(
    session: AsyncSession,
    client: KnowledgeProvider,
    *,
    key: str,
    intent: dict,
    artifact: ArtifactContent,
    recovery_document_id: str | None = None,
) -> ProviderDocument:
    row = await operation(session, key, intent)
    dataset_id = intent["dataset_id"]
    if recovery_document_id is not None:
        matches = [await client.get_document(dataset_id, recovery_document_id)]
    elif row.state == "confirmed":
        matches = [await client.get_document(dataset_id, row.receipt["document_id"])]
    else:
        matches = await client.find_documents(dataset_id, artifact.filename)
    if len(matches) > 1:
        raise ProviderOutcomeUnknown("multiple documents match the upload identity")
    if not matches:
        if not await start(session, key):
            raise ProviderOutcomeUnknown(
                "upload outcome has no verified receipt; not uploading again"
            )
        try:
            await delivery_for(session).check_lease(session)
            await assert_ingestion_current(session)
            matches = [await client.upload_document(dataset_id, artifact)]
        except ProviderError:
            await unknown(session, key)
            raise ProviderOutcomeUnknown(
                "upload outcome requires reconciliation"
            ) from None
    document = matches[0]
    if recovery_document_id is not None and document.id != recovery_document_id:
        raise ProviderProtocolError("recovery returned another document identity")
    if (
        document.name != artifact.filename
        or document.dataset_id != dataset_id
        or not isinstance(document.id, str)
        or not document.id
    ):
        raise ProviderProtocolError(
            "upload receipt does not match source version and dataset"
        )
    await client.verify_document_content(
        dataset_id, document.id, size=len(artifact.content), sha256=intent["sha256"]
    )
    await confirm(
        session,
        key,
        {
            "dataset_id": dataset_id,
            "document_id": document.id,
            "filename": artifact.filename,
            "sha256": intent["sha256"],
        },
    )
    return document


def upload_identity(job: KnowledgeIngestionJob) -> uuid.UUID:
    return uuid.uuid5(
        uuid.NAMESPACE_URL,
        f"knowledge-upload:{job.source_app}:{job.source_document_version_id}:"
        f"{job.target_dataset or 'default'}",
    )


async def prepare_artifact(
    job: KnowledgeIngestionJob, settings: Settings
) -> ArtifactContent:
    artifact = await resolve_artifact_content(
        settings=settings,
        title=job.title,
        canonical_url=job.canonical_url,
        source_artifact_refs=list(job.source_artifact_refs or []),
        metadata_json=dict(job.metadata_json or {}),
        source_document_version_id=str(job.source_document_version_id),
    )
    checksum = hashlib.sha256(artifact.content).hexdigest()
    extension = "md" if artifact.content_type.startswith("text/markdown") else "txt"
    return ArtifactContent(
        f"knowledge-{upload_identity(job).hex}-{checksum}.{extension}",
        artifact.content,
        artifact.content_type,
    )


def upload_intent(
    job: KnowledgeIngestionJob, scope: str, dataset_id: str, artifact: ArtifactContent
) -> dict:
    return {
        "provider_scope": scope,
        "dataset_id": dataset_id,
        "source_app": job.source_app,
        "source_version": str(job.source_document_version_id),
        "artifact_refs": job.source_artifact_refs,
        "sha256": hashlib.sha256(artifact.content).hexdigest(),
        "filename": artifact.filename,
    }


async def recover_upload_receipt(
    session: AsyncSession,
    *,
    job: KnowledgeIngestionJob,
    settings: Settings,
    document_id: str,
) -> ProviderDocument:
    """Operator-selected receipt, verified using GETs only; no upload or parse."""
    binding = require_job_binding(job, settings)
    key = f"upload:{upload_identity(job)}"
    row = await session.get(KnowledgeProviderOperation, key)
    if row is None or row.state == "legacy_unknown":
        raise ProviderOutcomeUnknown(
            "no stable upload intent; manual legacy investigation required"
        )
    if row.intent.get("dataset_id") != binding.dataset_id:
        raise ProviderProtocolError("recovery dataset differs from authorized binding")
    artifact = await prepare_artifact(job, settings)
    client = create_provider(settings)
    try:
        scope = await client.scope()
        expected = upload_intent(job, scope, row.intent["dataset_id"], artifact)
        if expected != row.intent:
            raise ProviderProtocolError(
                "recovery source version or provider scope changed"
            )
        return await uploaded_document(
            session,
            client,
            key=key,
            intent=expected,
            artifact=artifact,
            recovery_document_id=document_id,
        )
    finally:
        await client.close()


async def ingest_with_receipts(
    session: AsyncSession, *, job: KnowledgeIngestionJob, settings: Settings
) -> ProviderIngestionResult | None:
    """Prepare once, then perform a bounded single document query per poll message."""
    if "delivery_lease" not in session.info:
        raise RuntimeError("provider ingestion requires the durable consumer lease")
    binding = require_job_binding(job, settings)
    state = execution_state(job)
    identity = upload_identity(job)
    key = f"upload:{identity}"
    row = await session.get(KnowledgeProviderOperation, key)
    if row is not None and row.state == "legacy_unknown":
        raise ProviderOutcomeUnknown(
            "legacy running ingestion requires receipt investigation"
        )

    async def remaining() -> float | None:
        if state.deadline is None:
            return None
        seconds = (state.deadline - await database_now(session)).total_seconds()
        if seconds <= 0:
            raise ProviderParseError("provider parse timed out")
        return seconds

    def read_failed(exc: ProviderError) -> None:
        save_execution(job, state.model_copy(update={"read_error": type(exc).__name__}))

    client = create_provider(settings)
    try:
        try:
            async with asyncio.timeout(await remaining()):
                scope = await client.scope()
        except ProviderProtocolError:
            raise
        except ProviderError as exc:
            if state.deadline is None:
                raise
            read_failed(exc)
            return None

        if state.upload is None:
            artifact = await prepare_artifact(job, settings)
            target = await dataset(
                session, client, job.target_dataset or "", scope, settings
            )
            document = await uploaded_document(
                session,
                client,
                key=key,
                intent=upload_intent(job, scope, target.id, artifact),
                artifact=artifact,
            )
            upload = VerifiedUpload(
                dataset_id=target.id,
                dataset_name=target.name,
                document_id=document.id,
                filename=artifact.filename,
                sha256=hashlib.sha256(artifact.content).hexdigest(),
                provider_scope=scope,
            )
            state = state.model_copy(update={"upload": upload})
        else:
            upload = state.upload
            # A cursor is not a provider receipt: bind it back to the verified journal.
            expected_receipt = upload.model_dump(
                exclude={"dataset_name", "provider_scope"}
            )
            if (
                row is None
                or row.state != "confirmed"
                or row.receipt != expected_receipt
                or row.intent.get("provider_scope") != scope
                or row.intent.get("source_app") != job.source_app
                or row.intent.get("source_version")
                != str(job.source_document_version_id)
                or row.intent.get("artifact_refs") != job.source_artifact_refs
                or row.intent.get("sha256") != upload.sha256
                or row.intent.get("filename") != upload.filename
                or row.intent.get("dataset_id") != upload.dataset_id
            ):
                raise ProviderProtocolError(
                    "poll cursor conflicts with verified upload intent"
                )
        if (
            upload.dataset_id != binding.dataset_id
            or upload.dataset_name != binding.dataset_name
            or upload.provider_scope != scope
        ):
            raise ProviderProtocolError("poll provider or authorized binding changed")
        if state.deadline is None:
            state = state.model_copy(
                update={
                    "deadline": await database_now(session)
                    + timedelta(
                        seconds=provider_definition(settings).parse_timeout_seconds
                    ),
                    "interval": provider_definition(
                        settings
                    ).parse_poll_interval_seconds,
                }
            )
        save_execution(job, state)
        if job.ragflow_document_id != upload.document_id:
            job.ragflow_document_id = upload.document_id
        # Include the job as well as the retry generation; upload identity is shared
        # across duplicate requests, whereas each accepted job owns its retry cursor.
        parse_key = f"parse:{identity}:{job.id}:{state.generation}"
        parse_intent = {
            "dataset_id": upload.dataset_id,
            "document_id": upload.document_id,
        }

        async def read_document() -> ProviderDocument | None:
            try:
                async with asyncio.timeout(await remaining()):
                    value = await client.get_document(
                        upload.dataset_id, upload.document_id
                    )
            except ProviderProtocolError:
                raise
            except ProviderError as exc:
                read_failed(exc)
                return None
            if (
                value.id != upload.document_id
                or value.dataset_id != upload.dataset_id
                or value.name != upload.filename
            ):
                raise ProviderProtocolError(
                    "parse observation returned another document identity"
                )
            return value

        if state.phase == "prepare":
            # Persist the one deadline BEFORE a potentially ambiguous parse POST.
            parse = await operation(session, parse_key, parse_intent)
            current = await read_document()
            if current is None:
                return None
            run = current.parse_status
            if run is ParseStatus.UNKNOWN:
                raise ProviderOutcomeUnknown("unrecognised parse state")
            if (
                run
                in {ParseStatus.NOT_STARTED, ParseStatus.FAILED, ParseStatus.CANCELLED}
                and parse.state != "confirmed"
            ):
                unfinished = (
                    await session.execute(
                        select(KnowledgeProviderOperation.operation_key)
                        .where(
                            KnowledgeProviderOperation.operation_key.startswith(
                                f"parse:{identity}:"
                            ),
                            KnowledgeProviderOperation.state.in_(
                                ["executing", "unknown"]
                            ),
                        )
                        .limit(1)
                    )
                ).first()
                if unfinished is not None:
                    raise ProviderOutcomeUnknown(
                        "prior parse submission is still unconfirmed"
                    )
                if not await start(session, parse_key):
                    raise ProviderOutcomeUnknown(
                        "parse outcome requires reconciliation"
                    )
                try:
                    await delivery_for(session).check_lease(session)
                    await assert_ingestion_current(session)
                    async with asyncio.timeout(await remaining()):
                        await client.parse_document(
                            upload.dataset_id, upload.document_id
                        )
                    await confirm(
                        session,
                        parse_key,
                        {"document_id": upload.document_id, "submitted": True},
                    )
                except ProviderError:
                    await unknown(session, parse_key)
                    raise ProviderOutcomeUnknown(
                        "parse outcome requires reconciliation"
                    ) from None
                state = state.model_copy(update={"phase": "poll"})
                save_execution(job, state)
                # The prepare message may observe an immediately completed parse.
                # Subsequent poll messages never POST or enter this branch.
                current = await read_document()
                if current is None:
                    return None
            else:
                await confirm(
                    session,
                    parse_key,
                    {"document_id": upload.document_id, "submitted": True},
                )
                state = state.model_copy(update={"phase": "poll"})
                save_execution(job, state)
        else:
            parse = await session.get(KnowledgeProviderOperation, parse_key)
            if (
                parse is None
                or parse.intent != parse_intent
                or parse.state != "confirmed"
                or parse.receipt
                != {"document_id": upload.document_id, "submitted": True}
            ):
                raise ProviderOutcomeUnknown("poll requires a confirmed parse receipt")
            current = await read_document()
            if current is None:
                return None

        await remaining()  # A late response cannot extend the persisted deadline.
        run = current.parse_status
        state = state.model_copy(update={"last_run": run, "read_error": None})
        save_execution(job, state)
        if run is ParseStatus.FAILED:
            raise ProviderParseError("provider parse failed")
        if run is ParseStatus.CANCELLED:
            raise ProviderParseCancelledError("provider parse was cancelled")
        if run in {ParseStatus.NOT_STARTED, ParseStatus.RUNNING, ParseStatus.QUEUED}:
            return None
        if run is not ParseStatus.SUCCEEDED:
            raise ProviderOutcomeUnknown("unrecognised parse state")
        return ProviderIngestionResult(
            provider=client.name,
            dataset_id=upload.dataset_id,
            dataset_name=upload.dataset_name,
            document_id=upload.document_id,
            document_name=upload.filename,
            parse_status=run.value,
            chunk_count=current.chunk_count,
            token_count=current.token_count,
            metadata=client.ingestion_metadata(
                ProviderDataset(upload.dataset_id, upload.dataset_name), current
            ),
        )
    except TimeoutError:
        raise ProviderParseError("provider parse timed out") from None
    finally:
        await client.close()
