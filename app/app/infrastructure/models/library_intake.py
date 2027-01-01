from datetime import datetime
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, Index, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, UUIDMixin


class UploadItem(UUIDMixin, Base):
    __tablename__ = "library_upload"
    __table_args__ = (
        UniqueConstraint("subject", "item", name="uq_library_upload_owner"),
        Index("ix_library_upload_batch", "subject", "batch", "created_at"),
        Index("ix_library_upload_cleanup", "cleaned", "expires_at"),
        CheckConstraint(
            "state IN ('transferring','ready','removed','expired','saved') AND "
            "((state='saved')=(receipt IS NOT NULL AND decision IS NOT NULL))",
            name="ck_library_upload_state",
        ),
    )
    subject: Mapped[str] = mapped_column(String(255))
    batch: Mapped[UUID]
    item: Mapped[UUID]
    manifest: Mapped[dict] = mapped_column(JSONB)
    parts: Mapped[dict] = mapped_column(JSONB)
    state: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    decision: Mapped[str | None] = mapped_column(String(64))
    receipt: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    cleaned: Mapped[bool]
    cleanup: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
