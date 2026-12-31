"""The KnowFeed upload queue and read-only progress contract."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

Kind = Literal["text", "pages", "table"]


class PendingProcessingRead(BaseModel):
    owner: str
    material_id: str
    version_no: int


class ProcessingOrder(PendingProcessingRead):
    model_config = ConfigDict(extra="forbid")

    owner: str = Field(min_length=1, max_length=255)
    material_id: str = Field(min_length=1, max_length=64)
    version_no: int = Field(ge=1)
    operation: UUID
    kind: Kind
    rule: str = Field(min_length=1, max_length=40)


class ProcessingProgress(ProcessingOrder):
    status: Literal["queued", "unconfirmed", "withdrawn", "failed", "ready"]


PDF_TEXT_VERSION = "pdf-text-1"
PAGES_VERSION = "pages-pdfplumber-1"
FACTS_VERSION = "periodic-statements-4"
TEXT_VERSION = "text-1"


def processing_rules(media: str) -> dict[Kind, str]:
    base = media.partition(";")[0].strip().lower()
    if base == "application/pdf":
        return {
            "pages": PAGES_VERSION,
            "text": PDF_TEXT_VERSION,
            "table": FACTS_VERSION,
        }
    if base in (
        "text/plain",
        "text/markdown",
        "text/html",
        "application/xhtml+xml",
        "text/csv",
    ):
        return {"text": TEXT_VERSION}
    return {}
