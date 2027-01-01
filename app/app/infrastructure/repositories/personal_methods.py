"""Original evidence only. Holding confers no execution rights."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import Select, case, func, select, text, true
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.selectable import ScalarSelect

from app.application.errors.exceptions import ConcurrencyConflictError, NotFoundError
from app.domain.classification import Catalog, Selection
from app.domain.library_search import (
    HeldMethod,
    MethodPage,
    MethodQuery,
    MethodSummary,
    VisibleBranches,
)
from app.domain.method_classification import AuthorEdit, AuthorView, MethodAssignment
from app.domain.personal_methods import (
    HoldingNotice,
    HoldingReceipt,
    Source,
    fingerprint,
)
from app.domain.user_data import conflict, refused
from app.infrastructure.models.personal_methods import MethodClassification as Tag
from app.infrastructure.models.personal_methods import MethodOrigin as Origin
from app.infrastructure.models.personal_methods import PersonalMethod as Held
from app.infrastructure.models.user_data import UserDataItem as Item
from app.infrastructure.repositories.classification import catalog
from app.infrastructure.repositories.library_search import (
    classification_decision,
    held_versions,
    page_window,
)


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


def _original(source: Source, operation: UUID) -> Select[tuple[Origin, Held]]:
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


def _assignment(row: Tag | None) -> MethodAssignment | None:
    if row is None:
        return None
    return MethodAssignment.model_validate(row, from_attributes=True)


def _paths(current: Catalog, groups: dict[str, list[str]]) -> list[str]:
    def path(code: str) -> str:
        labels = []
        node = current.definition.nodes[code]
        while True:
            labels.append(node.label)
            if node.parent is None:
                break
            node = current.definition.nodes[node.parent]
        return " / ".join(reversed(labels))

    return [
        path(industry) + (" / " + path(topic) if topic else "")
        for industry, topics in groups.items()
        for topic in topics or [""]
    ]


async def author_classification(
    db: AsyncSession,
    author_operation: UUID,
    *,
    edit: AuthorEdit | None = None,
    operation: UUID | None = None,
) -> AuthorView:
    """Only KnowLab can maintain the exact version indexed for its author."""
    query = _original("author", author_operation)
    if edit:
        await db.execute(
            text("select pg_advisory_xact_lock(hashtextextended(:op, 0))"),
            {"op": f"method-classification:{edit.operation}"},
        )
        query = query.with_for_update()
    pair = (await db.execute(query)).one_or_none()
    if not pair:
        raise NotFoundError(code="holding_receipt_missing")
    origin, held = pair
    if held.conflict or held.subject != held.author:
        raise ConcurrencyConflictError(code="holding_identity_conflict")
    payload = fingerprint(origin.notice)
    target = edit.operation if edit else operation
    row = await db.get(Tag, target) if target is not None else None
    if row and (row.origin_id != origin.id or row.holding_id != held.id):
        raise NotFoundError(code="classification_receipt_missing")
    if operation and not row:
        raise NotFoundError(code="classification_receipt_missing")
    digest = fingerprint(edit.model_dump(mode="json")) if edit else ""
    if edit:
        if payload != edit.payload_sha256 or (row and row.request_digest != digest):
            raise ConcurrencyConflictError(code="classification_conflict")
    if row is None:
        row = await db.scalar(
            select(Tag)
            .where(Tag.holding_id == held.id)
            .order_by(Tag.revision.desc())
            .limit(1)
        )
        if edit:
            if (row.revision if row else 0) != edit.expected_revision:
                raise ConcurrencyConflictError(code="classification_conflict")
            current = await catalog(db, writing=True)
            if current.revision != edit.classification_revision:
                raise conflict(
                    "classification_changed", "check the current classification"
                )
            try:
                groups = current.group(
                    Selection(
                        revision=current.revision,
                        service_industries=edit.service_industries,
                        specialties=edit.specialties,
                    )
                )
            except ValueError as error:
                raise refused(
                    "classification_invalid", "check service industry and specialty"
                ) from error
            if (
                row
                and row.affiliations == groups
                and row.classification_revision == current.revision
            ):
                raise ConcurrencyConflictError(code="classification_unchanged")
            held.updated_at = datetime.now(UTC)
            row = Tag(
                operation=edit.operation,
                holding_id=held.id,
                origin_id=origin.id,
                request_digest=digest,
                revision=edit.expected_revision + 1,
                classification_revision=current.revision,
                affiliations=groups,
                paths=_paths(current, groups),
                created_at=held.updated_at,
            )
            db.add(row)
            await db.flush()
    result = AuthorView(
        author_operation=author_operation,
        payload_sha256=payload,
        operation=row.operation if row else None,
        assignment=_assignment(row),
    )
    if edit:
        await db.commit()
    return result


def _current_tag() -> ScalarSelect[UUID]:
    return (
        select(Tag.operation)
        .where(Tag.holding_id == Held.id, ~Held.conflict)
        .order_by(Tag.revision.desc())
        .limit(1)
        .correlate(Held)
        .scalar_subquery()
    )


def tagged_methods() -> Select[tuple[dict[str, list[str]]]]:
    return (
        select(Tag.affiliations)
        .select_from(Held)
        .join(Tag, Tag.operation == _current_tag())
    )


async def branches(db: AsyncSession, subject: str) -> VisibleBranches:
    await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    current = await catalog(db)
    knowledge = (
        held_versions(subject)
        .with_only_columns(Item.affiliations, maintain_column_froms=True)
        .where(Item.classification_revision.is_not(None))
    )
    visible = knowledge.union_all(
        tagged_methods().where(Held.subject == subject)
    ).subquery()
    entry = func.jsonb_each(visible.c.affiliations).table_valued("key", "value")
    pairs = (
        select(entry.c.key, entry.c.value)
        .select_from(visible)
        .join(entry, true())
        .distinct()
    )
    nodes = current.definition.nodes
    choices: dict[str, set[str]] = {}
    for service, topics in await db.execute(pairs):
        if service in nodes and nodes[service].active:
            choices.setdefault(service, set()).update(
                code for code in topics if code in nodes and nodes[code].active
            )
    return VisibleBranches(
        revision=current.revision,
        services={key: sorted(values) for key, values in choices.items()},
    )


async def methods(db: AsyncSession, subject: str, p: MethodQuery) -> MethodPage:
    kind, source, q, order, method_id, version = (
        p.kind,
        p.source,
        p.q,
        p.order,
        p.method_id,
        p.version,
    )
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
        select(Held, title, doc["purpose"].astext, Tag)
        .join(display, display.c.holding_id == Held.id)
        .outerjoin(Tag, Tag.operation == _current_tag())
        .where(Held.subject == subject)
    )
    if kind:
        query = query.where(Held.kind == kind)
    if method_id:
        query = query.where(Held.method_id == method_id)
    if version is not None:
        query = query.where(Held.version == version)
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
    decision = (
        classification_decision(
            await catalog(db),
            p.classification,
            method_groups=Tag.affiliations.expression,
        )
        if p.classification
        else true()
    )
    scope = query.with_only_columns(
        Held.id, Held.updated_at, decision.label("matches"), maintain_column_froms=True
    ).subquery()
    total, pending, stamp = (
        await db.execute(
            select(
                func.count().filter(scope.c.matches),
                func.count().filter(scope.c.matches.is_(None)),
                func.sum(
                    func.hashtextextended(
                        func.concat_ws(" ", scope.c.id, scope.c.updated_at), 0
                    )
                ).filter(scope.c.matches.is_not(False)),
            ).select_from(scope)
        )
    ).one()
    offset, next_cursor = page_window(
        [subject, p.model_dump(mode="json", exclude={"cursor"}), str(stamp)],
        total,
        p.limit,
        p.cursor,
    )
    rows = (
        await db.execute(
            query.where(decision).order_by(*sort).limit(p.limit).offset(offset)
        )
    ).all()
    origins: dict[UUID, set[Source]] = {h.id: set() for h, _, _, _ in rows}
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
                classification=_assignment(tag),
                title=name,
                purpose=purpose,
            )
        )
        for h, name, purpose, tag in rows
    ]
    return MethodPage(
        items=items,
        classification_pending=pending,
        total=total,
        next_cursor=next_cursor,
    )


def _base(
    held: Held, origins: set[Source]
) -> dict[str, UUID | datetime | str | int | list[Source]]:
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
            select(Held, Origin.notice, func.array_agg(Origin.source).over(), Tag)
            .join_from(Held, Origin, Origin.holding_id == Held.id)
            .outerjoin(Tag, Tag.operation == _current_tag())
            .where(Held.id == holding_id, Held.subject == subject)
            .order_by(Origin.source, Origin.issued_at.desc(), Origin.id)
            .limit(1)
        )
    ).one_or_none()
    if row is None:
        raise NotFoundError()
    held, doc, sources, tag = row
    if held.conflict:
        raise ConcurrencyConflictError(code="holding_identity_conflict")
    return HeldMethod.model_validate(
        dict(
            **_base(held, set(sources)),
            classification=_assignment(tag),
            title=doc["title"],
            purpose=doc["purpose"],
            inputs=doc["inputs"],
            outputs=doc["outputs"],
            conditions=doc["conditions"],
        )
    )
