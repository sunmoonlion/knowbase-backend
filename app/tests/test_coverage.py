"""Time is proved per member, never inherited from a completed worker run."""

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from app.domain.coverage import coverage
from app.domain.edition_request import Selection
from app.domain.original_evidence import Observation
from app.domain.verification import Group, Requirements

AT = datetime(2026, 7, 1, 10, tzinfo=UTC)
START = AT - timedelta(days=2)
END = AT - timedelta(minutes=30)
RULE = Requirements(
    modes=("latest", "as_of"),
    default_seconds=1800,
    maximum_seconds=1800,
    changes=("release", "correction", "withdrawal"),
    evidence=("history", "snapshot"),
    groups=(Group(sources=("a", "b"), combine=True),),
    allow_known=False,
)
LATEST = Selection(mode="latest", at=AT)


def evidence(source="a", **change):
    return Observation.model_validate(
        {
            "source": source,
            "record": "register",
            "revision": 1,
            "purposes": ("delegation",),
            "proof": "history",
            "changes": RULE.changes,
            "checked": AT,
            "since": START,
            "through": END,
            **change,
        }
    )


@pytest.mark.parametrize(
    "age,ok", [(1800, True), (1740, False), (0, False), (1801, True)]
)
def test_lag_measures_actual_horizon_in_seconds(age, ok):
    result = coverage(
        {"x": START},
        {"x": [evidence()]},
        Selection(mode="latest", at=AT, max_age_seconds=age),
        RULE,
        "delegation",
        AT,
    )
    assert result.through == END and result.seconds == min(age, 1800)
    assert (not result.missing) == ok


def test_offset_cutoff_observation_and_hard_limit():
    def check(selection=LATEST, start=START, **fields):
        return coverage(
            {"x": start}, {"x": [evidence(**fields)]}, selection, RULE, "delegation", AT
        )

    for second in (0, 1):
        choice = Selection(mode="as_of", at=f"2026-07-01T17:30:0{second}+08:00")
        assert bool(check(choice).missing) == bool(second)
        assert check(choice, proof="snapshot", since=END).missing
    assert check(through=None).missing
    assert check(
        Selection(mode="latest", at=AT, max_age_seconds=3700),
        through=END - timedelta(seconds=1),
    ).missing
    assert check(proof="snapshot", since=AT, through=AT).missing
    assert not check(proof="snapshot", since=AT, through=AT, start=AT).missing
    assert check(since=START + timedelta(seconds=1)).missing
    assert check(changes=["release"]).missing
    assert check(purposes=["test"]).missing
    assert check(gap="page").conflicts
    assert check(checked=AT + timedelta(seconds=1)).conflicts
    with pytest.raises(ValidationError):
        evidence(through=AT + timedelta(seconds=1))
    for timestamp in ("2026-07-01T10:00:00", "2026-07-01T10:00:00-00:00", 1782900000):
        with pytest.raises(ValidationError):
            evidence(checked=timestamp)
        with pytest.raises(ValidationError):
            Selection.model_validate(dict(mode="as_of", at=timestamp))


def test_actual_5000_members_only_and_independent_sources():
    scope = {str(i): START for i in range(5000)}
    a, b = evidence(), evidence("b", through=AT)
    items = {key: [a if int(key) < 4000 else b] for key in scope}

    def check(rules=RULE):
        return coverage(scope, items, LATEST, rules, "delegation", AT)

    assert not check().missing and check().through == END
    for groups in (
        (Group(sources=("a", "b"), combine=False),),
        tuple(Group(sources=(s,), combine=False) for s in ("a", "b")),
    ):
        assert check(RULE.model_copy(update={"groups": groups})).missing
    items["4900"] = [evidence("b", through=END - timedelta(seconds=1))]
    items["4901"] = [evidence("b", purposes=("test",))]
    items["4902"] = [evidence("unapproved")]
    assert check().missing == {"4900", "4901", "4902"}
    items["4900"] = items["4901"] = items["4902"] = [b]
    for index in range(100):
        items[str(3900 + index)].extend(items.pop(str(4900 + index)))
        items["different-caliber/" + str(index)] = [b]
    assert check().missing == {str(i) for i in range(4900, 5000)}
    assert check().through is None


def test_updates_forwarding_and_inconsistent_records():
    def check(*rows):
        return coverage({"x": START}, {"x": rows}, LATEST, RULE, "delegation", AT)

    assert not check(evidence(), evidence()).conflicts
    assert check(evidence(), evidence(through=AT)).conflicts
    assert check(evidence(revision=2, through=None), evidence()).missing
    assert check(evidence(), evidence(revision=2, purposes=["test"])).missing
    assert check(evidence(), evidence(revision=2, gap="page")).conflicts


@pytest.mark.parametrize(
    ("second", "combine", "success"),
    [("a", False, True), ("b", False, False), ("b", True, True)],
)
def test_continuous_segments_for_one_member(second, combine, success):
    rules = RULE.model_copy(
        update={"groups": (Group(sources=("a", "b"), combine=combine),)}
    )
    split = START + timedelta(hours=1)
    for gap in (0, 1):
        late = evidence(second, record="later", since=split + timedelta(seconds=gap))
        result = coverage(
            {"x": START},
            {"x": [late, evidence(through=split)]},
            LATEST,
            rules,
            "delegation",
            AT,
        )
        complete = success and not gap
        assert result.through == (END if complete else split)
        assert bool(result.missing) != complete


def test_replacement_does_not_patch_a_gap_with_obsolete_evidence():
    short = evidence(revision=2, since=START + timedelta(seconds=1))
    old = evidence(through=AT)
    assert coverage(
        {"x": START}, {"x": [old, short]}, LATEST, RULE, "delegation", AT
    ).missing
