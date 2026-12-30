"""Read pinned versions without evaluating markup or formulas."""

import io
import re
from decimal import Decimal
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field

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
    sheet: int = Field(0, ge=0, lt=50)
    seek: int | None = Field(None, ge=1)
    term: str = Field("", max_length=128)
    field: int | None = Field(None, ge=0, lt=200)
    sort: int | None = Field(None, ge=0, lt=200)
    descending: bool = False
    offset: int = Field(0, ge=0, le=100000)
    limit: int = Field(20, ge=1, le=50)


class ReadingRow(BaseModel):
    number: int
    values: list[str | None]


class ReadingPage(BaseModel):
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


def reading_page(
    version: ContentVersion, content: bytes | TextReading | list[Page], q: ReadWindow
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
        if not table and not media.startswith("text/"):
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
    if isinstance(content, bytes) and len(content) > 8 * 1024 * 1024:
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
        for sheets, _, source in sheets_of(media, content, index=q.sheet):
            names = sheets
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
            break
        else:
            raise refused("unknown_sheet", "unknown sheet")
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
    if q.term:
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
        if (
            q.offset
            or q.sort is not None
            or q.descending
            or q.term
            or q.field is not None
        ):
            raise refused("locator_invalid", "open a position without filters")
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
        offset=offset,
        version_no=version.version_no,
        sha256=version.sha256,
        kind="pages" if paged else "table" if table else "lines",
        rendition=q.rendition,
        sheets=names,
        sheet=q.sheet,
        columns=columns,
        rows=result,
        scanned=scanned,
        total=len(rows),
    )
