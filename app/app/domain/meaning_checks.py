"""Checks on exact, authorized releases. Never infer a relation from a name."""

from datetime import date
from uuid import UUID

from app.domain import meaning_work as m
from app.domain.classification import Catalog, Industry
from app.domain.semantic_catalog import fingerprint, normalize_label


def same_question(old: m.Document, proposed: m.Document) -> bool:
    if old.kind != proposed.kind or old.description != proposed.description:
        return False
    if isinstance(old, m.Mapping) and isinstance(proposed, m.Mapping):
        return (old.start, old.target, old.relation) == (
            proposed.start,
            proposed.target,
            proposed.relation,
        )
    if isinstance(old, m.Dimension) and isinstance(proposed, m.Dimension):
        return (old.domain, old.identity, old.comparison) == (
            proposed.domain,
            proposed.identity,
            proposed.comparison,
        )
    return True


def overlaps(left: m.Document, right: m.Document) -> bool:
    return max(left.since or date.min, right.since or date.min) <= min(
        left.until or date.max, right.until or date.max
    )


def usable(records: list[m.Snapshot]) -> dict[UUID, m.Snapshot]:
    # Exclude stale and transitively unsupported versions without falling back.
    found = {item.version: item for item in records}
    while True:
        invalid = [
            key
            for key, item in found.items()
            if any(ref not in found for ref in item.document.dependencies())
        ]
        if not invalid:
            return found
        for key in invalid:
            del found[key]


def affected(records: list[m.Snapshot], term: UUID | None) -> list[m.Snapshot]:
    pending = {row.version for row in records if row.term == term}
    results: list[m.Snapshot] = []
    seen = set(pending)
    while pending:
        newly = [
            row
            for row in records
            if row.version not in seen
            and any(key in pending for key in row.document.dependencies())
        ]
        results.extend(newly)
        pending = {r.version for r in newly}
        seen.update(pending)
    return results


def check(
    proposed: m.Document,
    directory: Catalog,
    available: dict[UUID, m.Snapshot],
) -> None:
    directory.group(proposed.classification)
    for alias in proposed.aliases:
        if alias.industry:
            directory.active(alias.industry, Industry)
    refs = proposed.dependencies()
    if not all(key in available for key in refs):
        raise LookupError("A dependency is unavailable")
    if any(not overlaps(proposed, available[key].document) for key in refs):
        raise ValueError("Inconsistent business dates")

    def condition(test: m.Condition) -> None:
        entry = available.get(test.axis)
        if (
            not entry
            or not isinstance(entry.document, m.Dimension)
            or entry.document.comparison != "exact"
            or test.value not in entry.document.values
        ):
            raise ValueError("Not a published condition")

    if isinstance(proposed, m.Term):
        if any(available[v].kind != "role" for v in proposed.roles):
            raise ValueError("Unknown role")
        for axis in proposed.dimensions:
            if available[axis.version].kind != "dimension":
                raise ValueError("Unknown dimension")
            if axis.when:
                condition(axis.when)
    if isinstance(proposed, m.Mapping):
        start = available[proposed.start].document
        target = available[proposed.target].document
        if (
            not isinstance(start, m.Term)
            or not isinstance(target, m.Term)
            or not overlaps(start, target)
        ):
            raise ValueError("Select applicable versions of two terms")
        axes = {
            a.version
            for a in (*start.dimensions, *target.dimensions)
            if a.need != "irrelevant"
        }
        for test in proposed.conditions:
            if test.axis not in axes:
                raise ValueError("Predicate outside the selected terms")
            condition(test)


def conflicting(
    proposed: m.Document,
    other: m.Document,
) -> bool:
    if not isinstance(proposed, m.Mapping) or not isinstance(other, m.Mapping):
        return False
    if proposed.dependencies() != other.dependencies() or not overlaps(proposed, other):
        return False
    values = {p.axis: p.value for p in proposed.conditions}
    return not any(
        c.axis in values and values[c.axis] != c.value for c in other.conditions
    )


def identity(doc: m.Document) -> str:
    """Ignore spellings, examples and citations when checking duplicate proposals."""
    content = doc.model_dump(
        mode="json", exclude={"name", "positive", "negative", "aliases", "basis"}
    )
    for field in ("description", "applies", "excludes"):
        content[field] = normalize_label(content[field])
    return fingerprint(content)
