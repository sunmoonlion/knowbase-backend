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

# Existing approved releases only. A name or an unreviewed import is not a grant.
RELEASE = "foundation-3"
EDITION = "uses-3"
SOURCE_PIN = "0d11c184416a5c7060c89d0f00d0a1e71f2eb89a62d44396692ffaaa75503ead"
INDEX_PIN = "960fadddf904d8812052a9ffe5610605ed61c15cae878f0fa5bf0bd7a0ead41a"
PUBLIC_INDEXES = {
    (RELEASE, EDITION): (SOURCE_PIN, INDEX_PIN),
    ("foundation-2", "uses-2"): (
        "68bdb90b13e4e5d1f029eff8c1492c9ce05e041ea31bd6cca693b3c8e56aa645",
        "af347e9c5f38b3f52c96a663df4896d71919a4114360450d3da660ff47bb998a",
    ),
    ("foundation-1", "uses-1"): (
        "106c873ca3de82b5226896bc734ed94867de69d9c24098b024941b0e9cb4912f",
        "7b049d4bd57e815e56067e6ea2f935f5918662646dc0b0e08ca6ef33233f2610",
    ),
}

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
FacetValue = Annotated[
    str, Field(min_length=1, max_length=256, pattern=r"^[^\x00-\x1f\x7f]+$")
]
Values = Annotated[tuple[FacetValue, ...], Field(min_length=1, max_length=20)]


class Filters(CatalogModel):
    label: FacetValue | None = None
    code: Identifier | None = None
    revision: Edition | None = None
    source: tuple[Source, ...] = Field(default=(), max_length=3)
    kind: tuple[Kind, ...] = Field(default=(), max_length=4)
    application: tuple[Application, ...] = Field(default=(), max_length=4)
    purpose: tuple[Purpose, ...] = Field(default=(), max_length=7)
    stage: tuple[Stage, ...] = Field(default=(), max_length=2)
    location: FacetValue | None = None
    artifact_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @field_validator("label")
    @classmethod
    def clean(cls, label: str | None) -> str | None:
        if label is None:
            return None
        normalized = normalize_label(label)
        if not 1 <= len(normalized) <= 256:
            raise ValueError("Invalid semantic label")
        return normalized


class CatalogQuery(Filters):
    release_id: ReleaseId
    edition: Edition
    facets: dict[Facet, Values] = Field(default_factory=dict)
    limit: int = Field(default=20, ge=1, le=100)


class Target(CatalogModel):
    source: Source
    revision: Edition
    code: Identifier


class CatalogCursor(CatalogModel):
    """Internal continuation for one immutable catalog, edition and filter."""

    selection: str = Field(pattern=r"^[0-9a-f]{64}$")
    last: Target
    reverse: bool

    @classmethod
    def at(cls, query: CatalogQuery, last: Target, reverse: bool) -> "CatalogCursor":
        selection = query.model_dump(mode="json", exclude={"limit"})
        return cls(
            selection=fingerprint(
                {
                    "query": selection,
                    "last": last.model_dump(mode="json"),
                    "reverse": reverse,
                }
            ),
            last=last,
            reverse=reverse,
        )

    def check(self, query: CatalogQuery) -> None:
        if self != self.at(query, self.last, self.reverse):
            raise ValueError("Cursor belongs to a different selection")


class CatalogPage(CatalogModel):
    items: tuple[Match, ...]
    previous_cursor: CatalogCursor | None
    next_cursor: CatalogCursor | None

    @property
    def complete(self) -> bool:
        # The last row of a multi-page result is never a unique answer.
        return self.previous_cursor is None and self.next_cursor is None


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
