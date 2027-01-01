"""Resolve original publications under ordered delivery and identity locks."""

from dataclasses import dataclass
from uuid import UUID, uuid4

from sqlalchemy import func, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.original_delivery import OriginalDelivery, Recipient
from app.domain.knowledge_identity import (
    Keys,
    Prior,
    PublicationRules,
    SourcePage,
    SourceRead,
    decide,
    keys,
)
from app.domain.original_evidence import Origin
from app.domain.semantic_catalog import fingerprint
from app.domain.user_data import UserDataError
from app.domain.user_library import PUBLIC_OWNER
from app.infrastructure.models.knowledge_arrival import KnowledgeArrival as Arrival
from app.infrastructure.models.semantic_catalog import SemanticConcept, SemanticSource
from app.infrastructure.models.user_data import UserDataHolding as Holding
from app.infrastructure.models.user_data import (
    UserDataItem as Item,
)
from app.infrastructure.models.user_data import (
    UserDataVersion as Version,
)
from app.infrastructure.repositories.library_search import held_versions

SOURCE = "knowbase.publication"
REVISION = "2"
ISSUED = ("new", "correction")


async def published_rules(
    db: AsyncSession, source: str, revision: str, kind: str
) -> SemanticSource:
    """The desk and admission consume the very same, complete publication."""
    src = await db.get(SemanticSource, (source, revision))
    terms = await db.scalars(
        select(SemanticConcept).filter_by(source=source, revision=revision, kind=kind)
    )
    indexed = {
        t.code: t.attributes for t in terms if t.label == t.attributes.get("label")
    }
    if (
        not src
        or not indexed
        or src.snapshot != indexed
        or src.digest != fingerprint(indexed)
    ):
        raise UserDataError(
            503, "identity_policy_unavailable", "check published identity rules"
        )
    return src


async def policies(db: AsyncSession, revision: str = REVISION) -> PublicationRules:
    src = await published_rules(db, SOURCE, revision, "knowledge_type")
    return PublicationRules.model_validate(
        dict(source=SOURCE, revision=revision, digest=src.digest, rules=src.snapshot)
    )


@dataclass(frozen=True)
class Plan:
    target: Recipient
    arrival: Arrival
    replay: bool = False
    previous: Version | None = None


async def _lock(db: AsyncSession, tokens: set[str]) -> None:
    # Use a separate advisory namespace from classification publication.
    for token in sorted(tokens):
        await db.execute(select(func.pg_advisory_xact_lock(4910, func.hashtext(token))))


async def prepare(
    db: AsyncSession, delivery: OriginalDelivery, targets: list[Recipient]
) -> list[Plan]:
    origin = delivery.origin
    rule = (await policies(db)).rules.get(origin.kind)
    checks = [
        keys(origin, rule, t.description, public=t.owner == PUBLIC_OWNER)
        for t in targets
    ]
    await _lock(db, {f"handoff/{t.realm}/{origin.handoff}" for t in targets})
    await _lock(
        db,
        {
            f"identity/{t.realm}/{digest}"
            for t, key in zip(targets, checks, strict=True)
            if isinstance(key, Keys)
            for digest in (key.business, key.source, key.related)
            if digest
        },
    )
    return [
        await _plan(db, delivery, t, key)
        for t, key in zip(targets, checks, strict=True)
    ]


async def _legacy(
    db: AsyncSession, delivery: OriginalDelivery, target: Recipient
) -> UUID | None:
    # A historic source locator can raise a question, never settle it.
    locator = (Item.provenance["channel"].astext == delivery.channel) & (
        Item.provenance["channel_doc_id"].astext == delivery.channel_doc_id
    )
    d = target.description
    if (
        target.owner == PUBLIC_OWNER
        and delivery.origin.kind == "periodic"
        and d.subject
        and d.period_start
        and d.period_end
    ):
        locator = or_(
            locator,
            (Item.subject_code == d.subject)
            & (Item.doc_type == d.doc_type)
            & (Item.period_start == d.period_start)
            & (Item.period_end == d.period_end)
            & (Item.doc_edition == d.edition),
        )
    if target.owner != PUBLIC_OWNER:
        locator = locator & (
            Item.provenance["item_ref"].astext == target.entitlement["item_ref"]
        )
    return await db.scalar(
        select(Arrival.id)
        .select_from(Arrival)
        .join(Version, Version.id == Arrival.version_id)
        .join(Item, Item.id == Version.item_id)
        .where(Arrival.decision == "legacy", Arrival.owner == target.owner, locator)
        .order_by(Version.version_no.desc(), Arrival.id)
        .limit(1)
    )


def _prior(pair: tuple[Arrival, Version] | None) -> Prior | None:
    if not pair:
        return None
    row, ver = pair
    origin = Origin.model_validate(row.evidence["origin"])
    assert row.source_key and row.business_key and row.origin_revision
    return Prior(
        row.source_key,
        row.business_key,
        row.origin_revision,
        ver.sha256,
        origin.corrects,
        ver.disclosed_on,
        origin.related,
    )


async def _plan(
    db: AsyncSession,
    delivery: OriginalDelivery,
    target: Recipient,
    identity: Keys | str,
) -> Plan:
    proof = delivery.origin
    evidence = delivery.evidence(target)
    signature = fingerprint([evidence, delivery.sha256])
    previous = select(Arrival).filter_by(realm=target.realm, handoff=proof.handoff)
    replay = await db.scalar(previous.where(Arrival.request == signature))
    if replay:
        return Plan(target, replay, replay=True)
    row = Arrival(
        id=uuid4(),
        owner=target.owner,
        realm=target.realm,
        handoff=proof.handoff,
        request=signature,
        policy=REVISION,
        evidence=evidence,
        sha256=delivery.sha256,
        origin_revision=proof.revision or str(proof.handoff),
        decision="review",
    )
    duplicate = await db.scalar(previous.where(Arrival.reason != "handoff_conflict"))
    if duplicate:
        row.reason = "handoff_conflict"
        row.prior = duplicate.id
        return Plan(target, row)
    if isinstance(identity, str):
        row.reason = identity
        return Plan(target, row)
    row.source_key = identity.source
    row.business_key = identity.business
    evidence["terms"] = identity.terms
    if proof.related:
        # A separate erratum/replacement never advances or authorizes its target.
        disclosed = target.description.disclosed_on
        linked = (
            await db.execute(
                select(Arrival.id, Version.disclosed_on)
                .join(Version, Version.id == Arrival.version_id)
                .where(
                    Arrival.realm == target.realm,
                    Arrival.owner == target.owner,
                    Arrival.decision.in_(ISSUED),
                    Arrival.source_key == identity.related,
                    Arrival.origin_revision == proof.related.revision,
                )
            )
        ).one_or_none()
        if not linked or (
            linked.disclosed_on and disclosed and disclosed < linked.disclosed_on
        ):
            row.reason = "relation_unverified"
            return Plan(target, row)
        row.related = linked.id
    issued = (
        select(Arrival, Version)
        .join(Version, Version.id == Arrival.version_id)
        .where(
            Arrival.realm == target.realm,
            Arrival.decision.in_(ISSUED),
            or_(
                Arrival.source_key == identity.source,
                Arrival.business_key == identity.business,
            ),
        )
    )
    latest = (
        (await db.execute(issued.order_by(Version.version_no.desc()).limit(1)))
        .tuples()
        .first()
    )
    exact = (
        (
            await db.execute(
                issued.where(Arrival.origin_revision == row.origin_revision).limit(1)
            )
        )
        .tuples()
        .first()
    )
    if not latest:
        historic = await _legacy(db, delivery, target)
        if historic:
            row.prior = historic
            row.reason = "historic_evidence"
            return Plan(target, row)
    row.decision, row.reason = decide(
        proof,
        identity,
        delivery.sha256,
        target.description.disclosed_on,
        exact=_prior(exact),
        latest=_prior(latest),
    )
    witness = exact or latest
    if witness:
        row.prior = witness[0].id
        if row.decision == "forward":
            row.version_id = witness[1].id
            row.object_key = witness[1].object_key
        elif row.decision == "correction" and target.owner != PUBLIC_OWNER:
            # Private versions belong to the owner and require their decision.
            row.decision, row.reason = "review", "owner_decision"
    return Plan(target, row, previous=witness[1] if witness else None)


async def held_sources(
    db: AsyncSession,
    subject: str,
    item: UUID,
    version: int,
    holding: UUID | None,
    page: int,
) -> SourcePage | None:
    # The selected right and delivered version must be live in this same query.
    visible = held_versions(subject, version).where(Item.id == item)
    if holding is not None:
        visible = visible.where(Holding.id == holding)
    entitled = (
        visible.with_only_columns(
            Version.id,
            (
                (Item.owner_subject == PUBLIC_OWNER) & (Item.current_version > version)
            ).label("corrected"),
        )
        .limit(1)
        .subquery()
    )
    receipts = (
        select(
            Arrival.version_id,
            Arrival.evidence["provenance"]["channel"].astext.label("channel"),
            Arrival.evidence["origin"]["issuer"].astext.label("issuer"),
            Arrival.evidence["origin"]["publication"].astext.label("publication"),
            Arrival.evidence["origin"]["revision"].astext.label("revision"),
            Arrival.decision,
            Arrival.policy,
            Arrival.evidence["origin"]["related"].label("related"),
            Arrival.created_at.label("received"),
        )
        .where(Arrival.version_id == entitled.c.id)
        .order_by(Arrival.created_at, Arrival.id)
        .limit(21)
        .offset(page * 20)
        .lateral()
    )
    rows = (
        (
            await db.execute(
                select(entitled.c.corrected, receipts).select_from(
                    entitled.outerjoin(receipts, true())
                )
            )
        )
        .mappings()
        .all()
    )
    if not rows:
        return None
    return SourcePage(
        sources=[
            SourceRead.model_validate(row) for row in rows[:20] if row["decision"]
        ],
        more=len(rows) > 20,
        corrected=rows[0]["corrected"],
    )
