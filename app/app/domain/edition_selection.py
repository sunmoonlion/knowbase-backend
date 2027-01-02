"""Proof of edition for one use. A version number is an address, never a clock."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict

from app.domain.coverage import accepted, coverage
from app.domain.edition_request import Cycle, Selection
from app.domain.original_evidence import Observation, Purpose
from app.domain.verification import Decision


@dataclass(frozen=True)
class Use:
    now: datetime
    selection: Selection | None
    initial_only: bool = False
    cutoff_day: date | None = None
    source_query: str | None = None


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: Literal["fixed", "as_of", "latest", "subscription"]
    state: Literal["satisfied", "unverified", "other"]
    reason: str
    at: AwareDatetime | None = None
    rule: int | None = None
    publication: str | None = None
    revision: str | None = None
    through: AwareDatetime | None = None
    expires: AwareDatetime | None = None
    lag_seconds: int | None = None
    observations: tuple[Observation, ...] = ()
    cycle: Cycle | None = None


@dataclass(frozen=True)
class Publication:
    number: int
    sha256: str
    publication: str | None = None
    revision: str | None = None
    corrects: str | None = None
    observations: tuple[Observation, ...] = ()
    deliveries: tuple[Cycle, ...] = ()


def _precise(
    item: str,
    version: Publication,
    request: Selection,
    purpose: Purpose,
    decision: Decision | None,
    now: datetime,
) -> Finding:
    exact = request.fixed
    right = (
        (item, version.number, version.sha256)
        == (str(exact.material_id), exact.version_no, exact.sha256)
        if exact
        else request.cycle in version.deliveries
    )
    rules = decision.requirements if decision and request.initial_only else None
    proof = tuple(accepted(version.observations, rules, purpose, request))
    bad = any(o.checked > now or o.gap for o in proof) or len(
        {(o.source, o.record) for o in proof}
    ) != len(proof)
    if not right:
        state, reason = "other", "different_edition"
    elif request.sources and (not proof or bad):
        state, reason = "unverified", "source_unknown"
    elif request.initial_only and (
        version.corrects
        or bad
        or not rules
        or any(not any(o.source in g.sources for o in proof) for g in rules.groups)
        or len({o.disclosed for o in proof}) != 1
        or any(
            o.initial is not True or o.disclosed is None or "release" not in o.changes
            for o in proof
        )
    ):
        state, reason = "unverified", "initial_unknown"
    else:
        state, reason = "satisfied", request.mode
    return Finding(
        mode=request.mode,
        state=state,
        reason=reason,
        publication=version.publication,
        revision=version.revision,
        cycle=request.cycle,
        rule=decision.revision if rules and decision else None,
        observations=proof if right else (),
    )


def judge(
    item: str,
    versions: list[Publication],
    request: Selection,
    purpose: Purpose,
    decision: Decision | None,
    now: datetime,
) -> dict[int, Finding]:
    if decision and (decision.action != "publish" or decision.purpose != purpose):
        decision = None
    if request.mode in ("fixed", "subscription"):
        result = {
            v.number: _precise(item, v, request, purpose, decision, now)
            for v in versions
        }
        if sum(f.state == "satisfied" for f in result.values()) > 1:
            return {
                n: Finding(mode=request.mode, state="unverified", reason="conflict")
                for n in result
            }
        return result

    at = request.at
    assert at
    rules = decision.requirements if decision else None
    rows: dict[int, tuple[Observation, ...]] = {
        v.number: tuple(accepted(v.observations, rules, purpose, request))
        if rules
        else ()
        for v in versions
    }

    def unknown(reason: str) -> dict[int, Finding]:
        return {
            v.number: Finding(
                mode=request.mode,
                state="unverified",
                reason=reason,
                at=at,
                rule=decision.revision if decision else None,
                publication=v.publication,
                revision=v.revision,
                observations=rows[v.number],
            )
            for v in versions
        }

    if not rules or not decision or request.mode not in rules.modes:
        return unknown("rule_missing")
    if at > now:
        return unknown("future")
    known: dict[str, Observation] = {}
    for v in versions:
        if not v.revision or not rows[v.number]:
            return unknown("evidence_missing")
        if v.revision in known:
            return unknown("conflict")
        times = {
            (o.disclosed, o.effective, o.withdrawn, o.expires, o.initial)
            for o in rows[v.number]
        }
        if len(times) != 1:
            return unknown("conflict")
        obs = rows[v.number][0]
        if not obs.disclosed or not obs.effective or obs.disclosed > now:
            return unknown("time_unknown")
        if any(
            o.checked > now or (o.obtained and o.obtained > now) for o in rows[v.number]
        ):
            return unknown("future")
        known[v.revision] = obs

    # Reconstruct the publisher's chain even for a late discovery. A withdrawn
    # correction does not silently reinstate its predecessor.
    roots = [v for v in versions if not v.corrects]
    if len(roots) != 1 or any(v.corrects and v.corrects not in known for v in versions):
        return unknown("incomplete_history")
    successors: dict[str, str] = {}
    for v in versions:
        if v.corrects:
            assert v.revision
            if v.corrects in successors or known[v.revision].initial:
                return unknown("conflict")
            successors[v.corrects] = v.revision
    # Every revision must occur on the one chain issuing from the original.
    head = roots[0].revision or ""
    while head in successors:
        head = successors.pop(head)
    if successors:
        return unknown("incomplete_history")
    root = known[roots[0].revision or ""]
    if root.initial is not True or not root.disclosed:
        return unknown("initial_unknown")
    required: dict[str, datetime] = {}
    evidence: dict[str, tuple[Observation, ...]] = {}
    eligible: set[str] = set()
    replaced: set[str] = set()
    for v in versions:
        assert v.revision
        row = known[v.revision]
        assert row.disclosed and row.effective
        if row.disclosed > at:
            continue
        if v.corrects:
            prior = known[v.corrects]
            if not prior.disclosed or prior.disclosed > row.disclosed:
                return unknown("conflict")
        required[v.revision] = row.disclosed
        evidence[v.revision] = rows[v.number]
        if row.effective > at:
            continue
        if v.corrects:
            if request.initial_only:
                continue
            replaced.add(v.corrects)
        if (not row.withdrawn or row.withdrawn > at) and (
            not row.expires or row.expires > at
        ):
            eligible.add(v.revision)
    selected = eligible - replaced
    if not required:
        return unknown("not_released")
    checked = coverage(required, evidence, request, rules, purpose, now)
    error: str | None = None
    if checked.conflicts or len(selected) > 1:
        error = "conflict"
    elif not selected:
        error = "withdrawn_or_expired"
    elif checked.missing or not checked.through:
        error = "coverage_missing"
    limit = (
        checked.through + timedelta(seconds=checked.seconds)
        if request.mode == "latest" and checked.through
        else None
    )
    return {
        v.number: Finding(
            mode=request.mode,
            state="unverified"
            if error
            else "satisfied"
            if v.revision in selected
            else "other",
            reason=error
            or ("verified" if v.revision in selected else "different_edition"),
            at=at,
            rule=decision.revision,
            through=checked.through,
            expires=limit,
            lag_seconds=checked.seconds,
            publication=v.publication,
            revision=v.revision,
            observations=rows[v.number],
        )
        for v in versions
    }
