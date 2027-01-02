"""Revision-bound governance of what constitutes verified knowledge for one use."""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.standard_check import Separation, StandardCheck
from app.application.errors.exceptions import ForbiddenError, NotFoundError
from app.domain.fact_needs import FACTS_KIND
from app.domain.original_evidence import Purpose
from app.domain.security import Principal
from app.domain.user_data import conflict
from app.domain.user_runs import DISPLAY_APP_OF
from app.domain.verification import Assignment, Command, Decision, Impact, Key, Preview
from app.domain.vocabulary import DOC_TYPES, class_of, is_periodic
from app.infrastructure.external.standard_staff import check_staff, require_separation


async def assignments(db: AsyncSession, actor: Principal) -> list[Assignment]:
    if actor.roles != ("knowbase.knowledge",):
        raise ForbiddenError()
    rows = await db.execute(
        text("""
            SELECT doc_type,purpose,can_edit,can_publish
              FROM verification_scope WHERE subject=:actor
              ORDER BY doc_type,purpose FOR SHARE
        """),
        dict(actor=actor.subject),
    )
    return [
        Assignment(**row, label=DOC_TYPES[row["doc_type"]][0])
        for row in rows.mappings()
        if row["doc_type"] in DOC_TYPES
    ]


async def _assigned(db: AsyncSession, actor: Principal, key: Key) -> Assignment:
    for row in await assignments(db, actor):
        if row.doc_type == key.doc_type and row.purpose == key.purpose:
            return row
    raise ForbiddenError()


# No private titles, customer identifiers or method definitions leave the database.
async def _impact(db: AsyncSession, key: Key) -> Impact:
    row = (
        (
            await db.execute(
                text("""
        WITH materials AS (
            SELECT id,current_version,disabled_at,
                   description_status,description_revision
            FROM user_data_item
            WHERE doc_type=:doc_type AND deleted_at IS NULL AND purged_at IS NULL
        ), methods AS (
            SELECT DISTINCT node->>'method_id' AS id,node->>'definition_digest' AS rev
            FROM user_data_method_read r
            JOIN user_data_run_grant g ON r.grant_id=g.id
            JOIN user_data_run_grant_item i ON i.grant_id=g.id
            JOIN materials m ON i.item_id=m.id
            CROSS JOIN LATERAL jsonb_array_elements(r.binding->'path') node
            WHERE g.executor_app=:app AND g.process=:purpose AND g.revoked_at IS NULL
                AND i.revoked_at IS NULL AND i.item_id::text=r.binding->>'material_id'
                AND i.version_no::text=r.binding->>'version_no'
                AND g.expires_at>statement_timestamp()
                AND r.revoked_at IS NULL AND r.expires_at>statement_timestamp()
        ), requests AS (
            SELECT DISTINCT ON (id) id,revision,items FROM user_data_resolution
            WHERE app=:app ORDER BY id,revision DESC
        ), pending AS (
            SELECT id,revision FROM requests WHERE EXISTS (
                SELECT FROM jsonb_array_elements(items) item
                WHERE item->>'status'<>'resolved' AND (
                    item->'key'->>'doc_type' IN (:doc_type,:family) OR
                    (:periodic AND item->'key'->>'kind'=:facts)
                )
            )
        ), scope AS (
            SELECT 'material' AS k,m::text AS v FROM materials m
            UNION ALL SELECT 'method',t::text FROM methods t
            UNION ALL SELECT 'request',p::text FROM pending p
        )
        SELECT count(*) FILTER(WHERE k='material') AS materials,
               count(*) FILTER(WHERE k='method') AS methods,
               count(*) FILTER(WHERE k='request') AS pending,
               encode(sha256(convert_to(concat(:doc_type, '/', :purpose, '/',
                   string_agg(k||v,',' ORDER BY k,v)), 'UTF8')), 'hex') AS digest
        FROM scope
        """),
                dict(
                    **key.model_dump(),
                    app=DISPLAY_APP_OF[key.purpose],
                    family=class_of(key.doc_type),
                    periodic=is_periodic(key.doc_type),
                    facts=FACTS_KIND,
                ),
            )
        )
        .mappings()
        .one()
    )
    return Impact.model_validate(row)


_FIELDS = """
    SELECT e.doc_type,e.purpose,e.operation,e.revision,e.action,e.reason,e.impact,
           e.proposal,d.requirements,e.decided_at
    FROM verification_event e JOIN verification_event d ON d.operation=e.proposal
"""


async def effective_rules(
    db: AsyncSession, purpose: Purpose, kinds: set[str]
) -> dict[str, Decision]:
    if not kinds:
        return {}
    await db.execute(text("SELECT pg_advisory_xact_lock_shared(4913,1)"))
    records = await db.execute(
        text(
            _FIELDS
            + """
       JOIN (SELECT doc_type, max(revision) AS revision FROM verification_event
              WHERE purpose=:purpose AND action<>'save' AND doc_type=ANY(:kinds)
              GROUP BY doc_type) last
          ON last.doc_type=e.doc_type AND e.revision=last.revision
       WHERE e.purpose=:purpose AND e.action='publish'
    """
        ),
        dict(kinds=sorted(kinds), purpose=purpose),
    )
    return {row["doc_type"]: Decision.model_validate(row) for row in records.mappings()}


async def receipt(
    db: AsyncSession, actor: Principal, operation: UUID, expected: int
) -> Decision:
    row = (
        (
            await db.execute(
                text(
                    _FIELDS
                    + " WHERE e.operation=:op AND e.revision=:rev AND e.actor=:actor"
                ),
                dict(op=operation, rev=expected + 1, actor=actor.subject),
            )
        )
        .mappings()
        .one_or_none()
    )
    if not row:
        raise NotFoundError()
    decision = Decision.model_validate(row)
    await _assigned(db, actor, decision)
    return decision


async def _state(
    db: AsyncSession, actor: Principal, key: Key
) -> tuple[Preview, tuple[str, ...]]:
    assignment = await _assigned(db, actor, key)
    events = (
        (
            await db.execute(
                text(
                    _FIELDS
                    + """
        WHERE e.doc_type=:doc_type AND e.purpose=:purpose AND
            (e.revision=(SELECT max(revision) FROM verification_event
                WHERE doc_type=:doc_type AND purpose=:purpose)
             OR e.revision=(SELECT max(revision) FROM verification_event
                WHERE doc_type=:doc_type AND purpose=:purpose AND action<>'save'))
        ORDER BY e.revision DESC
        """
                ),
                key.model_dump(),
            )
        )
        .mappings()
        .all()
    )
    history = [Decision.model_validate(row) for row in events]
    current = history[0] if history else None
    active = next((row for row in history if row.action == "publish"), None)
    people: tuple[str, ...] = ()
    if current and current.action == "save":
        people = tuple(
            await db.scalars(
                text("""
                SELECT DISTINCT actor FROM verification_event
                WHERE doc_type=:doc_type AND purpose=:purpose AND action='save'
                  AND revision>coalesce((SELECT max(revision) FROM verification_event
                      WHERE doc_type=:doc_type AND purpose=:purpose
                         AND action<>'save'),0)
                ORDER BY actor
            """),
                key.model_dump(),
            )
        )
    return Preview(
        **assignment.model_dump(),
        revision=current.revision if current else 0,
        active=active,
        last=current,
        impact=await _impact(db, key),
        contributed=actor.subject in people,
    ), people


async def preview(db: AsyncSession, actor: Principal, key: Key) -> Preview:
    await db.execute(text("SELECT pg_advisory_xact_lock_shared(4913,1)"))
    view, _ = await _state(db, actor, key)
    return view


async def _check(
    db: AsyncSession, actor: Principal, request: Command, key: Key
) -> tuple[Preview, StandardCheck | None]:
    view, people = await _state(db, actor, key)
    if not (view.can_edit if request.action == "save" else view.can_publish):
        raise ForbiddenError()
    if view.revision != request.expected or request.impact != view.impact.digest:
        raise conflict(
            "verification_changed", "Refresh the affected scope and revision"
        )
    if request.action == "publish":
        if not view.last or view.last.action != "save":
            raise conflict("verification_draft", "There is no current draft")
        if not people or len(people) > 128 or view.contributed:
            raise ForbiddenError()
        return view, StandardCheck(
            issuer=actor.issuer,
            candidate=actor.subject,
            participants=people,
            draft=view.last.operation,
            version=view.revision,
            kind="freshness",
            reference=request.operation,
            scope=request.impact,
            action="publish",
        )
    if request.action == "retire" and not view.active:
        raise conflict("verification_inactive", "There is no active rule")
    return view, None


async def _prior(
    db: AsyncSession, actor: Principal, request: Command
) -> Decision | None:
    exists = await db.scalar(
        text("SELECT 1 FROM verification_event WHERE operation=:op"),
        dict(op=request.operation),
    )
    if not exists:
        return None
    try:
        result = await receipt(db, actor, request.operation, request.expected)
    except NotFoundError:
        result = None
    if (
        not result
        or result.action != request.action
        or result.doc_type != request.doc_type
        or result.purpose != request.purpose
        or result.impact.digest != request.impact
        or result.reason != request.reason
        or request.action == "save"
        and result.requirements != request.requirements
    ):
        raise conflict("verification_operation", "This operation is already bound")
    return result


async def change(db: AsyncSession, actor: Principal, request: Command) -> Decision:
    key = Key(doc_type=request.doc_type, purpose=request.purpose)
    verified: Separation | None = None
    if request.action == "publish":
        # The identity check is read-only. Do not hold a transaction across it.
        await _assigned(db, actor, key)
        if previous := await _prior(db, actor, request):
            return previous
        _, check = await _check(db, actor, request, key)
        assert check
        await db.rollback()
        verified = await check_staff(check)
    await db.execute(text("SELECT pg_advisory_xact_lock(4913,1)"))
    await _assigned(db, actor, key)
    if previous := await _prior(db, actor, request):
        return previous
    view, check = await _check(db, actor, request, key)
    if check:
        if verified is None:
            raise ForbiddenError()
        require_separation(check, verified)
    proposal = request.operation
    if request.action == "publish" and view.last:
        proposal = view.last.operation
    elif request.action == "retire" and view.active:
        proposal = view.active.proposal
    await db.execute(
        text("""
        INSERT INTO verification_event
            (operation,doc_type,purpose,revision,action,actor,reason,proposal,
             requirements,impact,separation)
        VALUES (:operation,:doc_type,:purpose,:revision,:action,:actor,:reason,
                :proposal,:requirements,:impact,:separation)
        """),
        dict(
            **key.model_dump(),
            operation=request.operation,
            revision=view.revision + 1,
            action=request.action,
            actor=actor.subject,
            reason=request.reason,
            proposal=proposal,
            requirements=request.requirements.model_dump_json()
            if request.requirements
            else None,
            impact=view.impact.model_dump_json(),
            separation=verified.model_dump_json() if verified else None,
        ),
    )
    result = await receipt(db, actor, request.operation, request.expected)
    await db.commit()
    return result
