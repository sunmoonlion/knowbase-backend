"""Explicit mapping inputs, independent of the examples used in the editor."""

from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.domain.standard_rule import Rule, apply_rule
from app.domain.statement_mapping import ACCOUNTS, standardize
from app.domain.user_facts import RawFact
from app.domain.user_library import Description

DAY = date(2025, 12, 31)
DOC = Description(doc_type="annual_report", subject="issuer", period_end=DAY)


def field(label, amount, number=1):
    return RawFact(
        label,
        Decimal(amount),
        "万元",
        period_end=DAY,
        duration="year",
        consolidation="consolidated",
        statement_label="合并利润表",
        page=6,
        row_no=number,
    )


def rule(**change):
    return Rule.model_validate(
        dict(
            account_revision=ACCOUNTS.revision,
            account_digest=ACCOUNTS.digest,
            document="annual_report",
            subject=None,
            statement="合并利润表",
            scope="consolidated",
            start="2021-01-01",
            until=None,
            except_on=[],
            inputs=[dict(label="甲项", unit="万元"), dict(label="乙项", unit="元")],
            formula="sum",
            precision=2,
            target="IS.REVENUE",
            reason="核对收入合计口径",
        )
        | change
    )


def test_derive_from_the_exact_two_inputs_and_keep_a_third_unrelated_value():
    raw = [
        field("甲项", "90"),
        field("并非甲项", "90", 2),
        replace(field("乙项", "-0.125", 3), unit="元"),
    ]
    old = standardize(raw, DOC)
    current = apply_rule(rule(), "v2", raw, DOC, old)
    [result] = current.facts
    assert result.derived_from == (0, 2) and result.rule == "v2"
    assert result.value == Decimal("899999.88")
    assert current.issues == {1: "unmapped"}
    assert not old.facts and len(old.issues) == 3
    other = apply_rule(rule(formula="difference"), "v3", raw, DOC, old)
    assert other.facts[0].value == Decimal("900000.13")


@pytest.mark.parametrize(
    "problem",
    [
        "period",
        "subject",
        "unit",
        "currency",
        "missing",
        "duplicate",
        "scope",
        "exception",
        "range",
        "conflict",
    ],
)
def test_unusable_rows_never_complete_a_total(problem):
    raw = [field("甲项", "90"), replace(field("乙项", "0", 3), unit="元")]
    candidate = rule()
    if problem == "period":
        raw[1] = replace(raw[1], period_end=date(2024, 12, 31))
    elif problem == "subject":
        candidate = rule(subject="different")
    elif problem == "unit":
        raw[1] = replace(raw[1], unit_source="conflict")
    elif problem == "currency":
        raw[1] = replace(raw[1], currency="USD")
    elif problem == "missing":
        raw[1] = replace(raw[1], value=None)
    elif problem == "duplicate":
        raw.append(replace(raw[0], row_no=5))
    elif problem == "scope":
        raw[1] = replace(raw[1], consolidation="parent")
    elif problem == "exception":
        candidate = rule(except_on=[DAY])
    elif problem == "range":
        raw[0] = replace(raw[0], value=Decimal("1E21"))
    elif problem == "conflict":
        raw.append(field("营业收入", "90", 5))
    result = apply_rule(candidate, "trial", raw, DOC, standardize(raw, DOC))
    assert result.facts == []


def test_total_revenue_cannot_be_relabelled_even_with_an_order_prefix():
    with pytest.raises(ValidationError):
        rule(formula="copy", inputs=[{"label": "一、营业总收入", "unit": "万元"}])


def test_candidate_on_existing_mapping_cannot_hide_cashflow_or_replace_other_periods():
    raw = [
        field("营业收入", "2.123456"),
        replace(field("营业收入", "3.123456", 2), period_end=date(2024, 12, 31)),
        field("营业成本", "1", 3),
    ]
    candidate = rule(
        formula="copy",
        inputs=[dict(label="营业收入", unit="万元")],
        except_on=[date(2024, 12, 31)],
        precision=1,
    )
    result = apply_rule(candidate, "v2", raw, DOC, standardize(raw, DOC))
    revised = [f for f in result.facts if f.rule == "v2"]
    assert len(result.facts) == 3 and len(revised) == 1
    assert revised[0].value == Decimal("21234.6") and revised[0].derived_from == (0,)
