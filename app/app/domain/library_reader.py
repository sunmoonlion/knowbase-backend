"""Read pinned versions without evaluating markup or formulas."""

import io
import re
from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.reading_index import unavailable_index
from app.domain.table_format import Row, sheets_of
from app.domain.user_data import UserDataError, conflict, refused
from app.domain.user_library import ContentVersion
from app.domain.user_readings import Page, TextReading, pages_digest, text_digest


class ReadingPin(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Literal["pages", "text"]
    rendition_no: int = Field(ge=1, le=2147483647)
    sha256: str = Field(pattern="^[0-9a-f]{64}$")


class ReadWindow(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    sha256: str = Field(pattern="^[0-9a-f]{64}$")
    rendition: ReadingPin | None = None
    sheet: int = Field(default=0, ge=0, lt=50)
    seek: int | None = Field(default=None, ge=1)
    search_id: UUID | None = Field(default=None, strict=False)
    term: str = Field(default="", max_length=128)
    field: int | None = Field(default=None, ge=0, lt=200)
    sort: int | None = Field(default=None, ge=0, lt=200)
    descending: bool = False
    offset: int = Field(default=0, ge=0, le=100000)
    limit: int = Field(default=20, ge=1, le=50)

    @model_validator(mode="after")
    def position_without_filters(self) -> "ReadWindow":
        if self.seek is not None and (
            self.offset
            or self.sort is not None
            or self.descending
            or self.term
            or self.field is not None
            or self.search_id
        ):
            raise ValueError("open a position without filters")
        return self


class SearchReceipt(BaseModel):
    rendition: ReadingPin | None
    index: UUID
    offset: int
    total: int
    scanned: int
    returned: list[int]


def covered_text(content: bytes | TextReading | list[Page], body: str) -> bool:
    if isinstance(content, TextReading):
        return content.body == body
    if isinstance(content, bytes):
        try:
            return content.decode("utf-8-sig").strip() == body.strip()
        except UnicodeError:
            return False
    # Only locate pages whose complete text occurs in the approved body, in order.
    cursor = 0
    for page in content:
        start = body.find(page.text, cursor)
        if start < 0:
            return False
        cursor = start + len(page.text)
    return True


class MemberPin(BaseModel):
    id: UUID
    fact: UUID
    observed_at: datetime
    empty: bool
    corrected: bool


class MemberSet(BaseModel):
    value_column: int = Field(ge=0, lt=200)
    unit_column: int = Field(ge=0, lt=200)
    kind: str
    label: str
    policy: str
    digest: str
    total: int
    omitted: int
    empty: int
    first: datetime
    last: datetime


class ReadingRow(BaseModel):
    member: MemberPin | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    number: int
    values: list[str | None]


class ReadingPage(BaseModel):
    members: MemberSet | Literal["pending"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    read_id: UUID = Field(default_factory=uuid4)
    offset: int
    version_no: int
    sha256: str
    rendition: ReadingPin | None
    kind: Literal["lines", "table", "pages"]
    sheets: list[str]
    sheet: int
    columns: list[str]
    rows: list[ReadingRow]
    scanned: int
    total: int

    def evidence(self, query: ReadWindow) -> dict[str, object]:
        # Only positions and coverage. No keywords, raw values or private column labels.
        return {
            "kind": self.kind,
            "rendition": self.rendition.model_dump() if self.rendition else None,
            "sheet": self.sheet,
            "scanned": self.scanned,
            "filtered": bool(query.term),
            "field": query.field,
            "returned": [r.number for r in self.rows],
            **(
                {
                    "members": {
                        str(r.number): str(r.member.id) for r in self.rows if r.member
                    }
                }
                if isinstance(self.members, MemberSet)
                else {}
            ),
            "lengths": []
            if self.kind == "table"
            else [len(r.values[0] or "") for r in self.rows],
        }


def _order(rows: list[Row], field: int, descending: bool) -> list[Row]:
    present = []
    missing = []
    for row in rows:
        (present if (row[1][field] or "").strip() else missing).append(row)
    numeric = all(
        re.fullmatch(
            r"[+-]?(?:[0-9]+(?:[.][0-9]*)?|[.][0-9]+)", (r[1][field] or "").strip()
        )
        for r in present
    )
    # Stable sort keeps original row order on ties, including descending order.
    if numeric:
        present.sort(key=lambda r: Decimal(r[1][field] or ""), reverse=descending)
    else:
        present.sort(key=lambda r: (r[1][field] or "").casefold(), reverse=descending)
    return present + missing


def _too_large() -> UserDataError:
    return UserDataError(
        413, "reader_too_large", "use the original or a processed reading"
    )


def table_cells(
    media: str, content: bytes, sheet: int
) -> tuple[list[str], list[str], list[Row]]:
    """The steward and the reader must use the same original positions."""
    if len(content) > 8 * 1024 * 1024:
        raise _too_large()
    width = 0
    columns: list[str] = []
    rows: list[Row] = []
    for sheets, _, source in sheets_of(media, content, index=sheet):
        cells = characters = 0
        for number, values in source:
            cells += len(values)
            characters += sum(len(v or "") for v in values)
            width = max(width, len(values))
            if (
                width > 200
                or cells > 400000
                or characters > 8 * 1024 * 1024
                or any(len(v or "") > 32000 for v in values)
            ):
                raise _too_large()
            if number == 1:
                columns = [v or "" for v in values]
            else:
                if len(rows) >= 100000:
                    raise _too_large()
                rows.append((number, values))
        if width * len(rows) > 400000:
            raise _too_large()
        columns.extend([""] * (width - len(columns)))
        for _, values in rows:
            values.extend([""] * (width - len(values)))
        return sheets, columns, rows
    raise refused("unknown_sheet", "unknown sheet")


def original_readable(media_type: str) -> bool:
    media = media_type.split(";", 1)[0]
    return (
        media.startswith("text/")
        or media == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )


def reading_page(
    version: ContentVersion,
    content: bytes | TextReading | list[Page],
    q: ReadWindow,
    match: bool | SearchReceipt | None = None,
) -> ReadingPage:
    table = False
    paged = False
    if isinstance(content, bytes):
        if q.rendition is not None:
            raise refused("reading_unavailable", "expected a rendition")
        media = version.media_type.split(";", 1)[0]
        table = media in (
            "text/csv",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        if not original_readable(media):
            raise refused("reading_unavailable", "source needs a different reading")
    else:
        pin = q.rendition
        paged = isinstance(content, list)
        digest = (
            pages_digest(content) if isinstance(content, list) else text_digest(content)
        )
        if pin is None or paged != (pin.kind == "pages") or digest != pin.sha256:
            raise UserDataError(
                503, "storage_mismatch", "stored rendition does not match"
            )
        if isinstance(content, TextReading):
            content = content.body.encode("utf-8")
        media = "text/plain"
    if not table and q.term and not q.search_id:
        raise refused("search_id_required", "supply a text search identifier")
    if not table and isinstance(content, bytes) and len(content) > 8 * 1024 * 1024:
        raise _too_large()
    names = [""]
    columns: list[str] = []
    rows: list[Row] = []
    width = 0
    if not isinstance(content, bytes):
        if q.sheet:
            raise refused("unknown_sheet", "text is not a workbook")
        rows = [(p.number, [p.text]) for p in content]
    elif table:
        names, columns, rows = table_cells(media, content, q.sheet)
        width = len(columns)
    elif media.startswith("text/") and not q.sheet:
        try:
            for number, line in enumerate(
                io.TextIOWrapper(io.BytesIO(content), encoding="utf-8-sig"), 1
            ):
                if number > 100000 or len(line) > 32000:
                    raise _too_large()
                rows.append((number, [line.rstrip("\n")]))
        except UnicodeError:
            raise refused("format_unreadable", "unreadable text") from None
    else:
        raise refused("reading_unavailable", "source needs a different reading")
    if any(i is not None and i >= width for i in (q.sort, q.field)):
        raise refused("unknown_column", "unknown column")
    scanned = len(rows)
    if isinstance(match, SearchReceipt):
        positions = {n: v for n, v in rows}
        if (
            table
            or scanned != match.scanned
            or any(n not in positions for n in match.returned)
        ):
            raise conflict("locator_changed", "original positions unavailable")
        rows = [(n, positions[n]) for n in match.returned]
    elif q.term:
        if not table and match is None:
            raise unavailable_index()
        if match is False:
            rows = []
        needle = q.term.casefold()
        rows = [
            (n, v)
            for n, v in rows
            if any(
                needle in (cell or "").casefold()
                for cell in (v if q.field is None else [v[q.field]])
            )
        ]
    if q.sort is not None:
        rows = _order(rows, q.sort, q.descending)
    elif q.descending:
        rows.reverse()
    offset = q.offset
    if q.seek is not None:
        found = next(
            (i for i, (number, _) in enumerate(rows) if number == q.seek), None
        )
        if found is None:
            raise conflict("locator_changed", "original position unavailable")
        offset = found // q.limit * q.limit
    result = [
        ReadingRow(number=n, values=v) for n, v in rows[offset : offset + q.limit]
    ]
    if sum(len(v or "") for r in result for v in r.values) > 512000:
        raise _too_large()
    return ReadingPage(
        read_id=q.search_id or uuid4(),
        offset=match.offset if isinstance(match, SearchReceipt) else offset,
        version_no=version.version_no,
        sha256=version.sha256,
        kind="pages" if paged else "table" if table else "lines",
        rendition=q.rendition,
        sheets=names,
        sheet=q.sheet,
        columns=columns,
        rows=result,
        scanned=scanned,
        total=match.total if isinstance(match, SearchReceipt) else len(rows),
    )
