"""Pin a private inspection to an assigned case. Never delegate an owner's grant."""

from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID, uuid4

from sqlalchemy import text

from app.application.dto import private_evidence as m
from app.application.errors.exceptions import (
    AppException,
    ForbiddenError,
    NotFoundError,
)
from app.domain.user_library import PUBLIC_OWNER
from app.infrastructure.repositories.intake_case import Assigned

REVIEW = "knowbase.evidence_review"
INTAKE = "knowbase.intake"
QUALIFIED = "knowbase.evidence"
EXPORT = "knowbase.evidence_export"


@dataclass(frozen=True)
class Staff(Assigned):
    qualifications: frozenset[str]

    def verify(self, *, export: bool = False) -> None:
        self.actor_scope()
        if (
            self.duty != INTAKE
            or QUALIFIED not in self.qualifications
            or (export and EXPORT not in self.qualifications)
        ):
            raise ForbiddenError()


_EDITION = text("""
 SELECT i.id,v.version_no,
   jsonb_build_object('source',v.id,'original',v.id) ||
   coalesce((SELECT jsonb_object_agg(kind,id) FROM (
      SELECT DISTINCT ON (kind) kind,id FROM user_data_rendition r
       WHERE r.version_id=v.id AND r.status='ready' AND NOT EXISTS(
         SELECT FROM edition_limit l WHERE l.edition=v.id
           AND l.facet='reading' AND l.value=r.kind) AND (
         (r.kind='text' AND EXISTS (SELECT FROM user_data_text WHERE rendition_id=r.id))
         OR (r.kind='pages' AND EXISTS
             (SELECT FROM user_data_page WHERE rendition_id=r.id))
         OR (r.kind='table' AND EXISTS (
             SELECT FROM user_data_fact_raw f WHERE f.rendition_id=r.id
               AND f.item_id=i.id AND f.version_no=v.version_no)))
       ORDER BY kind,(id=c.source_id) DESC,rendition_no DESC,id
   ) parts),'{}'::jsonb) AS fields
 FROM user_data_item i JOIN user_data_version v ON v.item_id=i.id
 JOIN data_case c ON c.id=:parent
 WHERE v.id=:version AND i.owner_subject<>:public AND i.purged_at IS NULL
  AND i.disabled_at IS NULL AND i.deleted_at IS NULL
 FOR SHARE OF i,v
""")


async def _scope(a: Staff, case: UUID, version: UUID) -> m.Workspace | None:
    row = (
        await a.db.execute(
            _EDITION, dict(version=version, public=PUBLIC_OWNER, parent=case)
        )
    ).one_or_none()
    if not row:
        return None
    return m.Workspace(
        material=row.id,
        version=row.version_no,
        fields=row.fields,
        export=EXPORT in a.qualifications,
        request=None,
    )


_RECORD = text("""
 SELECT b.id AS "case",b.parent_id AS origin,v.item_id AS material,
    b.application,b.submitted,
    CASE WHEN b.decision IS NOT NULL THEN b.decision||
        jsonb_build_object('at',b.decided_at,'expires',b.expires_at) END AS decision,
    CASE WHEN b.ended_at IS NOT NULL THEN jsonb_build_object(
        'at',b.ended_at,'operation',b.end_operation,'reason',b.end_reason) END AS ended,
    CASE WHEN b.ended_at IS NOT NULL THEN 'ended'
         WHEN b.decision->>'outcome'='return' THEN 'returned'
         WHEN b.expires_at <= clock_timestamp() THEN 'expired'
         WHEN p.closed_at IS NOT NULL OR p.revision<>b.parent_revision
            OR p.assignee IS DISTINCT FROM b.applicant
            OR p.assigned_epoch IS DISTINCT FROM b.applicant_epoch
            OR NOT u.active OR u.session_epoch<>b.applicant_epoch
            OR i.disabled_at IS NOT NULL OR i.deleted_at IS NOT NULL
            OR i.purged_at IS NOT NULL THEN 'invalid'
         WHEN b.decision IS NULL THEN 'pending' ELSE 'approved' END AS state,
    clock_timestamp() AS checked,
    (SELECT to_jsonb(h) FROM (
       SELECT operation,action,field,part,size,more,at FROM evidence_access
        WHERE request_id=b.id ORDER BY at DESC,operation DESC LIMIT 1) h) AS latest,
    (SELECT count(*) FROM evidence_access WHERE request_id=b.id) AS count
 FROM private_evidence b JOIN user_data_version v ON v.id=b.version_id
 JOIN user_data_item i ON i.id=v.item_id
 JOIN data_case p ON p.id=b.parent_id JOIN auth_user u ON u.id=b.applicant
 WHERE b.id=:id
""")


async def _record(a: Staff, key: UUID) -> m.Record:
    result = (await a.db.execute(_RECORD, dict(id=key))).mappings().one()
    return m.Record.model_validate(result)


async def _latest(a: Staff, case: UUID, revision: int) -> m.Record | None:
    key = await a.db.scalar(
        text("""
      SELECT id FROM private_evidence
       WHERE parent_id=:parent AND parent_revision=:revision AND applicant=:actor
        AND applicant_epoch=:epoch ORDER BY submitted DESC,id DESC LIMIT 1
    """),
        dict(
            parent=case,
            revision=revision,
            actor=a.operator.actor_id,
            epoch=a.operator.session_epoch,
        ),
    )
    return await _record(a, key) if key else None


async def workspace(a: Staff, case: UUID, revision: int) -> m.Workspace | m.Ineligible:
    async with a.db.begin():
        version = await a.edition(case, revision)
        if QUALIFIED not in a.qualifications:
            return m.Ineligible()
        scope = await _scope(a, case, version)
        if not scope:
            return m.Ineligible()
        return scope.model_copy(update={"request": await _latest(a, case, revision)})


async def _by_operation(a: Staff, op: UUID) -> UUID | None:
    recorded = await a.recorded(op)
    if recorded:
        return await a.db.scalar(
            text("""
          SELECT c.id FROM data_case_event e JOIN data_case c ON e.case_id=c.id
          WHERE e.operation=:op AND c.source_state='evidence_review'
            AND e.kind IN ('received','resolved') AND e.actor=:actor AND e.duty=:duty
        """),
            dict(op=op, actor=a.operator.actor_id, duty=a.duty),
        )
    return await a.db.scalar(
        text("""
       SELECT request_id FROM evidence_access WHERE operation=:op AND actor=:actor
       UNION ALL SELECT id FROM private_evidence
         WHERE end_operation=:op AND end_actor=:actor
    """),
        dict(op=op, actor=a.operator.actor_id),
    )


async def _authorize(a: Staff, key: UUID, *, lock: bool = False) -> m.Record:
    if a.duty == REVIEW:
        a.actor_scope()
        if not await a.db.scalar(
            text("""
          SELECT 1 FROM data_case c JOIN auth_user u ON u.id=c.assignee
           WHERE c.id=:key AND c.duty=:duty AND c.assignee=:actor
             AND c.source_state='evidence_review' AND c.assigned_epoch=:epoch
             AND u.active AND u.session_epoch=:epoch AND u.surface='admin'
             AND u.organization='sunmoon-staff'
             AND u.issuer=:issuer AND u.subject=:subject
             AND NOT EXISTS (SELECT FROM data_case_exclusion x
                              WHERE x.case_id=c.id AND x.actor=:actor)
           FOR SHARE OF c,u
        """),
            dict(**a.actor_scope(), key=key),
        ):
            raise NotFoundError()
    else:
        a.verify()
        origin = (
            await a.db.execute(
                text("""
           SELECT parent_id,parent_revision,version_id FROM private_evidence
            WHERE id=:key AND applicant=:actor AND applicant_epoch=:epoch
        """),
                dict(
                    key=key, actor=a.operator.actor_id, epoch=a.operator.session_epoch
                ),
            )
        ).one_or_none()
        if (
            not origin
            or await a.edition(origin.parent_id, origin.parent_revision)
            != origin.version_id
        ):
            raise NotFoundError()
    if lock:
        await a.db.scalar(
            text("SELECT id FROM private_evidence WHERE id=:id FOR UPDATE"),
            dict(id=key),
        )
    return await _record(a, key)


async def _unique(a: Staff, op: UUID) -> m.Record | None:
    key = await _by_operation(a, op)
    if key:
        return await _authorize(a, key)
    if await a.db.scalar(
        text("""
       SELECT 1 FROM data_case_event WHERE operation=:op
       UNION ALL SELECT 1 FROM evidence_access WHERE operation=:op
       UNION ALL SELECT 1 FROM private_evidence WHERE end_operation=:op
    """),
        dict(op=op),
    ):
        raise AppException("operation_conflict", 409)
    return None


async def receipt(a: Staff, op: UUID) -> m.Receipt:
    async with a.db.begin():
        key = await _by_operation(a, op)
        if not key:
            raise NotFoundError()
        record = await _authorize(a, key)
        row = (
            (
                await a.db.execute(
                    text("""
            SELECT operation,at,action,field,part,size,more FROM evidence_access
             WHERE operation=:op AND request_id=:id AND actor=:actor
        """),
                    dict(op=op, id=key, actor=a.operator.actor_id),
                )
            )
            .mappings()
            .one_or_none()
        )
        return m.Receipt(
            request=record, access=m.Access.model_validate(row) if row else None
        )


async def apply(a: Staff, case: UUID, cmd: m.Apply) -> m.Record:
    a.verify(export=cmd.export)
    async with a.db.begin():
        saved = await _unique(a, cmd.operation)
        if saved:
            if saved.origin != case or saved.application != cmd:
                raise AppException("operation_conflict", 409)
            return saved
        version = await a.edition(case, cmd.revision)
        scope = await _scope(a, case, version)
        if not scope:
            raise NotFoundError()
        if (
            scope.version != cmd.version
            or not cmd.fields.items() <= scope.fields.items()
        ):
            raise AppException("scope_changed", 409)
        latest = await _latest(a, case, cmd.revision)
        if latest and latest.state in ("pending", "approved"):
            raise AppException("already_open", 409)
        key = uuid4()
        await a.db.execute(
            text("""
          WITH c AS (
            INSERT INTO data_case(id,source_id,source_state,duty)
            VALUES(:key,:key,'evidence_review','knowbase.evidence_review') RETURNING id
          ), opened AS (
            INSERT INTO private_evidence(id,parent_id,parent_revision,applicant,
              applicant_epoch,version_id,application)
            SELECT id,:parent,:rev,:actor,:epoch,:version,CAST(:request AS jsonb) FROM c
            RETURNING id,submitted
          )
          INSERT INTO data_case_event(case_id,revision,kind,duty,actor,reason,
            operation,created_at)
          SELECT id,1,'received','knowbase.intake',:actor,:purpose,:op,submitted
          FROM opened
        """),
            dict(
                key=key,
                parent=case,
                rev=cmd.revision,
                actor=a.operator.actor_id,
                epoch=a.operator.session_epoch,
                version=version,
                request=cmd.model_dump_json(),
                purpose=cmd.purpose,
                op=cmd.operation,
            ),
        )
        return await _record(a, key)


async def review(a: Staff, key: UUID, revision: int) -> m.Record:
    async with a.db.begin():
        await a.source(key, revision, "evidence_review")
        return await _record(a, key)


async def decide(a: Staff, key: UUID, cmd: m.Decide) -> m.Record:
    if a.duty != REVIEW:
        raise ForbiddenError()
    async with a.db.begin():
        prior = await _unique(a, cmd.operation)
        if prior:
            if (
                prior.case != key
                or not prior.decision
                or prior.decision.model_dump(exclude={"at", "expires"})
                != cmd.model_dump()
            ):
                raise AppException("operation_conflict", 409)
            return prior
        # Lock parent before its dependent case, as on assignment withdrawal.
        parent = await a.db.scalar(
            text("""
          SELECT c.id FROM private_evidence b JOIN data_case c ON c.id=b.parent_id
          WHERE b.id=:id AND b.applicant<>:actor AND c.revision=b.parent_revision
            AND c.assignee=b.applicant AND c.assigned_epoch=b.applicant_epoch
            AND c.closed_at IS NULL FOR SHARE OF c
        """),
            dict(id=key, actor=a.operator.actor_id),
        )
        if not parent:
            raise NotFoundError()
        pinned = await a.db.scalar(
            text("""
          SELECT version_id FROM private_evidence WHERE id=:id FOR UPDATE
        """),
            dict(id=key),
        )
        await a.source(key, cmd.revision, "evidence_review")
        request = await _record(a, key)
        if request.state != "pending":
            raise AppException("case_changed", 409)
        original = request.application
        if cmd.outcome == "approve":
            if (
                not set(cmd.fields) <= original.fields.keys()
                or cmd.minutes > original.minutes
                or cmd.export
                and not original.export
            ):
                raise ForbiddenError()
            narrow = (
                set(cmd.fields) != original.fields.keys()
                or cmd.minutes < original.minutes
                or cmd.export != original.export
            )
            if narrow != (cmd.reason == "narrowed"):
                raise AppException("check_scope", 409)
            scope = await _scope(a, parent, pinned)
            if not scope or any(
                scope.fields.get(k) != original.fields[k] for k in cmd.fields
            ):
                raise AppException("scope_changed", 409)
        at = await a.finish(key, cmd.revision, cmd.operation, cmd.reason)
        expires = (
            at + timedelta(minutes=cmd.minutes) if cmd.outcome == "approve" else None
        )
        await a.db.execute(
            text("""
          UPDATE private_evidence SET decision=CAST(:decision AS jsonb),
            decided_at=:at,expires_at=:expires WHERE id=:id
        """),
            dict(decision=cmd.model_dump_json(), at=at, expires=expires, id=key),
        )
        return await _record(a, key)


async def end(a: Staff, key: UUID, cmd: m.Stop) -> m.Record:
    async with a.db.begin():
        prior = await _unique(a, cmd.operation)
        if prior:
            if (
                prior.case != key
                or prior.application.revision != cmd.revision
                or not prior.ended
                or prior.ended.operation != cmd.operation
                or prior.ended.reason != cmd.reason
            ):
                raise AppException("operation_conflict", 409)
            return prior
        record = await _authorize(a, key, lock=True)
        if (
            record.state not in ("pending", "approved")
            or record.application.revision != cmd.revision
            or (a.duty == REVIEW and record.state != "approved")
        ):
            raise AppException("case_changed", 409)
        await a.db.execute(
            text("""
          UPDATE private_evidence SET ended_at=clock_timestamp(),end_reason=:reason,
             end_actor=:actor,end_operation=:op WHERE id=:id
        """),
            dict(
                id=key, actor=a.operator.actor_id, reason=cmd.reason, op=cmd.operation
            ),
        )
        return await _record(a, key)


async def access(
    a: Staff, key: UUID, cmd: m.Inspect, *, delivered: tuple[int, bool] | None = None
) -> m.Record | m.Part:
    """Validate before and after I/O. A replay can never return the contents again."""
    a.verify(export=cmd.action == "export")
    async with a.db.begin():
        if await _unique(a, cmd.operation):
            raise AppException("lookup_original", 409)
        r = await _authorize(a, key, lock=True)
        approval = r.decision
        if (
            r.state != "approved"
            or not approval
            or not approval.expires
            or approval.operation != cmd.approval
            or r.application.revision != cmd.revision
            or cmd.field not in approval.fields
            or cmd.action == "export"
            and not approval.export
        ):
            raise ForbiddenError()
        if delivered is None:
            return r
        size, more = delivered
        row = (
            (
                await a.db.execute(
                    text("""
          INSERT INTO evidence_access(operation,request_id,approval,actor,action,
             field,part,size,more,at)
          SELECT :op,:key,:approval,:actor,:action,:field,:part,:size,:more,t.at
          FROM (SELECT clock_timestamp() AS at) t WHERE t.at<:expires
          RETURNING operation,at,action,field,part,size,more
        """),
                    dict(
                        op=cmd.operation,
                        key=key,
                        approval=cmd.approval,
                        actor=a.operator.actor_id,
                        action=cmd.action,
                        field=cmd.field,
                        part=cmd.part,
                        size=size,
                        more=more,
                        expires=approval.expires,
                    ),
                )
            )
            .mappings()
            .one_or_none()
        )
        if not row:
            raise ForbiddenError()
        return m.Part(
            receipt=m.Access.model_validate(row),
            content=None,
            filename=None,
            checked=row["at"],
            expires=approval.expires,
        )
