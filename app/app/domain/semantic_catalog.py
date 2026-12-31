"""Business meanings for pinned sources. A lookup never grants compatibility."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Annotated, Literal
from unicodedata import normalize

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from app.domain import chart_of_accounts as chart
from app.domain import vocabulary

Kind = Literal["document_class", "document_type", "account", "slot"]
Source = Literal["knowbase.document", "knowbase.account", "knowlab.slot"]
Identifier = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,159}$")]
ReleaseId = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,95}$")]


def fingerprint(value: object) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(encoded.encode()).hexdigest()


def normalize_label(label: str) -> str:
    return normalize("NFKC", label).casefold().strip()


class CatalogModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class SlotTerm(CatalogModel):
    group: Identifier
    label: str = Field(min_length=1, max_length=256)


class Preset(CatalogModel):
    code: Identifier
    shape: dict[str, JsonValue] = Field(min_length=1)


class SlotSource(CatalogModel):
    version: str = Field(pattern=r"^[1-9][0-9]{0,8}$")
    terms: dict[Identifier, SlotTerm] = Field(min_length=1)
    presets: dict[Identifier, Preset] = Field(min_length=1)


class Concept(CatalogModel):
    code: Identifier
    label: str = Field(min_length=1, max_length=256)
    kind: Kind
    aliases: tuple[str, ...] = ()
    attributes: dict[str, JsonValue]

    def labels(self) -> list[str]:
        values = {normalize_label(x) for x in (self.label, *self.aliases)}
        if any(not x or len(x) > 256 for x in values):
            raise ValueError("Invalid semantic label")
        return sorted(values)


@dataclass(frozen=True)
class Snapshot:
    source: Source
    revision: str
    raw: dict[str, object]
    concepts: tuple[Concept, ...]
    presets: tuple[tuple[str, Preset], ...] = ()

    def __post_init__(self) -> None:
        codes = {item.code for item in self.concepts}
        if not codes or len(codes) != len(self.concepts):
            raise ValueError("Empty vocabulary or duplicate source code")
        for key, preset in self.presets:
            if preset.code not in codes or len(key) > 64:
                raise ValueError("Invalid preset reference")
        for item in self.concepts:
            item.labels()

    @property
    def digest(self) -> str:
        return fingerprint(self.raw)


def account_snapshot() -> Snapshot:
    return Snapshot(
        "knowbase.account",
        str(chart.CHART_VERSION),
        chart.snapshot(),
        tuple(
            Concept(
                code=i.code,
                label=i.name,
                kind="account",
                aliases=i.aliases,
                attributes={
                    "company_types": list(i.company_types),
                    "statement": i.statement,
                    "cas_element": i.cas_element,
                    "cas_note": i.cas_note,
                },
            )
            for i in chart.CHART.values()
        ),
    )


def foundation(slots: SlotSource) -> tuple[Snapshot, ...]:
    """Freeze source dictionaries independently from UI presets and live data."""
    doc_classes = (
        Concept(
            code=k,
            label=name,
            kind="document_class",
            attributes={"publisher": publisher},
        )
        for k, (name, publisher) in vocabulary.DOC_CLASSES.items()
    )
    doc_types = (
        Concept(code=k, label=name, kind="document_type", attributes={"class": parent})
        for k, (name, parent) in vocabulary.DOC_TYPES.items()
    )
    if any(
        parent not in vocabulary.DOC_CLASSES
        for _, parent in vocabulary.DOC_TYPES.values()
    ):
        raise ValueError("Unknown document class")
    documents = Snapshot(
        "knowbase.document",
        f"{vocabulary.VOCAB_VERSION}.2",  # 属性和筛选语义共同固定，旧版仍按原摘要读取
        vocabulary.snapshot(),
        (*doc_classes, *doc_types),
    )
    accounts = account_snapshot()
    terms = Snapshot(
        "knowlab.slot",
        slots.version,
        slots.model_dump(mode="json"),
        tuple(
            Concept(
                code=code,
                label=term.label,
                kind="slot",
                attributes={"group": term.group},
            )
            for code, term in slots.terms.items()
        ),
        tuple(sorted(slots.presets.items())),
    )
    return accounts, documents, terms


class Release(CatalogModel):
    release_id: ReleaseId
    digest: str
    concepts: int
    presets: int


def manifest(release_id: str, sources: tuple[Snapshot, ...]) -> Release:
    entries = {s.source: (s.revision, s.digest) for s in sources}
    if len(entries) != len(sources) or set(entries) != {
        "knowbase.document",
        "knowbase.account",
        "knowlab.slot",
    }:
        raise ValueError("Incomplete or duplicate semantic sources")
    return Release(
        release_id=release_id,
        digest=fingerprint(entries),
        concepts=sum(len(s.concepts) for s in sources),
        presets=sum(len(s.presets) for s in sources),
    )


class Match(CatalogModel):
    source: Source
    revision: str
    concept: Concept


class CatalogConflict(ValueError):
    """A pinned revision was reused or a stored projection has drifted."""
