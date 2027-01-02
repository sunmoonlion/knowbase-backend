"""Clean only the edition or personal relation named by a committed step."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.disposal import Part
from app.domain.user_library import Description
from app.infrastructure.models.user_data import UserDataItem
from app.infrastructure.repositories.user_library import store_description


async def apply(
    db: AsyncSession,
    part: Part,
    edition: UUID,
    subject: str,
    now: datetime,
    operation: UUID,
) -> None:
    item, number = (
        await db.execute(
            text("""
        SELECT item_id,version_no FROM user_data_version WHERE id=:v
    """),
            dict(v=edition),
        )
    ).one()
    args = dict(v=edition, i=item, n=number, subject=subject, at=now)
    if part == "relations":
        await db.execute(
            text(
                "DELETE FROM graph_personal_event WHERE edition=:v AND owner=:subject"
            ),
            args,
        )
        await db.execute(
            text("""
            DELETE FROM library_reading_mark
              WHERE item_id=:i AND version_no=:n AND subject=:subject
        """),
            args,
        )
        await db.execute(
            text("""
            DELETE FROM library_reading_offer o USING user_data_read r
             WHERE r.item_id=:i AND r.version_no=:n AND o.subject=:subject
               AND o.point->>'read_id'=r.id::text
        """),
            args,
        )
    elif part in {"pages", "text"}:
        table = "user_data_page" if part == "pages" else "user_data_text"
        await db.execute(
            text(f"""
            DELETE FROM {table} p USING user_data_rendition r
              WHERE p.rendition_id=r.id AND r.version_id=:v
        """),
            args,
        )
    elif part == "facts":
        for table in ("user_data_fact", "user_data_fact_raw"):
            await db.execute(
                text(f"""
                DELETE FROM {table} WHERE item_id=:i AND version_no=:n
            """),
                args,
            )
    elif part == "cache":
        await db.execute(
            text("""
             DELETE FROM approved_reading WHERE version_id=:v
        """),
            args,
        )
        await db.execute(
            text("""
            UPDATE organization_work SET candidates=NULL
             WHERE version_id=:v
        """),
            args,
        )
    elif part == "derivatives":
        await db.execute(
            text("""
            UPDATE organization_action a SET adopted=NULL, cleared_by=:operation
              FROM organization_work w
             WHERE w.version_id=:v AND a.work=w.id AND a.adopted IS NOT NULL
        """),
            dict(v=edition, operation=operation),
        )
        await db.execute(
            text("""
            UPDATE user_data_rendition SET detail='{}' WHERE version_id=:v
        """),
            args,
        )
        await db.execute(
            text("""
            UPDATE user_data_version SET source_url=NULL WHERE id=:v
        """),
            args,
        )
        await db.execute(
            text("""
            UPDATE library_upload SET manifest=jsonb_set(manifest,'{path}',
               to_jsonb('(cleared).' || right(manifest->>'path',
                  strpos(reverse(manifest->>'path'),'.')-1)))
            WHERE receipt->>'material_id'=CAST(:i AS uuid)::text
              AND receipt->>'version_no'=CAST(:n AS integer)::text
        """),
            args,
        )
    else:
        raise ValueError("Not a local clearance item")


async def retire_current(
    db: AsyncSession, item: UUID, version: int, at: datetime
) -> None:
    """The visible edition can move back. The sequence of issued numbers cannot."""
    await db.execute(
        text("""
       UPDATE user_data_item i SET current_version=v.version_no,
          sha256=v.sha256, size_bytes=v.size_bytes, media_type=v.media_type,
          object_key=v.object_key,updated_at=:at
        FROM (
           SELECT previous.* FROM user_data_version previous
           WHERE previous.item_id=:id AND previous.version_no<:version
             AND NOT EXISTS(SELECT FROM released_owner_edition s
                 WHERE s.edition=previous.id)
             AND NOT EXISTS(SELECT FROM retiring_edition e
                 WHERE e.edition=previous.id AND e.state='cleared')
             ORDER BY previous.version_no DESC LIMIT 1
        ) v
        WHERE i.id=:id AND i.current_version=:version
    """),
        dict(id=item, version=version, at=at),
    )


async def remove_description(db: AsyncSession, key: UUID, at: datetime) -> None:
    args = dict(id=key, at=at)
    item = await db.get(UserDataItem, key, with_for_update=True)
    if not item:
        raise ValueError("Missing material for clearance")
    item.purged_at = at
    item.deleted_at = item.deleted_at or at
    item.description_revision += 1
    item.name = "(cleared)"
    item.affiliations = {}
    item.provenance = None
    store_description(item, Description())
    await db.flush()
    await db.execute(
        text("""
        UPDATE user_data_material_log SET before='{}',after='{}',review=NULL
        WHERE item_id=:id AND what<>'license'
    """),
        args,
    )
    await db.execute(text("DELETE FROM industry_import WHERE item_id=:id"), args)
    await db.execute(
        text("DELETE FROM user_data_output WHERE item_id=:id AND NOT evidence"), args
    )
