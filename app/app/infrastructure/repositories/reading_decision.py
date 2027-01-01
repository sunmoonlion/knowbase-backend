"""Decide an assigned exception. Only a retry can queue work."""

import json
from datetime import datetime
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.application.errors.exceptions import AppException, NotFoundError
from app.domain.processing_order import Kind, Problem
from app.domain.semantic_catalog import fingerprint
from app.infrastructure.repositories.origin_review import Assigned
from app.infrastructure.repositories.reading_corrections import corrected
from app.infrastructure.repositories.reading_orders import progress
from app.infrastructure.repositories.reading_review import Target, reading_review
from app.infrastructure.repositories.statement_tables import lock_policy


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    revision: int = Field(gt=0, strict=True)
    operation: UUID
    location: str = Field(min_length=1, max_length=240)
    reason: str = Field(min_length=1, max_length=240)


class Retry(Decision):
    failed: UUID
    kind: Kind
    version: int = Field(gt=0, strict=True)
    rule: str = Field(min_length=1, max_length=40)


class Inspection(Decision):
    source: UUID
    field: str = Field(min_length=1, max_length=128)
    snapshot: str = Field(pattern=r"^[0-9a-f]{64}$")


class Accept(Inspection):
    candidate: UUID


class Return(Inspection):
    problem: Problem


class Receipt(BaseModel):
    case: UUID
    revision: int
    operation: UUID
    kind: Kind
    version: int
    rule: str
    at: datetime


class RetryReceipt(Receipt):
    failed: UUID
    queued: UUID
    status: str


class Acceptance(Receipt):
    source: UUID
    candidate: UUID
    field: str
    location: str
    rendition: int


class Returned(Receipt):
    source: UUID
    target: Target
    handoff: UUID | None
    problem: Problem
    field: str
    location: str


Result = RetryReceipt | Acceptance | Returned


async def decision_receipt(
    assignment: Assigned, operation: UUID, signature: str | None = None
) -> Result:
    row = (
        (
            await assignment.db.execute(
                text("""
        SELECT c.id AS "case", e.revision, e.operation, e.created_at AS at,
               a.operation AS queued, coalesce(a.kind,previous.kind) AS kind,
               coalesce(a.rule,previous.rule) AS rule, v.version_no AS version,
               a.quote, previous.operation AS failed, e.inspection,
               b.source,b.signature,b.problem,b.field,b.location,h.handoff
          FROM data_case_event e JOIN data_case c ON c.id=e.case_id
          JOIN auth_user u ON u.id=c.assignee
          LEFT JOIN reading_attempt previous ON previous.rendition_id=c.source_id
          LEFT JOIN reading_attempt a ON a.review=e.operation
          LEFT JOIN user_data_version v ON v.id=previous.version_id
          LEFT JOIN reading_return b ON b.operation=e.operation
            AND b.source=previous.operation
          LEFT JOIN knowledge_arrival h ON h.id=b.arrival
         WHERE e.operation=:op AND e.actor=:actor AND c.assignee=:actor
           AND c.source_state='reading_quality' AND e.kind IN ('resolved','returned')
           AND c.assigned_epoch=:epoch AND u.session_epoch=:epoch AND u.active
           AND u.issuer=:issuer AND u.subject=:subject AND u.surface='admin'
           AND u.organization='sunmoon-staff'
    """),
                {**assignment.actor_scope(), "op": operation},
            )
        )
        .mappings()
        .one_or_none()
    )
    if not row:
        raise NotFoundError()
    if row["source"]:
        if signature and signature != row["signature"]:
            raise AppException("operation_conflict", 409)
        return Returned.model_validate(
            {**row, "target": "knowfeed" if row["handoff"] else "upload"}
        )
    if proof := row["inspection"]:
        if signature and signature != proof["signature"]:
            raise AppException("operation_conflict", 409)
        return Acceptance.model_validate({**row, **proof})
    if not row["queued"] or not row["failed"]:
        raise NotFoundError()
    if signature and signature != row["quote"]:
        raise AppException("operation_conflict", 409)
    latest = await progress(assignment.db, row["queued"])
    return RetryReceipt.model_validate({**row, "status": latest.status})


async def decide(
    assignment: Assigned, case: UUID, request: Retry | Accept | Return
) -> Result:
    db = assignment.db
    actor = assignment.actor_scope()
    signature = fingerprint([str(case), request.model_dump(mode="json")])
    await db.execute(
        text("SELECT pg_advisory_xact_lock(4911,hashtext(:op))"),
        dict(op=str(request.operation)),
    )
    if await db.scalar(
        text("SELECT 1 FROM data_case_event WHERE operation=:op"),
        dict(op=request.operation),
    ):
        return await decision_receipt(assignment, request.operation, signature)
    if isinstance(request, Inspection):
        await lock_policy(db)
    source = await assignment.source(case, request.revision, "reading_quality")
    # Serialize with an owner's retry, withdrawal, version replacement and writeback.
    # Take the item lock before examining newer orders under a fresh snapshot.
    await db.execute(
        text("""
        SELECT i.id FROM user_data_rendition r
          JOIN user_data_version v ON v.id=r.version_id
          JOIN user_data_item i ON i.id=v.item_id
         WHERE r.id=:source FOR UPDATE OF i
    """),
        dict(source=source),
    )
    await db.execute(
        text("""
        SELECT u.id FROM user_data_use u JOIN reading_attempt a ON a.basis=u.id
         WHERE a.rendition_id=:source FOR SHARE OF u
    """),
        dict(source=source),
    )
    view = await reading_review(assignment, case, request.revision)
    inspection = None
    if isinstance(request, Retry):
        if not view.retryable or (
            view.operation,
            view.kind,
            view.version,
            view.rule,
        ) != (request.failed, request.kind, request.version, request.rule):
            raise AppException("reading_changed", 409)
    elif (
        request.snapshot != view.snapshot
        or request.source != view.operation
        or request.field not in view.fields
    ):
        raise AppException("reading_changed", 409)
    elif isinstance(request, Return):
        if not view.return_to:
            raise AppException("reading_changed", 409)
    else:
        candidate = view.candidate
        if (
            not candidate
            or not candidate.verified
            or request.candidate != candidate.operation
        ):
            raise AppException("reading_changed", 409)
        inspection = json.dumps(
            dict(
                source=str(request.source),
                candidate=str(candidate.operation),
                field=request.field,
                location=request.location,
                snapshot=view.snapshot,
                signature=signature,
                version=view.version,
                kind=view.kind,
                rule=candidate.rule,
                rendition=candidate.rendition,
            )
        )
    try:
        at = await db.scalar(
            text("""
            WITH done AS (
              UPDATE data_case SET revision=revision+1,
                  closed_at=CASE WHEN :event='resolved' THEN clock_timestamp() END
              WHERE id=:case AND revision=:revision AND assignee=:actor
                AND closed_at IS NULL
              RETURNING id,revision,duty,closed_at
            )
            INSERT INTO data_case_event
                (case_id,revision,duty,kind,actor,reason,operation,created_at,inspection)
              SELECT id,revision,duty,:event,:actor,:reason,:operation,
                     coalesce(closed_at,clock_timestamp()),CAST(:proof AS jsonb)
                FROM done
              RETURNING created_at
        """),
            dict(
                case=case,
                revision=request.revision,
                operation=request.operation,
                actor=actor["actor"],
                reason=request.reason,
                proof=inspection,
                event="returned" if isinstance(request, Return) else "resolved",
            ),
        )
        if not at:
            raise AppException("case_changed", 409)
        if isinstance(request, Retry):
            queued = await db.scalar(
                text("""
                INSERT INTO reading_attempt
                  (operation,version_id,basis,arrival,kind,rule,quote,created_at,review,location)
                SELECT :next,a.version_id,a.basis,a.arrival,a.kind,a.rule,
                       :signature,:at,:operation,:location
                  FROM reading_attempt a
                 WHERE a.operation=:failed AND a.rendition_id=:source
                RETURNING operation
            """),
                dict(
                    next=uuid4(),
                    signature=signature,
                    at=at,
                    operation=request.operation,
                    location=request.location,
                    failed=request.failed,
                    source=source,
                ),
            )
            if not queued:
                raise AppException("reading_changed", 409)
        elif isinstance(request, Return):
            # Channel readers advance a cursor. Allocate their numbers in commit order.
            if view.return_to == "knowfeed":
                await db.execute(text("SELECT pg_advisory_xact_lock(4911,0)"))
            saved = await db.scalar(
                text("""
              INSERT INTO reading_return
                (operation,source,upload,arrival,problem,field,location,signature,snapshot)
              SELECT :operation,a.operation,f.id,a.arrival,:problem,
                     :field,:location,:signature,:snapshot
                FROM reading_attempt a JOIN user_data_version v ON a.version_id=v.id
                JOIN user_data_item i ON i.id=v.item_id
                LEFT JOIN library_upload f ON f.subject=i.owner_subject
                  AND f.batch=:batch AND f.item=:item AND f.state='saved'
               WHERE a.operation=:source AND a.rendition_id=:result
                 AND (a.arrival IS NOT NULL OR f.id IS NOT NULL)
              RETURNING operation
            """),
                dict(
                    **request.model_dump(),
                    batch=view.batch,
                    item=view.upload_item,
                    signature=signature,
                    result=source,
                ),
            )
            if not saved:
                raise AppException("reading_changed", 409)
            # Retain every historic result and notify only its actual readers.
            prior = await db.scalar(
                text("""
             UPDATE approved_reading SET current=false
              WHERE rendition_id=:source AND current RETURNING version_id
            """),
                dict(source=source),
            )
            if prior:
                await corrected(
                    db, request.operation, prior, source, None, kind="table"
                )
        receipt = await decision_receipt(assignment, request.operation, signature)
        await db.commit()
        return receipt
    except IntegrityError as exc:
        if getattr(exc.orig, "sqlstate", None) == "23505":
            raise AppException("operation_conflict", 409) from None
        raise
