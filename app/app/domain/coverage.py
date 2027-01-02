"""Continuous evidence for the required members of one knowledge scope."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

from app.domain.edition_request import Selection
from app.domain.original_evidence import Observation, Purpose
from app.domain.verification import Requirements


@dataclass(frozen=True)
class Coverage:
    through: datetime | None
    missing: frozenset[str]
    conflicts: frozenset[str]
    seconds: int


def accepted(
    evidence: Iterable[Observation],
    rules: Requirements | None,
    purpose: Purpose,
    selection: Selection,
) -> list[Observation]:
    """The source is the original witness. A forwarding route is never a witness."""
    admitted = {s for group in rules.groups for s in group.sources} if rules else None
    current: dict[tuple[str, str], list[Observation]] = {}
    for entry in evidence:
        if (admitted is not None and entry.source not in admitted) or (
            selection.sources and entry.source not in selection.sources
        ):
            continue
        key = entry.source, entry.record
        prior = current.get(key)
        revision = prior[0].revision if prior else 0
        if entry.revision > revision:
            current[key] = [entry]
        elif prior and entry.revision == revision and entry not in prior:
            prior.append(entry)
    return [
        e
        for versions in current.values()
        for e in versions
        if purpose in e.purposes and (not rules or e.proof in rules.evidence)
    ]


def _horizon(
    start: datetime, spans: list[tuple[datetime, datetime]]
) -> datetime | None:
    """Stop at the first gap even when a later observation is very recent."""
    end = None
    for left, right in sorted(spans):
        if left > (end or start):
            break
        if right >= start and (end is None or right > end):
            end = right
    return end


def coverage(
    required: Mapping[str, datetime],
    observations: Mapping[str, Iterable[Observation]],
    selection: Selection,
    rules: Requirements,
    purpose: Purpose,
    now: datetime,
) -> Coverage:
    """Each member already denotes its object, period and meaning. No row counts."""
    lag = selection.max_age_seconds
    seconds = min(rules.default_seconds if lag is None else lag, rules.maximum_seconds)
    if selection.mode == "as_of":
        seconds = 0
    at = selection.at
    if not required or selection.mode not in rules.modes or not at or at > now:
        return Coverage(None, frozenset(required), frozenset(), seconds)
    # A source participates in exactly one group. Only a group which permits
    # combination can bridge segments or members from different sources.
    pools = {
        source: group.sources[0] if group.combine else source
        for group in rules.groups
        for source in group.sources
    }
    until: dict[str, dict[str, datetime]] = {}
    conflicts: set[str] = set()
    for member, start in required.items():
        seen: set[tuple[str, str]] = set()
        spans: dict[str, list[tuple[datetime, datetime]]] = {}
        for row in accepted(observations.get(member, ()), rules, purpose, selection):
            key = (row.source, row.record)
            if key in seen or row.gap or row.checked > now:
                conflicts.add(member)
                continue
            seen.add(key)
            if not set(rules.changes).issubset(row.changes) or row.through is None:
                continue
            left = row.since
            if row.proof == "snapshot":
                if selection.mode != "latest" or not start == row.through == at:
                    continue
                left = row.through
            if left is not None:
                spans.setdefault(pools[row.source], []).append((left, row.through))
        for pool, segments in spans.items():
            end = _horizon(start, segments)
            if end is not None:
                until.setdefault(pool, {})[member] = end
    missing: set[str] = set()
    horizon: datetime | None = None
    complete = True
    for group in rules.groups:
        if group.combine:
            members = until.get(group.sources[0], {})
        else:
            sources = [until.get(source, {}) for source in group.sources]
            # No mixing between sources, even if their partial results add up.
            full = [source for source in sources if len(source) == len(required)]
            members = max(full, key=lambda source: min(source.values()), default={})
        missing.update(required.keys() - members.keys())
        for member, time in members.items():
            if at - time > timedelta(seconds=seconds):
                missing.add(member)
            horizon = min(horizon, time) if horizon else time
        if len(members) != len(required):
            complete = False
    return Coverage(
        horizon if complete else None, frozenset(missing), frozenset(conflicts), seconds
    )
