"""Stage shared references with a scoped receipt. No derived facts or authorizations."""

import json
from uuid import UUID

from pydantic import ValidationError as DataError
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import (
    ConcurrencyConflictError,
    ForbiddenError,
    NotFoundError,
    ServiceUnavailableError,
    ValidationError,
)
from app.domain import meaning_import as mi
from app.domain.security import Principal
from app.domain.semantic_catalog import CatalogConflict, fingerprint
from app.infrastructure.models import SemanticConcept
from app.infrastructure.repositories.meaning_access import Access, permissions
from app.infrastructure.repositories.semantic_catalog import SemanticCatalogRepository
from app.infrastructure.semantic_foundation import approved_index


def changed() -> ConcurrencyConflictError:
    return ConcurrencyConflictError("Review this batch again", "meaning_import_changed")


async def resolved_rows(db: AsyncSession, previous: UUID) -> dict[str, UUID]:
    rows = await db.execute(
        text("""
        SELECT COALESCE(r->>'replaces',r->>'code'),i.operation
          FROM semantic_import i,
               jsonb_array_elements(i.receipt->'preview'->'rows') r
         WHERE i.previous=:batch AND r->>'status' IN ('eligible','linked')
    """),
        dict(batch=previous),
    )
    return {code: op for code, op in rows}


async def desk(db: AsyncSession, actor: Principal, operation: UUID | None) -> mi.Desk:
    allowed = await permissions(db, actor)
    if operation:
        try:
            await receipt_for(db, operation, {a.key for a in allowed.values()})
        except NotFoundError as exc:
            raise ForbiddenError() from exc
    visible = [
        dict(
            space=a.space,
            source=a.origin.source,
            revision=a.origin.revision,
            purpose=a.origin.purpose,
        )
        for a in allowed.values()
    ]
    recent = await db.execute(
        text("""
        SELECT operation,created_at,source,revision,purpose,
               receipt->'preview'->'origin'->>'context' AS context
        FROM semantic_import
        WHERE (space,source,revision,purpose) IN (
            SELECT * FROM jsonb_to_recordset(CAST(:visible AS jsonb))
                    AS p(space text,source text,revision text,purpose text)
        )
        ORDER BY created_at DESC,operation DESC LIMIT 20
        """),
        dict(visible=json.dumps(visible)),
    )
    return mi.Desk(
        operation=operation,
        resolved=await resolved_rows(db, operation) if operation else {},
        sources=[a.origin for a in allowed.values()],
        recent=[mi.Batch.model_validate(row) for row in recent.mappings()],
    )


async def read(db: AsyncSession, actor: Principal, operation: UUID) -> mi.Receipt:
    allowed = await permissions(db, actor)
    return await receipt_for(db, operation, {a.key for a in allowed.values()})


async def receipt_for(
    db: AsyncSession, operation: UUID, keys: set[tuple[str, str, str, str]]
) -> mi.Receipt:
    row = (
        await db.execute(
            text("""SELECT space,source,revision,purpose,receipt
        FROM semantic_import WHERE operation=:op"""),
            dict(op=operation),
        )
    ).one_or_none()
    if not row or row[:4] not in keys:
        raise NotFoundError()
    return mi.Receipt.model_validate(row.receipt)


def choose(allowed: dict[str, Access], selection: mi.Selection) -> Access:
    access = allowed.get(selection.permission)
    if access is None:
        raise ForbiddenError()
    return access


async def retry_lines(
    db: AsyncSession, access: Access, previous: UUID, lines: tuple[mi.Line, ...]
) -> tuple[mi.Line, ...]:
    prior = await receipt_for(db, previous, {access.key})
    # Root all corrections at the same batch to prevent double settlement.
    if prior.previous:
        raise changed()
    issues = {
        r.code: r.status
        for r in prior.preview.rows
        if r.status in ("conflict", "missing")
    }
    for code in await resolved_rows(db, previous):
        issues.pop(code, None)
    if not issues:
        raise changed()
    for line in lines:
        if line.replaces:
            if issues.get(line.replaces) != "missing" or line.replaces == line.code:
                raise ValidationError()
        elif line.code not in issues:
            raise ValidationError()
    if len({item.replaces or item.code for item in lines}) != len(lines) or len(
        {item.code for item in lines}
    ) != len(lines):
        raise ValidationError()
    return lines or tuple(mi.Line(code=code) for code in issues)


async def inspect_rows(
    db: AsyncSession, access: Access, selection: mi.Selection
) -> mi.Preview:
    try:
        index = await approved_index(db)
    except (CatalogConflict, DataError) as exc:
        raise ServiceUnavailableError(code="catalog_unavailable") from exc
    space, source, revision, purpose = access.key
    keys = {
        u.code
        for u in index.uses
        if (u.source, u.revision, u.purpose) == (source, revision, purpose)
    }
    values = await db.scalars(
        select(SemanticConcept)
        .filter_by(source=source, revision=revision)
        .where(SemanticConcept.code.in_(keys))
        .order_by(SemanticConcept.code.collate("C"))
    )
    entries = {row.code: SemanticCatalogRepository.read_concept(row) for row in values}
    if not entries or entries.keys() != keys:
        raise ServiceUnavailableError(code="catalog_unavailable")
    lines = selection.lines
    if selection.previous:
        lines = await retry_lines(db, access, selection.previous, lines)
    elif any(line.replaces for line in lines):
        raise ValidationError()
    elif not lines:
        lines = tuple(mi.Line(code=c) for c in entries)
    basis = dict(space=space, source=source, revision=revision, purpose=purpose)
    stored = await db.execute(
        text("""SELECT code,batch FROM semantic_intake
        WHERE space=:space AND source=:source AND revision=:revision
              AND purpose=:purpose"""),
        basis,
    )
    checked = mi.compare(
        selection,
        access.origin,
        entries,
        {code: batch for code, batch in stored},
        lines,
    )
    if selection.previous:
        # Linking a confirmed correction to an accepted row records no new intake.
        return checked
    prior = await db.scalar(
        text("""
        SELECT operation FROM semantic_import
        WHERE space=:space AND source=:source AND revision=:revision
          AND purpose=:purpose AND previous IS NULL
          AND receipt->'preview'->>'evidence'=:evidence
    """),
        dict(**basis, evidence=checked.evidence),
    )
    return checked.model_copy(update={"prior": prior})


async def preview(
    db: AsyncSession, actor: Principal, request: mi.Selection
) -> mi.Preview:
    choice = choose(await permissions(db, actor), request)
    return await inspect_rows(db, choice, request)


async def stage(db: AsyncSession, actor: Principal, command: mi.Confirm) -> mi.Receipt:
    # Serialize overlapping selections and operation numbers.
    await db.execute(text("SELECT pg_advisory_xact_lock(4909,2)"))
    selection = command.selection
    choice = choose(await permissions(db, actor, write=True), selection)
    digest = fingerprint(command.model_dump(mode="json"))
    saved = (
        await db.execute(
            text("""SELECT actor,request_digest,receipt
        FROM semantic_import WHERE operation=:op"""),
            dict(op=command.operation),
        )
    ).one_or_none()
    if saved:
        if saved.actor != actor.subject or saved.request_digest != digest:
            raise changed()
        return mi.Receipt.model_validate(saved.receipt)
    checked = await inspect_rows(db, choice, selection)
    if (
        checked.prior
        or checked.digest != command.preview
        or (
            selection.previous
            and not any(r.status in ("eligible", "linked") for r in checked.rows)
        )
        or all(r.status == "duplicate" for r in checked.rows)
    ):
        raise changed()
    result = mi.Receipt(
        operation=command.operation, previous=selection.previous, preview=checked
    )
    space, source, revision, purpose = choice.key
    basis = dict(
        batch=command.operation,
        space=space,
        source=source,
        revision=revision,
        purpose=purpose,
    )
    await db.execute(
        text("""
        INSERT INTO semantic_import(operation,previous,actor,space,source,
            revision,purpose,mandate,request_digest,receipt)
        VALUES(:batch,:previous,:actor,:space,:source,:revision,
            :purpose,:mandate,:digest,CAST(:receipt AS jsonb))
    """),
        dict(
            **basis,
            previous=result.previous,
            actor=actor.subject,
            mandate=choice.mandate,
            digest=digest,
            receipt=result.model_dump_json(),
        ),
    )
    records = [
        dict(**basis, code=r.code, digest=r.digest)
        for r in checked.rows
        if r.status == "eligible"
    ]
    if records:
        await db.execute(
            text("""
        INSERT INTO semantic_intake(batch,space,source,revision,purpose,code,digest)
        VALUES(:batch,:space,:source,:revision,:purpose,:code,:digest)"""),
            records,
        )
    if choice.mandate and not await db.scalar(
        text("""SELECT valid_until>clock_timestamp()
        FROM semantic_mandate WHERE id=:id"""),
        dict(id=choice.mandate),
    ):
        raise ForbiddenError()
    await db.commit()
    return result
