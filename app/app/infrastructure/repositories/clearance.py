"""Owner confirmation, expiry and approved erasure share the same edition plan."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto import disposal as m
from app.application.errors.exceptions import AppException, NotFoundError
from app.domain.semantic_catalog import fingerprint
from app.infrastructure.repositories import clearance_index
from app.infrastructure.repositories.disposal_actions import Actions, enqueue
from app.infrastructure.repositories.disposal_inventory import Inventory, inventory

# These references outlive the owner's relation. Their identities never cross the UI.
_INDEPENDENT = {
    "purchase",
    "holding",
    "reference",
    "grant",
    "frozen",
    "sharing",
    "contribution",
    "expert",
    "market",
    "subscription",
    "use",
    "method",
    "trial",
}
_UNCERTAIN = {
    "evidence",
    "contribution_review",
    "knowledge",
    "processing",
    "restriction",
    "organization",
    "unconfirmed",
}


def plan(
    scope: Inventory, record: UUID, revision: int, *, expiry: bool = False
) -> m.Clearance:
    versions = []
    for entry in scope.view.versions:
        effects = set(entry.effects)
        reasons: list[m.Effect] = [
            v for v in entry.effects if v in _INDEPENDENT | _UNCERTAIN
        ]
        review = bool(_UNCERTAIN & effects) or (expiry and bool(reasons))
        versions.append(
            m.Plan(
                version=entry.version,
                effect="review" if review else "release" if reasons else "erase",
                reasons=reasons,
            )
        )
    signature = fingerprint(
        [str(record), revision, scope.view.preview, [v.model_dump() for v in versions]]
    )
    return m.Clearance(preview=signature, versions=versions)


async def steps(db: AsyncSession, record: UUID) -> list[m.Step]:
    rows = await db.execute(
        text("""
       SELECT s.operation,t.version_no AS version,s.state,
              CASE WHEN s.part='index' THEN j.profile_key || '_index'
                   ELSE s.part END AS part,
              s.basis AS reasons,s.updated,
              CASE WHEN s.part='supply' AND s.state='retained'
                THEN CAST(CAST(s.tag AS jsonb)->>'keep_until' AS timestamptz)
              END AS keep_until
         FROM disposal_step s JOIN disposal_target t USING(record,edition)
         LEFT JOIN knowledge_ingestion_job j ON j.id=s.source AND s.part='index'
        WHERE s.record=:key ORDER BY t.version_no,s.part,j.profile_key,s.operation
    """),
        dict(key=record),
    )
    return [m.Step.model_validate(r) for r in rows.mappings()]


async def targets_match(db: AsyncSession, key: UUID, scope: Inventory) -> bool:
    saved = await db.execute(
        text("""
          SELECT t.edition,t.object_key,t.digest FROM disposal_target t
           WHERE t.record=:record AND NOT EXISTS(
            SELECT FROM retiring_edition e WHERE e.edition=t.edition)
          ORDER BY version_no
    """),
        dict(record=key),
    )
    return saved.tuples().all() == [
        (v.id, v.object_key, v.sha256) for v in scope.versions
    ]


async def require_targets(db: AsyncSession, key: UUID, scope: Inventory) -> None:
    if not await targets_match(db, key, scope):
        raise AppException("edition_changed", 409)


async def stage(
    db: AsyncSession,
    record: UUID,
    scope: Inventory,
    selection: list[m.Plan],
    at: datetime,
) -> None:
    by_number = {v.version_no: v.id for v in scope.versions}
    rows = []
    for decision in selection:
        edition = by_number[decision.version]
        if decision.effect == "review":
            raise AppException("needs_review", 409)
        keep = decision.effect == "release"

        parts = [("relations", edition), ("original", edition)]
        if not keep:
            parts.extend(
                (part, edition)
                for part in ("text", "pages", "facts", "derivatives", "cache")
            )
            external = await db.execute(
                text("""
                SELECT 'index',j.id FROM knowledge_ingestion_job j
                 JOIN user_data_rendition r ON r.id=j.source_document_version_id
                 WHERE r.version_id=:v AND j.source_app='knowbase'
                UNION ALL
                SELECT 'supply',id FROM knowledge_arrival WHERE version_id=:v
            """),
                dict(v=edition),
            )
            parts.extend(external.tuples())
        for part, source in parts:
            retained = keep and part == "original"
            tag = (
                await clearance_index.pin(db, source, edition)
                if part == "index"
                else None
            )
            released = part == "index" and tag is None
            rows.append(
                dict(
                    key=record,
                    v=edition,
                    part=part,
                    source=source,
                    at=at,
                    state="retained"
                    if retained
                    else "released"
                    if released
                    else "waiting",
                    tag=tag,
                    basis=decision.reasons,
                    due=None if retained or released else at,
                )
            )
    if not rows:
        raise AppException("edition_changed", 409)
    await db.execute(
        text("""
       INSERT INTO disposal_step(record,edition,part,source,updated,state,basis,due,tag)
       VALUES(:key,:v,:part,:source,:at,:state,:basis,:due,:tag)
    """),
        rows,
    )


async def confirm(a: Actions, key: UUID, cmd: m.Clear, now: datetime) -> m.Receipt:
    async with a.db.begin():
        signature, prior = await a.previous(key, cmd.operation, cmd.action, cmd)
        if prior:
            return prior
        row = (
            await a.db.execute(
                text("""
           SELECT * FROM disposal_case WHERE id=:key AND subject=:actor
            AND kind='recycle' FOR UPDATE
        """),
                dict(key=key, actor=a.actor),
            )
        ).one_or_none()
        if not row:
            raise NotFoundError()
        if row.revision != cmd.revision or row.state != "recycled":
            raise AppException("disposal_changed", 409)
        scope = await inventory(a.db, row.item_id, now, subject=a.actor, lock=True)
        if (
            scope.item.deleted_at != row.started
            or scope.item.content_origin == "disclosure"
            or scope.holding_ids
        ):
            raise AppException("disposal_changed", 409)
        await require_targets(a.db, key, scope)
        decision = plan(scope, key, row.revision)
        if decision.preview != cmd.preview:
            raise AppException("dependency_changed", 409)
        return await start(
            a,
            key,
            cmd.operation,
            cmd.revision,
            cmd.action,
            signature,
            scope,
            decision,
            now,
        )


async def start(
    a: Actions,
    key: UUID,
    operation: UUID,
    revision: int,
    action: str,
    signature: str,
    scope: Inventory,
    decision: m.Clearance,
    now: datetime,
) -> m.Receipt:
    evidence = decision.model_dump(mode="json")
    if any(v.effect == "review" for v in decision.versions):
        return await hold(
            a,
            key,
            operation,
            revision,
            action,
            signature,
            scope.versions[0].id,
            evidence,
            now,
        )
    await stage(a.db, key, scope, decision.versions, now)
    return await a.record(
        key, operation, revision, action, "clearing", now, signature, evidence
    )


async def expire(db: AsyncSession, now: datetime) -> m.Receipt | None:
    """Due time selects a candidate. It does not authorize a delete."""
    row = (
        await db.execute(
            text("""
       SELECT * FROM disposal_case WHERE kind='recycle' AND state='recycled'
        AND due<=:now ORDER BY due,id LIMIT 1 FOR UPDATE SKIP LOCKED
    """),
            dict(now=now),
        )
    ).one_or_none()
    if not row:
        return None
    actor = Actions(db, "knowbase", "expiry")
    operation = uuid4()
    signature = fingerprint([str(row.id), str(row.due), row.revision])
    try:
        scope = await inventory(db, row.item_id, now, lock=True)
        await require_targets(db, row.id, scope)
        if (
            scope.item.deleted_at != row.started
            or scope.item.disabled_at
            or scope.item.content_origin == "disclosure"
            or scope.holding_ids
        ):
            raise AppException("disposal_changed", 409)
    except AppException:
        first = await db.scalar(
            text("""
            SELECT edition FROM disposal_target WHERE record=:key
             ORDER BY version_no LIMIT 1
        """),
            dict(key=row.id),
        )
        return await hold(
            actor,
            row.id,
            operation,
            row.revision,
            "expire",
            signature,
            first,
            {"reason": "dependency_changed"},
            now,
        )
    return await start(
        actor,
        row.id,
        operation,
        row.revision,
        "expire",
        signature,
        scope,
        plan(scope, row.id, row.revision, expiry=True),
        now,
    )


async def hold(
    a: Actions,
    key: UUID,
    operation: UUID,
    revision: int,
    action: str,
    signature: str,
    edition: UUID,
    evidence: dict[str, object],
    now: datetime,
) -> m.Receipt:
    source, reason = (
        ("restriction_review", "privacy")
        if action == "expired"
        else ("retention_review", "retention")
    )
    case = await enqueue(a.db, source, edition, reason, record=key, due_at=now)
    await a.db.execute(
        text("UPDATE disposal_case SET review_at=:now WHERE id=:id"),
        dict(id=key, now=now),
    )
    return await a.record(
        key,
        operation,
        revision,
        action,
        "held",
        now,
        signature,
        {**evidence, "next_case": str(case)},
    )


async def stop(a: Actions, key: UUID, cmd: m.Stop, now: datetime) -> m.Receipt:
    async with a.db.begin():
        signature, prior = await a.previous(key, cmd.operation, cmd.action, cmd)
        if prior:
            return prior
        state = await a.db.scalar(
            text("""
          SELECT state FROM disposal_case WHERE id=:id AND subject=:owner
             AND kind='recycle' AND revision=:rev FOR UPDATE
        """),
            dict(id=key, owner=a.actor, rev=cmd.revision),
        )
        if state != "clearing":
            raise AppException("disposal_changed", 409)
        cancelled = await a.db.scalar(
            text("""
           WITH changes AS (
              UPDATE disposal_step s SET state='stopped',updated=:now,due=NULL
              WHERE record=:id AND state IN ('waiting','failed') AND EXISTS(
                SELECT FROM disposal_step e WHERE e.record=s.record
                 AND e.edition=s.edition AND e.part='original' AND e.attempt IS NULL
                 AND e.state IN ('waiting','failed'))
              RETURNING operation
           ), events AS (
             INSERT INTO disposal_step_event(operation,state,finding,at)
               SELECT operation,'stopped','withdrawn',:now FROM changes
           )
           SELECT count(*) FROM changes
        """),
            dict(id=key, now=now),
        )
        if not cancelled:
            raise AppException("disposal_changed", 409)
        return await a.record(
            key,
            cmd.operation,
            cmd.revision,
            cmd.action,
            "stopped",
            now,
            signature,
            {"stopped": cancelled},
        )
