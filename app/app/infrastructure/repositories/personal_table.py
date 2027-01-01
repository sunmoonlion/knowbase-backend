"""只查本人所选版的一份表格。禁止将空范围交给全市场查询。"""

from uuid import UUID

from sqlalchemy import func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.chart_of_accounts import CHART, CHART_VERSION, standard_unit
from app.domain.library_search import ListedEntry
from app.domain.personal_table import TablePage, TableRow, TableWindow
from app.domain.statement_quality import recorded_checks
from app.domain.user_data import conflict, not_found
from app.domain.user_facts import UNIT_FACTORS
from app.infrastructure.models.user_data import ApprovedReading
from app.infrastructure.models.user_data import UserDataFact as Standard
from app.infrastructure.models.user_data import UserDataFactRaw as Raw
from app.infrastructure.models.user_data import UserDataRendition as Rendition
from app.infrastructure.repositories.library_search import page_window
from app.infrastructure.repositories.restrictions import permitted_reading
from app.infrastructure.repositories.standard_meanings import traces


def table_row(row: Raw | Standard, number: int) -> TableRow:
    result = TableRow(
        id=row.id,
        number=number,
        label=row.label if isinstance(row, Raw) else row.code,
        value=format(row.value, "f") if row.value is not None else None,
        unit=None,
        unit_verified=False,
        currency=row.currency,
        period_end=row.period_end,
        duration=row.duration,
        consolidation=row.consolidation,
        page=row.page,
    )
    if isinstance(row, Raw):
        result.unit = row.unit
        result.unit_source = row.unit_source
        result.mapping_issue = row.mapping_issue
        result.label_parts = tuple(
            (int(p), int(n), str(text)) for p, n, text in row.label_parts or []
        )
        result.unit_verified = (
            row.unit_source in ("statement_page", "row")
            and (row.unit in UNIT_FACTORS or row.unit in ("元/股", "股", "%"))
            and row.currency != "XXX"
            and row.mapping_issue != "unit"
        )
        result.statement_label = row.statement_label
        result.sheet = row.sheet
        result.row_no = row.row_no
        result.cell = row.cell
    else:
        result.chart_version = row.chart_version
        result.rule = row.rule
        result.code = row.code
        if row.chart_version == CHART_VERSION and row.code in CHART:
            result.label = CHART[row.code].name
            result.unit = standard_unit(row.code)
            result.unit_verified = True
    return result


async def query(db: AsyncSession, entry: ListedEntry, q: TableWindow) -> TablePage:
    await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    item = UUID(entry.material.id)
    version = entry.version
    pin = await db.scalar(
        select(Rendition)
        .join(ApprovedReading)
        .where(
            Rendition.version_id == UUID(version.id),
            permitted_reading(),
            Rendition.kind == "table",
            Rendition.status == "ready",
            Rendition.rendition_no == q.rendition_no,
        )
    )
    if not pin:
        raise not_found("rendition")
    if pin.sha256 != q.table_sha256:
        raise conflict("sha256_mismatch", "wrong table revision")

    def scope(model: type[Standard] | type[Raw]):
        return (
            model.rendition_id == pin.id,
            model.item_id == item,
            model.version_no == version.version_no,
        )

    if q.layer == "raw":
        model = Raw
        ordinal = Raw.ordinal + 1
        label = Raw.label
    else:
        model = Standard
        # 标准行可由多行合成。先对整个修订编号，再做查询，避免换排序改变出处。
        ordinal = func.row_number().over(
            order_by=(
                Standard.code,
                Standard.period_end,
                Standard.duration,
                Standard.consolidation,
                Standard.id,
            )
        )
        label = Standard.code
    numbered = select(model.id, ordinal.label("number")).where(*scope(model)).subquery()
    stmt = select(model, numbered.c.number).join(numbered, numbered.c.id == model.id)
    scanned = await db.scalar(select(func.count()).select_from(numbered)) or 0
    indices = []
    if q.source_of:
        indices = await db.scalar(
            select(Standard.derived_from).where(
                *scope(Standard), Standard.id == q.source_of
            )
        )
        if not indices or not all(type(i) is int and 0 <= i < scanned for i in indices):
            raise not_found("fact")
        stmt = stmt.where(Raw.ordinal.in_(set(indices)))
    if q.field:
        match = label.icontains(q.field, autoescape=True)
        if model is Standard:
            codes = [
                code
                for code, desc in CHART.items()
                if q.field.casefold() in desc.name.casefold()
            ]
            match = or_(
                match,
                (Standard.chart_version == CHART_VERSION) & Standard.code.in_(codes),
            )
        stmt = stmt.where(match)
    if q.period_from:
        stmt = stmt.where(model.period_end >= q.period_from)
    if q.period_to:
        stmt = stmt.where(model.period_end <= q.period_to)
    total = await db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    if q.source_of and total != len(set(indices)):
        raise not_found("fact")
    holding = entry.holding.id
    offset, cursor = page_window(
        [
            holding,
            version.id,
            str(pin.id),
            q.model_dump(mode="json", exclude={"cursor"}),
        ],
        total,
        q.limit,
        q.cursor,
    )
    key = {
        "number": numbered.c.number,
        "value": model.value,
        "period": model.period_end,
        "field": label,
    }[q.order]
    direction = key.desc() if q.descending else key.asc()
    rows = await db.execute(
        stmt.order_by(direction.nulls_last(), numbered.c.number)
        .offset(offset)
        .limit(q.limit)
    )
    results = [table_row(row, n) for row, n in rows]
    meanings = await traces(db, {r.rule for r in results if r.rule})
    for result in results:
        if result.rule:
            result.meaning = meanings.get(result.rule)
    checks = recorded_checks(pin.detail)
    return TablePage(
        holding_id=UUID(holding),
        version_no=version.version_no,
        sha256=version.sha256,
        rendition_no=pin.rendition_no,
        table_sha256=q.table_sha256,
        processor_version=pin.processor_version,
        quality_passed=pin.detail.get("quality_passed") if checks else None,
        checks=checks,
        source_of=q.source_of,
        layer=q.layer,
        rows=results,
        scanned=scanned,
        total=total,
        offset=offset,
        next_cursor=cursor,
    )
