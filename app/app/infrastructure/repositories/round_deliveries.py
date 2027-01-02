"""An accepted round links the exact consent, holdings and originals atomically."""

from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import AppException
from app.domain.edition_request import Cycle
from app.domain.processing_order import RoundAcceptance, RoundDelivery
from app.domain.user_data import UserDataError
from app.domain.user_library import subscription_use
from app.domain.vocabulary import types_of
from app.infrastructure.models.user_data import UserDataUse
from app.infrastructure.repositories.handoff_readings import accepted_original


async def receipt(db: AsyncSession, event: UUID) -> RoundAcceptance | None:
    digest = await db.scalar(
        text("SELECT digest FROM round_delivery WHERE event=:event"), dict(event=event)
    )
    return RoundAcceptance(event=event, digest=digest) if digest else None


async def confirm(
    db: AsyncSession, event: UUID, proof: RoundDelivery
) -> RoundAcceptance:
    if proof.event != event:
        raise AppException("round_mismatch", 422)
    async with db.begin():
        await db.execute(
            text("SELECT pg_advisory_xact_lock(4914,hashtext(:event))"),
            dict(event=str(event)),
        )
        previous = await receipt(db, event)
        if previous:
            if previous.digest != proof.digest():
                raise AppException("round_changed", 409)
            return previous
        consent = await db.scalar(
            select(UserDataUse)
            .where(
                UserDataUse.subject == proof.subject,
                UserDataUse.use
                == subscription_use(str(proof.subscription), proof.consent_revision),
                UserDataUse.withdrawn_at.is_(None),
            )
            .with_for_update(read=True)
        )
        if not consent:
            raise AppException("subscription_not_found", 404)
        added = await db.scalar(
            text("""
          INSERT INTO round_delivery
              (event,digest,consent,subscription,number,revision,demand)
          VALUES(:event,:digest,:consent,:subscription,:number,:revision,:demand)
          ON CONFLICT DO NOTHING RETURNING event
        """),
            dict(
                event=event,
                digest=proof.digest(),
                consent=consent.id,
                subscription=proof.subscription,
                number=proof.number,
                revision=proof.delivery_revision,
                demand=proof.demand,
            ),
        )
        if not added:
            raise AppException("round_changed", 409)
        members = []
        for m in sorted(proof.members, key=lambda row: row.material_id):
            try:
                version, holding, subject, kind = await accepted_original(
                    db,
                    proof.subject,
                    m.handoff,
                    m.sha256,
                    str(m.material_id),
                    m.version_no,
                    f"demand:{proof.demand}:{m.line}",
                )
            except UserDataError as exc:
                raise AppException("delivery_not_found", 404) from exc
            if consent.scope.get("by") == "description" and (
                subject not in consent.scope["subjects"]
                or not any(kind in types_of(t) for t in consent.scope["doc_types"])
            ):
                raise AppException("outside_subscription", 409)
            members.append(
                dict(
                    event=event,
                    member=m.member,
                    version=version,
                    holding=holding,
                    handoff=m.handoff,
                )
            )
        await db.execute(
            text("""
          INSERT INTO round_member(event,member,version_id,holding,handoff)
          VALUES(:event,:member,:version,:holding,:handoff)
        """),
            members,
        )
        return RoundAcceptance(event=event, digest=proof.digest())


async def delivered_version(db: AsyncSession, subject: str, key: Cycle) -> UUID | None:
    # Expiry of automatic acquisition is distinct from expiry of a holding.
    return await db.scalar(
        text("""
        SELECT m.version_id FROM round_delivery d JOIN round_member m USING(event)
        JOIN user_data_use u ON u.id=d.consent
        JOIN user_data_version v ON v.id=m.version_id
        JOIN user_data_holding h ON h.id=m.holding AND h.item_id=v.item_id
        WHERE u.subject=:subject AND h.subject=:subject AND h.ended_at IS NULL
          AND holding_covers(h.version_no,h.revoked_versions,v.version_no)
          AND d.subscription=:subscription AND d.number=:number
          AND d.revision=:delivery_revision AND m.member=:member
        FOR SHARE OF h
    """),
        dict(subject=subject, **key.model_dump()),
    )
