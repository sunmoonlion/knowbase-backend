"""The governance desk rechecks the current duty and assignment for each case."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.errors.exceptions import (
    AppException,
    ForbiddenError,
    NotFoundError,
)
from app.domain.security import Principal

# These sources each identify an edition. An unaccepted arrival has no version.
EDITION_LINKS = """
 SELECT c.id AS case_id,c.source_state,x.version_id
 FROM data_case c JOIN (
    SELECT id,'reading_quality' AS state,version_id FROM user_data_rendition
    UNION ALL
    SELECT id,'member_review',version_id FROM knowledge_arrival
    UNION ALL
    SELECT j.id,j.status,r.version_id FROM knowledge_ingestion_job j
         JOIN user_data_rendition r ON j.source_document_version_id=r.id
         WHERE j.source_app='knowbase'
 ) x ON x.id=c.source_id AND x.state=c.source_state
 WHERE c.duty='knowbase.intake'
"""


LIVE_ASSIGNMENT = """
          JOIN auth_user u ON u.id=c.assignee
          WHERE c.closed_at IS NULL
            AND c.duty=:duty AND NOT EXISTS
              (SELECT FROM data_case_exclusion x
                WHERE x.case_id=c.id AND x.actor=:actor)
            AND c.assignee=:actor AND c.assigned_epoch=:epoch AND u.session_epoch=:epoch
            AND u.active AND u.organization='sunmoon-staff' AND u.surface='admin'
            AND u.issuer=:issuer AND u.subject=:subject
"""


@dataclass(frozen=True)
class Assigned:
    db: AsyncSession
    operator: Principal
    duty: str = field(default="knowbase.intake", kw_only=True)

    def actor_scope(self) -> dict[str, object]:
        user = self.operator
        if (
            user.app != "knowbase"
            or user.surface != "admin"
            or user.roles != (self.duty,)
            or not user.actor_id
            or not user.session_epoch
        ):
            raise ForbiddenError()
        return dict(
            duty=self.duty,
            actor=user.actor_id,
            epoch=user.session_epoch,
            issuer=user.issuer,
            subject=user.subject,
        )

    async def edition(self, case: UUID, revision: int) -> UUID:
        self.actor_scope()
        row = (
            await self.db.execute(
                text(EDITION_LINKS + " AND c.id=:case"), dict(case=case)
            )
        ).one_or_none()
        if not row or not row.version_id:
            raise NotFoundError()
        await self.source(case, revision, row.source_state)
        return row.version_id

    async def source(self, case: UUID, revision: int, state: str) -> UUID:
        row = (
            await self.db.execute(
                text(
                    """
          SELECT c.source_id,c.revision FROM data_case c
          """
                    + LIVE_ASSIGNMENT
                    + """
          AND c.id=:case AND c.source_state=:state
          FOR UPDATE OF c FOR SHARE OF u
        """
                ),
                {**self.actor_scope(), "case": case, "state": state},
            )
        ).one_or_none()
        if not row:
            raise NotFoundError()
        if revision != row.revision:
            raise AppException("case_changed", 409)
        return row.source_id

    async def recorded(self, operation: UUID) -> bool:
        self.actor_scope()
        await self.db.execute(
            text("SELECT pg_advisory_xact_lock(4911,hashtext(:op))"),
            dict(op=str(operation)),
        )
        return bool(
            await self.db.scalar(
                text("SELECT 1 FROM data_case_event WHERE operation=:op"),
                dict(op=operation),
            )
        )

    async def require_receipt(self, operation: UUID) -> None:
        if not await self.db.scalar(
            text("""
            SELECT 1 FROM data_case_event e
            JOIN data_case c ON c.id=e.case_id
            JOIN auth_user u ON u.id=c.assignee
            WHERE e.operation=:op AND e.actor=:actor AND c.assignee=:actor
             AND c.duty=:duty AND NOT EXISTS
              (SELECT FROM data_case_exclusion x
                WHERE x.case_id=c.id AND x.actor=:actor)
             AND c.assigned_epoch=:epoch AND u.active AND u.session_epoch=:epoch
             AND u.issuer=:issuer AND u.subject=:subject AND u.surface='admin'
             AND u.organization='sunmoon-staff'
             FOR SHARE OF c,u
        """),
            {**self.actor_scope(), "op": operation},
        ):
            raise NotFoundError()

    async def finish(
        self,
        case: UUID,
        revision: int,
        operation: UUID,
        reason: str,
        *,
        event: Literal["resolved", "returned", "deferred", "supplemented"] = "resolved",
        inspection: str | None = None,
        index_receipt: str | None = None,
    ) -> datetime:
        at = await self.db.scalar(
            text("""
            WITH done AS (
              UPDATE data_case SET revision=revision+1,
                  closed_at=CASE WHEN :event='resolved' THEN clock_timestamp() END
              WHERE id=:case AND revision=:revision AND assignee=:actor AND duty=:duty
                AND closed_at IS NULL
              RETURNING id,revision,duty,closed_at
            )
            INSERT INTO data_case_event
                (case_id,revision,duty,kind,actor,reason,operation,created_at,inspection,index_receipt)
              SELECT id,revision,duty,:event,:actor,:reason,:operation,
                     coalesce(closed_at,clock_timestamp()),
                     CAST(:inspection AS jsonb),CAST(:receipt AS jsonb)
                FROM done
              RETURNING created_at
        """),
            dict(
                case=case,
                revision=revision,
                operation=operation,
                actor=self.operator.actor_id,
                duty=self.duty,
                reason=reason,
                inspection=inspection,
                receipt=index_receipt,
                event=event,
            ),
        )
        if not at:
            raise AppException("case_changed", 409)
        return at
