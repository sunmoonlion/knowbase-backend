"""Exact definitions usable by the consolidated statement adapter."""

from datetime import date
from typing import Literal
from uuid import UUID

from pydantic import Field

from app.domain import meaning_work as m
from app.domain.chart_of_accounts import CHART, standard_unit
from app.domain.meaning_import import Digest, Model
from app.domain.standard_rule import Rule
from app.domain.statement_mapping import DURATIONS


class Assignment(m.Condition):
    field: Literal["consolidation", "currency", "duration", "unit"]


class Citation(Model):
    version: UUID
    publication: UUID
    digest: Digest
    role: UUID
    dimensions: tuple[Assignment, ...] = Field(max_length=64)


class Trace(Model):
    available: bool
    pin: Citation | None
    name: str | None
    revision: int | None


class Definition(Model):
    pin: Citation
    code: str
    name: str
    revision: int
    description: str
    applies: str
    excludes: str
    role: str
    axes: list[str]
    unit: str
    since: date | None
    until: date | None

    def covers(self, rule: Rule) -> bool:
        return bool(
            self.code == rule.target
            and (not self.since or self.since <= rule.start)
            and (not self.until or rule.until and rule.until <= self.until)
        )


def definition(
    ref: m.Snapshot, active: dict[UUID, m.Snapshot], document: str
) -> Definition | None:
    term = ref.document
    # One reporting entity per row. Do not infer other roles, periods or
    # comparisons from a similar name. The reviewer sees the exact assignment.
    if (
        not isinstance(term, m.Term)
        or len(term.roles) != 1
        or ref.code not in CHART
        or document not in DURATIONS
    ):
        return None
    role = active[term.roles[0]]
    if not isinstance(role.document, m.Role):
        return None
    unit = standard_unit(ref.code)
    duration = (
        "instant" if CHART[ref.code].statement == "balance" else DURATIONS[document]
    )
    choices = {
        "consolidation": ("group", "consolidated"),
        "currency": ("CNY",),
        "duration": (duration,),
        "unit": (unit,),
    }
    bound: dict[UUID, Assignment] = {}
    requirements = sorted(term.dimensions, key=lambda a: a.need == "conditional")
    for axis in requirements:
        if axis.need == "irrelevant":
            continue
        if axis.when:
            condition = bound.get(axis.when.axis)
            if condition is None:
                return None
            if condition.value != axis.when.value:
                continue
        doc = active[axis.version].document
        if not isinstance(doc, m.Dimension) or doc.comparison != "exact":
            return None
        # The statement reader proves these values in convert(). Other domains
        # require their own source evidence; a user cannot supply the value.
        matches = [
            Assignment.model_validate(dict(axis=axis.version, field=k, value=v))
            for k, values in choices.items()
            for v in values
            if v in doc.values
        ]
        if len(matches) != 1:
            return None
        bound[axis.version] = matches[0]
    if len({b.field for b in bound.values()}) != len(bound):
        return None
    docs = [term, *(active[d].document for d in term.dependencies())]
    since = max((d.since for d in docs if d.since), default=None)
    until = min((d.until for d in docs if d.until), default=None)
    if since and until and since > until:
        return None
    return Definition(
        pin=Citation(
            version=ref.version,
            publication=ref.operation,
            digest=ref.digest,
            role=role.version,
            dimensions=tuple(bound.values()),
        ),
        code=ref.code,
        name=term.name,
        revision=ref.revision,
        description=term.description,
        applies=term.applies,
        excludes=term.excludes,
        role=role.name,
        axes=[active[k].name for k in bound],
        unit=unit,
        since=since,
        until=until,
    )
