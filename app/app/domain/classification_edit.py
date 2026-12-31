"""Draft a change to one stable node. Only publication replaces the snapshot."""

from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import Field, model_validator

from app.domain.classification import (
    Affiliation,
    Catalog,
    Correspondence,
    Criterion,
    Definition,
    Facts,
    Industry,
    IndustryCode,
    Node,
    Record,
    Specialty,
    SpecialtyCode,
)
from app.domain.document_dimensions import Policy


class DimensionDraft(Policy):
    kind: Literal["dimension"]


class IndustryDraft(Node):
    kind: Literal["industry"]
    code: IndustryCode | None = None
    parent: IndustryCode | None = None
    mappings: tuple[Correspondence, ...] = ()


class SpecialtyDraft(Node):
    kind: Literal["specialty"]
    code: SpecialtyCode | None = None
    parent: SpecialtyCode | None = None
    industry: IndustryCode


class Edit(Record):
    operation: UUID
    base: int = Field(gt=0, strict=True)
    draft: UUID | None = None
    version: int = Field(ge=0, strict=True)
    node: Annotated[
        IndustryDraft | SpecialtyDraft | DimensionDraft, Field(discriminator="kind")
    ]
    place_before: IndustryCode | SpecialtyCode | None = None

    @model_validator(mode="after")
    def revision(self) -> Self:
        if (self.draft is None) != (self.version == 0):
            raise ValueError("supply the original draft and current version together")
        return self


class Publish(Record):
    operation: UUID
    change: UUID
    preview: str = Field(pattern=r"^[a-f0-9]{64}$")


def revise(base: Definition, node: dict, place_before: str | None) -> Definition:
    """Build from the published definition, never trust a submitted replacement tree."""
    data = dict(node)
    kind = data.pop("kind")
    changed: Industry | Specialty
    if kind == "dimension":
        if place_before:
            raise ValueError("dimensions have no siblings")
        policies = base.policies.revise(Policy.model_validate(data))
        return Definition.model_validate(
            {**base.model_dump(), "program": 2, "dimensions": policies}
        )
    if kind == "industry":
        changed = Industry.model_validate(data)
        collection = "industries"
    elif kind == "specialty":
        changed = Specialty.model_validate(data)
        collection = "specialties"
    else:
        raise ValueError("unknown node kind")
    original = base.nodes.get(changed.code)
    if isinstance(changed, Industry):

        def evidence(node: Industry | Specialty | None) -> tuple[Correspondence, ...]:
            if not isinstance(node, Industry):
                return ()
            return tuple(m for m in node.mappings if m.scope == "original")

        if evidence(changed) != evidence(original):
            raise ValueError("preserve original import evidence")
    if original:
        if (original.meaning, original.boundary) != (changed.meaning, changed.boundary):
            raise ValueError("a meaning change needs a new code")
        if (
            isinstance(original, Specialty)
            and isinstance(changed, Specialty)
            and original.industry != changed.industry
        ):
            raise ValueError("cannot change the industry of an assigned specialty")
    nodes = list(getattr(base, collection))
    index = len(nodes)
    if original is not None:
        index = nodes.index(original)
        nodes.pop(index)
    if place_before:
        neighbor = base.nodes.get(place_before)
        if (
            not neighbor
            or neighbor == original
            or neighbor.parent != changed.parent
            or getattr(neighbor, "industry", None) != getattr(changed, "industry", None)
        ):
            raise ValueError("order must refer to another sibling")
        index = nodes.index(neighbor)
    nodes.insert(index, changed)
    result = Definition.model_validate({**base.model_dump(), collection: nodes})
    if result == base:
        raise ValueError("no change")
    return result


class Group(Record):
    industry: IndustryCode
    specialty: SpecialtyCode | None


class Example(Record):
    groups: tuple[Group, Group]
    # Both original groups, followed by the second industry with the first specialty.
    results: tuple[bool, bool, bool]


def example_for(current: Catalog, focus: str | None = None) -> Example | None:
    """Use public codes to illustrate a two-group object. Never sample customer data."""
    definition = current.definition
    active = [n for n in definition.specialties if n.active]
    if not active:
        return None
    source = next((n for n in active if focus in (n.code, n.industry)), active[0])
    second = next((n for n in active if n.industry != source.industry), None)
    other = (
        second.industry
        if second
        else next(
            (
                n.code
                for n in definition.industries
                if n.active and n.code != source.industry
            ),
            None,
        )
    )
    if not other:
        return None
    pair = (
        Group(industry=source.industry, specialty=source.code),
        Group(industry=other, specialty=second.code if second else None),
    )
    data = Facts(
        None,
        tuple(
            Affiliation(g.industry, g.industry, (g.specialty,) if g.specialty else ())
            for g in pair
        ),
    )

    def matches(industry: str, specialty: str | None) -> bool:
        clause = Criterion(
            services=(industry,), specialties=(specialty,) if specialty else ()
        )
        d = current.decide(current.revision, (clause,), data)
        if d.status not in ("yes", "no"):
            raise ValueError("invalid public catalog example")
        return d.status == "yes"

    return Example(
        groups=pair,
        results=(
            matches(source.industry, source.code),
            matches(other, pair[1].specialty),
            matches(other, source.code),
        ),
    )
