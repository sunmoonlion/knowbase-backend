"""Locate evidence in the exact approved reading before returning a quote."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.domain.user_library import ContentVersion, Rendition
from app.domain.user_readings import Page
from app.domain.user_runs import RunGrant


@dataclass(frozen=True)
class Target:
    grant: RunGrant
    version: ContentVersion
    text: Rendition
    pages: Rendition | None


@dataclass(frozen=True)
class Lookup:
    call_id: UUID
    question: str
    limit: int
    requested: int
    targets: list[Target]


class Position(BaseModel):
    model_config = ConfigDict(extra="forbid")
    material_id: str
    version_no: int
    sha256: str
    reading: str
    reading_sha256: str
    page: int | None
    line: int | None
    start: int
    end: int


class Passage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: Position
    snippet: str
    score: float = Field(ge=0, le=1, allow_inf_nan=False)


class SearchResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    method: Literal["hybrid"] = "hybrid"
    coverage: Literal["no_scope", "unavailable", "partial", "complete"]
    materials_searched: int
    passages: list[Passage]


def locate(
    target: Target,
    body: str,
    pages: list[Page],
    chunk: str,
    score: float,
    question: str,
) -> Passage | None:
    """Return a contiguous excerpt only if its position is unique."""
    terms = question.split()
    lines = [s.strip() for s in chunk.splitlines() if s.strip()]
    lines.sort(key=lambda s: -sum(term in s for term in terms))
    for part in lines:
        pos = body.find(part)
        if pos < 0 or body.find(part, pos + 1) >= 0:
            continue
        rendition = target.text
        line = body.count("\n", 0, pos) + 1
        start = pos - body.rfind("\n", 0, pos) - 1
        page = None
        if target.pages:
            hits = [p for p in pages if part in p.text]
            if len(hits) != 1 or hits[0].text.count(part) != 1:
                continue
            rendition = target.pages
            line = None
            page = hits[0].number
            start = hits[0].text.index(part)
        anchor = min((part.index(term) for term in terms if term in part), default=0)
        offset = max(anchor - 100, 0)
        snippet = part[offset : offset + 300]
        start += offset
        v = target.version
        return Passage(
            source=Position(
                material_id=v.material_id,
                version_no=v.version_no,
                sha256=v.sha256,
                reading=f"{rendition.kind}/{rendition.rendition_no}",
                reading_sha256=rendition.sha256 or "",
                page=page,
                line=line,
                start=start,
                end=start + len(snippet),
            ),
            snippet=snippet,
            score=score,
        )
    return None
