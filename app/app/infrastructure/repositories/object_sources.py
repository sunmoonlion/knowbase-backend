"""Preview only immutable, approved publication metadata. Never use private holdings."""

from datetime import UTC, date, datetime, time, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import Select, String, column, select, table
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain import object_rules as g
from app.domain.original_evidence import Origin
from app.domain.semantic_catalog import fingerprint
from app.domain.user_library import PUBLIC_OWNER
from app.infrastructure.models.knowledge_arrival import KnowledgeArrival as Arrival
from app.infrastructure.models.user_data import (
    UserDataItem as Item,
)
from app.infrastructure.models.user_data import (
    UserDataVersion as Version,
)
from app.infrastructure.repositories.restrictions import public_original


class Edition(g.Record):
    edition: UUID
    arrival: UUID
    sha256: str
    channel: str
    subject: str | None
    described: str | None
    disclosed: date | None
    origin: Origin

    def value(self, field: str) -> str | None:
        if field == "issuer":
            return self.origin.issuer
        if field == "subject":
            return self.described if self.described == self.subject else None
        return self.origin.dimensions.get(field.removeprefix("dimension."))

    def window(self, zone: ZoneInfo) -> tuple[datetime, datetime] | None:
        point = self.origin.observation and self.origin.observation.disclosed
        if point:
            if self.disclosed and point.date() != self.disclosed:
                return None
            instant = point.astimezone(UTC)
            return instant, instant + timedelta(microseconds=1)
        return day_window(self.disclosed, zone)


def day_window(
    disclosed: date | None, zone: ZoneInfo
) -> tuple[datetime, datetime] | None:
    if disclosed and disclosed < date.max:
        start = datetime.combine(disclosed, time.min, zone)
        # A civil day can differ from 24 hours on either side of a transition.
        end = start + timedelta(days=1)
        if start.astimezone(UTC) < end.astimezone(UTC):
            return start.astimezone(UTC), end.astimezone(UTC)
    return None


_sources = table(
    "graph_source",
    column("channel", String),
    column("kind", String),
    column("domain", String),
)


def public_editions(
    domain: str,
    *,
    lock: bool = True,
) -> Select[
    tuple[UUID, UUID, str, str, str | None, str | None, date | None, dict[str, object]]
]:
    metadata = Arrival.evidence
    return (
        select(
            Arrival.id.label("arrival"),
            Version.id.label("edition"),
            Version.sha256,
            _sources.c.channel,
            Item.subject_code.label("subject"),
            metadata["description"]["subject"].astext.label("described"),
            Version.disclosed_on.label("disclosed"),
            metadata["origin"].label("origin"),
        )
        .select_from(Arrival)
        .join(
            Version,
            (Version.id == Arrival.version_id) & (Version.sha256 == Arrival.sha256),
        )
        .join(Item, Item.id == Version.item_id)
        .join(
            _sources,
            (_sources.c.channel == metadata["provenance"]["channel"].astext)
            & (_sources.c.kind == metadata["origin"]["kind"].astext),
        )
        .where(
            _sources.c.domain == domain,
            Arrival.owner == PUBLIC_OWNER,
            Arrival.realm == "disclosure",
            Arrival.decision.in_(("new", "correction")),
            metadata["origin"]["evidence"].astext.is_not(None),
            public_original(lock=lock),
        )
    )


def match(rule: g.Rule, item: Edition) -> list[tuple[g.Identifier, str]]:
    return [
        (field, value)
        for field in rule.identifiers
        if field.channel == item.channel
        and field.kind == item.origin.kind
        and (value := item.value(field.field))
    ]


async def impact(
    db: AsyncSession, desk: g.Desk, rule: g.Rule, change: g.Change
) -> g.Impact:
    current = desk.active and desk.active.rule
    before = set(current.identifiers) if current else set()
    after = set() if change.action == "retire" else set(rule.identifiers)
    zone = ZoneInfo(rule.zone)
    versions = identified = undated = conflicting = affected = 0
    signature = fingerprint(
        [
            desk.domain,
            change.model_dump(mode="json"),
            rule.model_dump(mode="json"),
            [s.model_dump() for s in desk.sources],
        ]
    )
    results = await db.stream(
        public_editions(desk.domain)
        .order_by(Version.id, Arrival.id)
        .with_for_update(read=True)
    )
    async for row in results.mappings():
        item = Edition.model_validate(row)
        time_range = item.window(zone)
        versions += 1
        signature = fingerprint([signature, item.model_dump(mode="json")])
        if time_range is None:
            undated += 1
        candidates = match(rule, item)
        identifiers = {(k.namespace, v) for k, v in candidates if k.reliable}
        if (
            time_range
            and time_range[0] >= rule.since
            and (not rule.until or time_range[1] <= rule.until)
        ):
            if len(identifiers) > len({system for system, _ in identifiers}):
                conflicting += 1
            elif identifiers:
                identified += 1
        if any(
            key.channel == item.channel and key.kind == item.origin.kind
            for key in before ^ after
        ) or (current != rule and (candidates or current and match(current, item))):
            affected += 1
    return g.Impact(
        versions=versions,
        identified=identified,
        undated=undated,
        conflicting=conflicting,
        affected=affected,
        digest=signature,
    )
