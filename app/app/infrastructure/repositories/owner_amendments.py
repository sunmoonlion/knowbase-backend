"""The owner's outstanding requests for additional material, in one order."""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dto.center_amendments import Amendment, Amendments
from app.domain.semantic_catalog import fingerprint


async def pending(
    db: AsyncSession, actor: str, limit: int, start: UUID | None
) -> Amendments:
    # Saving changes the link revision. Only submitting or withdrawing ends a return.
    rows = await db.execute(
        text("""
          WITH mine AS (
            SELECT c.application AS id,c.at,c.operation,
                   'amendment' AS category FROM current_contribution c
             WHERE c.author=:actor AND c.action IN ('save','return')
               AND (SELECT s.action FROM contribution_step s
                     WHERE s.application=c.application AND s.action<>'save'
                     ORDER BY s.revision DESC LIMIT 1)='return'
            UNION ALL
            SELECT f.id,l.decided_at,l.operation,'object_feedback'
              FROM graph_feedback f JOIN graph_current_feedback l ON f.id=l.feedback
             WHERE f.owner=:actor AND l.action='request'
          )
          SELECT * FROM mine
           WHERE CAST(:start AS uuid) IS NULL OR (at,id) <=
               (SELECT at,id FROM mine WHERE id=:start)
           ORDER BY at DESC, id DESC LIMIT :limit
        """),
        dict(actor=actor, limit=limit, start=start),
    )
    return Amendments(
        items=[
            Amendment(
                item_id=r.id,
                category=r.category,
                created_at=r.at,
                revision=fingerprint(str(r.operation)),
            )
            for r in rows
        ]
    )
