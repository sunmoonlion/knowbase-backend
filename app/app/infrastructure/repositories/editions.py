"""Read the publisher's evidence and active rules for the permitted candidates."""

import json
from collections import defaultdict
from dataclasses import replace
from datetime import datetime
from uuid import UUID

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.edition_request import Selection
from app.domain.edition_selection import Finding, Publication, Use, judge
from app.domain.original_evidence import Origin, Purpose
from app.domain.user_data import conflict
from app.domain.user_facts import Market
from app.domain.user_library import PUBLIC_OWNER
from app.domain.user_resolution import BoundEdition, Candidate
from app.domain.user_runs import DISPLAY_APP_OF
from app.infrastructure.models.knowledge_arrival import KnowledgeArrival as Arrival
from app.infrastructure.models.user_data import UserDataItem as Item
from app.infrastructure.models.user_data import UserDataVersion as Version
from app.infrastructure.repositories.round_deliveries import delivered_version
from app.infrastructure.repositories.verification import effective_rules


def _edition(item: Item, version: Version, arrivals: list[Arrival]) -> Publication:
    """A correction to subject, period or edition must not transplant evidence."""
    origins: list[Origin] = []
    for delivery in arrivals:
        description = delivery.evidence.get("description")
        if not isinstance(description, dict) or not all(
            description.get(name) == value
            for name, value in (
                ("subject", item.subject_code),
                ("doc_type", item.doc_type),
                ("edition", item.doc_edition),
                ("period_start", item.period_start and item.period_start.isoformat()),
                ("period_end", item.period_end and item.period_end.isoformat()),
            )
        ):
            continue
        origin = Origin.model_validate(delivery.evidence["origin"])
        if (
            origin.observation
            and origin.observation.disclosed
            and version.disclosed_on
            and origin.observation.disclosed.date() != version.disclosed_on
        ):
            continue
        origins.append(origin)
    identity = {(o.publication, o.revision, o.corrects) for o in origins}
    if len(identity) != 1:
        return Publication(version.version_no, version.sha256)
    name, revision, prior = identity.pop()
    return Publication(
        version.version_no,
        version.sha256,
        name,
        revision,
        prior,
        tuple(o.observation for o in origins if o.observation),
    )


async def assess(
    db: AsyncSession,
    subject: str,
    app: str,
    candidates: list[Candidate],
    use: Use,
) -> dict[tuple[str, int], Finding]:
    if not candidates:
        return {}
    output: dict[tuple[str, int], Finding] = {}
    ids: set[UUID] = set()
    wanted = {(c.material_id, c.version_no) for c in candidates}
    for c in candidates:
        if use.selection is None and c.content_origin in ("upload", "output"):
            # A file explicitly displayed by its owner is that version only.
            output[c.material_id, c.version_no] = Finding(
                mode="fixed", state="satisfied", reason="display"
            )
        else:
            ids.add(UUID(c.material_id))
    if ids:
        for version, finding in (await _inspect(db, subject, app, ids, use)).items():
            key = str(version.item_id), version.version_no
            if key in wanted:
                output[key] = finding
    return output


async def market_versions(
    db: AsyncSession, candidates: Select[tuple[UUID]], scope: Market
) -> list[UUID]:
    """Verify the chain before ranking. A fact id is an exact citation."""
    use = Use(scope.at, None, initial_only=scope.initial_only)
    findings = await _inspect(db, PUBLIC_OWNER, scope.app, candidates, use)
    allowed: list[UUID] = []
    for version, finding in findings.items():
        if finding.state == "unverified":
            raise conflict(
                "edition_unverified",
                f"Publication pending verification: {finding.reason}",
            )
        if finding.state == "satisfied":
            allowed.append(version.id)
    return allowed


async def _inspect(
    db: AsyncSession,
    subject: str,
    app: str,
    ids: set[UUID] | Select[tuple[UUID]],
    use: Use,
) -> dict[Version, Finding]:
    purpose: Purpose = "test" if app == DISPLAY_APP_OF["test"] else "delegation"
    output: dict[Version, Finding] = {}
    records = (
        await db.execute(
            select(Item, Version, Arrival)
            .join(Version, Version.item_id == Item.id)
            .outerjoin(
                Arrival,
                (Arrival.version_id == Version.id)
                & (Arrival.sha256 == Version.sha256)
                & Arrival.owner.in_((subject, PUBLIC_OWNER))
                & Arrival.decision.in_(("new", "correction", "forward")),
            )
            .where(Item.id.in_(ids))
            .order_by(Item.id, Version.version_no, Arrival.id)
        )
    ).all()
    info: dict[UUID, Item] = {}
    files: dict[tuple[UUID, int], Version] = {}
    entries: dict[UUID, list[Arrival]] = defaultdict(list)
    for item, version, row in records:
        if (
            use.source_query
            and not use.selection
            and row
            and row.owner == subject
            and json.loads(use.source_query).get("request_id")
            and item.content_origin == "collected"
            and item.provenance.get("source_query") == use.source_query
            and Origin.model_validate(row.evidence["origin"]).kind == "response"
        ):
            output[version] = Finding(
                mode="fixed", state="satisfied", reason="response"
            )
        info[item.id] = item
        files[item.id, version.version_no] = version
        if row is not None:
            entries[version.id].append(row)
    selection = use.selection or Selection(mode="latest", at=use.now)
    cycle = selection.cycle
    delivered = await delivered_version(db, subject, cycle) if cycle else None
    series: dict[UUID, list[Publication]] = defaultdict(list)
    for version in files.values():
        publication = _edition(info[version.item_id], version, entries[version.id])
        if cycle and version.id == delivered:
            publication = replace(publication, deliveries=(cycle,))
        series[version.item_id].append(publication)
    if use.initial_only:
        selection = selection.model_copy(update={"initial_only": True})
    policies = await effective_rules(
        db, purpose, {i.doc_type for i in info.values() if i.doc_type}
    )
    for ident, editions in series.items():
        active = policies.get(info[ident].doc_type or "")
        results = judge(str(ident), editions, selection, purpose, active, use.now)
        for number, result in results.items():
            version = files[ident, number]
            if (
                use.selection is None
                and use.cutoff_day
                and use.cutoff_day != use.now.date()
            ):
                result = Finding(
                    mode="as_of", state="unverified", reason="cutoff_missing"
                )
            output.setdefault(version, result)
    return output


async def require_current(
    db: AsyncSession,
    subject: str,
    app: str,
    approved: tuple[BoundEdition, ...],
    now: datetime,
) -> None:
    """The caller holds the input locks through the grant insert."""
    groups: dict[Use, list[Candidate]] = defaultdict(list)
    for proof in approved:
        groups[proof.usage(now)].append(proof.candidate)
    for use, items in groups.items():
        current = await assess(db, subject, app, items, use)
        for item in items:
            result = current.get((item.material_id, item.version_no))
            if not result or result.state != "satisfied" or result != item.finding:
                raise conflict(
                    "evidence_changed", "Recheck the original edition requirement"
                )
