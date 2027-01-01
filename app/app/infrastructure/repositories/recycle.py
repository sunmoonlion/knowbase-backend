"""One owner decision removes exactly the relations reviewed by that owner."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto import disposal as m
from app.application.errors.exceptions import AppException, NotFoundError
from app.application.services.user_library_service import UserLibraryService
from app.domain.user_library import PUBLIC_OWNER
from app.infrastructure.repositories import clearance
from app.infrastructure.repositories.disposal_actions import Actions
from app.infrastructure.repositories.disposal_inventory import Inventory, inventory
from app.infrastructure.repositories.organization_actions import withdraw_work
from app.infrastructure.repositories.reading_orders import withdraw_attempt
from app.infrastructure.repositories.restrictions import withdraw_branches
from app.infrastructure.repositories.user_library import content_version


async def review(
    db: AsyncSession,
    owner: str,
    key: UUID,
    now: datetime,
    days: int | None,
    *,
    lock: bool = False,
) -> Inventory:
    scope = await inventory(db, key, now, subject=owner, policy_days=days, lock=lock)
    if (
        not scope.holding_ids
        or scope.item.deleted_at
        or owner == PUBLIC_OWNER
        or scope.item.content_origin == "disclosure"
    ):
        raise NotFoundError()
    return scope


async def stop_processing(
    db: AsyncSession,
    key: UUID,
    at: datetime,
    *,
    holdings: list[UUID] | None = None,
    edition: UUID | None = None,
    kind: str | None = None,
) -> None:
    pending = await db.execute(
        text("""
        SELECT a.version_id,a.operation FROM reading_attempt a
         JOIN user_data_version v ON v.id=a.version_id
        WHERE v.item_id=:item AND a.rendition_id IS NULL AND a.withdrawn_at IS NULL
          AND (CAST(:edition AS uuid) IS NULL OR a.version_id=:edition)
          AND (CAST(:kind AS text) IS NULL OR a.kind=:kind)
        ORDER BY a.operation FOR UPDATE OF a
    """),
        dict(item=key, edition=edition, kind=kind),
    )
    for row in pending:
        await withdraw_attempt(db, row.version_id, row.operation, at)
    if kind and kind != "text":
        return
    work = await db.scalars(
        text("""
        SELECT w.id FROM organization_work w
        JOIN user_data_version v ON w.version_id=v.id
        WHERE v.item_id=:item AND w.revoked_at IS NULL
           AND (CAST(:edition AS uuid) IS NULL OR w.version_id=:edition)
           AND (CAST(:holdings AS uuid[]) IS NULL OR w.holding_id=ANY(:holdings))
         ORDER BY w.id FOR UPDATE OF w
    """),
        dict(item=key, holdings=holdings, edition=edition),
    )
    if ids := list(work):
        await withdraw_work(db, ids)


async def retire(db: AsyncSession, scope: Inventory, at: datetime) -> None:
    item = scope.item
    item.deleted_at = at
    values = dict(item=item.id, at=at, owner=item.owner_subject, ids=scope.holding_ids)
    changed = await db.scalars(
        text("""
        UPDATE user_data_holding SET ended_at=:at,end_reason='deleted'
         WHERE item_id=:item AND subject=:owner AND ended_at IS NULL
           AND id=ANY(:ids) RETURNING id
    """),
        values,
    )
    if sorted(changed) != scope.holding_ids:
        raise AppException("dependency_changed", 409)
    await db.execute(
        text("""
       DELETE FROM library_folder_member WHERE subject=:owner AND item_id=:item
    """),
        values,
    )
    # Keep previously frozen deliveries and independent holders intact.
    await db.execute(
        text("""
       UPDATE user_data_use SET withdrawn_at=:at
        WHERE subject=:owner AND item_id=:item AND withdrawn_at IS NULL
         AND use NOT LIKE 'expert:%@%'
    """),
        values,
    )
    await stop_processing(db, item.id, at, holdings=scope.holding_ids)


async def remove(
    a: Actions, key: UUID, cmd: m.Remove, now: datetime, days: int | None
) -> m.Receipt:
    async with a.db.begin():
        signature, prior = await a.previous(key, cmd.operation, "remove", cmd)
        if prior:
            return prior
        scope = await review(a.db, a.actor, key, now, days, lock=True)
        if scope.view.preview != cmd.preview:
            raise AppException("dependency_changed", 409)
        await a.create(cmd.operation, "recycle", "recycled", scope, now)
        await withdraw_branches(a.db, cmd.operation, now, owner=a.actor)
        await retire(a.db, scope, now)
        return await a.record(
            cmd.operation,
            cmd.operation,
            0,
            "remove",
            "recycled",
            now,
            signature,
            {
                "preview": cmd.preview,
                "effects": [v.effects for v in scope.view.versions],
            },
        )


async def restore(
    a: Actions, key: UUID, cmd: m.Restore, now: datetime, lib: UserLibraryService
) -> m.Receipt:
    db = a.db
    async with db.begin():
        signature, prior = await a.previous(key, cmd.operation, cmd.action, cmd)
        if prior:
            return prior
        # The review desk locks its assignment before the disposal.
        await db.execute(
            text("""
           SELECT c.id FROM data_case c JOIN disposal_review r ON r.id=c.id
           JOIN disposal_case d ON d.id=r.record
           WHERE r.record=:key AND c.source_state='retention_review'
             AND c.closed_at IS NULL AND d.subject=:owner FOR UPDATE OF c
        """),
            dict(key=key, owner=a.actor),
        )
        row = (
            await db.execute(
                text("""
           SELECT * FROM disposal_case WHERE id=:id AND subject=:owner
             AND kind='recycle' FOR UPDATE
        """),
                dict(id=key, owner=a.actor),
            )
        ).one_or_none()
        if not row:
            raise NotFoundError()
        if row.revision != cmd.revision or row.state not in (
            "recycled",
            "held",
            "stopped",
        ):
            raise AppException("disposal_changed", 409)
        if row.state == "stopped" and await db.scalar(
            text("""
         SELECT EXISTS(SELECT FROM disposal_step WHERE record=:id AND
            state NOT IN ('stopped','released','cleared','retained'))
        """),
            dict(id=key),
        ):
            raise AppException("awaiting_verification", 409)
        scope = await inventory(db, row.item_id, now, subject=a.actor, lock=True)
        if scope.item.deleted_at != row.started or not row.holdings:
            raise AppException("disposal_changed", 409)
        await clearance.require_targets(db, key, scope)
        for version in scope.versions:
            await lib.verified_blob(content_version(version))
        params = dict(
            item=row.item_id,
            owner=a.actor,
            at=row.started,
            ids=row.holdings,
            folders=row.folders,
        )
        restored = await db.scalars(
            text("""
          UPDATE user_data_holding h SET ended_at=NULL,end_reason=NULL
          WHERE h.item_id=:item AND h.subject=:owner AND h.ended_at=:at
            AND h.end_reason='deleted' AND h.id=ANY(:ids)
            AND NOT EXISTS(SELECT FROM user_data_holding active
               WHERE active.subject=h.subject AND active.item_id=h.item_id
                 AND active.ref=h.ref AND active.ended_at IS NULL)
          RETURNING h.id
        """),
            params,
        )
        if sorted(restored) != sorted(row.holdings):
            raise AppException("holding_changed", 409)
        scope.item.deleted_at = None
        if row.state == "held":
            await db.execute(
                text("""
             WITH closed AS (
                UPDATE data_case c SET revision=revision+1,closed_at=:at
                 FROM disposal_review r WHERE r.record=:key AND c.id=r.id
                  AND c.source_state='retention_review' AND c.closed_at IS NULL
                RETURNING c.id,c.revision,c.duty
             )
             INSERT INTO data_case_event(case_id,revision,duty,kind,reason)
               SELECT id,revision,duty,'resolved','owner_restored' FROM closed
            """),
                dict(at=now, key=key),
            )
            await db.execute(
                text("UPDATE disposal_case SET review_at=NULL WHERE id=:id"),
                dict(id=key),
            )
        linked = await db.scalars(
            text("""
            INSERT INTO library_folder_member(subject,folder,item_id)
             SELECT subject,id,:item FROM library_folder
              WHERE subject=:owner AND id=ANY(:folders)
             ON CONFLICT DO NOTHING RETURNING folder
        """),
            params,
        )
        return await a.record(
            key,
            cmd.operation,
            row.revision,
            cmd.action,
            "restored",
            now,
            signature,
            {"linked": [str(f) for f in linked]},
        )


_RECORDS = """
    SELECT c.id AS record,c.kind,c.item_id AS material,c.revision,c.state,
           coalesce(a.at,c.started) AS started,
           c.due,c.review_at,
           CASE WHEN i.purged_at IS NULL THEN i.name END AS name,
           CASE WHEN i.purged_at IS NULL THEN ARRAY(
              SELECT f.name FROM library_folder f WHERE f.id=ANY(c.folders)
                AND f.subject=c.subject ORDER BY f.name,f.id
           ) ELSE '{}'::varchar[] END AS folders,
           (c.kind='recycle' AND i.deleted_at=c.started AND i.disabled_at IS NULL
             AND i.purged_at IS NULL AND cardinality(c.holdings)>0
             AND (c.state IN ('recycled','held') OR
                (c.state='stopped' AND NOT EXISTS(
                   SELECT FROM disposal_step s WHERE s.record=c.id AND
                    s.state NOT IN ('stopped','released','cleared','retained'))))
             ) IS TRUE AS recoverable
    FROM disposal_case c JOIN user_data_item i ON i.id=c.item_id
    LEFT JOIN disposal_action a ON a.record=c.id AND a.kind='execute'
    WHERE c.subject=:owner AND i.owner_subject=c.subject AND
        (c.kind='recycle' OR (c.kind='special' AND a.record IS NOT NULL))
"""


async def search(a: Actions, query: m.Search) -> m.Page:
    rows = (
        (
            await a.db.execute(
                text(
                    """
      WITH records AS ("""
                    + _RECORDS
                    + """), matches AS (
       SELECT * FROM records
         WHERE (CAST(:name AS text) IS NULL OR strpos(lower(name),lower(:name))>0)
         AND (CAST(:state AS text) IS NULL OR state=:state)
         AND (CAST(:start AS date) IS NULL
           OR (started AT TIME ZONE 'Asia/Shanghai')::date>=:start)
         AND (CAST(:end AS date) IS NULL
           OR (started AT TIME ZONE 'Asia/Shanghai')::date<=:end)
      )
      SELECT * FROM matches
      WHERE CAST(:after AS uuid) IS NULL OR (started,record)<
            (SELECT started,record FROM matches WHERE record=:after)
      ORDER BY started DESC,record DESC LIMIT :take
    """
                ),
                dict(**query.model_dump(), owner=a.actor, take=query.limit + 1),
            )
        )
        .mappings()
        .all()
    )
    if query.after and not rows:
        raise AppException("disposal_changed", 409)
    return m.Page(
        records=[m.Record.model_validate(r) for r in rows[: query.limit]],
        after=rows[query.limit - 1]["record"] if len(rows) > query.limit else None,
    )


async def detail(a: Actions, key: UUID, now: datetime) -> m.Detail:
    data = dict(owner=a.actor, key=key)
    row = (
        (await a.db.execute(text(_RECORDS + " AND c.id=:key FOR SHARE OF c,i"), data))
        .mappings()
        .one_or_none()
    )
    if not row:
        raise NotFoundError()
    history = await a.db.execute(
        text("""
       SELECT operation,record,revision,kind AS action,state,at FROM disposal_action
        WHERE record=:key AND duty='owner' AND actor=:owner ORDER BY revision DESC
    """),
        data,
    )
    versions = []
    decision = None
    progress = await clearance.steps(a.db, key)
    if row["name"]:
        scope = await inventory(
            a.db, row["material"], now, include_retiring=not row["recoverable"]
        )
        if row["recoverable"] and row["state"] == "recycled" and not scope.holding_ids:
            await clearance.require_targets(a.db, key, scope)
            decision = clearance.plan(scope, key, row["revision"])
        targets = set(
            await a.db.scalars(
                text("SELECT edition FROM disposal_target WHERE record=:key"), data
            )
        )
        versions = [
            v
            for edition, v in zip(scope.versions, scope.view.versions, strict=True)
            if edition.id in targets
        ]
    reason = None
    if row["kind"] == "recycle" and row["state"] == "held":
        reason = await a.db.scalar(
            text("""
            SELECT evidence->'note'->>'reason' FROM disposal_action
             WHERE record=:key AND kind='retain' ORDER BY revision DESC LIMIT 1
        """),
            data,
        )
    return m.Detail(
        **row,
        retention_reason=reason,
        versions=versions,
        clearance=decision,
        steps=progress,
        stoppable=row["kind"] == "recycle"
        and row["state"] == "clearing"
        and any(
            s.part == "original" and s.state in ("waiting", "failed") for s in progress
        ),
        history=[m.Receipt.model_validate(r) for r in history.mappings()],
    )
