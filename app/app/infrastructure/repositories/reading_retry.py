"""Keep one assigned decision and its queued reading in the same transaction."""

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


class Retry(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    revision: int = Field(gt=0, strict=True)
    operation: UUID
    failed: UUID
    kind: Kind
    version: int = Field(gt=0, strict=True)
    rule: str = Field(min_length=1, max_length=40)
    location: str = Field(min_length=1, max_length=240)
    reason: str = Field(min_length=1, max_length=240)


class RetryReceipt(BaseModel):
    case: UUID
    revision: int
    operation: UUID
    failed: UUID
    queued: UUID
    kind: Kind
    version: int
    rule: str
    at: datetime
    status: str


async def retry_receipt(
    assignment: Assigned, operation: UUID, signature: str | None = None
) -> RetryReceipt:
    row = (
        (
            await assignment.db.execute(
                text("""
        SELECT c.id AS "case", e.revision, e.operation, e.created_at AS at,
               a.operation AS queued, a.kind, a.rule, v.version_no AS version,
               a.quote, previous.operation AS failed
          FROM data_case_event e JOIN data_case c ON c.id=e.case_id
          JOIN auth_user u ON u.id=c.assignee
          JOIN reading_attempt previous ON previous.rendition_id=c.source_id
          JOIN reading_attempt a ON a.review=e.operation
          JOIN user_data_version v ON v.id=a.version_id
         WHERE e.operation=:op AND e.actor=:actor AND c.assignee=:actor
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
    if signature and signature != row["quote"]:
        raise AppException("operation_conflict", 409)
    latest = await progress(assignment.db, row["queued"])
    return RetryReceipt.model_validate({**row, "status": latest.status})


async def retry_reading(
    assignment: Assigned, case: UUID, request: Retry
) -> RetryReceipt:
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
        return await retry_receipt(assignment, request.operation, signature)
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
    if not view.retryable or (view.operation, view.kind, view.version, view.rule) != (
        request.failed,
        request.kind,
        request.version,
        request.rule,
    ):
        raise AppException("reading_changed", 409)
    try:
        queued = await db.scalar(
            text("""
            WITH done AS (
              UPDATE data_case SET revision=revision+1,closed_at=clock_timestamp()
              WHERE id=:case AND revision=:revision AND assignee=:actor
                AND closed_at IS NULL
              RETURNING id,revision,duty,closed_at
            ), event AS (
              INSERT INTO data_case_event
                (case_id,revision,duty,kind,actor,reason,operation,created_at)
              SELECT id,revision,duty,'resolved',:actor,:reason,:operation,closed_at
                FROM done
              RETURNING operation,created_at
            )
            INSERT INTO reading_attempt
              (operation,version_id,basis,arrival,kind,rule,quote,created_at,review,location)
            SELECT :next,a.version_id,a.basis,a.arrival,a.kind,a.rule,
                   :signature,e.created_at,e.operation,:location
              FROM reading_attempt a CROSS JOIN event e
             WHERE a.operation=:failed AND a.rendition_id=:source
            RETURNING operation
        """),
            {
                **request.model_dump(),
                "actor": actor["actor"],
                "source": source,
                "case": case,
                "next": uuid4(),
                "signature": signature,
            },
        )
        if not queued:
            raise AppException("reading_changed", 409)
        receipt = await retry_receipt(assignment, request.operation, signature)
        await db.commit()
        return receipt
    except IntegrityError as exc:
        if getattr(exc.orig, "sqlstate", None) == "23505":
            raise AppException("operation_conflict", 409) from None
        raise
