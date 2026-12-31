"""Commit each directory change and its receipt under the same owner lock."""

import json
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from sqlalchemy import Text, delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import (
    ConcurrencyConflictError,
    NotFoundError,
    ValidationError,
)
from app.domain.library_folders import (
    Folder,
    FolderDecision,
    FolderImpact,
    FolderReceipt,
    FolderResult,
    FolderTree,
    Organize,
)
from app.domain.library_search import MaterialTarget
from app.infrastructure.models.library_folders import FolderMember as Member
from app.infrastructure.models.library_folders import FolderRecord as Record
from app.infrastructure.models.library_folders import LibraryFolder as Node
from app.infrastructure.models.user_data import UserDataItem as Item
from app.infrastructure.repositories.library_search import held_versions, lock_materials


async def tree(db: AsyncSession, subject: str) -> FolderTree:
    # Multiple reads of revision, tree and membership must observe the same state.
    if not db.in_transaction():
        await db.execute(
            text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        )
    revision = await db.scalar(
        select(func.max(Record.revision)).where(Record.subject == subject)
    )
    folders = await db.scalars(
        select(Node).filter_by(subject=subject).order_by(Node.name, Node.id)
    )
    return FolderTree(
        revision=revision or 0, items=[Folder.model_validate(f) for f in folders]
    )


async def lookup(db: AsyncSession, subject: str, operation: UUID) -> FolderReceipt:
    row = await db.get(Record, (subject, operation))
    if row is None:
        raise NotFoundError()
    return FolderReceipt.model_validate(row.receipt)


async def lock_folders(db: AsyncSession, subject: str) -> None:
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": "kb-folders:" + subject},
    )


async def _plan(db: AsyncSession, subject: str, req: Organize) -> FolderImpact:
    current = await tree(db, subject)
    if req.revision != current.revision:
        raise ConcurrencyConflictError(code="folder_changed")
    nodes = {f.id: f for f in current.items}
    if any(i and i not in nodes for i in [req.folder, req.destination]):
        raise NotFoundError()
    node = nodes[req.folder] if req.folder else None
    subtree = (
        current.branch(node.id) if node and req.action in {"move", "delete"} else []
    )
    if req.destination in subtree:
        raise ValidationError(code="folder_cycle")
    if req.action in {"create", "rename", "move"}:
        name = node.name if node and req.action == "move" else req.name
        parent = node.parent if node and req.action == "rename" else req.destination
        if any(
            f.parent == parent and f.name == name and f.id != req.folder
            for f in current.items
        ):
            raise ConcurrencyConflictError(code="folder_name_used")

    results: list[FolderResult] = []
    affected = unfiled = 0
    evidence = []
    members = select(Member.item_id, Member.folder).where(Member.subject == subject)
    if req.targets:
        pins = [(t.material_id, t.version_no) for t in req.targets]
        held = await lock_materials(db, subject, pins)
        evidence = [tuple(v) for v in held]
        eligible = {v.item_id for v in held}
        links = set(
            (await db.execute(members.where(Member.item_id.in_(eligible)))).tuples()
        )
        for target in req.targets:
            key = target.material_id
            if key not in eligible:
                status = "unavailable"
            elif req.folder and (key, req.folder) not in links:
                status = "missing_source"
            elif req.action == "add" and (key, req.destination) in links:
                status = "unchanged"
            else:
                status = "changed"
                affected += 1
                if req.action == "remove" and not any(
                    i == key and f != req.folder for i, f in links
                ):
                    unfiled += 1
            results.append(FolderResult(**target.model_dump(), status=status))
    elif subtree:
        contained = select(Member.item_id).where(
            Member.subject == subject, Member.folder.in_(subtree)
        )
        if req.action == "move":
            affected = (
                await db.scalar(
                    select(func.count()).select_from(contained.distinct().subquery())
                )
            ) or 0
        else:
            # 子树会移除所有目录关系。只有本人仍可见且没有其他目录的资料才进未归档。
            per_item = (
                select(
                    Member.item_id,
                    func.bool_and(Member.folder.in_(subtree)).label("last"),
                )
                .where(Member.subject == subject, Member.item_id.in_(contained))
                .group_by(Member.item_id)
            ).subquery()
            visible = (
                held_versions(subject)
                .with_only_columns(Item.id)
                .where(Item.id.in_(contained))
                .distinct()
                .subquery()
            )
            affected, unfiled, stamp = (
                await db.execute(
                    select(
                        func.count(),
                        func.count(visible.c.id),
                        func.sum(func.hashtextextended(visible.c.id.cast(Text), 0)),
                    )
                    .select_from(per_item)
                    .outerjoin(
                        visible, per_item.c.last & (visible.c.id == per_item.c.item_id)
                    )
                )
            ).one()
            # 撤权与重新取得可能使数量不变，仍需重看实际将转入的资料。
            evidence.append((stamp,))
    preview_id = uuid5(
        NAMESPACE_URL,
        json.dumps(
            [
                subject,
                req.model_dump(mode="json"),
                evidence,
                subtree,
                affected,
                unfiled,
            ],
            sort_keys=True,
            default=str,
        ),
    )
    return FolderImpact(
        subtree=subtree,
        affected=affected,
        unfiled=unfiled,
        results=results,
        preview_id=preview_id,
    )


async def preview(db: AsyncSession, subject: str, req: Organize) -> FolderImpact:
    async with db.begin():
        await lock_folders(db, subject)
        return await _plan(db, subject, req)


async def decide(
    db: AsyncSession, subject: str, decision: FolderDecision
) -> FolderReceipt:
    async with db.begin():
        await lock_folders(db, subject)
        return await apply_decision(db, subject, decision)


async def file_upload(
    db: AsyncSession,
    subject: str,
    folder: UUID,
    material_id: UUID,
    version_no: int,
    operation: UUID,
) -> None:
    """Caller holds the same directory lock through upload, assignment and receipt."""
    req = Organize(
        action="add",
        destination=folder,
        revision=(await tree(db, subject)).revision,
        targets=(MaterialTarget(material_id=material_id, version_no=version_no),),
    )
    impact = await _plan(db, subject, req)
    if impact.results[0].status not in ("changed", "unchanged"):
        raise NotFoundError()
    await apply_decision(
        db,
        subject,
        FolderDecision(
            request=req, operation_id=operation, preview_id=impact.preview_id
        ),
    )


async def apply_decision(
    db: AsyncSession, subject: str, decision: FolderDecision
) -> FolderReceipt:
    prior = await db.get(Record, (subject, decision.operation_id))
    payload = decision.model_dump(mode="json")
    if prior:
        if prior.decision != payload:
            raise ConcurrencyConflictError(code="folder_operation_conflict")
        return FolderReceipt.model_validate(prior.receipt)
    req = decision.request
    impact = await _plan(db, subject, req)
    if impact.preview_id != decision.preview_id:
        raise ConcurrencyConflictError(code="folder_changed")
    own = (Node.id == req.folder) & (Node.subject == subject)
    selected = req.folder
    if req.action == "create":
        selected = uuid4()
        db.add(
            Node(subject=subject, id=selected, parent=req.destination, name=req.name)
        )
    elif req.action == "rename":
        await db.execute(update(Node).where(own).values(name=req.name))
    elif req.action == "move":
        await db.execute(update(Node).where(own).values(parent=req.destination))
    elif req.action == "delete":
        selected = await db.scalar(delete(Node).where(own).returning(Node.parent))
    else:
        keys = [r.material_id for r in impact.results if r.status == "changed"]
        if keys and req.destination:
            await db.execute(
                insert(Member)
                .values(
                    [
                        dict(subject=subject, folder=req.destination, item_id=k)
                        for k in keys
                    ]
                )
                .on_conflict_do_nothing()
            )
        if keys and req.folder:
            await db.execute(
                delete(Member).where(
                    Member.subject == subject,
                    Member.folder == req.folder,
                    Member.item_id.in_(keys),
                )
            )
    result = FolderReceipt(
        operation_id=decision.operation_id,
        revision=req.revision + 1,
        selected=selected,
        results=impact.results,
    )
    db.add(
        Record(
            subject=subject,
            operation_id=decision.operation_id,
            revision=result.revision,
            decision=payload,
            receipt=result.model_dump(mode="json"),
        )
    )
    return result
