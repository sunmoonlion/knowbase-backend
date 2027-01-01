"""A typed calculation over rows from a single immutable statement edition."""

from collections import defaultdict
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, localcontext
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.chart_of_accounts import standard_unit
from app.domain.statement_mapping import (
    ACCOUNTS,
    DURATIONS,
    NAMES,
    Mapped,
    convert,
    label_key,
    printed_key,
)
from app.domain.user_facts import UNIT_FACTORS, RawFact, StandardFact, check_batch
from app.domain.user_library import Description


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, frozen=True)


class Operand(Strict):
    label: str = Field(min_length=1, max_length=200)
    unit: str = Field(min_length=1, max_length=8)


class Rule(Strict):
    account_revision: str
    account_digest: str
    document: str
    subject: str | None = Field(min_length=1, max_length=64)
    statement: str = Field(min_length=1, max_length=100)
    scope: Literal["consolidated"]
    start: date
    until: date | None
    except_on: tuple[date, ...] = Field(max_length=100)
    inputs: tuple[Operand, ...] = Field(min_length=1, max_length=8)
    target: str
    formula: Literal["copy", "sum", "difference"]
    precision: Annotated[int, Field(ge=0, le=6, strict=True)]
    reason: str = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def verified(self) -> Self:
        if (self.account_revision, self.account_digest) != (
            ACCOUNTS.revision,
            ACCOUNTS.digest,
        ):
            raise ValueError("The shared account edition must be verified")
        if self.document not in DURATIONS or self.target not in targets(self.statement):
            raise ValueError("Unsupported document or statement")
        if self.until and self.until < self.start:
            raise ValueError("Invalid range")
        if len(set(self.except_on)) != len(self.except_on) or any(
            d < self.start or (self.until and d > self.until) for d in self.except_on
        ):
            raise ValueError("Every exception must be within the selected period")
        keys = self.keys()
        if not all(keys) or len(set(keys)) != len(keys):
            raise ValueError("Each input must be distinct")
        if (self.formula == "copy") != (len(keys) == 1) or (
            self.formula == "difference" and len(keys) != 2
        ):
            raise ValueError("Invalid number of operands")
        unit = standard_unit(self.target)
        for operand, key in zip(self.inputs, keys, strict=True):
            if operand.unit not in (tuple(UNIT_FACTORS) if unit == "元" else (unit,)):
                raise ValueError("Incompatible units")
            existing = NAMES.get((self.statement, key))
            if existing and (
                standard_unit(existing) != unit
                or (len(keys) == 1 and existing != self.target)
                or (len(keys) > 1 and existing == self.target)
            ):
                raise ValueError("Incompatible concepts or recursive calculation")
        return self

    def keys(self) -> tuple[str, ...]:
        return tuple(label_key(item.label) for item in self.inputs)

    def applies(self, row: RawFact, doc: Description) -> bool:
        return bool(
            doc.doc_type == self.document
            and doc.subject
            and self.subject in (None, doc.subject)
            and row.statement_label == self.statement
            and row.consolidation == self.scope
            and row.period_end
            and self.start <= row.period_end
            and (not self.until or row.period_end <= self.until)
            and row.period_end not in self.except_on
        )

    def calculate(
        self,
        raw: list[RawFact],
        doc: Description,
        indices: tuple[int, ...],
        revision: str,
    ) -> StandardFact | str:
        first = raw[indices[0]]
        if not first.period_end or not first.duration:
            return "period"
        with localcontext() as ctx:
            ctx.prec = 48
            total = Decimal(0)
            for n, (index, expected) in enumerate(
                zip(indices, self.inputs, strict=True)
            ):
                row = raw[index]
                converted = convert(row, index, doc, self.target)
                if isinstance(converted, str):
                    return converted
                if row.unit != expected.unit:
                    return "unit"
                if n and self.formula == "difference":
                    total -= converted.value
                else:
                    total += converted.value
            amount = total.quantize(
                Decimal(1).scaleb(-self.precision), rounding=ROUND_HALF_UP
            )
        if amount.copy_abs() >= Decimal("1E24"):
            return "range"
        return StandardFact(
            self.target,
            amount,
            first.period_end,
            first.duration,
            self.scope,
            indices,
            revision,
            first.currency,
            first.page,
        )


def targets(statement: str) -> list[str]:
    return sorted({code for (table, _), code in NAMES.items() if table == statement})


def apply_rule(
    rule: Rule,
    revision: str,
    raw: list[RawFact],
    doc: Description,
    prior: Mapped,
    *,
    available: bool = True,
) -> Mapped:
    """Replace only the same observation. Competing evidence never wins by order."""
    groups: dict[tuple[date | None, str | None], dict[str, list[int]]] = defaultdict(
        lambda: defaultdict(list)
    )
    keys = rule.keys()
    for i, row in enumerate(raw):
        if rule.applies(row, doc) and (key := printed_key(row)) in keys:
            groups[row.period_end, row.duration][key].append(i)
    if not groups:
        return prior
    issues = prior.issues.copy()
    facts = {
        (f.code, f.period_end, f.duration, f.consolidation): f for f in prior.facts
    }
    for (day, duration), bucket in groups.items():
        if not day or not duration:
            continue
        dest = rule.target, day, duration, rule.scope
        previous = facts.get(dest)
        participants = tuple(i for k in keys for i in bucket.get(k, ()))
        if not bucket.get(keys[0]):
            continue
        if not available:
            result = "meaning"
        elif any(len(v) > 1 for v in bucket.values()):
            result = "ambiguous"
        elif len(bucket) != len(keys):
            result = "source"
        else:
            result = rule.calculate(raw, doc, participants, revision)
        if previous and (not available or previous.derived_from == participants):
            if not available:
                for index in previous.derived_from:
                    issues[index] = "meaning"
            del facts[dest]
        elif previous and isinstance(result, StandardFact):
            result = "ambiguous"
            del facts[dest]
            for index in previous.derived_from:
                issues[index] = "ambiguous"
        if isinstance(result, str):
            for index in participants:
                if not available or issues.get(index) == "unmapped" or len(keys) == 1:
                    issues[index] = result
        else:
            facts[dest] = result
            for index in participants:
                issues.pop(index, None)
    rows = list(facts.values())
    check_batch(raw, rows)
    return Mapped(rows, issues)
