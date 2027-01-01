"""Compare independent expectations and an actual source table."""

from dataclasses import replace
from decimal import Decimal
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import Field, model_validator

from app.domain.standard_policy import Policy
from app.domain.standard_rule import Rule, Strict, apply_rule
from app.domain.statement_mapping import Mapped, printed_key
from app.domain.statement_meaning import Citation
from app.domain.user_data import refused
from app.domain.user_facts import RawFact
from app.domain.user_library import Description

Number = Annotated[str, Field(pattern=r"^-?(?:0|[1-9][0-9]{0,23})(?:\.[0-9]{1,6})?$")]
Digest = Annotated[str, Field(pattern="^[a-f0-9]{64}$")]
Version = Annotated[int, Field(ge=1, le=2147483647, strict=True)]
Case = Literal["normal", "negative", "zero", "missing", "boundary"]
CASES: tuple[Case, ...] = ("normal", "negative", "zero", "missing", "boundary")


class Edit(Strict):
    operation: UUID
    draft: UUID | None = None
    version: Annotated[int, Field(ge=0, le=2147483646, strict=True)]
    base: str = Field(min_length=1, max_length=80)
    row: UUID
    table_digest: Digest
    rule: Rule
    meaning: Citation

    @model_validator(mode="after")
    def check_base(self) -> Self:
        if bool(self.draft) != bool(self.version):
            raise ValueError("Only the first draft starts at zero")
        return self


class Draft(Strict):
    kind: Literal["draft"] = "draft"
    operation: UUID
    draft: UUID
    version: Version
    base: str
    row: UUID
    table_digest: Digest
    rule: Rule
    # Earlier signed receipts have no proof. They can be inspected but never used.
    meaning: Citation | None = None
    digest: Digest


class Example(Strict):
    values: tuple[Number | None, ...] = Field(min_length=1, max_length=8)
    expected: Number | None


class Trial(Strict):
    operation: UUID
    draft: UUID
    version: Version
    digest: Digest
    samples: dict[Case, Example]
    history: Number | None

    @model_validator(mode="after")
    def independent(self) -> Self:
        if set(self.samples) != set(CASES):
            raise ValueError("An independent expectation is required in every case")
        for name, example in self.samples.items():
            values = [Decimal(n) for n in example.values if n is not None]
            missing = len(values) != len(example.values)
            if missing != (name == "missing") or (
                missing and example.expected is not None
            ):
                raise ValueError("A missing operand is not zero")
            if name != "boundary" and not missing and example.expected is None:
                raise ValueError("Provide a numeric expectation")
            if (
                (name == "normal" and not all(n > 0 for n in values))
                or (name == "negative" and not any(n < 0 for n in values))
                or (name == "zero" and any(values))
                or (
                    name == "boundary"
                    and not any(
                        n.copy_abs() == Decimal("0.000001")
                        or n.copy_abs() >= Decimal("1E18")
                        for n in values
                    )
                )
            ):
                raise ValueError("Example does not cover its assigned case")
        return self


class Result(Strict):
    values: list[str | None]
    rows: list[int]
    old: str | None
    old_issue: str | None
    new: str | None
    issue: str | None
    expected: str | None
    passed: bool


class TrialReceipt(Strict):
    kind: Literal["trial"] = "trial"
    row: UUID
    operation: UUID
    draft: UUID
    version: Version
    digest: Digest
    checks: dict[str, Result]
    passed: bool


def inputs(
    rule: Rule, raw: list[RawFact], first: int, doc: Description
) -> tuple[int, ...]:
    anchor = raw[first]
    if not rule.applies(anchor, doc) or printed_key(anchor) != rule.keys()[0]:
        raise refused("standard_scope", "The rule must cover the selected field")
    selected = []
    for key, item in zip(rule.keys(), rule.inputs, strict=True):
        indices = [
            i
            for i, r in enumerate(raw)
            if rule.applies(r, doc)
            and (r.duration, r.period_end) == (anchor.duration, anchor.period_end)
            and printed_key(r) == key
        ]
        if len(indices) != 1:
            raise refused("standard_inputs", "Each operand needs exactly one source")
        row = raw[indices[0]]
        if (
            row.unit != item.unit
            or row.unit_source not in {"row", "statement_page"}
            or row.currency != "CNY"
        ):
            raise refused("standard_unit", "Unit evidence does not match the input")
        selected.extend(indices)
    return tuple(selected)


def observation(data: Mapped, code: str, index: int) -> tuple[str | None, str | None]:
    for value in data.facts:
        if value.code == code and index in value.derived_from:
            return format(value.value, "f"), None
    return None, data.issues.get(index, "unmapped")


def run_trial(
    command: Trial,
    rule: Rule,
    raw: list[RawFact],
    anchor: int,
    doc: Description,
    row: UUID,
    policy: Policy,
) -> TrialReceipt:
    indices = inputs(rule, raw, anchor, doc)
    checks: dict[str, Result] = {}

    def evaluate(rows: list[RawFact], expected: str | None) -> Result:
        prior = policy.map(rows, doc)
        candidate = apply_rule(rule, "trial", rows, doc, prior)
        old, reason = observation(prior, rule.target, anchor)
        new, issue = observation(candidate, rule.target, anchor)
        amounts = [rows[i].value for i in indices]
        return Result(
            values=[str(v) if v is not None else None for v in amounts],
            rows=[i + 1 for i in indices],
            old=old,
            old_issue=reason,
            new=new,
            issue=issue,
            expected=expected,
            passed=(
                new is None
                if expected is None
                else new is not None and Decimal(new) == Decimal(expected)
            ),
        )

    for name in CASES:
        sample = command.samples[name]
        if len(sample.values) != len(indices):
            raise refused("standard_example", "Each example must cover all operands")
        rows = raw.copy()
        for i, amount in zip(indices, sample.values, strict=True):
            rows[i] = replace(
                rows[i], value=Decimal(amount) if amount is not None else None
            )
        checks[name] = evaluate(rows, sample.expected)
    checks["history"] = evaluate(raw, command.history)
    return TrialReceipt(
        row=row,
        operation=command.operation,
        draft=command.draft,
        version=command.version,
        digest=command.digest,
        checks=checks,
        passed=all(item.passed for item in checks.values()),
    )
