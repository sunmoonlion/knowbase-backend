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
from app.domain.organization_delivery import Order
from app.domain.semantic_catalog import fingerprint
from app.domain.user_library import PUBLIC_OWNER, RESOLVABLE
from app.infrastructure.models.knowledge_arrival import KnowledgeArrival as Arrival
from app.infrastructure.models.user_data import UserDataHolding as Holding
from app.infrastructure.models.user_data import UserDataItem as Item
from app.infrastructure.models.user_data import UserDataVersion as Version
from app.infrastructure.repositories import object_evidence as evidence
from app.infrastructure.repositories.library_search import held_editions
from app.infrastructure.repositories.object_sources import Edition, day_window, match
from app.infrastructure.repositories.organization_views import released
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
        # A second authorized edition can conflict with the requested one.
        # Only fetch the same owner's assertions on the same subject and predicate.
        related = text("""
            SELECT b.edition FROM graph_personal_event a
            JOIN user_data_version v ON v.id=a.edition
            JOIN graph_personal_event b ON b.owner=a.owner AND b.subject=a.subject
              AND b.domain=a.domain AND b.predicate=a.predicate AND b.action='connect'
            WHERE a.owner=:actor AND a.action='connect' AND v.item_id=:material
              AND v.version_no=:version
        """).bindparams(actor=owner, material=pin.material, version=pin.version)
        query = query.where(
            or_(
                (Version.item_id == pin.material) & (Version.version_no == pin.version),
                Version.id.in_(related),
            )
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
    if pin and not any(
        (f.sheet.material, f.sheet.version) == (pin.material, pin.version)
        for f in result.values()
    ):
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


@dataclass(frozen=True)
class Suggestion:
    value: str
    citation: p.Citation


def stamp(value: str, citation: p.Citation) -> str:
    return fingerprint([value, citation.model_dump(mode="json")])


Suggestions = dict[UUID, dict[tuple[UUID, int], Suggestion]]


async def suggestions(
    db: AsyncSession, owner: str, editions: set[UUID], *, lock: bool
) -> Suggestions:
    result: Suggestions = {edition: {} for edition in editions}
    if not result:
        return result
    rows = await db.execute(
        text(
            """
        SELECT w.id,w.version_id,w.request,w.holding_id,w.read_id,w.candidates,
               w.revoked_at,w.task_id
          FROM organization_work w
          JOIN user_data_version v ON v.id=w.version_id
          JOIN user_data_item i ON i.id=v.item_id AND i.current_version=v.version_no
         WHERE w.owner=:owner AND w.version_id=ANY(CAST(:ids AS uuid[]))
           AND w.state='ready' AND w.revoked_at IS NULL AND w.candidates IS NOT NULL
         ORDER BY w.version_id,w.id
    """
            + (" FOR SHARE OF w" if lock else "")
        ),
        dict(owner=owner, ids=list(editions)),
    )
    for row in rows.mappings():
        order = Order.model_validate(row["request"])
        pin = order.pin
        release = await released(db, owner, row, order, lock=lock)
        if not release or not release.current:
            continue
        edits = {d.position: d.adopted for d in release.decisions}
        for position, original in enumerate(release.candidates.items):
            item = edits.get(position, original)
            if not item or item.kind not in ("entity", "relation"):
                continue
            result[row["version_id"]][row["id"], position] = Suggestion(
                item.value,
                p.Citation(
                    pair=p.Pair(left=item.left, right=item.right)
                    if item.left and item.right
                    else None,
                    work=row["id"],
                    position=position,
                    read=row["read_id"],
                    reading=pin.reading,
                    edition=pin.edition,
                    line=item.line,
                    text=release.evidence[item.line],
                ),
            )
    return result


async def names(
    db: AsyncSession,
    owner: str,
    rules: dict[str, Rule],
    values: set[str],
    needed: set[UUID],
    *,
    q: str | None = None,
    quotes: Suggestions | None = None,
    lock: bool = False,
) -> dict[UUID, Name]:
    # Keys are the exact authority revisions, never the display text.
    result: dict[UUID, Name] = {}
    event = table(
        "graph_personal_event",
        *[
            column(k)
            for k in (
                "owner",
                "operation",
                "edition",
                "label",
                "entity",
                "action",
                "work",
                "position",
                "suggestion",
            )
        ],
    )
    e = event.c
    private = (
        held(owner)
        .join(event, e.edition == Version.id)
        .where(e.owner == owner, e.action == "create")
        .with_only_columns(
            e.operation, e.label, e.entity, e.edition, e.work, e.position, e.suggestion
        )
    )
    if q is not None:
        private = private.where(func.strpos(func.lower(e.label), q.lower()) > 0)
    else:
        private = private.where(or_(e.operation.in_(needed), e.label.in_(values)))
    if lock:
        private = private.with_for_update(read=True, of=[Item, Version, Holding])
    rows = (await db.execute(private)).all()
    if quotes is None:
        quotes = {}
    missing = {r.edition for r in rows if r.work and r.edition not in quotes}
    quotes.update(await suggestions(db, owner, missing, lock=lock))
    for row in rows:
        if row.work:
            origin = quotes[row.edition].get((row.work, row.position))
            if not origin or row.suggestion != stamp(origin.value, origin.citation):
                continue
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
    citation: p.Citation | None = None


def hints(
    file: File,
    rules: dict[str, Rule],
    catalog: list[Name],
    proposed: dict[tuple[UUID, int], Suggestion],
) -> list[Hint]:
    original = file.original

    def matches(value: str) -> list[Name]:
        # A name created from this clue cannot replace the decided candidate.
        return [
            n
            for n in catalog
            if n.private_origin != file.sheet.edition
            and value in (n.obj.identifier, n.obj.label)
        ]

    result = [
        Hint("relation", s.value, None, [], None, False, s.citation)
        if s.citation.pair
        else Hint("entity", s.value, None, matches(s.value), None, False, s.citation)
        for s in proposed.values()
    ]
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
    if file.subject and not any(
        not h.citation and h.value == file.subject for h in result
    ):
        value = file.subject
        hits = matches(value)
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
