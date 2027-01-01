"""A governance referral permits inspection of metadata for one pinned version."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import text

from app.application.dto import access_review as model
from app.application.errors.exceptions import AppException, NotFoundError
from app.domain.user_data import QUOTA_BYTES
from app.domain.user_library import PUBLIC_OWNER
from app.infrastructure.repositories.intake_case import Assigned

AUDIT = "knowbase.audit"

# These sources each identify an edition. An unaccepted arrival has no version.
_LINK = text("""
 SELECT c.source_state,x.version_id
 FROM data_case c JOIN (
    SELECT id,'reading_quality' AS state,version_id FROM user_data_rendition
    UNION ALL
    SELECT id,'member_review',version_id FROM knowledge_arrival
    UNION ALL
    SELECT j.id,j.status,r.version_id FROM knowledge_ingestion_job j
         JOIN user_data_rendition r ON j.source_document_version_id=r.id
         WHERE j.source_app='knowbase'
 ) x ON x.id=c.source_id AND x.state=c.source_state
 WHERE c.id=:case AND c.duty='knowbase.intake'
""")


async def referral(
    a: Assigned,
    case: UUID,
    revision: int,
    request: model.Refer | None = None,
    operation: UUID | None = None,
) -> model.Referral | None:
    async with a.db.begin():
        a.actor_scope()
        link = (await a.db.execute(_LINK, {"case": case})).one_or_none()
        if not link or link.version_id is None:
            raise NotFoundError()
        await a.source(case, revision, link.source_state)
        prior = bool(request and await a.recorded(request.operation))
        saved = (
            (
                await a.db.execute(
                    text("""
          SELECT c.id AS "case",r.parent_id AS origin,r.parent_revision AS revision,
               e.operation,e.reason,e.created_at AS at,finish.reason AS outcome
          FROM access_referral r JOIN data_case c ON c.source_id=r.id
          JOIN data_case_event e ON e.case_id=c.id AND e.revision=1 AND e.actor=:actor
          LEFT JOIN data_case_event finish ON finish.case_id=c.id
            AND finish.kind='resolved'
          WHERE r.parent_id=:case AND r.parent_revision=:revision
            AND c.source_state='access_review' AND r.version_id=:version
        """),
                    dict(
                        actor=a.operator.actor_id,
                        case=case,
                        revision=revision,
                        version=link.version_id,
                    ),
                )
            )
            .mappings()
            .one_or_none()
        )
        if saved:
            receipt = model.Referral.model_validate(saved)
            if request and (
                request.operation != receipt.operation
                or request.reason != receipt.reason
            ):
                raise AppException("case_changed", 409)
            if operation and receipt.operation != operation:
                raise NotFoundError()
            return receipt
        if not request:
            if operation:
                raise NotFoundError()
            return None
        if prior:
            raise AppException("operation_conflict", 409)
        new = uuid4()
        at = await a.db.scalar(
            text("""
            WITH opened AS (
              INSERT INTO access_referral(id,parent_id,parent_revision,version_id)
              VALUES(:id,:case,:revision,:version) RETURNING id
            ), created AS (
              INSERT INTO data_case(id,source_id,source_state,duty)
              SELECT :new,id,'access_review','knowbase.audit' FROM opened
              RETURNING id
            )
            INSERT INTO data_case_event
              (case_id,revision,operation,kind,duty,actor,reason)
              SELECT id,1,:operation,'received','knowbase.intake',:actor,:reason
              FROM created
              RETURNING created_at
        """),
            dict(
                new=new,
                id=uuid4(),
                case=case,
                revision=revision,
                version=link.version_id,
                operation=request.operation,
                actor=a.operator.actor_id,
                reason=request.reason,
            ),
        )
        return model.Referral(
            case=new, origin=case, **request.model_dump(), at=at, outcome=None
        )


# Never project the owner's name, raw subject, provider payload or file key.
_SCOPES = """
    WITH eligible AS (
      SELECT c.id AS "case",c.revision,c.received_at AS received,r.parent_id AS origin,
             e.reason,v.item_id AS material,v.version_no AS version,
             i.owner_subject AS subject,
             CASE WHEN i.owner_subject=:public THEN 'public' ELSE 'personal' END
               AS beneficiary,
             CASE WHEN i.owner_subject<>:public AND i.purged_at IS NULL
               AND (i.deleted_at IS NULL OR EXISTS (
                   SELECT FROM user_data_holding h WHERE h.item_id=i.id
                     AND h.subject<>i.owner_subject AND h.ended_at IS NULL
                     AND (h.version_no IS NULL OR h.version_no=v.version_no)))
               THEN v.size_bytes END AS bytes_used,
             CASE WHEN i.owner_subject<>:public THEN CAST(:quota AS bigint) END
               AS quota_bytes
      FROM data_case c JOIN access_referral r ON r.id=c.source_id
      JOIN user_data_version v ON v.id=r.version_id
      JOIN user_data_item i ON i.id=v.item_id
      JOIN data_case_event e ON e.case_id=c.id AND e.revision=1
      JOIN auth_user u ON u.id=c.assignee
      WHERE c.source_state='access_review' AND c.duty=:duty AND c.closed_at IS NULL
        AND c.assignee=:actor AND c.assigned_epoch=:epoch AND u.session_epoch=:epoch
        AND u.active AND u.organization='sunmoon-staff' AND u.surface='admin'
        AND u.issuer=:issuer AND u.subject=:subject
        AND NOT EXISTS(SELECT FROM data_case_exclusion x
                       WHERE x.case_id=c.id AND x.actor=:actor)
    )
    SELECT * FROM eligible WHERE (CAST(:case AS uuid) IS NULL OR "case"=:case)
    AND (CAST(:after AS uuid) IS NULL OR (received,"case") <
      (SELECT received,"case" FROM eligible WHERE "case"=:after))
    ORDER BY received DESC,"case" DESC LIMIT :size
"""


async def scopes(
    a: Assigned, case: UUID | None, position: model.Position
) -> list[tuple[model.Scope, str]]:
    rows = await a.db.execute(
        text(_SCOPES),
        dict(
            **a.actor_scope(),
            case=case,
            public=PUBLIC_OWNER,
            quota=QUOTA_BYTES,
            after=position.after,
            size=position.limit + 1,
        ),
    )
    items = []
    for row in rows.mappings():
        safe = dict(row)
        owner = safe.pop("subject")
        items.append((model.Scope.model_validate(safe), owner))
    if not items and (case or position.after):
        raise NotFoundError()
    return items


async def reviews(a: Assigned, page: model.Position) -> model.Work:
    rows = await scopes(a, None, page)
    items = [row for row, _ in rows[: page.limit]]
    return model.Work(
        checked_at=datetime.now(UTC),
        items=items,
        after=items[-1].case if len(rows) > page.limit else None,
    )


async def resolution(
    a: Assigned, operation: UUID, submission: tuple[UUID, model.Report] | None = None
) -> model.Resolution:
    async with a.db.begin():
        if await a.recorded(operation):
            await a.require_receipt(operation)
            row = (
                (
                    await a.db.execute(
                        text("""
              SELECT e.case_id AS "case",e.created_at AS at,
                     e.reason AS outcome,e.operation,
                     e.revision-1 AS revision
              FROM data_case_event e JOIN data_case c ON c.id=e.case_id
               WHERE c.source_state='access_review' AND e.kind='resolved'
                 AND e.operation=:operation AND e.duty=:duty
            """),
                        dict(operation=operation, duty=AUDIT),
                    )
                )
                .mappings()
                .one_or_none()
            )
            if not row:
                raise NotFoundError()
            saved = model.Resolution.model_validate(row)
            if submission and (
                submission[0] != saved.case
                or submission[1]
                != model.Report(
                    operation=operation, revision=saved.revision, outcome=saved.outcome
                )
            ):
                raise AppException("operation_conflict", 409)
            return saved
        if not submission:
            raise NotFoundError()
        case, request = submission
        await a.source(case, request.revision, "access_review")
        at = await a.finish(case, request.revision, operation, request.outcome)
        return model.Resolution(case=case, at=at, **request.model_dump())
