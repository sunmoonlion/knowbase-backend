"""Reverse references. Only the evidence hash survives a change of access."""

from collections import defaultdict
from uuid import UUID

from sqlalchemy import String, Uuid, column, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.meaning_work import FieldUse
from app.domain.security import Principal
from app.domain.semantic_catalog import fingerprint
from app.infrastructure.repositories.standard_fields import Raw, Standard, readable
from app.infrastructure.repositories.standard_meanings import CONTEXT, links


async def usage(
    db: AsyncSession, user: Principal, context: str, versions: list[UUID]
) -> dict[UUID, tuple[FieldUse, str]]:
    if not versions or context != CONTEXT or user.roles != ("knowbase.standards",):
        return {}
    refs = links(versions)
    # An edition can reference a draft authored against a different material.
    # Check the draft, effect and dispatch independently, before counting.
    visible = readable(user)
    tasks = (
        text("""
        SELECT publication,prior,id,state FROM standard_recalculation
         WHERE state IN ('pending','sent')
    """)
        .columns(
            column("publication", Uuid),
            column("prior", Uuid),
            column("id", Uuid),
            column("state", String),
        )
        .subquery()
    )
    drafts = visible.join(refs, refs.c.origin == Raw.id).with_only_columns(
        refs.c.used, refs.c.draft, Raw.id
    )
    facts = (
        visible.join(Standard, Standard.rendition_id == Raw.rendition_id)
        .join(refs, refs.c.rule == Standard.rule)
        .where(
            Standard.item_id == Raw.item_id,
            Standard.version_no == Raw.version_no,
            Raw.ordinal == 0,
        )
        .with_only_columns(refs.c.used, Standard.id)
    )
    queue = (
        visible.join(tasks, tasks.c.prior == Raw.rendition_id)
        .join(refs, refs.c.release == tasks.c.publication)
        .where(Raw.ordinal == 0)
        .with_only_columns(refs.c.used, tasks.c.id, tasks.c.state)
    )
    rows: dict[UUID, list[tuple[str, str]]] = defaultdict(list)
    for version, op, origin in await db.execute(drafts):
        rows[version].append(("draft", f"{op}/{origin}"))
    for version, ref in await db.execute(facts):
        rows[version].append(("fact", str(ref)))
    for version, task, state in await db.execute(queue):
        rows[version].append((state, str(task)))
    result = {}
    for version, items in rows.items():
        kinds = [kind for kind, _ in items]
        result[version] = (
            FieldUse(
                version=version,
                drafts=kinds.count("draft"),
                facts=kinds.count("fact"),
                pending=kinds.count("pending"),
                sent=kinds.count("sent"),
            ),
            fingerprint(sorted(items)),
        )
    return result
