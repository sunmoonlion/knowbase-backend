"""Do not infer an original issue from a disconnected or contradictory series."""

from uuid import uuid4

import pytest
from test_coverage import AT, LATEST, RULE, START, evidence

from app.domain.edition_request import Fixed, Selection
from app.domain.edition_selection import Publication, judge
from app.domain.verification import Decision, Impact

RULES = Decision(
    doc_type="policy",
    purpose="delegation",
    revision=2,
    operation=uuid4(),
    proposal=uuid4(),
    action="publish",
    requirements=RULE,
    reason="approved",
    impact=Impact(materials=0, methods=0, pending=0, digest="f" * 64),
    decided_at=AT,
)


def version(n, prior=None, **changes):
    obs = evidence(
        **dict({"disclosed": START, "effective": START, "initial": n == 1}, **changes)
    )
    return Publication(n, "a" * 64, "act", str(n), prior, (obs,))


@pytest.mark.parametrize(
    "other",
    [
        [version(2, "2")],
        [version(2, "3"), version(3, "2")],
        [version(2, "1", initial=True)],
        [version(2, "1"), version(3, "1", withdrawn=AT)],
    ],
)
def test_a_bad_chain_never_elects_a_winner(other):
    result = judge("policy", [version(1), *other], LATEST, "delegation", RULES, AT)
    assert {r.state for r in result.values()} == {"unverified"}


def test_fixed_does_not_claim_first_release_without_eligible_proof():
    item = uuid4()
    edition = Fixed(material_id=item, version_no=1, sha256="a" * 64)
    initial = Selection(mode="fixed", fixed=edition, initial_only=True)
    direct = Selection(mode="fixed", fixed=edition)

    def state(v, request=initial, rules=RULES):
        return judge(str(item), [v], request, "delegation", rules, AT)[1].state

    assert state(version(1)) == "satisfied"
    assert state(version(1), direct, rules=None) == "satisfied"
    assert state(version(1), rules=None) == "unverified"
    for row in [
        version(1, source="unknown"),
        version(1, changes=["withdrawal"]),
        version(1, gap="omission"),
    ]:
        assert state(row) == "unverified"
        assert state(row, direct) == "satisfied"
