"""Bind in-flight reads and an owner's withdrawal to an exact run item."""

from alembic import op

revision = "20270102_0085"
down_revision = "20270102_0084"


def _rename(old: str, new: str) -> None:
    before, after = f"user_data_{old}_access", f"user_data_{new}_access"
    op.rename_table(before, after)
    for suffix in ("pkey", "grant_id_fkey", "check"):
        op.execute(
            f"ALTER TABLE {after} RENAME CONSTRAINT "
            f"{before}_{suffix} TO {after}_{suffix}"
        )
    op.execute(f"ALTER INDEX {old}_access_pending RENAME TO {new}_access_pending")


def upgrade() -> None:
    _rename("platform", "run")
    # The old platform records only name the grant. Keep them at that granularity.
    op.execute("""
      ALTER TABLE user_data_run_access
        ADD COLUMN item_id uuid,
        ADD COLUMN version_no integer,
        ADD CONSTRAINT access_item_pair CHECK ((item_id IS NULL)=(version_no IS NULL)),
        ADD CONSTRAINT access_item FOREIGN KEY(grant_id,item_id,version_no)
          REFERENCES user_data_run_grant_item(grant_id,item_id,version_no)
    """)
    op.execute("""
      ALTER TABLE user_data_run_grant_item
        DROP CONSTRAINT grant_restriction_check,
        ADD COLUMN withdrawal_id uuid UNIQUE,
        ADD COLUMN withdrawal_preview jsonb,
        ADD CONSTRAINT grant_restriction_check CHECK (
          num_nonnulls(revoke_record,withdrawal_id) = (revoked_at IS NOT NULL)::integer
          AND (withdrawal_id IS NULL)=(withdrawal_preview IS NULL)
          AND jsonb_typeof(withdrawal_preview)='object')
    """)


def downgrade() -> None:
    op.execute("""
      DO $$ BEGIN
        IF EXISTS (SELECT FROM user_data_run_grant_item WHERE withdrawal_id IS NOT NULL)
          OR EXISTS (SELECT FROM user_data_run_access WHERE item_id IS NOT NULL)
        THEN RAISE EXCEPTION 'preserve item withdrawals and read evidence'; END IF;
      END $$
    """)
    op.execute("""
      ALTER TABLE user_data_run_grant_item
        DROP CONSTRAINT grant_restriction_check,
        DROP COLUMN withdrawal_id, DROP COLUMN withdrawal_preview,
        ADD CONSTRAINT grant_restriction_check
          CHECK((revoke_record IS NULL)=(revoked_at IS NULL))
    """)
    op.execute(
        "ALTER TABLE user_data_run_access DROP COLUMN item_id, DROP COLUMN version_no"
    )
    _rename("run", "platform")
