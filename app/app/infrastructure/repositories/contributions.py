"""One owner action replaces the current revision or recovers the original receipt."""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto import contributions as m
from app.application.dto.center_contributions import Amendment, Amendments
from app.application.errors.exceptions import NotFoundError
from app.domain.semantic_catalog import fingerprint
from app.infrastructure.repositories import contribution_record as log
from app.infrastructure.repositories.share_scope import Context, own


async def pending(
    db: AsyncSession, actor: str, limit: int, start: UUID | None
) -> Amendments:
    # Saving changes the link revision. Only submitting or withdrawing ends a return.
    rows = await db.execute(
        text("""
          WITH mine AS (
            SELECT c.application,c.at,c.operation FROM current_contribution c
             WHERE c.author=:actor AND c.action IN ('save','return')
               AND (SELECT s.action FROM contribution_step s
                     WHERE s.application=c.application AND s.action<>'save'
                     ORDER BY s.revision DESC LIMIT 1)='return'
          )
          SELECT * FROM mine
           WHERE CAST(:start AS uuid) IS NULL OR (at,application) <=
               (SELECT at,application FROM mine WHERE application=:start)
           ORDER BY at DESC, application DESC LIMIT :limit
        """),
        dict(actor=actor, limit=limit, start=start),
    )
    return Amendments(
        items=[
            Amendment(
                item_id=r.application,
                created_at=r.at,
                revision=fingerprint(str(r.operation)),
            )
            for r in rows
        ]
    )


async def list_applications(a: Context, q: m.Position) -> m.Page:
    async with a.db.begin():
        records = await a.db.execute(
            text("""
          WITH mine AS (
            SELECT c.application,c.revision,c.action,c.at,v.item_id AS material,
                   v.version_no AS version,c.disclosure->>'title' AS title
            FROM current_contribution c JOIN user_data_version v ON c.edition=v.id
            WHERE c.author=:author
              AND (CAST(:material AS uuid) IS NULL OR v.item_id=:material)
          ) SELECT * FROM mine
            WHERE CAST(:after AS uuid) IS NULL OR (at,application) <
              (SELECT at,application FROM mine WHERE application=:after)
            ORDER BY at DESC,application DESC LIMIT :limit
        """),
            dict(author=a.actor, material=q.material, after=q.after, limit=q.limit + 1),
        )
        rows = records.mappings().all()
        items = [
            m.Item.model_validate(
                {
                    **{k: r[k] for k in m.Item.model_fields if k != "state"},
                    "state": log.STATES[r["action"]],
                }
            )
            for r in rows[: q.limit]
        ]
        return m.Page(
            items=items, after=items[-1].application if len(rows) > q.limit else None
        )


async def detail(a: Context, application: UUID) -> m.Detail:
    async with a.db.begin():
        return await log.snapshot(a, await log.current(a.db, application, a.actor))


async def _prior(a: Context, op: UUID, digest: str | None = None) -> m.Receipt | None:
    row = (
        (
            await a.db.execute(
                text("""
      SELECT s.application,s.revision,s.operation,s.signature,s.at,s.action,
        v.item_id AS material,v.version_no AS version,p.digest,p.author
      FROM contribution_step s JOIN contribution_copy p ON p.id=s.copy_id
        JOIN user_data_version v ON v.id=p.edition
        WHERE s.operation=:op
    """),
                dict(op=op),
            )
        )
        .mappings()
        .one_or_none()
    )
    if not row:
        return None
    if row["author"] != a.actor or row["action"] not in {
        "save",
        "submit",
        "withdraw",
        "cancel",
    }:
        raise NotFoundError()
    if digest and row["signature"] != digest:
        raise log.changed()
    return m.Receipt.model_validate(
        {
            **{k: row[k] for k in m.Receipt.model_fields if k != "state"},
            "state": log.STATES[row["action"]],
        }
    )


async def receipt(a: Context, op: UUID) -> m.Receipt:
    async with a.db.begin():
        result = await _prior(a, op)
        if not result:
            raise NotFoundError()
        return result


async def _save(a: Context, cmd: m.Save) -> None:
    if cmd.revision:
        prior = await log.current(a.db, cmd.application, a.actor)
        if (
            prior.revision != cmd.revision
            or prior.material != cmd.material
            or prior.state not in {"draft", "correction"}
        ):
            raise log.changed()
    elif await a.db.scalar(
        text("SELECT 1 FROM contribution_step WHERE application=:id"),
        dict(id=cmd.application),
    ):
        raise log.changed()
    asset, basis = await own(a, cmd.material, cmd.version)
    version = asset.version
    copy = m.Disclosure(
        title=cmd.title,
        body=cmd.body,
        source=cmd.source,
        signature=cmd.signature,
        attachment=m.Attachment(
            sha256=version.sha256, size=version.size_bytes, media=version.media_type
        )
        if cmd.attachment
        else None,
    )
    await a.db.execute(
        text("""
      INSERT INTO contribution_copy(id,application,author,edition,holding,
        permission,evidence,source_pin,disclosure,digest)
      VALUES(:id,:app,:author,:version,:holding,:permission,:evidence,:pin,
              CAST(:copy AS jsonb),:digest)
    """),
        dict(
            id=cmd.operation,
            app=cmd.application,
            author=a.actor,
            version=version.id,
            holding=basis.holding,
            permission=cmd.permission,
            evidence=cmd.evidence,
            pin=await log.source_pin(a.db, asset, basis.holding),
            copy=copy.model_dump_json(),
            digest=fingerprint(copy.model_dump(mode="json")),
        ),
    )


async def _decide(a: Context, cmd: m.Decision) -> tuple[UUID, UUID | None]:
    row = await log.current(a.db, cmd.application, a.actor)
    if row.revision != cmd.revision:
        raise log.changed()
    # All changes to independent bases lock the same material before computing impact.
    await a.db.execute(
        text("SELECT id FROM user_data_item WHERE id=:item FOR UPDATE"),
        dict(item=row.material),
    )
    view = await log.snapshot(a, row)
    if view.preview != cmd.preview:
        raise log.changed()
    case = None
    if cmd.action == "submit":
        if row.state != "draft" or view.missing:
            raise log.changed()
        case = (
            await a.db.execute(
                text("""
          WITH next AS (
            INSERT INTO data_case(source_id,source_state,duty)
            VALUES(:op,:kind,:duty) RETURNING id,duty
          ) INSERT INTO data_case_event(case_id,revision,duty,kind)
              SELECT id,1,duty,'received' FROM next RETURNING case_id
        """),
                dict(op=cmd.operation, duty=log.DUTY, kind=log.KIND),
            )
        ).scalar_one()
    elif cmd.action == "withdraw":
        if row.state not in {"draft", "pending", "correction"}:
            raise log.changed()
        if row.state == "pending":
            case = row.case_id
            ended = await a.db.scalar(
                text("""
              WITH done AS (
                UPDATE data_case SET closed_at=clock_timestamp(),revision=revision+1
                WHERE id=:case AND source_id=:submission AND closed_at IS NULL
                RETURNING id,revision,duty
              ) INSERT INTO data_case_event(case_id,revision,duty,kind,reason)
                  SELECT id,revision,duty,'resolved','withdrawn' FROM done
                  RETURNING case_id
            """),
                dict(case=case, submission=row.operation),
            )
            if not ended:
                raise log.changed()
    elif row.state != "approved":
        raise log.changed()
    return row.copy_id, case


async def apply(a: Context, cmd: m.Save | m.Decision) -> m.Receipt:
    async with a.db.begin():
        await log.serialize(a.db, cmd.operation, cmd.application)
        digest = fingerprint(cmd.model_dump(mode="json"))
        prior = await _prior(a, cmd.operation, digest)
        if prior:
            return prior
        if isinstance(cmd, m.Save):
            await _save(a, cmd)
            copy_id, case = cmd.operation, None
        else:
            copy_id, case = await _decide(a, cmd)
        await log.append(
            a.db,
            application=cmd.application,
            revision=cmd.revision + 1,
            operation=cmd.operation,
            copy_id=copy_id,
            signature=digest,
            action=cmd.action,
            case=case,
        )
        saved = await _prior(a, cmd.operation, digest)
        if not saved:
            raise log.changed()
        return saved
