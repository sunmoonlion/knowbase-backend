"""Compare the exact source row in its original and table revision."""

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import Select, and_, exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import ForbiddenError, NotFoundError
from app.domain.chart_of_accounts import CHART, CHART_VERSION, standard_unit
from app.domain.personal_table import TableRow
from app.domain.security import Principal
from app.domain.statement_mapping import proposed_code
from app.domain.statement_meaning import Trace
from app.domain.user_facts import Consolidation, RawFact, StandardFact
from app.domain.user_library import PUBLIC_OWNER
from app.infrastructure.models.user_data import ApprovedReading
from app.infrastructure.models.user_data import UserDataFact as Standard
from app.infrastructure.models.user_data import UserDataFactRaw as Raw
from app.infrastructure.models.user_data import UserDataItem as Item
from app.infrastructure.models.user_data import UserDataRendition as Table
from app.infrastructure.models.user_data import UserDataVersion as Version
from app.infrastructure.repositories.personal_table import table_row
from app.infrastructure.repositories.standard_meanings import links, traces


class Filters(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    meaning: UUID | None = None
    material: UUID | None = None
    version: int | None = Field(None, ge=1, le=2147483647)
    edition: int | None = Field(None, ge=1, le=2147483647)
    name: str | None = Field(None, min_length=1, max_length=200)
    label: str | None = Field(None, min_length=1, max_length=200)
    period: date | None = None
    scope: Consolidation | None = None
    issue: (
        Literal[
            "source",
            "position",
            "scope",
            "unmapped",
            "period",
            "unit",
            "currency",
            "range",
            "ambiguous",
            "meaning",
        ]
        | None
    ) = None
    status: Literal["pending", "mapped", "all"] = "pending"
    limit: int = Field(20, ge=1, le=50)
    offset: int = Field(0, ge=0, le=2147483647)

    @model_validator(mode="after")
    def coherent(self) -> Self:
        if (self.version and not self.material) or (self.edition and not self.version):
            raise ValueError("Specify the material and version")
        if self.issue and self.status == "mapped":
            raise ValueError("Choose an unresolved field to filter by reason")
        return self


class Account(BaseModel):
    code: str
    name: str
    unit: str
    revision: int = CHART_VERSION

    @classmethod
    def from_code(cls, code: str) -> Self:
        return cls(code=code, name=CHART[code].name, unit=standard_unit(code))


class FieldResult(BaseModel):
    id: UUID
    code: str
    label: str
    unit: str | None
    value: str
    currency: str
    rule: str
    chart: int
    meaning: Trace | None
    rows: list[int]


class FieldRow(BaseModel):
    material: UUID
    name: str
    version: int
    edition: int
    table_digest: str
    mapping: str | None
    raw: TableRow
    results: list[FieldResult]


class FieldPage(BaseModel):
    rows: list[FieldRow]
    more: bool


class Comparison(BaseModel):
    field: FieldRow
    subject: str | None
    document: str | None
    disclosed: date | None
    original_digest: str
    processor: str
    proposal: Account | None
    other_sources: list[FieldRow]
    more: bool
    operands: list[TableRow]


@dataclass(frozen=True)
class Evidence:
    raw: Raw
    table: Table
    item: Item
    version: Version


def source_row(raw: Raw) -> RawFact:
    return RawFact(
        label=raw.label,
        value=raw.value,
        unit=raw.unit,
        currency=raw.currency,
        period_end=raw.period_end,
        duration=raw.duration,
        consolidation=raw.consolidation,
        statement_label=raw.statement_label,
        page=raw.page,
        row_no=raw.row_no,
        sheet=raw.sheet,
        cell=raw.cell,
        unit_source=raw.unit_source or "missing",
        label_parts=tuple(
            (int(p), int(n), str(label)) for p, n, label in raw.label_parts or []
        ),
    )


async def stored_rows(
    db: AsyncSession, table: Table, item: Item, version: Version
) -> tuple[list[RawFact], dict[int, str]]:
    records = (
        await db.scalars(
            select(Raw)
            .where(
                Raw.rendition_id == table.id,
                Raw.item_id == item.id,
                Raw.version_no == version.version_no,
            )
            .order_by(Raw.ordinal)
            .with_for_update(read=True)
        )
    ).all()
    if len(records) != table.detail.get("raw_rows") or any(
        r.ordinal != i for i, r in enumerate(records)
    ):
        return [], {}
    return [source_row(r) for r in records], {
        r.ordinal: r.mapping_issue for r in records if r.mapping_issue
    }


async def stored_values(
    db: AsyncSession, table: Table, item: Item, version: Version
) -> list[StandardFact]:
    stored = (
        await db.scalars(
            select(Standard)
            .where(
                Standard.rendition_id == table.id,
                Standard.item_id == item.id,
                Standard.version_no == version.version_no,
                Standard.subject_code == item.subject_code,
            )
            .with_for_update(read=True)
        )
    ).all()
    if len(stored) != table.detail.get("standard_rows"):
        return []
    return [
        StandardFact(
            v.code,
            v.value,
            v.period_end,
            v.duration,
            v.consolidation,
            tuple(v.derived_from),
            v.rule,
            v.currency,
            v.page,
        )
        for v in stored
    ]


def readable(actor: Principal) -> Select[tuple[Raw, Table, Item, Version]]:
    if actor.roles not in (("knowbase.intake",), ("knowbase.standards",)):
        raise ForbiddenError()
    # Staff assignments confer no right to a private upload or collected document.
    return (
        select(Raw, Table, Item, Version)
        .select_from(Raw)
        .join(Table, Table.id == Raw.rendition_id)
        .join(ApprovedReading, ApprovedReading.rendition_id == Table.id)
        .join(Version, Version.id == Table.version_id)
        .join(Item, Item.id == Version.item_id)
        .where(
            Item.id == Raw.item_id,
            Version.version_no == Raw.version_no,
            Table.kind == "table",
            Table.status == "ready",
            Table.sha256.is_not(None),
            Item.content_origin == "disclosure",
            Item.owner_subject == PUBLIC_OWNER,
            Item.disabled_at.is_(None),
            Item.purged_at.is_(None),
            Item.deleted_at.is_(None),
        )
        .with_for_update(of=Item, read=True)
    )


async def source(db: AsyncSession, actor: Principal, key: UUID) -> Evidence:
    row = (await db.execute(readable(actor).where(Raw.id == key))).one_or_none()
    if row is None:
        raise NotFoundError()
    return Evidence(*row._tuple())


async def _page(db: AsyncSession, found: Sequence[Evidence]) -> list[FieldRow]:
    if not found:
        return []
    mapped: dict[tuple[UUID, int], list[FieldResult]] = defaultdict(list)
    # Ordinals are local to one table. Two equal values do not identify a source.
    values = await db.execute(
        select(Raw.ordinal, Standard)
        .select_from(Raw)
        .join(
            Standard,
            and_(
                Standard.rendition_id == Raw.rendition_id,
                Standard.item_id == Raw.item_id,
                Standard.version_no == Raw.version_no,
                Standard.derived_from.contains(func.to_jsonb(Raw.ordinal)),
            ),
        )
        .where(Raw.id.in_([m.raw.id for m in found]))
        .order_by(Standard.code, Standard.id)
    )
    records = values.all()
    meanings = await traces(db, {v.rule for _, v in records})
    for index, result in records:
        known = result.chart_version == CHART_VERSION and result.code in CHART
        value = FieldResult(
            id=result.id,
            code=result.code,
            label=CHART[result.code].name if known else result.code,
            unit=standard_unit(result.code) if known else None,
            value=format(result.value, "f"),
            currency=result.currency,
            rule=result.rule,
            chart=result.chart_version,
            meaning=meanings.get(result.rule),
            rows=[n + 1 for n in result.derived_from],
        )
        mapped[result.rendition_id, index].append(value)
    return [
        FieldRow(
            material=m.item.id,
            name=m.item.name,
            version=m.version.version_no,
            edition=m.table.rendition_no,
            table_digest=m.table.sha256 or "",
            mapping=m.table.detail.get("mapping_rule"),
            raw=table_row(m.raw, m.raw.ordinal + 1),
            results=mapped[m.table.id, m.raw.ordinal],
        )
        for m in found
    ]


async def fields(db: AsyncSession, actor: Principal, q: Filters) -> FieldPage:
    query = readable(actor)
    if q.meaning:
        if actor.roles != ("knowbase.standards",):
            raise ForbiddenError()
        refs = links([q.meaning])
        query = query.where(
            Raw.id.in_(select(refs.c.origin))
            | exists(
                select(Standard.id).where(
                    Standard.rendition_id == Raw.rendition_id,
                    Standard.item_id == Raw.item_id,
                    Standard.version_no == Raw.version_no,
                    Standard.derived_from.contains(func.to_jsonb(Raw.ordinal)),
                    Standard.rule.in_(select(refs.c.rule)),
                )
            )
        )
    if q.material:
        query = query.where(Item.id == q.material)
    if q.version:
        query = query.where(Version.version_no == q.version)
    elif not q.meaning:
        query = query.where(Version.version_no == Item.current_version)
    if q.edition:
        query = query.where(Table.rendition_no == q.edition)
    elif not q.meaning:
        query = query.where(ApprovedReading.current)
    if q.name:
        query = query.where(Item.name.icontains(q.name, autoescape=True))
    if q.label:
        query = query.where(Raw.label.icontains(q.label, autoescape=True))
    if q.period:
        query = query.where(Raw.period_end == q.period)
    if q.scope:
        query = query.where(Raw.consolidation == q.scope)
    if q.issue:
        query = query.where(Raw.mapping_issue == q.issue)
    elif q.status == "pending":
        query = query.where(Raw.mapping_issue.is_not(None))
    elif q.status == "mapped":
        query = query.where(
            exists(
                select(Standard.id).where(
                    Standard.rendition_id == Raw.rendition_id,
                    Standard.derived_from.contains(func.to_jsonb(Raw.ordinal)),
                )
            )
        )
    data = await db.execute(
        query.order_by(Table.created_at.desc(), Table.id, Raw.ordinal)
        .offset(q.offset)
        .limit(q.limit + 1)
    )
    rows = [Evidence(*row._tuple()) for row in data]
    return FieldPage(rows=await _page(db, rows[: q.limit]), more=len(rows) > q.limit)


async def compare(db: AsyncSession, actor: Principal, key: UUID) -> Comparison:
    match = await source(db, actor, key)
    row = match.raw
    [field] = await _page(db, [match])
    proposed = proposed_code(source_row(row))
    involved = {n - 1 for result in field.results for n in result.rows}
    others = []
    if (
        match.item.subject_code
        and row.period_end
        and row.duration
        and row.consolidation
    ):
        query = (
            readable(actor)
            .where(
                Item.subject_code == match.item.subject_code,
                Version.id != match.version.id,
                ApprovedReading.current,
                Raw.period_end == row.period_end,
                Raw.duration == row.duration,
                Raw.consolidation == row.consolidation,
                Raw.statement_label == row.statement_label,
                Raw.label == row.label,
            )
            .order_by(Table.created_at.desc(), Table.id, Raw.ordinal)
            .limit(11)
        )
        others = [Evidence(*r._tuple()) for r in await db.execute(query)]
    operands = await db.scalars(
        select(Raw)
        .where(Raw.rendition_id == match.table.id, Raw.ordinal.in_(involved))
        .order_by(Raw.ordinal)
    )
    return Comparison(
        field=field,
        subject=match.item.subject_code,
        document=match.item.doc_type,
        disclosed=match.version.disclosed_on,
        original_digest=match.version.sha256,
        processor=match.table.processor_version,
        proposal=Account.from_code(proposed) if proposed else None,
        other_sources=await _page(db, others[:10]),
        more=len(others) > 10,
        operands=[table_row(r, r.ordinal + 1) for r in operands],
    )
