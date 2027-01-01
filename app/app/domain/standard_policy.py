"""Run the same versioned mapping for trials, incoming tables and recalculations."""

from dataclasses import dataclass, replace
from uuid import UUID

from app.domain.chart_of_accounts import CHART_VERSION
from app.domain.standard_rule import Rule, apply_rule
from app.domain.statement_mapping import (
    ACCOUNTS,
    RULE,
    Mapped,
    printed_key,
    standardize,
)
from app.domain.statement_quality import assessment
from app.domain.user_facts import RawFact, batch_digest
from app.domain.user_library import Description, Rendition


def revision(operation: UUID) -> str:
    return f"{RULE}#{operation}"


@dataclass(frozen=True)
class Effective:
    operation: UUID
    rule: Rule
    available: bool


@dataclass(frozen=True)
class Policy:
    base: str = RULE
    rules: tuple[Effective, ...] = ()

    def permitted(self) -> set[str]:
        return {RULE, *(revision(e.operation) for e in self.rules if e.available)}

    def map(self, raw: list[RawFact], doc: Description) -> Mapped:
        mapped = standardize(raw, doc)
        for entry in self.rules:
            mapped = apply_rule(
                entry.rule,
                revision(entry.operation),
                raw,
                doc,
                mapped,
                available=entry.available,
            )
        return mapped

    def render(
        self, template: Rendition, raw: list[RawFact], doc: Description
    ) -> tuple[Rendition, Mapped]:
        mapped = self.map(raw, doc)
        table = replace(
            template,
            sha256=batch_digest(raw, mapped.facts),
            detail={
                **template.detail,
                "mapping_rule": self.base,
                "mapping_sources": [
                    str(e.operation)
                    for e in self.rules
                    if any(
                        e.rule.applies(r, doc) and printed_key(r) == e.rule.keys()[0]
                        for r in raw
                    )
                ],
                "account_digest": ACCOUNTS.digest,
                "mapping_issues": mapped.counts(),
                "chart_version": CHART_VERSION,
                "raw_rows": len(raw),
                "standard_rows": len(mapped.facts),
                **assessment(raw, mapped.facts),
            },
        )
        return table, mapped
