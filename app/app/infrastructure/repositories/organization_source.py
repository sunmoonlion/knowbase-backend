"""Resolve personal rights before a quote, dispatch, excerpt read or decision."""

from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import AppException
from app.domain.library_organization import Automatic, Preview, Selection
from app.domain.organization_delivery import (
    Account,
    Excerpt,
    Offer,
    Order,
    Pin,
    Quote,
    Release,
)
from app.domain.semantic_catalog import fingerprint
from app.domain.user_data import UserDataError, conflict, not_found, refused
from app.domain.user_readings import text_digest
from app.domain.user_runs import denied
from app.infrastructure.external import organization_turn
from app.infrastructure.models.user_data import UserDataRead
from app.infrastructure.repositories import reading_content
from app.infrastructure.repositories.reading_indexes import approved_source


@dataclass(frozen=True)
class Source:
    version_id: UUID
    holding: UUID
    pin: Pin
    body: str
    current: bool


async def lock_person(db: AsyncSession, owner: str) -> None:
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:owner,0))"),
        dict(owner="own-organization:" + owner),
    )


async def account(db: AsyncSession, owner: str) -> Account:
    issuer = await db.scalar(
        text("""
        SELECT issuer FROM auth_user WHERE subject=:owner
           AND surface='web' AND active FOR SHARE
    """),
        dict(owner=owner),
    )
    if not issuer:
        raise denied("account_inactive", "Check your account")
    return Account(issuer=issuer, subject=owner)


async def resolve(
    db: AsyncSession,
    owner: str,
    selection: Selection,
    *,
    holding: UUID | None = None,
    lock: bool = False,
    shorten: bool = False,
) -> Source:
    row = (
        await db.execute(
            text(
                """
        SELECT h.id, h.basis, v.id AS version_id,v.sha256,i.current_version,
               i.content_origin, i.owner_subject
          FROM user_data_version v JOIN user_data_item i ON i.id=v.item_id
          JOIN user_data_holding h ON h.item_id=v.item_id AND h.subject=:owner
           AND holding_covers(h.version_no,h.revoked_versions,v.version_no)
         WHERE i.id=:m AND v.version_no=:n AND h.ended_at IS NULL
           AND i.disabled_at IS NULL AND i.deleted_at IS NULL AND i.purged_at IS NULL
           AND (CAST(:holding AS uuid) IS NULL OR h.id=:holding)
         ORDER BY h.basis='upload' DESC,h.created_at,h.id LIMIT 1
    """
                + (" FOR SHARE OF i,v,h" if lock else "")
            ),
            dict(
                owner=owner, m=selection.material, n=selection.version, holding=holding
            ),
        )
    ).one_or_none()
    if not row:
        raise not_found("holding")
    if row.sha256 != selection.original:
        raise conflict("version_changed", "Check the original")
    # A purchase, reference or channel receipt alone proves no right to send to a model.
    if (
        row.owner_subject != owner
        or row.content_origin != "upload"
        or row.basis != "upload"
    ):
        raise denied("disclosure_unverified", "No model disclosure authority")
    reading = await db.scalar(
        text("""
        SELECT reading FROM indexable_text WHERE version=:version
    """),
        dict(version=row.version_id),
    )
    source = await approved_source(db, reading, lock=lock) if reading else None
    if (
        not source
        or source.original != selection.original
        or source.version != row.version_id
    ):
        raise conflict("text_required", "Check the approved text first")
    text_row = await reading_content.body(db, source.reading)
    if not text_row or text_digest(text_row) != source.digest:
        raise UserDataError(503, "storage_mismatch", "Check the original reading")
    lines = (
        text_row.body.replace("\r\n", "\n")
        .replace("\r", "\n")
        .removesuffix("\n")
        .split("\n")
    )
    last = min(len(lines), selection.last) if shorten else selection.last
    segment = "\n".join(lines[selection.first - 1 : last])
    if last > len(lines) or not segment.strip() or len(segment) > 16000:
        raise refused("excerpt_invalid", "Choose a shorter, nonempty excerpt")
    pin = Pin(
        material=source.material,
        version=source.version_no,
        original=source.original,
        reading=source.reading,
        edition=source.edition,
        digest=source.digest,
        head=row.current_version,
        first=selection.first,
        last=last,
        excerpt=sha256(segment.encode()).hexdigest(),
    )
    return Source(
        row.version_id, row.id, pin, segment, row.current_version == source.version_no
    )


def selection_of(pin: Pin) -> Selection:
    return Selection(
        material=pin.material,
        version=pin.version,
        original=pin.original,
        first=pin.first,
        last=pin.last,
    )


def approval(
    account: Account, terms: Selection | Automatic, price: Offer, source: Source | None
) -> str:
    return fingerprint(
        [
            account.model_dump(mode="json"),
            terms.model_dump(mode="json"),
            price.model_dump(mode="json"),
            [str(source.holding), source.pin.model_dump(mode="json")]
            if source
            else None,
        ]
    )


async def preview(
    db: AsyncSession, owner: str, terms: Selection | Automatic
) -> Preview:
    if (
        isinstance(terms, Automatic)
        and terms.material
        and not await db.scalar(
            text("""
        SELECT 1 FROM user_data_item i JOIN user_data_holding h ON i.id=h.item_id
         WHERE i.id=:material AND i.owner_subject=:owner AND i.content_origin=:source
           AND h.subject=:owner AND h.basis='upload' AND h.ended_at IS NULL
           AND i.deleted_at IS NULL AND i.disabled_at IS NULL AND i.purged_at IS NULL
    """),
            dict(owner=owner, material=terms.material, source=terms.source),
        )
    ):
        raise not_found("holding")
    source = await resolve(db, owner, terms) if isinstance(terms, Selection) else None
    who = await account(db, owner)
    try:
        price = await organization_turn.quote(
            Quote(account=who, characters=len(source.body) if source else None)
        )
    except AppException:
        raise UserDataError(
            503, "quote_unavailable", "Check the executor and its price"
        ) from None
    pin = source.pin if source else None
    return Preview(
        terms=terms,
        offer=price,
        pin=pin,
        excerpt=source.body if source else None,
        basis=approval(who, terms, price, source),
    )


def reading_record(order: Order, task: UUID) -> dict[str, object]:
    pin = order.pin
    return dict(
        kind="organization",
        first=pin.first,
        last=pin.last,
        task=str(task),
        operation=str(order.operation_id),
        rendition=dict(kind="text", rendition_no=pin.edition, sha256=pin.digest),
    )


async def excerpt(db: AsyncSession, release: Release) -> Excerpt:
    """Recheck even a repeated request. Never trust an old receipt as read authority."""
    order = release.order
    owner = order.account.subject
    await lock_person(db, owner)
    row = (
        await db.execute(
            text("""
        SELECT request,holding_id,task_id,read_id FROM organization_work w
         WHERE id=:op AND owner=:owner AND sent_at IS NOT NULL AND revoked_at IS NULL
           AND state IN ('sent','pending','unconfirmed')
           AND (setting IS NULL OR EXISTS (
             SELECT FROM organization_setting s WHERE s.owner=w.owner
               AND s.revision=w.setting AND s.ended_at IS NULL))
         FOR UPDATE
    """),
            dict(op=order.operation_id, owner=owner),
        )
    ).one_or_none()
    if (
        not row
        or row.task_id not in (None, release.task_id)
        or Order.model_validate(row.request) != order
        or await account(db, owner) != order.account
    ):
        raise denied("release_invalid", "Check the original task")
    pin = order.pin
    live = await resolve(
        db, owner, selection_of(pin), holding=row.holding_id, lock=True
    )
    if live.pin != pin:
        raise denied("release_invalid", "Check the original excerpt")
    if row.read_id:
        return Excerpt(receipt=row.read_id, text=live.body)
    receipt = uuid4()
    db.add(
        UserDataRead(
            id=receipt,
            at=datetime.now(UTC),
            owner_subject=owner,
            app="knowbench",
            item_id=pin.material,
            version_no=pin.version,
            sha256=pin.original,
            reader=str(release.task_id),
            operation="rendition",
            beneficiary=owner,
            reader_role="executor",
            reading=reading_record(order, release.task_id),
        )
    )
    await db.execute(
        text(
            "UPDATE organization_work SET task_id=:task,read_id=:receipt WHERE id=:op"
        ),
        dict(task=release.task_id, receipt=receipt, op=order.operation_id),
    )
    await db.commit()
    return Excerpt(receipt=receipt, text=live.body)
