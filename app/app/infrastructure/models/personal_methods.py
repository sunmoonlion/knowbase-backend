"""One visible version per holder. Each original source keeps its own receipt."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.domain.personal_methods import Kind, Source

from .base import Base, UUIDMixin


class PersonalMethod(UUIDMixin, Base):
    __tablename__ = "personal_method"
    __table_args__ = (
        UniqueConstraint(
            "subject", "method_id", "version", name="uq_personal_method_version"
        ),
        CheckConstraint(
            "version > 0 AND kind IN ('tool','expert') "
            "AND digest ~ '^sha256:[0-9a-f]{64}$'",
            name="ck_personal_method_identity",
        ),
        Index("ix_personal_method_subject", "subject", "kind", "updated_at", "id"),
    )
    subject: Mapped[str] = mapped_column(String(512))
    author: Mapped[str] = mapped_column(String(512))
    method_id: Mapped[UUID]
    version: Mapped[int]
    kind: Mapped[Kind] = mapped_column(String(8))
    digest: Mapped[str] = mapped_column(String(71))
    conflict: Mapped[bool]
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class MethodOrigin(UUIDMixin, Base):
    __tablename__ = "personal_method_origin"
    __table_args__ = (
        UniqueConstraint("source", "operation", name="uq_personal_method_origin"),
        CheckConstraint(
            "source IN ('author','market') AND proof ~ '^sha256:[0-9a-f]{64}$'",
            name="ck_personal_method_origin",
        ),
        Index("ix_personal_method_origin", "holding_id"),
    )
    holding_id: Mapped[UUID] = mapped_column(
        ForeignKey("personal_method.id", ondelete="RESTRICT")
    )
    source: Mapped[Source] = mapped_column(String(8))
    operation: Mapped[UUID]
    proof: Mapped[str] = mapped_column(String(71))
    issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    notice: Mapped[dict] = mapped_column(JSONB)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
