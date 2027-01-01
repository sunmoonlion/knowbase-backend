"""知识按有效依据筛选后按资料分页。方法与知识共用游标失效规则。"""

import hashlib
import json
from uuid import UUID

from sqlalchemy import (
    ColumnElement,
    Integer,
    Select,
    and_,
    case,
    cast,
    distinct,
    exists,
    extract,
    func,
    or_,
    select,
    text,
    true,
    tuple_,
)
from sqlalchemy.dialects.postgresql import JSONB, aggregate_order_by, array
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.application.errors.exceptions import ConcurrencyConflictError, NotFoundError
from app.domain.attribute_rules import Predicate
from app.domain.classification import Catalog, Condition, Filter
from app.domain.document_dimensions import filter_fields
from app.domain.library_search import READING_KINDS, ShelfQuery, ShelfWindow
from app.domain.user_data import conflict, refused
from app.domain.user_library import BASES, CATEGORY_OF_BASIS
from app.domain.vocabulary import (
    DOC_CLASSES,
    DOC_TYPES,
    PERIODIC,
    TOPICS,
    class_of,
)
from app.infrastructure.models.classification import IndustryImport
from app.infrastructure.models.library_folders import FolderMember, LibraryFolder
from app.infrastructure.models.user_data import ApprovedReading
from app.infrastructure.models.user_data import UserDataHolding as Holding
from app.infrastructure.models.user_data import UserDataItem as Item
from app.infrastructure.models.user_data import UserDataMaterialLog as Review
from app.infrastructure.models.user_data import UserDataRendition as Rendition
from app.infrastructure.models.user_data import UserDataUse as Use
from app.infrastructure.models.user_data import UserDataVersion as Version
from app.infrastructure.repositories.classification import catalog
from app.infrastructure.repositories.restrictions import permitted_reading, usable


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


async def lock_materials(
    session: AsyncSession, subject: str, pins: list[tuple[UUID, int]]
):
    """目录和应用展示按相同次序锁资料、版本与当前人的有效取得依据。"""
    keys = sorted({k for k, _ in pins})
    items = list(
        await session.scalars(
            select(Item.id)
            .where(
                Item.id.in_(keys), Item.disabled_at.is_(None), Item.purged_at.is_(None)
            )
            .order_by(Item.id)
            .with_for_update()
        )
    )
    return (
        await session.execute(
            select(Version.item_id, Version.version_no, Version.sha256, Holding.id)
            .join(Holding, Holding.item_id == Version.item_id)
            .where(
                Version.item_id.in_(items),
                usable(Version.id),
                Holding.subject == subject,
                Holding.ended_at.is_(None),
                or_(
                    Holding.version_no.is_(None),
                    Holding.version_no == Version.version_no,
                ),
                tuple_(Version.item_id, Version.version_no).in_(pins),
            )
            .order_by(Version.item_id, Version.version_no, Holding.id)
            .with_for_update()
        )
    ).all()


def held_versions(
    owner: str, version_no: int | None = None
) -> Select[tuple[Item, Holding, Version]]:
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
            usable(Version.id),
            Item.disabled_at.is_(None),
            Item.purged_at.is_(None),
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
        .where(other.item_id == Item.id, covered, usable(other.id))
        .correlate(Item)
        .scalar_subquery()
    )
    tags = (
        select(func.array_agg(aggregate_order_by(Use.use, Use.created_at, Use.use)))
        .where(*_displayed(owner))
        .correlate(Item, Version)
        .scalar_subquery()
    )
    # 与选中的内容版同一次查询。卡片只列可打开的种类，具体修订到详情再取。
    readings = (
        select(func.array_agg(distinct(Rendition.kind)))
        .select_from(Rendition)
        .join(ApprovedReading)
        .where(
            permitted_reading(),
            ApprovedReading.current,
            Rendition.version_id == Version.id,
            Rendition.kind.in_(READING_KINDS),
            Rendition.status == "ready",
            Rendition.sha256.regexp_match("^[0-9a-f]{64}$"),
        )
        .correlate(Version)
        .scalar_subquery()
    )
    return held_versions(owner, version_no).add_columns(count, tags, readings)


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


def _attribute(test: Predicate) -> ColumnElement[bool]:
    match test.operator:
        case "substring":
            return Item.attributes[test.field].astext.icontains(
                test.value, autoescape=True
            )
        case "includes":
            return Item.attributes.contains({test.field: [test.value]})
        case "equal":
            return Item.attributes[test.field].astext == test.value


def classification_decision(
    current: Catalog, selected: Filter, *, method_groups: ColumnElement | None = None
) -> ColumnElement[bool]:
    if selected.revision != current.revision:
        raise conflict("classification_changed", "check the current classification")
    try:
        plan = current.plan(selected.choices)
    except ValueError as error:
        raise refused(
            "classification_invalid", "check classification filters"
        ) from error
    if method_groups is not None:
        if any(c.industries for c in plan.alternatives):
            raise refused("classification_invalid", "method has no research industry")
        return case(
            (
                method_groups.is_not(None),
                or_(*(_group(c, method_groups) for c in plan.alternatives)),
            )
        )
    return or_(*map(_classification, plan.alternatives))


def _classification(condition: Condition) -> ColumnElement[bool]:
    # SQL NULL preserves the same three outcomes as Catalog.decide through AND/OR.
    tests = []
    known = Item.classification_revision.is_not(None)
    if condition.industries:
        tests.append(
            case((known, func.coalesce(Item.industry.in_(condition.industries), False)))
        )
    if condition.unclassified or condition.services or condition.specialties:
        # The 0045 import attests only the research industry. No service
        # coverage was offered to that user until a published form was saved.
        imported = exists().where(IndustryImport.item_id == Item.id)
        reviewed = exists().where(
            Review.item_id == Item.id,
            Review.what == "description",
            Review.after["classification_revision"].as_integer().is_not(None),
        )
        verified = known & (~imported | reviewed)
        tests.append(case((verified, _group(condition, Item.affiliations.expression))))
    return and_(*tests)


def _group(condition: Condition, affiliations: ColumnElement) -> ColumnElement[bool]:
    if condition.unclassified:
        return affiliations == {}

    group = func.jsonb_each(affiliations).table_valued("key", "value")
    query = select(1).select_from(group)
    if condition.services:
        query = query.where(group.c.key.in_(condition.services))
    if condition.specialties:
        query = query.where(
            cast(group.c.value, JSONB).has_any(array(sorted(condition.specialties)))
        )
    return query.exists()


async def search(db: AsyncSession, owner: str, p: ShelfQuery):
    await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    base = held_versions(owner)
    category = case(CATEGORY_OF_BASIS, value=Holding.basis)
    year = extract(
        "year",
        case(
            (Item.doc_type.in_(tuple(PERIODIC)), Item.period_end),
            else_=Item.disclosed_on,
        ),
    ).cast(Integer)
    pending = Item.description_status == "unconfirmed"
    # 同一资料可有多项来源。不同来源不合并使用许可。
    stats = (
        await db.execute(
            base.with_only_columns(
                func.count(distinct(Item.id)),
                func.array_agg(distinct(year)).filter(year.is_not(None)),
                func.count(distinct(Item.id)).filter(
                    pending & (Item.owner_subject == owner)
                ),
                *(
                    func.count(distinct(Item.id)).filter(Holding.basis == basis)
                    for basis in BASES
                ),
            )
        )
    ).one()
    query = base
    if p.folder is not None:
        member = exists().where(
            FolderMember.subject == owner, FolderMember.item_id == Item.id
        )
        if p.folder == "unfiled":
            query = query.where(~member)
        else:
            found = await db.scalar(
                select(LibraryFolder.id).filter_by(subject=owner, id=p.folder)
            )
            if not found:
                raise NotFoundError()
            query = query.where(member.where(FolderMember.folder == p.folder))
    if p.category:
        query = query.where(category == p.category)
    if p.basis:
        query = query.where(Holding.basis == p.basis)
    if p.topic:
        query = query.where(Item.topics.contains([p.topic]))
    decision: ColumnElement[bool] = true()
    if p.classification or p.attributes:
        current = await catalog(db)
        if p.classification:
            decision = classification_decision(current, p.classification)
        try:
            if p.attributes:
                if p.attributes.revision != current.revision:
                    raise conflict(
                        "classification_changed", "check the current classification"
                    )
                tests = filter_fields(
                    current.definition.fields,
                    class_of(p.doc_type or p.doc_class),
                    p.attributes.values,
                )
                query = query.where(*map(_attribute, tests))
        except ValueError as error:
            raise refused(
                "classification_invalid", "check classification filters"
            ) from error
    if p.data_format:
        query = query.where(Item.data_format == p.data_format)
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
        query = query.where(pending, Item.owner_subject == owner)

    # 同一版多笔凭据撤回其一也会更换可用依据，不能只看资料总数或最新时间。
    changed = case(
        (Holding.version_no.is_(None), Item.updated_at), else_=Version.created_at
    )
    stamp = func.sum(
        func.hashtextextended(
            func.concat_ws(" ", Holding.id, Version.id, Holding.license, changed), 0
        )
    )
    total, uncertain, revision = (
        await db.execute(
            query.with_only_columns(
                func.count(distinct(Item.id)).filter(decision),
                func.count(distinct(Item.id)).filter(decision.is_(None)),
                stamp.filter(decision.is_not(False)),
            )
        )
    ).one()
    query = query.where(decision)
    offset, cursor = page_window(
        [
            owner,
            p.model_dump(mode="json", exclude={"cursor"}),
            str(revision),
            uncertain,
        ],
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
        classification_pending=uncertain,
        basis_counts=dict(zip(BASES, stats[3:], strict=True)),
        total=total,
        next_cursor=cursor,
    ), rows.tuples().all()
