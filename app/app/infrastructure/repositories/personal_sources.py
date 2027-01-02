"""Build the private view from live holdings and current, approved identities.

No receipt, owner or AI output can turn a personal hint into a public approval.
"""

from dataclasses import dataclass
from datetime import date, datetime
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import Date, Row, Select, column, func, or_, table, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import NotFoundError
from app.domain import object_rules as g
from app.domain import personal_objects as p
from app.domain.object_identities import Authority, Term
from app.domain.semantic_catalog import fingerprint
from app.domain.user_library import PUBLIC_OWNER, RESOLVABLE
from app.infrastructure.models.knowledge_arrival import KnowledgeArrival as Arrival
from app.infrastructure.models.user_data import UserDataHolding as Holding
from app.infrastructure.models.user_data import UserDataItem as Item
from app.infrastructure.models.user_data import UserDataVersion as Version
from app.infrastructure.repositories import object_evidence as evidence
from app.infrastructure.repositories.library_search import held_editions
from app.infrastructure.repositories.object_sources import Edition, day_window, match
from app.infrastructure.repositories.restrictions import enabled, public_original


@dataclass(frozen=True)
class File:
    sheet: p.Sheet
    subject: str | None
    checked: bool
    start: date | None
    end: date | None
    original: Edition | None


def held(owner: str) -> Select[tuple[Item, Holding, Version]]:
    return held_editions(owner).where(
        Holding.basis.in_(("upload", "collect", "purchase", "reference")),
        enabled(Version.id),
        or_(Item.owner_subject != PUBLIC_OWNER, public_original(lock=False)),
    )


async def files(db: AsyncSession, owner: str, pin: p.Pin | None) -> dict[UUID, File]:
    # Select a live way back into the edition, without duplicating multiple rights.
    query = (
        held(owner)
        .outerjoin(
            Arrival,
            (Arrival.version_id == Version.id)
            & (Arrival.owner == Item.owner_subject)
            & (Arrival.sha256 == Version.sha256)
            & Arrival.decision.in_(("new", "correction")),
        )
        .with_only_columns(
            Version.id.label("edition"),
            Version.item_id,
            Version.version_no,
            Version.sha256,
            Version.disclosed_on,
            Item.disclosed_on.label("described_day"),
            Version.created_at,
            Item.name,
            Item.current_version,
            Item.content_origin,
            Item.period_start,
            Item.period_end,
            Item.subject_code,
            Item.description_status,
            Holding.id.label("holding"),
            Holding.created_at.label("acquired"),
            Arrival.id.label("arrival"),
            Arrival.evidence["origin"].label("origin"),
            Arrival.evidence["provenance"]["channel"].astext.label("channel"),
            Arrival.evidence["description"]["subject"].astext.label("described"),
            Arrival.evidence["description"]["period_start"]
            .astext.cast(Date)
            .label("start"),
            Arrival.evidence["description"]["period_end"]
            .astext.cast(Date)
            .label("end"),
        )
        .distinct(Version.id)
        .order_by(Version.id, Holding.created_at, Holding.id)
    )
    if pin:
        query = query.where(
            Version.item_id == pin.material, Version.version_no == pin.version
        )
    result = {}
    for row in await db.execute(query):
        # Upload descriptions belong to the logical item (SDD 0043 §2.1).
        # Delivered originals instead carry their own dated description.
        uploaded = row.content_origin == "upload"
        current = uploaded or row.current_version == row.version_no
        sheet = p.Sheet(
            material=row.item_id,
            version=row.version_no,
            edition=row.edition,
            holding=row.holding,
            title=row.name,
            disclosed=row.disclosed_on or (row.described_day if current else None),
            updated=max(row.acquired, row.created_at),
            digest=fingerprint([owner, str(row.edition), row.sha256, row.name]),
        )
        original = None
        if row.origin and row.channel:
            original = Edition(
                edition=row.edition,
                arrival=row.arrival,
                sha256=row.sha256,
                channel=row.channel,
                disclosed=row.disclosed_on,
                origin=row.origin,
                subject=row.subject_code if current else row.described,
                described=row.described,
            )
        result[row.edition] = File(
            sheet,
            row.subject_code if current else row.described,
            uploaded and row.description_status in RESOLVABLE,
            row.start if original else row.period_start if current else None,
            row.end if original else row.period_end if current else None,
            original,
        )
    if pin and not result:
        raise NotFoundError()
    return result


@dataclass(frozen=True)
class Rule:
    operation: UUID
    rule: g.Rule
    active: bool


async def policies(db: AsyncSession, public: bool) -> dict[str, Rule]:
    if not public:
        return {}
    rows = await db.execute(
        text("""
        SELECT DISTINCT ON(p.domain) p.domain,p.operation,d.definition,
          NOT EXISTS (SELECT FROM graph_rule_event r WHERE r.domain=p.domain
            AND r.revision>p.revision AND r.action='retire') AS active
        FROM graph_rule_event p JOIN graph_rule_event d ON d.operation=p.proposal
        WHERE p.action='publish' ORDER BY p.domain,p.revision DESC
    """)
    )
    return {
        row.domain: Rule(
            row.operation, g.Rule.model_validate(row.definition), row.active
        )
        for row in rows
    }


@dataclass(frozen=True)
class Name:
    obj: p.Object
    source: Authority | None
    private_origin: UUID | None = None


def public_name(domain: str, row: Row) -> Name:
    basis = Authority.model_validate(row, from_attributes=True)
    return Name(
        p.Object(
            identity=basis.identity,
            authority=basis.operation,
            domain=domain,
            zone=row.zone,
            label=basis.label,
            entity=row.entity,
            namespace=basis.namespace,
            identifier=basis.identifier,
            term=Term.model_validate(basis, from_attributes=True),
        ),
        basis,
    )


async def names(
    db: AsyncSession,
    owner: str,
    rules: dict[str, Rule],
    values: set[str],
    needed: set[UUID],
    *,
    q: str | None = None,
    lock: bool = False,
) -> dict[UUID, Name]:
    # Keys are the exact authority revisions, never the display text.
    result: dict[UUID, Name] = {}
    event = table(
        "graph_personal_event",
        *[
            column(k)
            for k in ("owner", "operation", "edition", "label", "entity", "action")
        ],
    )
    e = event.c
    private = (
        held(owner)
        .join(event, e.edition == Version.id)
        .where(e.owner == owner, e.action == "create")
        .with_only_columns(e.operation, e.label, e.entity, e.edition)
    )
    if q is not None:
        private = private.where(func.strpos(func.lower(e.label), q.lower()) > 0)
    else:
        private = private.where(or_(e.operation.in_(needed), e.label.in_(values)))
    if lock:
        private = private.with_for_update(read=True, of=[Item, Version, Holding])
    for row in await db.execute(private):
        key = row.operation
        result[key] = Name(
            p.Object(
                identity=key,
                authority=key,
                domain=None,
                zone="UTC",
                label=row.label,
                entity=row.entity,
                namespace=None,
                identifier=None,
                term=None,
            ),
            None,
            row.edition,
        )
    for domain in rules:
        approved = evidence.approvals(domain, lock=lock)
        fields = approved.selected_columns
        if q is not None:
            approved = approved.where(
                or_(
                    func.strpos(func.lower(fields.label), q.lower()) > 0,
                    func.strpos(func.lower(fields.identifier), q.lower()) > 0,
                )
            )
        else:
            approved = approved.where(
                or_(
                    fields.operation.in_(needed),
                    fields.identifier.in_(values),
                    fields.label.in_(values),
                )
            )
        for row in await db.execute(approved):
            result[row.operation] = public_name(domain, row)
    return result


@dataclass(frozen=True)
class Hint:
    field: str
    value: str
    rule: UUID | None
    matches: list[Name]
    window: tuple[datetime, datetime] | None
    reliable: bool


def hints(file: File, rules: dict[str, Rule], catalog: list[Name]) -> list[Hint]:
    original = file.original
    result = []
    if original:
        for domain, item in rules.items():
            if not item.active:
                continue
            window = original.window(ZoneInfo(item.rule.zone))
            for field, value in match(item.rule, original):
                hits = [
                    n
                    for n in catalog
                    if n.obj.domain == domain
                    and n.obj.entity == field.entity
                    and n.obj.namespace == field.namespace
                    and n.obj.identifier == value
                ]
                result.append(
                    Hint(
                        field.field, value, item.operation, hits, window, field.reliable
                    )
                )
    if file.subject and not any(h.value == file.subject for h in result):
        value = file.subject
        # Creating a name from this very clue cannot replace the decided
        # candidate with a new suggestion on its next read.
        hits = [
            n
            for n in catalog
            if n.private_origin != file.sheet.edition
            and value in (n.obj.identifier, n.obj.label)
        ]
        # An unqualified subject cannot choose between fields, domains or names.
        keys = {(n.obj.domain, n.obj.entity, n.obj.namespace) for n in hits}
        domain = hits[0].obj.domain if hits and len(keys) == 1 else None
        policy = rules.get(domain) if domain else None
        window = None
        trusted = False
        if policy and policy.active and all(n.obj.identifier == value for n in hits):
            window = day_window(file.sheet.disclosed, ZoneInfo(policy.rule.zone))
            trusted = (
                not original
                and file.checked
                and any(
                    f.reliable
                    and f.namespace == hits[0].obj.namespace
                    and f.entity == hits[0].obj.entity
                    for f in policy.rule.identifiers
                )
            )
        result.append(
            Hint(
                "subject",
                value,
                policy.operation if policy else None,
                hits,
                window,
                trusted,
            )
        )
    return result
