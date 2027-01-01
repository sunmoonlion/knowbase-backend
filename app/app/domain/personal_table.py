"""个人表格固定到同一凭据、内容及加工修订，原样行序独立于排序和分页。"""

from datetime import date
from typing import Literal, Self
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.statement_meaning import Trace
from app.domain.statement_quality import Check


class TableWindow(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    sha256: str = Field(pattern="^[0-9a-f]{64}$")
    rendition_no: int = Field(ge=1, le=2147483647, strict=True)
    table_sha256: str = Field(pattern="^[0-9a-f]{64}$")
    layer: Literal["raw", "standard"] = "standard"
    source_of: UUID | None = None
    field: str = Field(default="", max_length=200)
    period_from: date | None = None
    period_to: date | None = None
    order: Literal["number", "value", "period", "field"] = "number"
    descending: bool = Field(False, strict=True)
    limit: int = Field(20, ge=1, le=50, strict=True)
    cursor: str | None = Field(None, min_length=1, max_length=100)

    @model_validator(mode="after")
    def scope(self) -> Self:
        if self.period_from and self.period_to and self.period_from > self.period_to:
            raise ValueError("invalid period")
        if self.source_of and (
            self.layer != "raw" or self.field or self.period_from or self.period_to
        ):
            raise ValueError("a trace must cover every source row")
        return self


class TableRow(BaseModel):
    id: UUID
    number: int
    label: str
    code: str | None = None
    value: str | None
    unit: str | None
    unit_verified: bool
    unit_source: str | None = None
    mapping_issue: str | None = None
    label_parts: tuple[tuple[int, int, str], ...] = ()
    currency: str
    period_end: date | None
    duration: str | None
    consolidation: str | None
    page: int | None
    row_no: int | None = None
    statement_label: str | None = None
    sheet: str | None = None
    cell: str | None = None
    rule: str | None = None
    chart_version: int | None = None
    meaning: Trace | None = None


class TablePage(BaseModel):
    read_id: UUID = Field(default_factory=uuid4)
    holding_id: UUID
    version_no: int
    sha256: str
    rendition_no: int
    table_sha256: str
    processor_version: str
    quality_passed: bool | None
    checks: list[Check]
    layer: Literal["raw", "standard"]
    source_of: UUID | None
    rows: list[TableRow]
    offset: int
    scanned: int
    total: int
    next_cursor: str | None

    def evidence(self, q: TableWindow) -> dict[str, object]:
        return {
            "kind": "facts",
            "layer": self.layer,
            "holding": str(self.holding_id),
            "rendition": {
                "kind": "table",
                "rendition_no": self.rendition_no,
                "sha256": self.table_sha256,
            },
            "source_of": str(q.source_of) if q.source_of else None,
            "scanned": self.scanned,
            "filtered": bool(q.field or q.period_from or q.period_to or q.source_of),
            "returned": [row.number for row in self.rows],
            "ids": [str(row.id) for row in self.rows],
        }
