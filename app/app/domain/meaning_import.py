"""A released dictionary is evidence for review, not a business definition."""

from collections import defaultdict
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.domain.semantic_catalog import Concept, Identifier, Source, fingerprint
from app.domain.semantic_index import Edition, Purpose

Digest = Annotated[str, Field(pattern="^[0-9a-f]{64}$")]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Origin(Model):
    source: Source
    revision: Edition
    purpose: Purpose
    scope: Literal["public", "personal", "organization"]
    title: str | None
    valid_until: datetime | None
    material: Digest
    release_id: str
    edition: Edition
    permission: Digest
    context: Digest


class Line(Model):
    code: Identifier
    replaces: Identifier | None = None
    digest: Digest | None = None


class Selection(Model):
    permission: Digest
    previous: UUID | None = None
    lines: tuple[Line, ...] = Field(default=(), max_length=500)


class Confirm(Model):
    operation: UUID
    selection: Selection
    preview: Digest


Status = Literal["eligible", "conflict", "duplicate", "missing", "linked"]


class Check(Model):
    code: Identifier
    replaces: Identifier | None
    label: str | None
    digest: Digest | None
    received: Digest | None
    status: Status
    original: UUID | None = None
    similar: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()


class Preview(Model):
    origin: Origin
    prior: UUID | None = None
    evidence: Digest
    digest: Digest
    rows: tuple[Check, ...]


class Receipt(Model):
    operation: UUID
    previous: UUID | None
    preview: Preview


class Batch(Model):
    context: Digest
    operation: UUID
    created_at: datetime
    source: Source
    revision: Edition
    purpose: Purpose


class Desk(Model):
    operation: UUID | None
    resolved: dict[Identifier, UUID]
    sources: list[Origin]
    recent: list[Batch]


def compare(
    selection: Selection,
    origin: Origin,
    entries: dict[str, Concept],
    existing: dict[str, UUID],
    lines: tuple[Line, ...],
) -> Preview:
    """Hold every copy when a code has divergent content."""
    names: dict[str, set[str]] = defaultdict(set)
    for code, concept in entries.items():
        for name in concept.labels():
            names[name].add(code)
    digests = {k: fingerprint(v.model_dump(mode="json")) for k, v in entries.items()}
    conflicts = {r.code for r in lines if r.digest and digests.get(r.code) != r.digest}
    seen: set[str] = set()
    rows: list[Check] = []
    for line in lines:
        key = line.code
        term = entries.get(key)
        others: set[str] = set()
        if term:
            for name in term.labels():
                others.update(names[name])
            others.discard(key)
        state: Status
        if not term:
            state = "missing"
        elif key in conflicts:
            state = "conflict"
        elif key in existing and selection.previous:
            state = "linked"
        elif key in existing or key in seen:
            state = "duplicate"
        else:
            state = "eligible"
        seen.add(key)
        rows.append(
            Check(
                code=key,
                replaces=line.replaces,
                label=term.label if term else None,
                aliases=term.aliases if term else (),
                digest=digests.get(key),
                received=line.digest,
                similar=tuple(sorted(others)),
                status=state,
                original=existing.get(key),
            )
        )
    digest = fingerprint(
        [
            selection.model_dump(mode="json"),
            origin.model_dump(mode="json"),
            [r.model_dump(mode="json") for r in rows],
        ]
    )
    # The same material, even in a different order, is one import.
    evidence = fingerprint(
        sorted((r.code, r.replaces or "", r.received or r.digest or "") for r in rows)
    )
    return Preview(origin=origin, evidence=evidence, digest=digest, rows=tuple(rows))
