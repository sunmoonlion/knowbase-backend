"""Only approved descriptions travel with an exact, held version. No execution grant."""

# Exported imports
import hashlib
import json
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

# Holding wire model
Digest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
Subject = Annotated[str, Field(min_length=1, max_length=512, pattern=r"^\S+$")]
Description = Annotated[str, Field(pattern=r"\S", max_length=20000)]
Kind = Literal["tool", "expert"]
Source = Literal["author", "market"]


class Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Reference(Closed):
    method_id: UUID
    version: int = Field(strict=True, ge=1, le=2147483647)
    digest: Digest
    kind: Kind


class DescriptionFields(Closed):
    title: Description
    purpose: Description
    inputs: list[Description] = Field(max_length=100)
    outputs: list[Description] = Field(max_length=100)
    conditions: list[Description] = Field(max_length=60)


class HoldingNotice(Reference, DescriptionFields):
    operation: UUID
    subject: Subject
    author: Subject
    proof: Digest
    issued_at: AwareDatetime


class HoldingReceipt(Reference):
    operation: UUID
    holding_id: UUID
    origin_id: UUID
    proof: Digest
    payload_sha256: Digest
    conflict: bool = Field(strict=True)


def fingerprint(document: object) -> str:
    encoded = json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


# Personal web views
class MethodSummary(Reference):
    title: Description
    purpose: Description
    id: UUID
    sources: list[Source]
    updated_at: AwareDatetime
    conflict: bool
    eligibility: Literal["unverified"] = "unverified"


class HeldMethod(MethodSummary, DescriptionFields):
    pass


class MethodPage(Closed):
    items: list[MethodSummary]
    total: int
    next_cursor: str | None
