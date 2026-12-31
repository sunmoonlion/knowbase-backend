"""Reserve once before contact. A lost response allows only original-id lookup."""

import logging
from datetime import datetime
from decimal import Decimal
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import RowMapping, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.errors.exceptions import AppException
from app.domain.library_organization import Selection
from app.domain.organization_delivery import (
    Candidates,
    Excerpt,
    Offer,
    Order,
    OrganizationUsage,
    Quote,
    Result,
)
from app.domain.semantic_catalog import fingerprint
from app.domain.user_data import UserDataError, conflict
from app.infrastructure.external import organization_turn
from app.infrastructure.repositories import organization_source as source
from app.infrastructure.repositories import organization_views as views

logger = logging.getLogger(__name__)


async def _prepare(db: AsyncSession, row: RowMapping) -> tuple[Order, Offer]:
    owner = row["owner"]
    who = await source.account(db, owner)
    if row["setting"] is None:
        order = Order.model_validate(row["request"])
        price = Offer.model_validate(row["price"])
        live = await source.resolve(
            db,
            owner,
            source.selection_of(order.pin),
            holding=row["holding_id"],
            lock=True,
        )
        if order.account != who or order.pin != live.pin:
            raise conflict("version_changed", "Review the current version")
        characters = len(live.body)
    else:
        revision, setting = await views.setting(db, owner)
        if (
            not setting
            or revision != row["setting"]
            or row["origin"] != setting.scope.source
            or setting.scope.material not in (None, row["item_id"])
        ):
            raise conflict("setting_ended", "Automatic organization is off")
        price = setting.price
        if Decimal(setting.held) + Decimal(price.maximum) > Decimal(setting.ceiling):
            raise conflict("limit_reached", "Check the automatic limit")
        sel = Selection(
            material=row["item_id"],
            version=row["version_no"],
            original=row["sha256"],
            first=setting.scope.first,
            last=setting.scope.last,
        )
        live = await source.resolve(
            db, owner, sel, holding=row["holding_id"], lock=True, shorten=True
        )
        if not live.current:
            raise conflict("version_changed", "Review the current version")
        order = Order(
            operation_id=row["id"],
            account=who,
            revision=revision,
            ceiling=setting.ceiling,
            pin=live.pin,
            basis=price.basis,
            approval=fingerprint(
                [
                    revision,
                    setting.ceiling,
                    source.approval(who, setting.scope, price, live),
                ]
            ),
        )
        characters = None
    if (
        await organization_turn.quote(Quote(account=who, characters=characters))
        != price
    ):
        raise conflict("price_changed", "Check the current executor and tariff")
    return order, price


async def _hold(db: AsyncSession, work: UUID, reason: str) -> None:
    # A delayed reading is distinct from a withdrawal. Only the former may start later.
    wait = reason == "text_required" and not await db.scalar(
        text("""
        SELECT 1 FROM organization_work w
           JOIN reading_attempt a ON w.version_id=a.version_id
          JOIN user_data_use u ON u.id=a.basis
         WHERE w.id=:id AND a.kind='text'
           AND (a.withdrawn_at IS NOT NULL OR u.withdrawn_at IS NOT NULL) LIMIT 1
    """),
        dict(id=work),
    )
    if reason == "text_required" and not wait:
        reason = "disclosure_unverified"
    await db.execute(
        text("""
       UPDATE organization_work SET state=:state,reason=:reason,
              next_check=CASE WHEN :check THEN clock_timestamp()+interval '1 minute' END
        WHERE id=:id
    """),
        dict(
            id=work,
            state="waiting"
            if wait
            else "stopped"
            if reason == "setting_ended"
            else "paused",
            reason=reason,
            check=wait
            or reason in {"limit_reached", "quote_unavailable", "storage_mismatch"},
        ),
    )


async def _reserve(
    db: AsyncSession, owner: str, work: UUID
) -> tuple[datetime, Order | None] | None:
    await source.lock_person(db, owner)
    row = (
        (
            await db.execute(
                text("""
        SELECT w.*,v.item_id,v.version_no,v.sha256,i.content_origin AS origin
          FROM organization_work w JOIN user_data_version v ON w.version_id=v.id
          JOIN user_data_item i ON i.id=v.item_id
         WHERE w.id=:id AND w.owner=:owner AND w.next_check<=clock_timestamp()
         FOR UPDATE OF w
    """),
                dict(id=work, owner=owner),
            )
        )
        .mappings()
        .one_or_none()
    )
    if not row:
        return None
    order = None
    if row["sent_at"] is None:
        try:
            order, price = await _prepare(db, row)
        except (AppException, UserDataError) as e:
            await _hold(
                db,
                work,
                e.code if isinstance(e, UserDataError) else "quote_unavailable",
            )
            return None
        await db.execute(
            text("""
            UPDATE organization_work SET state='sent',reason=NULL,
               sent_at=clock_timestamp(),
               request=CAST(:request AS jsonb),price=CAST(:price AS jsonb),
                  held=:held WHERE id=:id
        """),
            dict(
                id=work,
                request=order.model_dump_json(),
                price=price.model_dump_json(),
                held=Decimal(price.maximum),
            ),
        )
    lease = (
        await db.execute(
            text("""
       UPDATE organization_work SET next_check=clock_timestamp()+interval '30 seconds'
       WHERE id=:id RETURNING next_check
    """),
            dict(id=work),
        )
    ).scalar_one()
    return lease, order


async def _confirm(
    db: AsyncSession, row: RowMapping, result: Result
) -> Candidates | None:
    order = Order.model_validate(row["request"])
    price = Offer.model_validate(row["price"])
    prior = OrganizationUsage.model_validate(row["result"]) if row["result"] else None
    if (
        result.operation_id != order.operation_id
        or result.approval != order.approval
        or result.revision != order.revision
        or row["task_id"] not in (None, result.task_id)
        or any(
            getattr(result, k) != getattr(price, k)
            for k in ("currency", "provider", "model", "maximum")
        )
        or prior
        and (
            prior.request_time != result.request_time
            or prior.attempt_id not in (None, result.attempt_id)
            or prior.meter == "pending"
            and result.meter == "not_called"
            or prior.meter == "measured"
            and (
                prior.billing_reference not in (None, result.billing_reference)
                or prior.model_copy(
                    update={"billing_reference": result.billing_reference}
                )
                != views.metered(result)
            )
        )
    ):
        raise ValueError("Mismatched receipt")
    if row["state"] in {"ready", "failed"}:
        if result.state != row["state"]:
            raise ValueError("Terminal organization state changed")
        return None
    if not result.candidates:
        return None
    if not row["read_id"]:
        raise ValueError("Missing excerpt receipt")
    # Reconcile usage, even when the text may no longer be displayed.
    if not row["revoked_at"]:
        try:
            live = await source.resolve(
                db,
                row["owner"],
                source.selection_of(order.pin),
                holding=row["holding_id"],
            )
        except UserDataError:
            live = None
        if live and live.pin.excerpt == order.pin.excerpt:
            lines = Excerpt(receipt=row["read_id"], text=live.body).lines(order.pin)
            items = result.candidates.check(order.pin).items
            if any(p.line not in lines for p in items):
                raise ValueError("Missing evidence")
            return result.candidates
    return None


async def _observe(
    db: AsyncSession, work: UUID, lease: datetime, result: Result | None
) -> None:
    row = (
        (
            await db.execute(
                text("""
         SELECT * FROM organization_work WHERE id=:id AND next_check=:lease FOR UPDATE
    """),
                dict(id=work, lease=lease),
            )
        )
        .mappings()
        .one_or_none()
    )
    if not row:
        return
    candidates = None
    if result:
        try:
            candidates = await _confirm(db, row, result)
        except ValueError:
            result = None
    if row["state"] in {"ready", "failed"}:
        # The only outstanding observation is the bill. Never replace the original
        # result or candidates with a timeout, or re-read the owner's excerpt.
        ack = (
            views.metered(result).model_dump_json()
            if result and result.billing_reference
            else None
        )
        await db.execute(
            text("""
            UPDATE organization_work SET
              result=COALESCE(CAST(:ack AS jsonb),result),
              next_check=CASE WHEN CAST(:ack AS jsonb) IS NULL
                THEN clock_timestamp()+interval '5 minutes' END
            WHERE id=:id
        """),
            dict(ack=ack, id=work),
        )
        return
    state = "unconfirmed" if result is None else result.state
    if state in {"queued", "processing"}:
        state = "pending"
    held = row["held"]
    if result and result.estimated is not None:
        held = Decimal(result.estimated)
    elif result and state == "failed" and result.meter == "not_called":
        held = Decimal(0)
    await db.execute(
        text("""
        UPDATE organization_work SET state=:state,reason=:reason,held=:held,
          candidates=CAST(:candidates AS jsonb),
             task_id=COALESCE(task_id,:task),
             result=COALESCE(CAST(:result AS jsonb),result),
          next_check=CASE WHEN :watch THEN clock_timestamp()+interval '15 seconds' END
        WHERE id=:id
    """),
        dict(
            id=work,
            state=state,
            reason="check_original" if state == "unconfirmed" else None,
            held=held,
            task=result.task_id if result else None,
            result=views.metered(result).model_dump_json() if result else None,
            candidates=candidates.model_dump_json() if candidates else None,
            watch=state in {"pending", "unconfirmed"}
            or bool(
                result and result.meter == "measured" and not result.billing_reference
            ),
        ),
    )


async def pump(sessions: async_sessionmaker[AsyncSession], *, limit: int = 8) -> int:
    async with sessions() as db:
        due = (
            await db.execute(
                text("""
            SELECT owner,id FROM organization_work WHERE next_check<=clock_timestamp()
             ORDER BY next_check,id LIMIT :n
        """),
                dict(n=limit),
            )
        ).all()
    count = 0
    for owner, work in due:
        async with sessions.begin() as db:
            reserved = await _reserve(db, owner, work)
        if reserved is None:
            continue
        lease, order = reserved
        try:
            result = (
                await organization_turn.send(order)
                if order
                else await organization_turn.lookup(work)
            )
        except (AppException, ValidationError) as exc:
            # A refused or malformed reply cannot establish that no task exists.
            # Keep the original identifier, never the response or its input.
            logger.warning(
                "Organization %s %s: %s (%s)",
                work,
                "submit" if order else "lookup",
                exc.code if isinstance(exc, AppException) else "invalid_receipt",
                type(exc.__cause__ or exc).__name__,
            )
            result = None
        async with sessions.begin() as db:
            await _observe(db, work, lease, result)
        count += 1
    return count
