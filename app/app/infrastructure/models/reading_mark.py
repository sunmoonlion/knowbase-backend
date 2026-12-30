"""Keep each decision but only the current revision holds annotation text."""

from uuid import UUID

from sqlalchemy import CheckConstraint, Index, String, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class ReadingMarkRecord(Base):
    __tablename__ = "library_reading_mark"
    subject: Mapped[str] = mapped_column(String(255), primary_key=True)
    operation: Mapped[UUID] = mapped_column(primary_key=True)
    digest: Mapped[str] = mapped_column(String(64))
    item_id: Mapped[UUID]
    version_no: Mapped[int]
    action: Mapped[str] = mapped_column(String(12))
    mark_id: Mapped[UUID]
    revision: Mapped[int]
    anchor: Mapped[dict[str, object] | None] = mapped_column(JSONB(none_as_null=True))
    __table_args__ = (
        CheckConstraint(
            "revision > 0 AND version_no > 0", name="ck_reading_mark_revision"
        ),
        UniqueConstraint(
            "subject", "mark_id", "revision", name="uq_reading_mark_revision"
        ),
        Index(
            "ix_reading_mark_active",
            "subject",
            "item_id",
            "version_no",
            postgresql_where=text("anchor IS NOT NULL"),
        ),
    )
