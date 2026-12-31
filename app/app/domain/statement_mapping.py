"""KnowBase 的定期报告映射。只认获准的表、原文和维度，不按近似名或数值猜配。"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, localcontext
from unicodedata import normalize

from app.domain.chart_of_accounts import CHART, standard_unit
from app.domain.semantic_catalog import account_snapshot
from app.domain.user_facts import UNIT_FACTORS, RawFact, StandardFact, check_batch
from app.domain.user_library import Description

ACCOUNTS = account_snapshot()
if (
    ACCOUNTS.digest
    != "3209d20d23cebcc29d5ccb6af2ae22438ae9cd2e832ecb2b3b4edc72acab9313"
):
    raise ValueError("The account revision needs a mapping review")

REVISION = "statements-1"
RULE = f"{ACCOUNTS.source}@{ACCOUNTS.revision}/{REVISION}"
DURATIONS = {
    "annual_report": "year",
    "semiannual_report": "half",
    "q1_report": "quarter",
    "q3_report": "ytd",
}
TABLES = {
    "income": "合并利润表",
    "balance": "合并资产负债表",
    "cashflow": "合并现金流量表",
}
SUPPLEMENT = "现金流量表补充资料"
# 仅接续已核过的范围。共享科目表有其他行业和其他口径，不自动启用。
LINES = (
    "BS.ACCOUNTS_PAYABLE",
    "BS.ACCOUNTS_RECEIVABLE",
    "BS.BONDS_PAYABLE",
    "BS.CASH",
    "BS.CIP",
    "BS.EQUITY_PARENT",
    "BS.FIXED_ASSETS",
    "BS.INTANGIBLES",
    "BS.INVENTORIES",
    "BS.LEASE_LIABILITIES",
    "BS.LT_BORROWINGS",
    "BS.LT_EQUITY_INVEST",
    "BS.MINORITY_EQUITY",
    "BS.NONCURRENT_LIAB_DUE_1Y",
    "BS.PAID_IN_CAPITAL",
    "BS.RETAINED_EARNINGS",
    "BS.RIGHT_OF_USE",
    "BS.SHORT_BORROWINGS",
    "BS.TOTAL_ASSETS",
    "BS.TOTAL_CURRENT_ASSETS",
    "BS.TOTAL_CURRENT_LIABILITIES",
    "BS.TOTAL_EQUITY",
    "BS.TOTAL_LIABILITIES",
    "BS.TOTAL_LIABILITIES_EQUITY",
    "BS.TOTAL_NONCURRENT_ASSETS",
    "BS.TOTAL_NONCURRENT_LIABILITIES",
    "CF.BEGINNING_CASH",
    "CF.CAPEX",
    "CF.DIVIDENDS_INTEREST_PAID",
    "CF.ENDING_CASH",
    "CF.FX_EFFECT",
    "CF.NET_CHANGE_CASH",
    "CF.NET_FINANCING",
    "CF.NET_INVESTING",
    "CF.NET_OPERATING",
    "CF.OPERATING_INFLOW",
    "CF.OPERATING_OUTFLOW",
    "CF.SALES_CASH",
    "IS.ADMIN",
    "IS.COST",
    "IS.EPS_BASIC",
    "IS.FINANCE",
    "IS.INCOME_TAX",
    "IS.INTEREST_EXPENSE",
    "IS.INVESTMENT_INCOME",
    "IS.INVESTMENT_INCOME_JV",
    "IS.MINORITY_PROFIT",
    "IS.NET_PROFIT",
    "IS.NET_PROFIT_PARENT",
    "IS.NET_PROFIT_PARENT_DEDUCTED",
    "IS.OPERATING_PROFIT",
    "IS.PROFIT_BEFORE_TAX",
    "IS.REVENUE",
    "IS.RND",
    "IS.SELLING",
    "IS.TOTAL_COST",
    "IS.TOTAL_REVENUE",
)
NOTES = (
    "CF.AMORTIZATION_INTANGIBLES",
    "CF.AMORTIZATION_LT_PREPAID",
    "CF.DEPRECIATION_FIXED_ASSETS",
    "CF.DEPRECIATION_RIGHT_OF_USE",
)

# 仅在相应报表中使用的完整原文写法。行序、附注序号和填列说明不属于科目名。
PRINTED_NAMES: dict[str, tuple[str, ...]] = {
    "BS.EQUITY_PARENT": ("归属于母公司股东的权益合计", "归母权益"),
    "BS.TOTAL_LIABILITIES_EQUITY": ("负债及股东权益总计",),
    "BS.PAID_IN_CAPITAL": ("实收资本(股本)",),
    "IS.NET_PROFIT_PARENT": ("归母净利润",),
    "CF.CAPEX": ("购建固定资产、无形资产和其他长期资产所支付的现金",),
    "CF.BEGINNING_CASH": ("年初现金及现金等价物余额",),
    "CF.ENDING_CASH": ("年末现金及现金等价物余额",),
}
_ORDER = re.compile(
    r"^(?:[一二三四五六七八九十]+、|\([一二三四五六七八九十0-9]+\)|\d+[.、]|其中:|加:|减:)+"
)
_NOTE = re.compile(
    r"(?:[一二三四五六七八九十]+[、.]?)?(?:\([一二三四五六七八九十百零\d]+\)|\d+)$"
)
_COMMENT = re.compile(r"\([^()]*(?:填列|或股东权益|或股本|元/股)[^()]*\)")


def label_key(label: str) -> str:
    printed = "".join(normalize("NFKC", label).split())
    return _COMMENT.sub("", _ORDER.sub("", _NOTE.sub("", printed))).replace(
        "所有者", "股东"
    )


def _lines() -> dict[tuple[str, str], str]:
    names: dict[tuple[str, str], str] = {}
    for code in (*LINES, *NOTES):
        item = CHART[code]
        table = SUPPLEMENT if code in NOTES else TABLES[item.statement]
        for label in (item.name, *item.aliases, *PRINTED_NAMES.get(code, ())):
            key = table, label_key(label)
            if names.setdefault(key, code) != code:
                raise ValueError(f"Conflicting approved name: {key}")
    return names


NAMES = _lines()


def locations() -> dict[str, str]:
    """Stable names used in semantic reverse lookups, from the applied mapping."""
    return {
        f"{REVISION}.{table}.{label}": code for (table, label), code in NAMES.items()
    }


@dataclass(frozen=True)
class Mapped:
    facts: list[StandardFact]
    issues: dict[int, str]

    def counts(self) -> dict[str, int]:
        return dict(Counter(self.issues.values()))


def _period(row: RawFact, doc: Description, balance: bool) -> bool:
    day = row.period_end
    duration = row.duration
    if not day or duration not in (
        ("instant",) if balance else tuple(DURATIONS.values())
    ):
        return False
    if (
        doc.doc_type in DURATIONS
        and not balance
        and DURATIONS[doc.doc_type] != duration
    ):
        return False
    end = doc.period_end
    if end is None or day == end:
        return True
    if end.year <= 1:
        return False
    if balance:
        return day == date(end.year - 1, 12, 31)
    return day == date(
        end.year - 1, end.month, 28 if (end.month, end.day) == (2, 29) else end.day
    )


def printed_key(row: RawFact) -> str:
    printed = (
        "".join(
            _NOTE.sub("", normalize("NFKC", text)) for _, _, text in row.label_parts
        )
        if row.label_parts
        else row.label
    )
    return label_key(printed)


def proposed_code(row: RawFact) -> str | None:
    return NAMES.get((row.statement_label or "", printed_key(row)))


def convert(
    row: RawFact, index: int, doc: Description, code: str | None
) -> StandardFact | str:
    if row.value is None:
        return "source"
    if not ((row.page and row.row_no) or (row.sheet and row.cell)):
        return "position"
    if (
        doc.doc_type and doc.doc_type not in DURATIONS
    ) or row.consolidation != "consolidated":
        return "scope"
    if not code:
        return "unmapped"
    if (
        not _period(row, doc, CHART[code].statement == "balance")
        or not row.period_end
        or not row.duration
    ):
        return "period"
    if row.unit_source not in {"statement_page", "row"}:
        return "unit"
    if row.currency != "CNY":
        return "currency"
    unit = standard_unit(code)
    if unit == "元":
        factor = UNIT_FACTORS.get(row.unit)
    else:
        factor = Decimal(1) if row.unit == unit else None
    if factor is None:
        return "unit"
    with localcontext() as ctx:
        ctx.prec = 40
        value = row.value * factor
    if value.copy_abs() >= Decimal("1E24"):
        return "range"
    return StandardFact(
        code,
        value,
        row.period_end,
        row.duration,
        row.consolidation,
        (index,),
        RULE,
        row.currency,
        row.page,
    )


def standardize(raw: list[RawFact], doc: Description) -> Mapped:
    """同一版同一维度命中多行时整组待核，不能因先到一行就采用它。"""
    issues: dict[int, str] = {}
    groups: dict[tuple[str, date, str, str], list[StandardFact]] = defaultdict(list)
    for n, source in enumerate(raw):
        result = convert(source.checked(), n, doc, proposed_code(source))
        if isinstance(result, str):
            issues[n] = result
        else:
            groups[
                result.code, result.period_end, result.duration, result.consolidation
            ].append(result)
    chosen: list[StandardFact] = []
    for rows in groups.values():
        if len(rows) > 1:
            issues.update((row.derived_from[0], "ambiguous") for row in rows)
        else:
            chosen.extend(rows)
    check_batch(raw, chosen)
    return Mapped(chosen, issues)
