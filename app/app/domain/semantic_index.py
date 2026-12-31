"""Facets describe a definition. Use cases and observed references are independent."""

from typing import Annotated, Literal

from pydantic import Field, field_validator

from app.domain.semantic_catalog import (
    CatalogModel,
    Identifier,
    Kind,
    Match,
    ReleaseId,
    Snapshot,
    Source,
    fingerprint,
    normalize_label,
)

Edition = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")]
Application = Literal["knowbase", "knowfeed", "knowlab", "knowbench"]
Purpose = Literal[
    "document_description",
    "supply_matching",
    "fact_standardization",
    "source_mapping",
    "method_construction",
    "method_execution",
    "data_question",
]
Stage = Literal["contract", "planned"]
Facet = Literal[
    "company_types", "statement", "class", "publisher", "group", "cas_element"
]
FacetValue = Annotated[str, Field(min_length=1, max_length=256)]
Values = Annotated[tuple[FacetValue, ...], Field(min_length=1, max_length=20)]


class CatalogQuery(CatalogModel):
    release_id: ReleaseId
    edition: Edition
    label: str | None = None
    source: Source | None = None
    kind: Kind | None = None
    facets: dict[Facet, Values] = Field(default_factory=dict)
    application: Application | None = None
    purpose: Purpose | None = None
    stage: Stage | None = None
    limit: int = Field(default=20, ge=1, le=100)

    @field_validator("label")
    @classmethod
    def clean(cls, label: str | None) -> str | None:
        if label is None:
            return None
        normalized = normalize_label(label)
        if not 1 <= len(normalized) <= 256:
            raise ValueError("Invalid semantic label")
        return normalized


class Target(CatalogModel):
    source: Source
    revision: Edition
    code: Identifier


class CatalogCursor(CatalogModel):
    """Internal continuation for one immutable catalog, edition and filter."""

    selection: str = Field(pattern=r"^[0-9a-f]{64}$")
    last: Target

    @classmethod
    def at(cls, query: CatalogQuery, last: Target) -> "CatalogCursor":
        selection = query.model_dump(mode="json", exclude={"limit"})
        return cls(
            selection=fingerprint(
                {"query": selection, "last": last.model_dump(mode="json")}
            ),
            last=last,
        )

    def check(self, query: CatalogQuery) -> None:
        if self != self.at(query, self.last):
            raise ValueError("Cursor belongs to a different selection")


class CatalogPage(CatalogModel):
    items: tuple[Match, ...]
    continued: bool
    next_cursor: CatalogCursor | None

    @property
    def complete(self) -> bool:
        # The last row of a multi-page result is never a unique answer.
        return not self.continued and self.next_cursor is None


class Use(Target):
    application: Application
    purpose: Purpose
    stage: Stage


class Reference(Target):
    purpose: Purpose
    application: Application
    location: str = Field(min_length=1, max_length=256)
    artifact_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class UsageIndex(CatalogModel):
    release_id: ReleaseId
    edition: Edition
    uses: tuple[Use, ...]
    references: tuple[Reference, ...]

    @property
    def digest(self) -> str:
        return fingerprint(self.model_dump(mode="json"))


class CatalogInputs(CatalogModel):
    version: int | str
    classes: dict[Identifier, Identifier] = Field(min_length=1)
    mappings: dict[Annotated[str, Field(min_length=1, max_length=256)], Identifier] = (
        Field(min_length=1)
    )


def build_index(
    release_id: str, edition: str, sources: tuple[Snapshot, ...], inputs: CatalogInputs
) -> UsageIndex:
    """Only the checked source contracts can contribute static references."""
    snapshots = {s.source: s for s in sources}
    docs = snapshots["knowbase.document"]
    accounts = snapshots["knowbase.account"]
    slots = snapshots["knowlab.slot"]
    classes = {
        c.code: c.attributes["class"]
        for c in docs.concepts
        if c.kind == "document_type"
    }
    mapped = set(inputs.mappings.values())
    if (
        inputs.classes != classes
        or inputs.version != docs.raw["version"]
        or not mapped <= {c.code for c in accounts.concepts}
    ):
        raise ValueError("Supply class or statement mapping drift")

    uses: list[Use] = []
    refs: list[Reference] = []

    def include(
        snapshot: Snapshot,
        app: Application,
        purpose: Purpose,
        stage: Stage,
        codes: set[str] | None = None,
    ) -> None:
        uses.extend(
            Use(
                source=snapshot.source,
                revision=snapshot.revision,
                code=c.code,
                application=app,
                purpose=purpose,
                stage=stage,
            )
            for c in snapshot.concepts
            if codes is None or c.code in codes
        )

    include(docs, "knowbase", "document_description", "contract")
    include(
        docs,
        "knowfeed",
        "supply_matching",
        "contract",
        set(inputs.classes) | set(inputs.classes.values()),
    )
    include(accounts, "knowbase", "fact_standardization", "contract")
    include(accounts, "knowbase", "source_mapping", "contract", mapped)
    include(slots, "knowlab", "method_construction", "contract")
    include(slots, "knowbench", "method_execution", "contract")
    for snapshot in (accounts, docs):
        include(snapshot, "knowlab", "method_construction", "planned")
    include(accounts, "knowbench", "data_question", "planned")

    def observe(
        snapshot: Snapshot,
        app: Application,
        purpose: Purpose,
        entries: dict[str, str],
        digest: str,
    ) -> None:
        refs.extend(
            Reference(
                source=snapshot.source,
                revision=snapshot.revision,
                code=code,
                application=app,
                location=name,
                purpose=purpose,
                artifact_digest=digest,
            )
            for name, code in entries.items()
        )

    supply_digest = fingerprint(inputs.model_dump(mode="json", exclude={"mappings"}))
    observe(
        accounts,
        "knowbase",
        "source_mapping",
        inputs.mappings,
        fingerprint(inputs.mappings),
    )
    observe(
        docs,
        "knowfeed",
        "supply_matching",
        {f"DOC_TYPE_CLASS.{code}.type": code for code in inputs.classes},
        supply_digest,
    )
    observe(
        docs,
        "knowfeed",
        "supply_matching",
        {
            f"DOC_TYPE_CLASS.{code}.class": parent
            for code, parent in inputs.classes.items()
        },
        supply_digest,
    )
    presets = {
        f"build_slot_preset.{name}": preset.code for name, preset in slots.presets
    }
    observe(slots, "knowlab", "method_construction", presets, slots.digest)
    observe(slots, "knowbench", "method_execution", presets, slots.digest)
    return UsageIndex(
        release_id=release_id,
        edition=edition,
        uses=tuple(
            sorted(uses, key=lambda u: (u.source, u.code, u.application, u.purpose))
        ),
        references=tuple(sorted(refs, key=lambda r: (r.application, r.location))),
    )
