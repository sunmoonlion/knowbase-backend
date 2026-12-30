"""知识按有效依据筛选后按资料分页。方法与知识共用游标失效规则。"""

import hashlib
import json

from sqlalchemy import Integer, case, distinct, exists, extract, func, or_, select, text
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.application.errors.exceptions import ConcurrencyConflictError
from app.domain.library_search import ShelfQuery, ShelfWindow
from app.domain.user_library import CATEGORY_OF_BASIS
from app.domain.vocabulary import DOC_CLASSES, DOC_TYPES, TOPICS
from app.infrastructure.models.user_data import UserDataHolding as Holding
from app.infrastructure.models.user_data import UserDataItem as Item
from app.infrastructure.models.user_data import UserDataUse as Use
from app.infrastructure.models.user_data import UserDataVersion as Version


def page_window(
    scope: list[object], total: int, limit: int, cursor: str | None
) -> tuple[int, str | None]:
    signature = hashlib.sha256(json.dumps([scope, total, limit]).encode()).hexdigest()
    offset = 0
    if cursor is not None:
        number, _, tag = cursor.partition(".")
        if (
            tag != signature
            or not number.isdecimal()
            or len(number) > 10
            or not 0 < int(number) < total
            or int(number) % limit
        ):
            raise ConcurrencyConflictError()
        offset = int(number)
    end = offset + limit
    return offset, f"{end}.{signature}" if end < total else None


def held_versions(owner: str, version_no: int | None = None):
    return (
        select(Item, Holding, Version)
        .join_from(Item, Holding, Holding.item_id == Item.id)
        .join_from(
            Item,
            Version,
            (Version.item_id == Item.id)
            & (
                (
                    Version.version_no
                    == func.coalesce(Holding.version_no, Item.current_version)
                )
                if version_no is None
                else (
                    (Version.version_no == version_no)
                    & (
                        Holding.version_no.is_(None)
                        | (Holding.version_no == version_no)
                    )
                )
            ),
        )
        .where(
            Holding.subject == owner,
            Holding.ended_at.is_(None),
            Item.disabled_at.is_(None),
        )
    )


def _displayed(owner: str):
    return (
        Use.subject == owner,
        Use.item_id == Item.id,
        Use.withdrawn_at.is_(None),
        (Use.use == "market")
        | Use.use.startswith("expert:")
        | (Use.use.startswith("app:") & (Use.version_no == Version.version_no)),
    )


def listed_versions(owner: str, version_no: int | None = None):
    # 与清单共用同一版、同一快照。EXISTS 保证同版多项权源只算一次。
    other, claim = aliased(Version), aliased(Holding)
    covered = exists().where(
        claim.item_id == other.item_id,
        claim.subject == owner,
        claim.ended_at.is_(None),
        claim.version_no.is_(None) | (claim.version_no == other.version_no),
    )
    count = (
        select(func.count())
        .select_from(other)
        .where(other.item_id == Item.id, covered)
        .correlate(Item)
        .scalar_subquery()
    )
    tags = (
        select(func.array_agg(aggregate_order_by(Use.use, Use.created_at, Use.use)))
        .where(*_displayed(owner))
        .correlate(Item, Version)
        .scalar_subquery()
    )
    return held_versions(owner, version_no).add_columns(count, tags)


def preferred():
    return (
        Holding.version_no.is_(None).desc(),
        Version.version_no.desc(),
        Holding.created_at.desc(),
        Holding.id,
    )


def _keywords(q: str):
    term = q.casefold()
    doc_types = [
        code
        for code, (title, group) in DOC_TYPES.items()
        if term in title.casefold() or term in DOC_CLASSES[group][0].casefold()
    ]
    topics = [
        Item.topics.contains([code])
        for code, title in TOPICS.items()
        if term in title.casefold()
    ]
    return or_(
        Item.name.icontains(q, autoescape=True),
        Item.subject_code.icontains(q, autoescape=True),
        Item.doc_type.in_(doc_types),
        *topics,
    )


async def search(db: AsyncSession, owner: str, p: ShelfQuery):
    await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    base = held_versions(owner)
    category = case(CATEGORY_OF_BASIS, value=Holding.basis)
    year = extract("year", func.coalesce(Item.period_end, Item.disclosed_on)).cast(
        Integer
    )
    pending = Item.description_status == "unconfirmed"
    # 分栏统计独立于当前页及筛选，每栏只数一次。不同依据的许可不合并。
    groups = sorted(set(CATEGORY_OF_BASIS.values()))
    stats = (
        await db.execute(
            base.with_only_columns(
                func.count(distinct(Item.id)),
                func.array_agg(distinct(year)).filter(year.is_not(None)),
                func.count(distinct(Item.id)).filter(
                    pending & (Item.owner_subject == owner)
                ),
                *(
                    func.count(distinct(Item.id)).filter(category == group)
                    for group in groups
                ),
            )
        )
    ).one()
    query = base
    if p.category:
        query = query.where(category == p.category)
    if p.same_name:
        query = query.where(
            Item.name == p.same_name,
            Item.owner_subject == owner,
            category == "uploaded",
        )
    if p.q:
        query = query.where(_keywords(p.q))
    if p.subject:
        query = query.where(Item.subject_code.icontains(p.subject, autoescape=True))
    if p.doc_class:
        query = query.where(
            Item.doc_type.in_(
                [code for code, (_, group) in DOC_TYPES.items() if group == p.doc_class]
            )
        )
    if p.doc_type:
        query = query.where(Item.doc_type == p.doc_type)
    if p.year:
        query = query.where(year == p.year)
    if p.shown_to:
        active = exists().where(*_displayed(owner))
        query = query.where(
            ~active if p.shown_to == "none" else active.where(Use.use == p.shown_to)
        )
    if p.unconfirmed:
        query = query.where(pending)

    # 同一版多笔凭据撤回其一也会更换可用依据，不能只看资料总数或最新时间。
    changed = case(
        (Holding.version_no.is_(None), Item.updated_at), else_=Version.created_at
    )
    stamp = func.sum(
        func.hashtextextended(
            func.concat_ws(" ", Holding.id, Version.id, Holding.license, changed), 0
        )
    )
    total, revision = (
        await db.execute(query.with_only_columns(func.count(distinct(Item.id)), stamp))
    ).one()
    offset, cursor = page_window(
        [owner, p.model_dump(exclude={"cursor"}), str(revision)],
        total,
        p.limit,
        p.cursor,
    )
    chosen = (
        query.with_only_columns(Holding.id)
        .distinct(Item.id)
        .order_by(Item.id, *preferred())
    )
    order = [func.greatest(changed, Holding.created_at).desc(), Item.id]
    if p.order == "name":
        order.insert(0, func.lower(Item.name))
    elif p.order in {"period", "disclosed"}:
        day = Item.period_end if p.order == "period" else Item.disclosed_on
        order.insert(0, day.desc().nulls_last())
    elif p.q:
        order.insert(
            0,
            case(
                (func.lower(Item.name) == p.q.lower(), 0),
                (Item.name.icontains(p.q, autoescape=True), 1),
                else_=2,
            ),
        )
    rows = await db.execute(
        listed_versions(owner)
        .where(Holding.id.in_(chosen))
        .order_by(*order)
        .limit(p.limit)
        .offset(offset)
    )
    return ShelfWindow(
        overall=stats[0],
        years=sorted(stats[1] or [], reverse=True),
        unconfirmed=stats[2],
        counts=dict(zip(groups, stats[3:], strict=True)),
        total=total,
        next_cursor=cursor,
    ), rows.tuples().all()
