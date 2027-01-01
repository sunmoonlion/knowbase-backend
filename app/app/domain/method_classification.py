"""KnowLab maintains descriptions of the author's exact personal version."""

from uuid import UUID

from pydantic import Field

from app.domain.classification import IndustryCode, Record, SpecialtyCode


class ClassificationEdit(Record):
    operation: UUID
    expected_revision: int = Field(strict=True, ge=0)
    classification_revision: int = Field(strict=True, gt=0)
    service_industries: tuple[IndustryCode, ...]
    specialties: tuple[SpecialtyCode, ...]


class AuthorEdit(ClassificationEdit):
    payload_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")


class MethodAssignment(Record):
    revision: int = Field(strict=True, gt=0)
    classification_revision: int = Field(strict=True, gt=0)
    affiliations: dict[IndustryCode, tuple[SpecialtyCode, ...]]
    paths: tuple[str, ...]


class AuthorView(Record):
    author_operation: UUID
    payload_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    operation: UUID | None
    assignment: MethodAssignment | None
