"""The owner's current description, proposed classification and versioned review."""

from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.domain.user_library import Description


class DescriptionIn(BaseModel):
    """本人填的描述；整份替换。`confirm` 勾了才算用户确认过（参与解析）。"""

    model_config = ConfigDict(extra="forbid")

    subject: str | None = Field(default=None, max_length=64)
    doc_type: str | None = Field(default=None, max_length=32)
    period_start: date | None = None
    period_end: date | None = None
    disclosed_on: date | None = None
    # 词表第 2 版的几维（SDD 0049）：版本形态进键；事项、行业、语言、研报的几维只筛选
    edition: str = Field(default="full", max_length=16)
    topics: list[str] = Field(default_factory=list, max_length=12)
    industry: str | None = Field(default=None, max_length=16)
    classification_revision: int | None = Field(default=None, gt=0)
    service_industries: list[str] = Field(default_factory=list)
    specialties: list[str] = Field(default_factory=list)
    language: str | None = Field(default=None, max_length=8)
    confirm: bool = False
    data_format: str | None = Field(default=None, max_length=16)
    attributes: dict[str, object] = Field(default_factory=dict)

    def values(self) -> Description:
        return Description(
            subject=self.subject,
            doc_type=self.doc_type,
            period_start=self.period_start,
            period_end=self.period_end,
            disclosed_on=self.disclosed_on,
            data_format=self.data_format,
            edition=self.edition,
            topics=tuple(self.topics),
            industry=self.industry,
            classification_revision=self.classification_revision,
            service_industries=tuple(self.service_industries),
            specialties=tuple(self.specialties),
            language=self.language,
            attributes=dict(self.attributes),
        )


class Proposal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(strict=True, ge=1)
    revision: int = Field(strict=True, ge=0)
    description: DescriptionIn


class Approval(Proposal):
    operation: UUID
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    reason: str | None = Field(
        default=None, min_length=1, max_length=500, pattern=r"\S"
    )


class Difference(BaseModel):
    field: Literal[
        "doc_type", "subject", "period_start", "period_end", "edition", "disclosed_on"
    ]
    before: str | None
    after: str | None


class Comparison(BaseModel):
    material_id: UUID
    version: int
    revision: int
    digest: str
    differences: list[Difference]
    uses: int
    facts: int
    rule: str | None
    blocked: Literal["origin", "facts"] | None


class Receipt(Comparison):
    operation: UUID
    confirmed: bool
    reason: str | None
    decided_at: datetime
