"""Identity of a reported observation. Only its evidence has a row number."""

from collections import Counter
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError

from app.domain.knowledge_identity import instant
from app.domain.original_evidence import Token
from app.domain.semantic_catalog import fingerprint
from app.domain.table_format import Row
from app.domain.user_data import refused

SOURCE = "knowbase.member"
POLICY = "1"
_TOKEN = TypeAdapter(Token)


class MemberRule(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    label: str
    description: str
    publications: tuple[str, ...]
    roles: dict[str, str]
    number_scope: tuple[str, ...]
    match: dict[str, dict[str, str]]


class MemberRules(BaseModel):
    source: str
    revision: str
    digest: str
    rules: dict[str, MemberRule]


@dataclass(frozen=True)
class Witness:
    fact: UUID
    member: UUID
    identity: str
    descriptor: str
    native: str | None
    value: str | None
    unit: str
    position: int
    predecessor: bool


class Record(BaseModel):
    position: int
    terms: dict[str, str]
    value: str | None
    unit: str
    number: str | None
    issues: list[str]
    fact: UUID | None = None
    previous: UUID | None = None
    previous_row: int | None = None
    previous_value: str | None = None

    @property
    def outcome(self) -> Literal["blocked", "new", "same", "corrected"]:
        if self.issues:
            return "blocked"
        if not self.fact:
            return "new"
        if self.previous and self.previous_value != self.value:
            return "corrected"
        return "same"


@dataclass(frozen=True)
class Candidate:
    record: Record
    descriptor: str
    identity: str
    native: str | None


def candidates(
    kind: str,
    rule: MemberRule,
    publication: str,
    terms: dict[str, str],
    columns: dict[str, int],
    width: int,
    rows: list[Row],
) -> list[Candidate]:
    if (
        set(columns) - set(rule.roles) - {"number", "value", "unit"}
        or len(set(columns.values())) != len(columns)
        or any(i >= width or i < 0 for i in columns.values())
    ):
        raise refused("member_columns", "check the original columns")
    entries: list[Candidate] = []
    for position, row in rows:
        selected = {key: row[index] for key, index in columns.items()}
        issues: list[str] = []
        fields: dict[str, str] = {}
        for role in (*rule.roles, "unit", "number"):
            value = selected.get(role)
            if not value:
                if role != "number" or role in columns:
                    issues.append("missing:" + role)
                continue
            try:
                fields[role] = (
                    instant(value)
                    if role == "instant"
                    else _TOKEN.validate_python(value)
                )
            except (ValidationError, ValueError, OverflowError):
                issues.append("invalid:" + role)
        for role, field in rule.match.get(publication, {}).items():
            if role in fields and fields[role] != terms.get(field):
                issues.append("mismatch:" + role)
        if "value" not in columns:
            issues.append("missing:value")
        elif selected["value"] is None:
            # The workbook reader deliberately does not evaluate formulas.
            issues.append("invalid:value")
        value = selected.get("value") or None
        if value and (len(value) > 200 or not value.strip()):
            issues.append("invalid:value")
            value = None
        unit = fields.pop("unit", "")
        number = fields.pop("number", None)
        record = Record(
            position=position,
            terms=fields,
            number=number,
            unit=unit,
            value=value,
            issues=issues,
        )
        descriptor = fingerprint([kind, fields])
        native = (
            fingerprint([kind, [fields.get(r) for r in rule.number_scope], number])
            if number
            else None
        )
        entries.append(
            Candidate(record, descriptor, fingerprint([descriptor, number]), native)
        )
    return entries


def compare(entries: list[Candidate], history: list[Witness]) -> int:
    """Compare the whole selection, including collisions outside the visible page."""
    counts = Counter(c.identity for c in entries)
    numbers = Counter(c.native for c in entries if c.native)
    prior = {w.identity: w for w in history if w.predecessor}
    known = {w.identity: w for w in history}
    observed: dict[str, set[tuple[str | None, str]]] = {}
    for w in history:
        observed.setdefault(w.identity, set()).add((w.value, w.unit))
    native = {w.native: w for w in history if w.native}
    unnumbered = {w.descriptor for w in history if not w.native}
    descriptors = {w.descriptor for w in history}
    retained = set()
    for c in entries:
        r = c.record
        if r.issues:
            continue
        if counts[c.identity] > 1 or (c.native and numbers[c.native] > 1):
            r.issues.append("duplicate:number" if c.native else "missing:number")
        if c.native and c.native in native and native[c.native].identity != c.identity:
            r.issues.append("conflict:number")
        # An absent number cannot be a wildcard for any of several records.
        if c.identity not in known and c.descriptor in (
            unnumbered if c.native else descriptors
        ):
            r.issues.append("conflict:number")
        previous = prior.get(c.identity)
        match = previous or known.get(c.identity)
        if not match:
            continue
        r.fact = match.fact
        if previous:
            r.previous = previous.member
            r.previous_value = previous.value
            r.previous_row = previous.position
            retained.add(c.identity)
        if any(r.unit != unit for _, unit in observed[c.identity]):
            r.issues.append("conflict:unit")
        if not previous and any(r.value != value for value, _ in observed[c.identity]):
            r.issues.append("conflict:value")
    return len(prior.keys() - retained)
