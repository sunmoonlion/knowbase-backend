"""One authorized projection for the record list and all edition drill-downs."""

from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy import Date, Integer, String, Uuid, case, cast, func, or_, select, text

from app.application.dto import governed_editions as m
from app.application.errors.exceptions import AppException, NotFoundError
from app.domain.specialty_display import affiliation_paths, vocabulary
from app.domain.user_library import PUBLIC_OWNER
from app.domain.vocabulary import DOC_CLASSES, DOC_TYPES, types_of
from app.infrastructure.models.knowledge_arrival import KnowledgeArrival as Arrival
from app.infrastructure.models.user_data import (
    UserDataItem as Item,
)
from app.infrastructure.models.user_data import (
    UserDataMaterialLog as Log,
)
from app.infrastructure.models.user_data import (
    UserDataVersion as Version,
)
from app.infrastructure.repositories.classification import catalog
from app.infrastructure.repositories.intake_case import (
    EDITION_LINKS,
    LIVE_ASSIGNMENT,
    Assigned,
)
from app.infrastructure.repositories.library_search import classification_decision


async def options(a: Assigned) -> m.Options:
    a.actor_scope()
    return m.Options(
        categories={key: v[0] for key, v in DOC_CLASSES.items()},
        types=DOC_TYPES,
        catalog=vocabulary(await catalog(a.db)),
    )


# A new failed reading must not erase or change the history of an accepted one.
_LATEST = """
 SELECT DISTINCT ON (r.version_id,r.kind) r.version_id,r.kind,r.id,
        r.rendition_no AS number,
        r.processor_version AS rule,
        CASE WHEN r.status='ready' AND ar.current IS NOT TRUE THEN 'review'
             ELSE r.status END AS quality
 FROM user_data_rendition r LEFT JOIN approved_reading ar ON ar.rendition_id=r.id
 ORDER BY r.version_id,r.kind,r.rendition_no DESC
"""


def _visible(a: Assigned):
    assignments = (
        text(
            """
        SELECT DISTINCT ON (l.version_id) l.version_id,c.id AS linked,c.revision
        FROM ("""
            + EDITION_LINKS
            + """) l JOIN data_case c ON c.id=l.case_id
        """
            + LIVE_ASSIGNMENT
            + """
        ORDER BY l.version_id,c.received_at DESC,c.id
    """
        )
        .bindparams(**a.actor_scope())
        .columns(version_id=Uuid, linked=Uuid, revision=Integer)
        .subquery()
    )
    public = Item.owner_subject == PUBLIC_OWNER
    current = Item.current_version == Version.version_no
    original = (
        select(Arrival.version_id, Arrival.evidence)
        .where(
            Arrival.realm == "disclosure",
            Arrival.owner == PUBLIC_OWNER,
            Arrival.decision.in_(("new", "correction")),
        )
        .distinct(Arrival.version_id)
        .order_by(Arrival.version_id, Arrival.created_at, Arrival.id)
        .subquery()
    )
    fields = original.c.evidence["description"]
    qualities = (
        text(
            """
        SELECT version_id, CASE WHEN bool_or(quality='failed') THEN 'failed'
            WHEN bool_or(quality='review') THEN 'review'
            WHEN bool_or(quality='pending') THEN 'pending' ELSE 'ready' END AS quality
        FROM ("""
            + _LATEST
            + """) latest GROUP BY version_id
    """
        )
        .columns(version_id=Uuid, quality=String)
        .subquery()
    )
    return (
        select(
            Version.id.label("edition"),
            Version.version_no.label("version"),
            Item.id.label("material"),
            public.label("public"),
            assignments.c.linked.label("case"),
            assignments.c.revision,
            case(
                (
                    public,
                    func.coalesce(
                        original.c.evidence["name"].astext, case((current, Item.name))
                    ),
                )
            ).label("name"),
            case((public, fields["subject"].astext)).label("subject"),
            case((public, fields["doc_type"].astext)).label("doc_type"),
            case((public, cast(fields["period_start"].astext, Date))).label("start"),
            case((public, cast(fields["period_end"].astext, Date))).label("end"),
            case((public, Version.disclosed_on)).label("disclosed"),
            Item.content_origin.label("origin"),
            func.coalesce(qualities.c.quality, "missing").label("quality"),
            Item.disabled_at.is_not(None).label("disabled"),
            current.label("current"),
            Version.created_at.label("created"),
        )
        .select_from(Version)
        .join(Item, Item.id == Version.item_id)
        .outerjoin(assignments, assignments.c.version_id == Version.id)
        .outerjoin(original, original.c.version_id == Version.id)
        .outerjoin(qualities, qualities.c.version_id == Version.id)
        .where(Item.purged_at.is_(None), or_(public, assignments.c.linked.is_not(None)))
    )


async def search(a: Assigned, p: m.Query) -> m.Page:
    scoped = _visible(a)
    if p.classification:
        scoped = scoped.where(
            Item.owner_subject == PUBLIC_OWNER,
            Version.version_no == Item.current_version,
            classification_decision(await catalog(a.db), p.classification),
        )
    source = scoped.cte()
    c = source.c
    query = select(
        source,
        func.count().over().label("total"),
        func.row_number()
        .over(order_by=(c.created.desc(), c.version.desc(), c.edition))
        .label("position"),
    )
    if p.material:
        query = query.where(c.material == p.material)
    if p.origin:
        query = query.where(c.origin == p.origin)
    if p.quality:
        query = query.where(c.quality == p.quality)
    if target := p.doc_type or p.category:
        query = query.where(c.doc_type.in_(types_of(target)))
    if p.subject:
        query = query.where(c.subject == p.subject)
    if p.q:
        query = query.where(c.name.icontains(p.q, autoescape=True))
    if p.start:
        query = query.where(c.end >= p.start)
    if p.end:
        query = query.where(c.end <= p.end)
    window = query.cte()
    page = select(window).order_by(window.c.position).limit(p.limit + 1)
    if p.after:
        page = page.where(
            window.c.position
            > select(window.c.position)
            .where(window.c.edition == p.after)
            .correlate(None)
            .scalar_subquery()
        )
    rows = (await a.db.execute(page)).mappings().all()
    if p.after and not rows:
        raise AppException("scope_changed", 409)
    records = [m.Record.model_validate(row) for row in rows[: p.limit]]
    return m.Page(
        records=records,
        total=rows[0]["total"] if rows else 0,
        after=records[-1].edition if len(rows) > p.limit else None,
    )


def _location(value: str | None) -> str | None:
    if not value:
        return None
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme in ("http", "https")
            and parsed.hostname
            and not parsed.username
        ):
            return parsed._replace(query="", fragment="").geturl()
    except ValueError:
        pass
    return None


async def detail(a: Assigned, key: UUID) -> m.Detail:
    scoped = _visible(a).cte()
    material = (
        select(scoped.c.material).where(scoped.c.edition == key).scalar_subquery()
    )
    rows = (
        await a.db.execute(
            select(scoped)
            .where(scoped.c.material == material)
            .order_by(scoped.c.version.desc())
        )
    ).mappings()
    versions = [m.Record.model_validate(row) for row in rows]
    record = next((row for row in versions if row.edition == key), None)
    if not record:
        raise NotFoundError()
    if not record.public and record.case and record.revision:
        if await a.edition(record.case, record.revision) != key:
            raise NotFoundError()
    readings = (
        await a.db.execute(
            text(
                """
      SELECT kind,number,rule,quality,
        CASE WHEN :public AND r.quality='ready' THEN r.id END AS pin,
        CASE WHEN kind='table' THEN (SELECT count(*) FROM user_data_fact_raw
             WHERE rendition_id=r.id) END AS raw,
        CASE WHEN kind='table' THEN (SELECT count(*) FROM user_data_fact
             WHERE rendition_id=r.id) END AS facts
        FROM ("""
                + _LATEST
                + """) r WHERE r.version_id=:edition ORDER BY kind
    """
            ),
            dict(edition=key, public=record.public),
        )
    ).mappings()
    detail = m.Detail(
        record=record,
        versions=versions,
        readings=[m.Reading.model_validate(row) for row in readings],
        sources=[],
        readable=False,
        editable=False,
        description_revision=None,
        groups={},
        paths=[],
        saved_paths=[],
        history=[],
    )
    if not record.public:
        return detail
    item = await a.db.scalar(
        select(Item)
        .where(
            Item.id == record.material,
            Item.owner_subject == PUBLIC_OWNER,
            Item.purged_at.is_(None),
        )
        .with_for_update(read=True)
    )
    if not item:
        raise NotFoundError()
    detail.readable = item.disabled_at is None and item.deleted_at is None
    sources = await a.db.execute(
        text("""
       SELECT v.id AS edition,v.sha256 AS digest,v.size_bytes AS size,
              v.media_type AS media,v.created_at AS received,v.source_url,
          (SELECT count(*) FROM user_data_use
            WHERE item_id=v.item_id AND version_no=v.version_no
             AND withdrawn_at IS NULL) AS "references",
          (SELECT count(*) FROM user_data_run_grant_item
            WHERE item_id=v.item_id AND version_no=v.version_no) AS grants,
          (SELECT count(*) FROM user_data_read
            WHERE item_id=v.item_id AND version_no=v.version_no) AS reads
       FROM user_data_version v WHERE item_id=:item AND v.id=ANY(:editions)
       ORDER BY version_no DESC
    """),
        dict(item=item.id, editions=[v.edition for v in versions]),
    )
    detail.sources = [
        m.Source.model_validate({**row, "location": _location(row["source_url"])})
        for row in sources.mappings()
    ]
    log = await a.db.scalars(
        select(Log.review)
        .where(
            Log.item_id == item.id,
            Log.review["edition"].astext == str(key),
        )
        .order_by(Log.at.desc(), Log.id)
    )
    detail.history = [m.Receipt.model_validate(entry) for entry in log if entry]
    if item.current_version == record.version:
        detail.editable = (
            a.duty == "knowbase.intake"
            and item.disabled_at is None
            and item.deleted_at is None
        )
        detail.description_revision = item.description_revision
        detail.groups = item.affiliations
        if item.affiliations:
            detail.paths = affiliation_paths(await catalog(a.db), item.affiliations)
            detail.saved_paths = affiliation_paths(
                await catalog(a.db, revision=item.classification_revision),
                item.affiliations,
            )
    return detail
