from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, ForeignKey, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, UUIDMixin


class KnowledgeArrival(UUIDMixin, Base):
    __tablename__ = "knowledge_arrival"

    owner: Mapped[str] = mapped_column(String(255))
    realm: Mapped[str] = mapped_column(String(64))
    handoff: Mapped[UUID]
    request: Mapped[str] = mapped_column(String(64))
    policy: Mapped[str] = mapped_column(String(64))
    source_key: Mapped[str | None] = mapped_column(String(64))
    business_key: Mapped[str | None] = mapped_column(String(64))
    origin_revision: Mapped[str | None] = mapped_column(String(200))
    decision: Mapped[str] = mapped_column(String(16))
    reason: Mapped[str] = mapped_column(String(64))
    evidence: Mapped[dict[str, object]] = mapped_column(JSONB)
    sha256: Mapped[str] = mapped_column(String(64))
    object_key: Mapped[str] = mapped_column(Text)
    version_id: Mapped[UUID | None] = mapped_column(ForeignKey("user_data_version.id"))
    related: Mapped[UUID | None] = mapped_column(ForeignKey("knowledge_arrival.id"))
    prior: Mapped[UUID | None] = mapped_column(ForeignKey("knowledge_arrival.id"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
