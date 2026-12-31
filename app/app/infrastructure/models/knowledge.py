from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Index, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.infrastructure.models.base import Base, TimestampMixin, UUIDMixin


class KnowledgeIngestionJob(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "knowledge_ingestion_job"
    __table_args__ = (
        UniqueConstraint(
            "idempotency_key", name="uq_knowledge_ingestion_idempotency_key"
        ),
        Index(
            "ix_knowledge_ingestion_source_version",
            "source_app",
            "source_document_version_id",
        ),
        Index("ix_knowledge_ingestion_status", "status"),
        UniqueConstraint(
            "profile_key",
            "indexed_dataset",
            "indexed_document",
            name="index_document_owner",
        ),
    )

    source_app: Mapped[str] = mapped_column(String(80), nullable=False)
    source_document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    source_document_version_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    target_dataset: Mapped[str | None] = mapped_column(String(255))
    profile_key: Mapped[str] = mapped_column(String(80), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False)

    content_hash: Mapped[str | None] = mapped_column(String(128))

    reading_basis: Mapped[dict | None] = mapped_column(JSONB)
    indexed_dataset: Mapped[str | None] = mapped_column(Text)
    indexed_document: Mapped[str | None] = mapped_column(Text)
    metadata_json: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)

    status: Mapped[str] = mapped_column(String(30), nullable=False, default="accepted")
    last_error: Mapped[str | None] = mapped_column(Text)
    status_history: Mapped[list[dict]] = mapped_column(
        JSONB, nullable=False, default=list
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class KnowledgeProviderOperation(TimestampMixin, Base):
    """Durable external-effect intent/receipt, not a second document master."""

    __tablename__ = "knowledge_provider_operation"

    operation_key: Mapped[str] = mapped_column(String(512), primary_key=True)
    intent: Mapped[dict] = mapped_column(JSONB, nullable=False)
    state: Mapped[str] = mapped_column(String(30), nullable=False)
    receipt: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
