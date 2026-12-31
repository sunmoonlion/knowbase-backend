"""Decide an assigned exception. Only a retry can queue work."""

import json
from datetime import datetime
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.application.errors.exceptions import AppException, NotFoundError
from app.domain.processing_order import Kind
from app.domain.semantic_catalog import fingerprint
from app.infrastructure.repositories.origin_review import Assigned
from app.infrastructure.repositories.reading_orders import progress
from app.infrastructure.repositories.reading_review import reading_review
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


class Accept(Decision):
    source: UUID
    candidate: UUID
    field: str = Field(min_length=1, max_length=128)
    snapshot: str = Field(pattern=r"^[0-9a-f]{64}$")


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


Result = RetryReceipt | Acceptance


async def decision_receipt(
    assignment: Assigned, operation: UUID, signature: str | None = None
) -> Result:
    row = (
        (
            await assignment.db.execute(
                text("""
        SELECT c.id AS "case", e.revision, e.operation, e.created_at AS at,
               a.operation AS queued, a.kind, a.rule, v.version_no AS version,
               a.quote, previous.operation AS failed, e.inspection
          FROM data_case_event e JOIN data_case c ON c.id=e.case_id
          JOIN auth_user u ON u.id=c.assignee
          LEFT JOIN reading_attempt previous ON previous.rendition_id=c.source_id
          LEFT JOIN reading_attempt a ON a.review=e.operation
          LEFT JOIN user_data_version v ON v.id=a.version_id
         WHERE e.operation=:op AND e.actor=:actor AND c.assignee=:actor
           AND c.source_state='reading_quality' AND e.kind='resolved'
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


async def decide(assignment: Assigned, case: UUID, request: Retry | Accept) -> Result:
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
    if isinstance(request, Accept):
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
    else:
        candidate = view.candidate
        if (
            not candidate
            or not candidate.verified
            or request.snapshot != view.snapshot
            or request.source != view.operation
            or request.candidate != candidate.operation
            or request.field not in view.fields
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
              UPDATE data_case SET revision=revision+1,closed_at=clock_timestamp()
              WHERE id=:case AND revision=:revision AND assignee=:actor
                AND closed_at IS NULL
              RETURNING id,revision,duty,closed_at
            )
            INSERT INTO data_case_event
                (case_id,revision,duty,kind,actor,reason,operation,created_at,inspection)
              SELECT id,revision,duty,'resolved',:actor,:reason,:operation,
                     closed_at,CAST(:proof AS jsonb)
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
        receipt = await decision_receipt(assignment, request.operation, signature)
        await db.commit()
        return receipt
    except IntegrityError as exc:
        if getattr(exc.orig, "sqlstate", None) == "23505":
            raise AppException("operation_conflict", 409) from None
        raise
