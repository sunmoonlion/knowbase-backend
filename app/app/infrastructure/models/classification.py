"""Immutable, numbered industry & specialty definitions and import evidence."""

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.domain.classification_sync import Issue
from app.infrastructure.models.base import Base


class ClassificationRelease(Base):
    __tablename__ = "classification_release"

    revision: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=False
    )
    operation_id: Mapped[uuid.UUID | None] = mapped_column(unique=True)
    change_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(
            "classification_change.operation_id",
            use_alter=True,
            name="classification_release_change_id_fkey",
        ),
        unique=True,
    )
    preview: Mapped[str | None] = mapped_column(String(64))
    actor: Mapped[str] = mapped_column(String(255))
    released_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    digest: Mapped[str] = mapped_column(String(64))
    definition: Mapped[dict] = mapped_column(JSONB)
    __table_args__ = (
        CheckConstraint("revision>0"),
        CheckConstraint("digest ~ '^[0-9a-f]{64}$'"),
        CheckConstraint("jsonb_typeof(definition)='object'"),
        CheckConstraint("(revision=1)=(operation_id IS NULL)"),
    )


class IndustryImport(Base):
    __tablename__ = "industry_import"

    item_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("user_data_item.id", ondelete="CASCADE"), primary_key=True
    )
    original_name: Mapped[str] = mapped_column(String(16))
    vocab_version: Mapped[int | None]
    resolved_code: Mapped[str | None] = mapped_column(String(16))


class ClassificationGrant(Base):
    __tablename__ = "classification_grant"
    subject: Mapped[str] = mapped_column(String(255), primary_key=True)
    industry: Mapped[str] = mapped_column(String(16), primary_key=True)
    can_edit: Mapped[bool] = mapped_column(Boolean)
    can_publish: Mapped[bool] = mapped_column(Boolean)
    __table_args__ = (
        CheckConstraint("industry='*' OR industry ~ '^ind_[a-z0-9]{4,12}$'"),
    )


class ClassificationChange(Base):
    __tablename__ = "classification_change"
    operation_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    draft: Mapped[uuid.UUID]
    version: Mapped[int]
    base: Mapped[int] = mapped_column(ForeignKey("classification_release.revision"))
    actor: Mapped[str] = mapped_column(String(255))
    scope: Mapped[str] = mapped_column(String(16))
    request_digest: Mapped[str] = mapped_column(String(64))
    node: Mapped[dict] = mapped_column(JSONB)
    place_before: Mapped[str | None] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    __table_args__ = (
        CheckConstraint("version>0"),
        CheckConstraint("jsonb_typeof(node)='object'"),
        UniqueConstraint("draft", "version"),
    )


class ClassificationNotice(Base):
    __tablename__ = "classification_notice"
    revision: Mapped[int] = mapped_column(
        ForeignKey("classification_release.revision"), primary_key=True
    )
    app: Mapped[str] = mapped_column(String(16), primary_key=True)
    sequence: Mapped[int] = mapped_column(BigInteger, server_default="0")
    applied: Mapped[int | None] = mapped_column(
        ForeignKey("classification_release.revision")
    )
    indexed: Mapped[int | None] = mapped_column(
        ForeignKey("classification_release.revision")
    )
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    issue: Mapped[Issue | None] = mapped_column(String(32))
    __table_args__ = (
        CheckConstraint("sequence>=0"),
        CheckConstraint("app IN ('knowbench','knowlab','knowfeed','knowmart')"),
        CheckConstraint(
            "applied<=revision AND (indexed IS NULL OR "
            "(applied IS NOT NULL AND indexed<=applied))"
        ),
    )
