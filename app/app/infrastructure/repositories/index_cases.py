"""Review and resume a single assigned index exception on its original authority."""

import json
from uuid import UUID

from sqlalchemy import column, select, text
from sqlalchemy.exc import IntegrityError

from app.application.dto.knowledge import (
    IndexEntry,
    IndexPage,
    IndexReceipt,
    IndexRequest,
)
from app.application.errors.exceptions import (
    AppException,
    ForbiddenError,
    NotFoundError,
)
from app.application.services.knowledge_ingestion_service import RETRYABLE
from app.domain.reading_index import IndexSource
from app.domain.semantic_catalog import fingerprint
from app.infrastructure.messaging import index_delivery as ingestion
from app.infrastructure.models.knowledge import KnowledgeIngestionJob as Job
from app.infrastructure.repositories.origin_review import Assigned
from app.infrastructure.repositories.reading_indexes import (
    execution_state,
    require_job_binding,
    upload_identity,
    validated_source,
)


def _entry(row) -> IndexEntry:
    job: Job = row[0]
    entry = IndexEntry(
        job=job.id,
        purpose=None,
        status=job.status,
        queued=job.created_at,
        updated=job.updated_at,
        case=row.case_id,
        revision=row.revision,
        assigned=row.assigned,
        mine=row.mine,
    )
    if job.source_app != "knowbase" or job.profile_key not in ("web", "evidence"):
        entry.failure = "prior_unverified"
        return entry
    entry.purpose = job.profile_key
    if row.case_id and not row.mine:
        return entry
    try:
        state = execution_state(job)
        entry.step = state.step
        entry.generation = state.generation
        entry.progress = state.last_run
        entry.failure = job.last_error
        pin = validated_source(
            job, IndexSource.model_validate(row.pin) if row.pin else None
        )
        entry.reading = pin.reading
        entry.material = pin.material
        entry.version = pin.version_no
        entry.edition = pin.edition
        entry.rule = pin.rule
        binding = require_job_binding(job, ingestion.get_settings())
    except ForbiddenError as exc:
        entry.failure = exc.code
        return entry
    entry.available = row.dataset == binding.dataset_id
    if not row.mine:
        return entry
    if job.status == "reconciliation_required":
        entry.action = "verify"
    elif job.status in RETRYABLE:
        entry.action = "retry"
    if entry.action:
        entry.snapshot = fingerprint(
            [
                str(job.id),
                job.status,
                job.profile_key,
                state.generation,
                state.step,
                pin.model_dump(mode="json"),
                binding.dataset_id,
                entry.action,
            ]
        )
    return entry


_LIST = text("""
   SELECT j.*,c.id AS case_id,c.revision,c.assignee IS NOT NULL AS assigned,
          to_jsonb(i) AS pin,
          coalesce(c.assignee=:actor AND c.assigned_epoch=:epoch,false) AS mine,
          (SELECT p.dataset FROM published_text p WHERE p.job=j.id) AS dataset
     FROM knowledge_ingestion_job j
     LEFT JOIN indexable_text i ON i.reading=j.source_document_version_id
     LEFT JOIN data_case c ON c.source_id=j.id AND c.closed_at IS NULL
     JOIN auth_user u ON u.id=:actor AND u.active AND u.session_epoch=:epoch
       AND u.organization='sunmoon-staff' AND u.surface='admin'
       AND u.issuer=:issuer AND u.subject=:subject
    WHERE (CAST(:job AS uuid) IS NULL OR j.id=:job)
      AND (CAST(:case AS uuid) IS NULL OR c.id=:case)
      AND (CAST(:reading AS uuid) IS NULL OR j.source_document_version_id=:reading)
      AND (CAST(:after AS uuid) IS NULL OR
           (j.created_at,j.id)<(SELECT created_at,id FROM knowledge_ingestion_job
                                  WHERE id=:after))
 ORDER BY j.created_at DESC,j.id DESC LIMIT 21
""")


async def index_page(
    assignment: Assigned,
    *,
    job: UUID | None = None,
    case: UUID | None = None,
    reading: UUID | None = None,
    after: UUID | None = None,
) -> IndexPage:
    db = assignment.db
    rows = (
        await db.execute(
            select(
                Job,
                column("case_id"),
                column("revision"),
                column("assigned"),
                column("mine"),
                column("pin"),
                column("dataset"),
            ).from_statement(_LIST),
            {
                **assignment.actor_scope(),
                "case": case,
                "job": job,
                "reading": reading,
                "after": after,
            },
        )
    ).all()
    entries = [_entry(row) for row in rows[:20]]
    return IndexPage(items=entries, more=len(rows) > 20)


async def index_receipt(
    assignment: Assigned, operation: UUID, signature: str | None = None
) -> IndexReceipt:
    row = (
        await assignment.db.execute(
            text("""
        SELECT e.case_id,e.created_at,e.index_receipt FROM data_case_event e
          JOIN data_case c ON c.id=e.case_id
          JOIN auth_user u ON u.id=c.assignee
         WHERE e.operation=:op AND e.actor=:actor AND c.assignee=:actor
           AND e.index_receipt IS NOT NULL AND c.assigned_epoch=:epoch
           AND u.session_epoch=:epoch AND u.issuer=:issuer AND u.subject=:subject
           AND u.organization='sunmoon-staff' AND u.surface='admin' AND u.active
    """),
            {**assignment.actor_scope(), "op": operation},
        )
    ).one_or_none()
    if not row:
        raise NotFoundError()
    if signature and signature != row.index_receipt["signature"]:
        raise AppException("operation_conflict", 409)
    return IndexReceipt(
        case=row.case_id, operation=operation, at=row.created_at, **row.index_receipt
    )


async def act(assignment: Assigned, case: UUID, request: IndexRequest) -> IndexReceipt:
    db = assignment.db
    actor = assignment.actor_scope()
    signature = fingerprint([str(case), request.model_dump(mode="json")])
    await db.execute(
        text("SELECT pg_advisory_xact_lock(4911,hashtext(:id))"),
        dict(id=str(request.operation)),
    )
    if await db.scalar(
        text("SELECT 1 FROM data_case_event WHERE operation=:id"),
        dict(id=request.operation),
    ):
        return await index_receipt(assignment, request.operation, signature)
    job = await db.get(Job, request.job, with_for_update=True, populate_existing=True)
    if not job or await assignment.source(case, request.revision, job.status) != job.id:
        raise NotFoundError()
    page = await index_page(assignment, job=job.id, case=case)
    if not page.items:
        raise NotFoundError()
    view = page.items[0]
    if (view.action, view.snapshot) != (request.action, request.snapshot):
        raise AppException("index_changed", 409)
    if await db.scalar(
        text("""
        SELECT 1 FROM outbox_execution WHERE resource_key=:resource
          AND expires_at>clock_timestamp()
    """),
        dict(resource=f"knowledge.ingest.v1:{upload_identity(job)}"),
    ):
        raise AppException("index_in_progress", 409)
    try:
        receipt = dict(
            signature=signature,
            job=str(job.id),
            action=request.action,
            generation=view.generation + int(request.action == "retry"),
            reading=str(view.reading),
            purpose=view.purpose,
        )
        await db.execute(
            text("""
            WITH closed AS (
                UPDATE data_case SET revision=revision+1,closed_at=clock_timestamp()
                 WHERE id=:case AND revision=:revision AND assignee=:actor
                   AND closed_at IS NULL
             RETURNING id,revision,duty,closed_at
            )
            INSERT INTO data_case_event
              (case_id,revision,duty,kind,actor,operation,reason,created_at,index_receipt)
            SELECT id,revision,duty,'resolved',:actor,:op,:reason,
               closed_at,CAST(:receipt AS jsonb) FROM closed
        """),
            dict(
                case=case,
                revision=request.revision,
                actor=actor["actor"],
                op=request.operation,
                reason=request.reason,
                receipt=json.dumps(receipt),
            ),
        )
        if request.action == "retry":
            await ingestion.retry_ingestion_job(
                db, ingestion_id=job.id, reason=request.reason
            )
        else:
            await ingestion.verify_index(
                db, job, operation=request.operation, reason=request.reason
            )
        result = await index_receipt(assignment, request.operation, signature)
        await db.commit()
        return result
    except IntegrityError as exc:
        if getattr(exc.orig, "sqlstate", None) == "23505":
            raise AppException("operation_conflict", 409) from None
        raise
    except (ValueError, ingestion.ProviderOutcomeUnknown) as exc:
        raise AppException("index_changed", 409) from exc
