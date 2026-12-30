"""Original evidence only. Holding confers no execution rights."""

import hashlib
import json
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import case, func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import ConcurrencyConflictError, NotFoundError
from app.domain.personal_methods import (
    HeldMethod,
    HoldingNotice,
    HoldingReceipt,
    Kind,
    MethodPage,
    MethodSummary,
    Source,
    fingerprint,
)
from app.infrastructure.models.personal_methods import MethodOrigin as Origin
from app.infrastructure.models.personal_methods import PersonalMethod as Held


def _receipt(origin: Origin, held: Held) -> HoldingReceipt:
    return HoldingReceipt(
        operation=origin.operation,
        origin_id=origin.id,
        holding_id=held.id,
        kind=held.kind,
        method_id=held.method_id,
        version=held.version,
        digest=held.digest,
        proof=origin.proof,
        payload_sha256=fingerprint(origin.notice),
        conflict=held.conflict,
    )


def _original(source: Source, operation: UUID):
    return (
        select(Origin, Held)
        .join(Held)
        .where(Origin.source == source, Origin.operation == operation)
    )


async def receipt(db: AsyncSession, source: Source, operation: UUID) -> HoldingReceipt:
    original = (await db.execute(_original(source, operation))).one_or_none()
    if original is None:
        raise NotFoundError(code="holding_receipt_missing")
    return _receipt(*original)


async def receive(db: AsyncSession, source: Source, n: HoldingNotice) -> HoldingReceipt:
    doc = n.model_dump(mode="json")
    key = {"subject": n.subject, "method_id": n.method_id, "version": n.version}
    async with db.begin():
        await db.execute(
            text("select pg_advisory_xact_lock(hashtextextended(:op, 0))"),
            {"op": f"holding:{source}:{n.operation}"},
        )
        original = (
            await db.execute(_original(source, n.operation).with_for_update())
        ).one_or_none()
        if original and original[0].notice == doc:
            return _receipt(*original)
        if original and any(getattr(original[1], k) != v for k, v in key.items()):
            raise ConcurrencyConflictError(code="holding_operation_conflict")
        now = datetime.now(UTC)
        await db.execute(
            insert(Held)
            .values(
                **key,
                author=n.author,
                digest=n.digest,
                kind=n.kind,
                updated_at=now,
                conflict=False,
            )
            .on_conflict_do_nothing(constraint="uq_personal_method_version")
        )
        held = (await db.scalars(select(Held).filter_by(**key).with_for_update())).one()
        if (held.digest, held.author, held.kind) != (n.digest, n.author, n.kind):
            held.conflict = True
            held.updated_at = now
        elif original:
            raise ConcurrencyConflictError(code="holding_operation_conflict")
        if not held.conflict:
            origin = Origin(
                holding_id=held.id,
                source=source,
                operation=n.operation,
                proof=n.proof,
                issued_at=n.issued_at,
                notice=doc,
                received_at=now,
            )
            db.add(origin)
            held.updated_at = now
            await db.flush()
            return _receipt(origin, held)
    # Commit quarantine even when we decline the incoming source.
    raise ConcurrencyConflictError(code="holding_identity_conflict")


async def methods(
    db: AsyncSession,
    subject: str,
    *,
    kind: Kind | None = None,
    source: Source | None = None,
    q: str = "",
    order: str = "recent",
    limit: int = 30,
    cursor: str | None = None,
    method_id: UUID | None = None,
) -> MethodPage:
    await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    # Select one disclosure for display. Never assemble permissions across origins.
    display = (
        select(Origin.holding_id, Origin.notice)
        .join(Held)
        .where(Held.subject == subject)
        .distinct(Origin.holding_id)
        .order_by(Origin.holding_id, Origin.source, Origin.issued_at.desc(), Origin.id)
        .subquery()
    )
    doc = display.c.notice
    title = doc["title"].astext
    query = (
        select(Held, title, doc["purpose"].astext)
        .join(display, display.c.holding_id == Held.id)
        .where(Held.subject == subject)
    )
    if kind:
        query = query.where(Held.kind == kind)
    if method_id:
        query = query.where(Held.method_id == method_id)
    if source:
        query = query.where(
            select(1)
            .where(Origin.holding_id == Held.id, Origin.source == source)
            .exists()
        )
    sort = [Held.updated_at.desc(), Held.id]
    if order == "name":
        sort.insert(0, func.lower(title))
    if q:
        name = title.icontains(q, autoescape=True)
        purpose = doc["purpose"].astext.icontains(q, autoescape=True)
        rest = func.concat_ws(
            " ", *(doc[k].astext for k in ("inputs", "outputs", "conditions"))
        )
        query = query.where(name | purpose | rest.icontains(q, autoescape=True))
        if order == "recent":
            sort.insert(0, case((name, 0), (purpose, 1), else_=2))
    # Bind pagination to the subject, normalized query and exact visible revisions.
    scope = query.with_only_columns(
        Held.id, Held.updated_at, maintain_column_froms=True
    ).subquery()
    total, stamp = (
        await db.execute(
            select(func.count(), func.max(scope.c.updated_at)).select_from(scope)
        )
    ).one()
    signature = hashlib.sha256(
        json.dumps(
            [subject, kind, source, q, order, limit, str(method_id), total, str(stamp)]
        ).encode()
    ).hexdigest()
    offset = 0
    if cursor:
        number, _, tag = cursor.partition(".")
        if (
            tag != signature
            or not number.isdecimal()
            or len(number) > 10
            or not 0 < int(number) < total
        ):
            raise ConcurrencyConflictError()
        offset = int(number)
    rows = (await db.execute(query.order_by(*sort).limit(limit).offset(offset))).all()
    origins: dict[UUID, set[Source]] = {h.id: set() for h, _, _ in rows}
    if rows:
        for key, basis in await db.execute(
            select(Origin.holding_id, Origin.source).where(
                Origin.holding_id.in_(list(origins))
            )
        ):
            origins[key].add(basis)
    items = [
        MethodSummary.model_validate(
            dict(
                **_base(h, origins[h.id]),
                title=name,
                purpose=purpose,
            )
        )
        for h, name, purpose in rows
    ]
    end = offset + len(items)
    return MethodPage(
        items=items,
        total=total,
        next_cursor=f"{end}.{signature}" if end < total else None,
    )


def _base(held: Held, origins: set[Source]):
    return dict(
        id=held.id,
        method_id=held.method_id,
        version=held.version,
        kind=held.kind,
        digest=held.digest,
        updated_at=held.updated_at,
        sources=sorted(origins),
        conflict=held.conflict,
    )


async def method_detail(db: AsyncSession, subject: str, holding_id: UUID) -> HeldMethod:
    row = (
        await db.execute(
            select(Held, Origin.notice, func.array_agg(Origin.source).over())
            .join(Origin)
            .where(Held.id == holding_id, Held.subject == subject)
            .order_by(Origin.source, Origin.issued_at.desc(), Origin.id)
            .limit(1)
        )
    ).one_or_none()
    if row is None:
        raise NotFoundError()
    held, doc, sources = row
    if held.conflict:
        raise ConcurrencyConflictError(code="holding_identity_conflict")
    return HeldMethod.model_validate(
        dict(
            **_base(held, set(sources)),
            title=doc["title"],
            purpose=doc["purpose"],
            inputs=doc["inputs"],
            outputs=doc["outputs"],
            conditions=doc["conditions"],
        )
    )
