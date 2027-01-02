"""Scope each source to the viewer before joining display data."""

from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.authorizations import (
    CONTENT_READS,
    Authorization,
    AuthorizationPage,
    AuthorizationQuery,
)
from app.domain.user_data import not_found

# Project individual version pins. In particular, a sale does not reveal the buyer's
# tasks to the owner and the worker's service identity does not acquire a holding.
SCOPED = """
WITH sources AS (
  SELECT h.id AS authorization_id,'holding' AS kind,h.item_id AS material_id,
         coalesce(h.version_no,v.version_no) AS version_no,
         NULL::text AS app,h.basis AS purpose,h.ref AS reference,h.basis,
         NULL::int AS revision,h.license AS scope,NULL::text AS reader_role,
         h.created_at,NULL::timestamptz AS expires_at,
         least(release.at,h.ended_at) AS ended_at,
         NULL::text AS process_key,NULL::jsonb AS method,false AS missing,
         NULL::timestamptz AS starts_at,NULL::text AS input_set_id
    FROM user_data_holding h
    LEFT JOIN user_data_version v ON h.item_id=v.item_id AND h.version_no IS NULL
    LEFT JOIN released_owner_edition release ON release.item_id=h.item_id
     AND release.version_no=coalesce(h.version_no,v.version_no)
     AND h.id=ANY(release.holdings)
   WHERE :view IN ('received','audit') AND h.subject=:subject
  UNION ALL
  SELECT u.id,
         CASE split_part(u.use,':',1)
           WHEN 'app' THEN 'display'
           WHEN 'expert' THEN CASE WHEN strpos(u.use,'@')>0 THEN 'frozen' ELSE 'expert'
               END
           ELSE split_part(u.use,':',1)
         END,u.item_id,u.version_no,
         CASE split_part(u.use,':',1)
           WHEN 'app' THEN split_part(u.use,':',2)
           WHEN 'platform' THEN split_part(u.use,':',2)
           WHEN 'subscription' THEN 'knowfeed'
           WHEN 'processing' THEN 'knowfeed'
           WHEN 'market' THEN 'knowmart'
           WHEN 'expert' THEN 'knowlab' END,
         CASE WHEN u.use LIKE 'platform:%' THEN split_part(u.use,':',3)
              WHEN u.use LIKE 'subscription:%' THEN u.scope->>'purpose' END,
         CASE WHEN u.use LIKE 'platform:%' THEN split_part(u.use,':',4)
              WHEN u.use LIKE 'subscription:%' THEN
                  split_part(split_part(u.use,':',2),'@',1)
              WHEN u.use LIKE 'expert:%' OR u.use LIKE 'processing:%' THEN
                  split_part(u.use,':',2) END,
         NULL,CASE WHEN u.use LIKE 'subscription:%' THEN cast(split_part(u.use,'@',2)
             as int) END,
         u.scope->>'license',NULL,u.created_at,
         CASE WHEN u.use LIKE 'subscription:%' THEN
           (cast(u.scope->>'ends_on' as date)+1)::timestamp AT TIME ZONE
               'UTC' END,
         u.withdrawn_at,CASE WHEN u.use LIKE 'platform:%' THEN u.use END,NULL,
         (u.use LIKE 'app:%' AND (u.version_no IS NULL OR NOT EXISTS (
            SELECT 1 FROM user_data_holding h WHERE h.subject=:subject
             AND h.item_id=u.item_id AND h.ended_at IS NULL
             AND holding_covers(h.version_no,h.revoked_versions,u.version_no)
         ))),
         CASE WHEN u.use LIKE 'subscription:%' THEN
           cast(u.scope->>'starts_on' as date)::timestamp AT TIME ZONE 'UTC' END,NULL
    FROM user_data_use u
   WHERE :view IN ('issued','audit') AND u.subject=:subject
     AND split_part(u.use,':',1) IN
         ('app','expert','market','platform','subscription','processing')
  UNION ALL
  SELECT g.id,CASE WHEN g.method_only THEN 'method' ELSE 'run' END,
         i.item_id,i.version_no,g.executor_app,g.process,g.ref,i.basis,g.revision,
         g.scope,g.reader_role,g.issued_at,least(g.expires_at,m.expires_at),
         least(g.revoked_at,i.revoked_at,m.revoked_at),NULL,m.binding,
         (g.method_only AND m.call_id IS NULL) OR
         (g.platform_use IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM user_data_use u
             WHERE u.subject=:subject AND u.use=g.platform_use
               AND u.withdrawn_at IS NULL
               AND u.item_id=i.item_id AND u.version_no=i.version_no
         )),NULL,g.input_set_id
    FROM user_data_run_grant g
    JOIN user_data_run_grant_item i ON g.id=i.grant_id
    LEFT JOIN user_data_method_read m ON g.method_only AND m.grant_id=g.id
            AND m.beneficiary=:subject AND g.issued_by=:subject
            AND m.binding->>'material_id'=i.item_id::text
            AND m.binding->>'version_no'=i.version_no::text
   WHERE :view IN ('issued','audit') AND g.beneficiary=:subject
), records AS (
  SELECT s.*,
       coalesce((
         SELECT jsonb_agg(jsonb_build_object(
             'kind',pin->>'rendition_kind','revision',pin->'rendition_no'
         ) ORDER BY pin->>'rendition_kind')
           FROM user_data_input_set i
           CROSS JOIN LATERAL jsonb_array_elements(i.pins) pin
          WHERE i.id=s.input_set_id AND s.scope='content'
            AND pin->>'material_id'=s.material_id::text
            AND pin->>'version_no'=s.version_no::text
            AND pin->>'rendition_kind' IS NOT NULL
       ),'[]'::jsonb) AS renditions,
       CASE WHEN a.purged_at IS NULL AND a.deleted_at IS NULL
                         AND (a.owner_subject=:subject OR EXISTS (
                           SELECT 1 FROM user_data_holding h WHERE h.subject=:subject
                             AND h.item_id=a.id AND h.ended_at IS NULL
                    AND holding_covers(h.version_no,h.revoked_versions,s.version_no)))
                    THEN a.name END AS name,
          CASE WHEN s.ended_at IS NOT NULL THEN 'ended'
               WHEN s.expires_at<=:now THEN 'expired'
               WHEN s.missing OR a.deleted_at IS NOT NULL OR a.disabled_at IS NOT NULL
                    OR a.purged_at IS NOT NULL OR (s.material_id IS NOT NULL AND a.id
                        IS NULL)
                    THEN 'unverified'
               WHEN s.starts_at>:now THEN 'scheduled'
               ELSE 'active' END AS state,
          concat_ws('.',s.kind,s.authorization_id,s.material_id,s.version_no,
                    s.method->'path'->-1->>'call_id') AS key
     FROM sources s LEFT JOIN user_data_item a ON a.id=s.material_id
  UNION ALL
  SELECT c.share_id,'sharing',CASE WHEN visible THEN v.item_id END,v.version_no,
         'knowbase',CASE WHEN visible THEN c.terms->>'use' END,
         CASE WHEN c.sender=:subject THEN account.username END,'sharing',
         c.revision,CASE WHEN visible THEN c.terms->>'use' END,NULL,
         c.decided_at,c.expires_at,CASE WHEN c.ended THEN c.decided_at END,
         NULL,NULL,NOT valid,NULL,NULL,
         CASE WHEN visible THEN (
           SELECT jsonb_agg(jsonb_build_object('kind',p.key,'revision',
                    p.value->'revision') ORDER BY p.key)
             FROM jsonb_each(c.pins) p
         ) ELSE '[]'::jsonb END,
         CASE WHEN visible THEN c.title END,
         CASE WHEN c.ended THEN 'ended' WHEN c.expires_at<=:now THEN 'expired'
              WHEN valid THEN 'active' ELSE 'unverified' END,
         concat_ws('.','sharing',c.share_id)
    FROM current_share c JOIN user_data_version v ON v.id=c.edition
    LEFT JOIN auth_user account ON account.id=c.recipient_binding AND account.active
          AND account.surface='web' AND account.subject=c.recipient
    CROSS JOIN LATERAL (
      SELECT account.username IS NOT NULL AND EXISTS (
         SELECT FROM shareable_reading r
           WHERE r.edition=c.edition AND r.pin=c.pins->r.kind) AS valid
    ) readiness
    CROSS JOIN LATERAL (
      SELECT (c.sender=:subject AND c.holding IS NOT NULL AND EXISTS(
               SELECT FROM user_data_item i WHERE i.id=v.item_id
                  AND i.purged_at IS NULL))
             OR :view='audit' OR
             (valid AND NOT c.ended AND c.expires_at>:now) AS visible
    ) exposure
   WHERE (:view IN ('issued','audit') AND c.sender=:subject)
      OR (:view IN ('received','audit') AND c.recipient=:subject
             AND account.username IS NOT NULL)
  UNION ALL
  -- One entry per original receipt. Holding a method gives no use rights.
  SELECT h.id,'held_'||h.kind,NULL,h.version,
         CASE o.source WHEN 'author' THEN 'knowlab' WHEN 'market' THEN 'knowmart' END,
         NULL,o.operation::text,o.source,NULL,NULL,NULL,o.issued_at,NULL,NULL,
         NULL,NULL,true,NULL,NULL,'[]'::jsonb,
         CASE WHEN NOT h.conflict THEN o.notice->>'title' END,
         'unverified',concat_ws('.','held',h.id,o.id)
    FROM personal_method h JOIN personal_method_origin o ON o.holding_id=h.id
   WHERE :view='received' AND h.subject=:subject
), scoped AS (
   SELECT * FROM records s
    WHERE (cast(:kind as text) IS NULL OR s.kind=:kind)
      AND (cast(:material as uuid) IS NULL OR s.material_id=:material)
      AND (cast(:version as int) IS NULL OR s.version_no=:version)
      AND (cast(:specific as uuid) IS NULL OR s.authorization_id=:specific)
      AND (cast(:until as timestamptz) IS NULL OR (s.expires_at>:now AND
          s.expires_at<=:until))
)"""

_ROWS = text(
    SCOPED
    + """, filtered AS (
  SELECT *, state<>'active' AS inactive,
         coalesce(expires_at,'infinity'::timestamptz) AS deadline
    FROM scoped
   WHERE (cast(:state as text) IS NULL OR state=:state)
     AND (:search='' OR strpos(lower(concat_ws(' ',name,app,reference,purpose,
              method->>'purpose')),lower(:search))>0)
), cursor_row AS (
  SELECT inactive,deadline,authorization_id,key FROM filtered WHERE key=:cursor
), page AS (
  SELECT * FROM filtered
   WHERE cast(:cursor as text) IS NULL OR
         (inactive,deadline,authorization_id,key)>(SELECT * FROM cursor_row)
   ORDER BY inactive,deadline,authorization_id,key LIMIT :size
)
SELECT page.*,
       CASE WHEN process_key IS NOT NULL AND page.material_id IS NOT NULL
                 AND page.version_no IS NOT NULL THEN (
         SELECT count(*) FROM user_data_read r JOIN user_data_run_grant g ON
             g.id=r.grant_id
          WHERE g.beneficiary=:subject AND g.platform_use=page.process_key AND
              r.reader_role='operator' AND r.item_id=page.material_id AND
              r.version_no=page.version_no AND r.operation=ANY(CAST(:reads AS text[]))
       ) END AS operator_reads
  FROM page ORDER BY inactive,deadline,authorization_id,key
"""
)


async def list_authorizations(
    session: AsyncSession, subject: str, query: AuthorizationQuery, now: datetime
) -> AuthorizationPage:
    result = await session.execute(
        _ROWS,
        dict(
            subject=subject,
            reads=CONTENT_READS,
            view=query.view,
            kind=query.kind,
            material=query.material_id,
            version=query.version_no,
            specific=query.authorization_id,
            now=now,
            until=now + timedelta(days=query.days) if query.days else None,
            state=query.state,
            search=query.search,
            cursor=query.after,
            size=query.limit + 1,
        ),
    )
    rows = result.mappings().all()
    if query.after and not rows:
        # No next row means this snapshot has changed or the cursor is out of scope.
        raise not_found("authorization_page")
    items = [Authorization.model_validate(r) for r in rows[: query.limit]]
    return AuthorizationPage(
        checked_at=now,
        items=items,
        next_after=items[-1].key if len(rows) > query.limit else None,
    )
