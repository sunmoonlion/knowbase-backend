"""Serialize a reader's approvals and keep the decision independent of delivery."""

from decimal import Decimal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.library_organization import (
    Action,
    Decide,
    Disable,
    Enable,
    Manual,
    Preview,
    Receipt,
    Withdraw,
)
from app.domain.organization_delivery import Candidates, Order, Proposal
from app.domain.semantic_catalog import fingerprint
from app.domain.user_data import conflict, not_found
from app.infrastructure.repositories import organization_source as source
from app.infrastructure.repositories import organization_views as views


async def withdraw_work(db: AsyncSession, ids: list[UUID]) -> None:
    await db.execute(
        text("""
            UPDATE organization_work SET revoked_at=clock_timestamp(),
                state=CASE WHEN sent_at IS NULL THEN 'stopped' ELSE state END,
                next_check=CASE WHEN sent_at IS NULL THEN NULL ELSE next_check END
             WHERE id=ANY(:ids)
        """),
        dict(ids=ids),
    )


async def _review(db: AsyncSession, owner: str, action: Enable | Manual) -> Preview:
    terms = action.scope if isinstance(action, Enable) else action.selection
    quote = await source.preview(db, owner, terms)
    if quote.basis != action.basis or Decimal(action.ceiling) < Decimal(
        quote.offer.maximum
    ):
        raise conflict(
            "price_changed", "Review the selected text, destination and price"
        )
    return quote


async def _configure(db: AsyncSession, owner: str, action: Enable | Disable) -> int:
    prior = (
        await db.execute(
            text("""
        SELECT revision,scope FROM organization_setting
           WHERE owner=:owner AND ended_at IS NULL FOR UPDATE
    """),
            dict(owner=owner),
        )
    ).one_or_none()
    revision = prior.revision if prior else 0
    if (
        action.revision != revision
        or isinstance(action, Disable)
        and (not prior or not prior.scope)
    ):
        raise conflict("setting_changed", "Review the current automatic setting")
    quote = await _review(db, owner, action) if isinstance(action, Enable) else None
    values = dict(owner=owner, n=revision)
    await db.execute(
        text("""
        UPDATE organization_setting SET ended_at=clock_timestamp()
         WHERE owner=:owner AND revision=:n
    """),
        values,
    )
    await db.execute(
        text("""
        UPDATE organization_work SET state='stopped',
           next_check=NULL,reason='setting_ended'
         WHERE owner=:owner AND setting=:n AND sent_at IS NULL
           AND state IN ('waiting','queued','paused')
    """),
        values,
    )
    await db.execute(
        text("""
        INSERT INTO organization_setting(owner,revision,scope,price,ceiling)
        VALUES(:owner,:n,CAST(:scope AS jsonb),CAST(:price AS jsonb),:cap)
    """),
        dict(
            owner=owner,
            n=revision + 1,
            scope=quote.terms.model_dump_json() if quote else None,
            price=quote.offer.model_dump_json() if quote else None,
            cap=Decimal(action.ceiling) if isinstance(action, Enable) else None,
        ),
    )
    return revision + 1


async def _submit(db: AsyncSession, owner: str, action: Manual) -> None:
    reviewed = await _review(db, owner, action)
    live = await source.resolve(db, owner, action.selection, lock=True)
    if live.pin != reviewed.pin:
        raise conflict("version_changed", "Check the original text")
    if await db.scalar(
        text("""
        SELECT 1 FROM organization_work WHERE owner=:owner AND version_id=:version
         AND (state IN ('waiting','queued','sent','pending','unconfirmed')
              OR (state='paused' AND next_check IS NOT NULL))
    """),
        dict(owner=owner, version=live.version_id),
    ):
        raise conflict("organization_open", "Check the original organization request")
    request = Order(
        account=await source.account(db, owner),
        operation_id=action.operation,
        pin=live.pin,
        basis=reviewed.offer.basis,
        ceiling=action.ceiling,
        approval=reviewed.basis,
        revision=0,
    )
    await db.execute(
        text("""
        INSERT INTO organization_work(id,owner,version_id,
           holding_id,state,request,price)
        VALUES(:op,:owner,:v,:holding,'queued',
           CAST(:request AS jsonb),CAST(:price AS jsonb))
    """),
        dict(
            op=action.operation,
            owner=owner,
            v=live.version_id,
            holding=live.holding,
            request=request.model_dump_json(),
            price=reviewed.offer.model_dump_json(),
        ),
    )


async def _change(
    db: AsyncSession, owner: str, action: Decide | Withdraw
) -> tuple[int, Proposal | None]:
    row = (
        await db.execute(
            text("""
        SELECT * FROM organization_work WHERE id=:id AND owner=:owner FOR UPDATE
    """),
            dict(id=action.work, owner=owner),
        )
    ).one_or_none()
    if not row:
        raise not_found("organization")
    revision = await views.revision(db, owner, row.version_id)
    if row.revoked_at:
        raise conflict("release_ended", "This release has ended")
    if isinstance(action, Withdraw):
        await withdraw_work(db, [row.id])
        return revision, None
    if revision != action.revision or row.state != "ready":
        raise conflict("organization_changed", "Review your current decisions")
    order = Order.model_validate(row.request)
    candidates = Candidates.model_validate(row.candidates) if row.candidates else None
    pin = order.pin
    live = await source.resolve(
        db, owner, source.selection_of(pin), holding=row.holding_id, lock=True
    )
    if live.pin != pin or not candidates or action.position >= len(candidates.items):
        raise conflict("version_changed", "Review this original text")
    item = candidates.items[action.position]
    if action.replacement:
        if (action.replacement.kind, action.replacement.line) != (item.kind, item.line):
            raise conflict("evidence_changed", "Keep the original evidence")
        item = action.replacement
    return revision + 1, None if action.action == "discard" else item


async def apply(db: AsyncSession, owner: str, action: Action) -> Receipt:
    signature = fingerprint(action.model_dump(mode="json"))
    await source.lock_person(db, owner)
    prior = await views.receipt(db, owner, action.operation, signature)
    if prior:
        return prior
    try:
        work = None
        adopted = None
        if isinstance(action, (Enable, Disable)):
            revision = await _configure(db, owner, action)
        elif isinstance(action, Manual):
            await _submit(db, owner, action)
            revision = 0
            work = action.operation
        else:
            revision, adopted = await _change(db, owner, action)
            work = action.work
        await db.execute(
            text("""
            INSERT INTO organization_action(operation,owner,signature,action,
               work,position,revision,adopted)
            VALUES(:op,:owner,:sig,:kind,:work,:pos,:revision,CAST(:adopted AS jsonb))
        """),
            dict(
                op=action.operation,
                owner=owner,
                sig=signature,
                kind=action.action,
                work=work,
                pos=action.position if isinstance(action, Decide) else None,
                revision=revision,
                adopted=adopted.model_dump_json() if adopted else None,
            ),
        )
        saved = await views.receipt(db, owner, action.operation)
        await db.commit()
    except IntegrityError as exc:
        if getattr(exc.orig, "sqlstate", None) == "23505":
            raise conflict(
                "organization_changed", "Check the original decision"
            ) from None
        raise
    assert saved is not None
    return saved
