"""Correct readiness claims whose original content or digest is unavailable."""

from alembic import op

revision = "20261128_0024"
down_revision = "20261128_0023"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        UPDATE user_data_rendition r SET status='failed', ready_at=NULL,
            detail=r.detail || '{"reason":"reading content missing; reprocessing required"}'::jsonb
        WHERE r.status='ready' AND (
            (r.kind='text' AND NOT EXISTS (SELECT 1 FROM user_data_text t WHERE t.rendition_id=r.id))
            OR (r.kind='pages' AND NOT EXISTS (SELECT 1 FROM user_data_page p WHERE p.rendition_id=r.id)))
    """)
    op.execute("""
        WITH affected AS (
          UPDATE knowledge_document_version v SET status='unverified', updated_at=now()
          FROM knowledge_ingestion_job j WHERE v.ingestion_id=j.id AND v.status='indexed'
            AND v.content_hash=repeat('0',64) AND (j.content_hash ~ '^[a-f0-9]{64}$') IS NOT TRUE
          RETURNING v.ingestion_id
        ) UPDATE knowledge_ingestion_job j SET status='failed', updated_at=now(),
            last_error='legacy content hash missing; re-ingestion required',
            status_history=j.status_history || jsonb_build_array(jsonb_build_object(
              'status','failed','at',now(),'metadata',jsonb_build_object('migration','20261128_0024','error_type','content_hash_missing')))
          FROM affected a WHERE j.id=a.ingestion_id AND j.status='succeeded'
    """)


def downgrade():
    # The previous schema supports both dispositions. Recovery requires the actual content.
    pass
