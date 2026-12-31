"""Published classification decisions. Only visible, evidenced facts are supplied."""

import pytest
from pydantic import ValidationError

from app.domain.classification import (
    Affiliation,
    Catalog,
    Criterion,
    Decision,
    Definition,
    Facts,
    Industry,
    Selection,
    Specialty,
    Term,
)

BANK = "ind_0021"
FIN = "ind_0022"
FOOD = "ind_0019"
INSURANCE = "ind_1999"
LOAN = "spc_0001"
STUDY = "spc_0002"
CREDIT = "spc_0003"


def node(code: str, label: str, parent: str | None = None) -> Industry:
    return Industry(
        code=code, label=label, meaning=label, boundary="样本范围", parent=parent
    )


def topic(code: str, label: str, industry: str, parent: str | None = None) -> Specialty:
    return Specialty(
        code=code,
        label=label,
        industry=industry,
        meaning=label,
        boundary="测试范围",
        parent=parent,
    )


def sample() -> Definition:
    return Definition(
        program=1,
        term=Term(
            source="knowbase.classification",
            revision="1",
            code="industry",
            digest="b" * 64,
        ),
        industries=(
            node(FIN, "非银行金融"),
            node(BANK, "银行"),
            node(FOOD, "食品饮料"),
            node(INSURANCE, "保险", FIN),
        ),
        specialties=(
            topic(LOAN, "授信评估", BANK),
            topic(STUDY, "投资研究", FIN),
            topic(CREDIT, "企业授信", BANK, LOAN),
        ),
    )


def test_one_assignment_must_satisfy_all_linked_conditions() -> None:
    catalog = Catalog(3, sample())
    data = Facts(
        FOOD, (Affiliation("a", BANK, (CREDIT,)), Affiliation("b", FIN, (STUDY,)))
    )
    credit = Criterion(services=(BANK,), specialties=(LOAN,), descendants=True)
    study = Criterion(services=(FIN,), specialties=(STUDY,))
    assert catalog.decide(3, (credit, study), data) == Decision("yes", 3, ("a", "b"))
    assert (
        catalog.decide(
            3, (credit.model_copy(update={"descendants": False}),), data
        ).status
        == "no"
    )
    wrong = study.model_copy(update={"services": (BANK,)})
    assert catalog.decide(3, (wrong,), data).status == "no"
    assert (
        catalog.decide(3, (study.model_copy(update={"industry": FOOD}),), data).status
        == "yes"
    )
    assert (
        catalog.decide(3, (study.model_copy(update={"industry": FIN}),), data).status
        == "no"
    )
    assert catalog.decide(2, (credit,), data).status == "pending_sync"
    assert catalog.decide(3, (), data).status == "yes"


def test_no_evidence_is_not_unclassified() -> None:
    catalog = Catalog(3, sample())
    empty = (Criterion(unclassified=True),)
    assert catalog.decide(3, empty, Facts(None, ())).status == "yes"
    assert catalog.decide(3, empty, Facts(None, None)).status == "unknown"
    assert (
        catalog.decide(3, empty, Facts(None, (Affiliation("a", FIN, ()),))).status
        == "no"
    )
    assert (
        catalog.decide(
            3, (Criterion(industry=FOOD),), Facts(None, (), industry_known=False)
        ).status
        == "unknown"
    )
    with pytest.raises(ValueError):
        catalog.decide(
            3, (Criterion(unclassified=True, services=(FIN,)),), Facts(None, ())
        )
    with pytest.raises(ValueError):
        catalog.decide(3, (Criterion(services=("ind_8888",)),), Facts(None, ()))


def test_select_uses_codes_and_release_without_inferring_service() -> None:
    catalog = Catalog(3, sample())
    assert catalog.group(Selection(revision=3, industry=FOOD)) == {}
    selected = Selection(
        revision=3,
        industry=FOOD,
        service_industries=(BANK, FIN),
        specialties=(LOAN, STUDY),
    )
    assert catalog.group(selected) == {BANK: [LOAN], FIN: [STUDY]}
    for bad in (
        dict(revision=2),
        dict(service_industries=(FIN,)),
        dict(industry="银行"),
        dict(specialties=(LOAN, LOAN)),
    ):
        with pytest.raises(ValueError):
            catalog.group(selected.model_copy(update=bad))


def test_publication_rejects_cycle_bad_parent_and_missing_service() -> None:
    data = sample().model_dump()
    for parent in (INSURANCE, BANK, "ind_6666"):
        nodes = list(data["industries"])
        nodes[1] = {**nodes[1], "parent": parent}
        if parent == INSURANCE:
            nodes[3] = {**nodes[3], "parent": BANK}
        with pytest.raises(ValidationError):
            Definition.model_validate({**data, "industries": tuple(nodes)})
    with pytest.raises(ValidationError):
        Definition.model_validate({**data, "industries": data["industries"][1:]})


def test_untrusted_assignments_cannot_make_a_false_hit_or_prove_an_empty_set() -> None:
    catalog = Catalog(3, sample())
    selected = (Criterion(services=(BANK,), specialties=(STUDY,)),)
    for broken in (
        (Affiliation("invalid", BANK, (STUDY,)),),
        (Affiliation("missing", "ind_9999", ()),),
        (Affiliation("same", FIN, (STUDY,)), Affiliation("same", BANK, (LOAN,))),
    ):
        found = catalog.decide(3, selected, Facts(FOOD, broken))
        assert found.status == "unknown"
        assert not found.groups
        assert (
            catalog.decide(3, (Criterion(industry=FOOD),), Facts(FOOD, broken)).status
            == "yes"
        )
    assert (
        catalog.decide(3, (Criterion(industry=FOOD),), Facts("ind_9999", ())).status
        == "unknown"
    )
    assert (
        catalog.decide(3, (Criterion(industry=FOOD),), Facts(None, ())).status == "no"
    )


def test_no_implicit_empty_alternative_and_no_coerced_protocol_versions() -> None:
    catalog = Catalog(1, sample())
    with pytest.raises(ValueError):
        catalog.decide(1, (Criterion(services=(FIN,)), Criterion()), Facts(FOOD, ()))
    assert (
        catalog.decide(True, (Criterion(industry=FOOD),), Facts(FOOD, ())).status
        == "pending_sync"
    )
    with pytest.raises(ValidationError):
        Definition.model_validate({**sample().model_dump(), "program": True})
    with pytest.raises(ValidationError):
        Criterion.model_validate({"descendants": "false", "industry": FOOD})
    with pytest.raises(ValidationError):
        Criterion.model_validate({"operation": "contains", "industry": FOOD})
