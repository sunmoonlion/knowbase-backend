"""Check each balance equation against the evidence of this reading."""

from collections import Counter
from datetime import date
from decimal import Decimal, InvalidOperation, localcontext
from typing import Literal

from pydantic import BaseModel, ValidationError

from app.domain.fact_needs import FactKey
from app.domain.statement_mapping import ACCOUNTS
from app.domain.user_data import UserDataError
from app.domain.user_facts import UNIT_FACTORS, RawFact, StandardFact

# The two identities have independent inputs, even if their left sides coincide.
IDENTITIES = {
    "assets_equal_liabilities_plus_equity": ("BS.TOTAL_LIABILITIES", "BS.TOTAL_EQUITY"),
    "assets_equal_liabilities_and_equity": ("BS.TOTAL_LIABILITIES_EQUITY",),
}
ASSETS = "BS.TOTAL_ASSETS"
TOLERANCE = Decimal(10)
REVISION = "balance-2"


class Check(BaseModel):
    check: str
    period_end: date
    consolidation: str
    passed: bool | None
    diff: str | None
    missing: list[str]
    issues: list[Literal["currency", "unit", "source", "period", "scope"]]
    rows: dict[str, list[int]]


def _check(
    name: str,
    period: date,
    scope: str,
    values: dict[str, StandardFact],
    raw: list[RawFact],
) -> Check:
    codes = (ASSETS, *IDENTITIES[name])
    result = Check(
        check=name,
        period_end=period,
        consolidation=scope,
        passed=None,
        diff=None,
        missing=[c for c in codes if c not in values],
        issues=[],
        rows={},
    )
    currencies: set[str] = set()
    for code in codes:
        value = values.get(code)
        if value is None:
            continue
        currencies.add(value.currency)
        result.rows[code] = [index + 1 for index in value.derived_from]
        for index in value.derived_from:
            row = raw[index]
            currencies.add(row.currency)
            if row.unit not in UNIT_FACTORS:
                result.issues.append("unit")
            if row.value is None:
                result.issues.append("source")
            if row.period_end != period or row.duration != "instant":
                result.issues.append("period")
            if row.consolidation != scope:
                result.issues.append("scope")
    if len(currencies) > 1 or any(
        len(c) != 3 or not c.isascii() or not c.isalpha() or not c.isupper()
        for c in currencies
    ):
        result.issues.append("currency")
    result.issues = list(dict.fromkeys(result.issues))
    if not result.missing and not result.issues:
        with localcontext() as ctx:
            ctx.prec = 36
            diff = values[ASSETS].value - sum(
                (values[c].value for c in IDENTITIES[name]), Decimal(0)
            )
            result.diff = str(diff)
            result.passed = abs(diff) <= TOLERANCE
    return result


def assessment(raw: list[RawFact], standard: list[StandardFact]) -> dict[str, object]:
    groups: dict[tuple[date, str], dict[str, StandardFact]] = {}
    for item in standard:
        if item.duration == "instant" and item.code.startswith("BS."):
            groups.setdefault((item.period_end, item.consolidation), {})[item.code] = (
                item
            )
    checks = [
        _check(name, period, scope, values, raw)
        for (period, scope), values in sorted(groups.items())
        for name in IDENTITIES
    ]
    passed: bool | None = None
    if any(c.passed is False for c in checks):
        passed = False
    elif checks and all(c.passed is True for c in checks):
        passed = True
    return {
        "quality_rule": REVISION,
        "quality": [c.model_dump(mode="json") for c in checks],
        "quality_passed": passed,
        "quality_scope": "balance" if checks else "no_balance_inputs",
    }


def recorded_checks(detail: dict[str, object]) -> list[Check]:
    """Historical summaries without the inputs cannot attest to the present checks."""
    data = detail.get("quality")
    if detail.get("quality_rule") != REVISION or not isinstance(data, list):
        return []
    return [Check.model_validate(row) for row in data]


Review = tuple[
    Literal["evidence", "balance", "mapping", "fields"] | None, tuple[str, ...]
]


def delivery_review(
    detail: dict[str, object],
    raw: list[RawFact],
    standard: list[StandardFact],
    issues: dict[int, str],
    key: FactKey | None,
) -> Review:
    """Recheck only the requested scope against the recorded source and checks."""
    if (
        not raw
        or not isinstance(detail.get("quality"), list)
        or detail.get("account_digest") != ACCOUNTS.digest
        or detail.get("quality_rule") != REVISION
    ):
        return "evidence", ()
    try:
        for value in standard:
            value.checked(len(raw))
        checks = recorded_checks(detail)
    except (UserDataError, ValidationError):
        return "evidence", ()
    computed = recorded_checks(assessment(raw, standard))
    if len(checks) != len(computed):
        return "evidence", ()
    if key:
        counts = Counter(
            value.code
            for value in standard
            if value.period_end == key.period_end
            and value.duration == key.duration
            and value.consolidation == key.consolidation
            and not any(n in issues or raw[n].value is None for n in value.derived_from)
        )
        missing = tuple(c for c in key.codes if counts[c] != 1)
        if missing:
            return "fields", missing
        # A verified income item does not require unrelated balance fields.
        if not any(code.startswith("BS.") for code in key.codes):
            return None, ()
    elif not standard or issues or detail.get("source_problems"):
        return "mapping", ()
    applicable = 0
    for observed, expected in zip(checks, computed, strict=True):
        if key and (
            expected.period_end != key.period_end
            or expected.consolidation != key.consolidation
        ):
            continue
        applicable += 1
        if expected.passed is not True:
            return "balance", ()
        # Numeric storage normalizes scale, including for exact zero.
        if (
            not observed.diff
            or not expected.diff
            or observed.model_copy(update={"diff": expected.diff}) != expected
        ):
            return "evidence", ()
        try:
            if Decimal(observed.diff) != Decimal(expected.diff):
                return "evidence", ()
        except InvalidOperation:
            return "evidence", ()
    if not applicable:
        return "evidence", ()
    return None, ()
