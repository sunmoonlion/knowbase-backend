"""The latest decision for this person and original determines membership."""

from uuid import UUID

from sqlalchemy import CheckConstraint, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class FavoriteRecord(Base):
    __tablename__ = "library_favorite"
    __table_args__ = (
        UniqueConstraint(
            "subject", "material_id", "revision", name="uq_library_favorite_revision"
        ),
        CheckConstraint("revision > 0 AND version_no > 0"),
    )
    subject: Mapped[str] = mapped_column(String(255), primary_key=True)
    operation: Mapped[UUID] = mapped_column(primary_key=True)
    material_id: Mapped[UUID]
    version_no: Mapped[int]
    revision: Mapped[int]
    saved: Mapped[bool]
