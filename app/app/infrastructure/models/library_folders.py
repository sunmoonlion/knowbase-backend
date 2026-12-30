"""Only folder links cascade. User data and grants do not depend on a folder."""

from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, UUIDMixin


class LibraryFolder(UUIDMixin, Base):
    __tablename__ = "library_folder"
    __table_args__ = (
        UniqueConstraint("subject", "id", name="uq_library_folder_owner"),
        ForeignKeyConstraint(
            ["subject", "parent"],
            ["library_folder.subject", "library_folder.id"],
            ondelete="CASCADE",
        ),
        UniqueConstraint(
            "subject",
            "parent",
            "name",
            postgresql_nulls_not_distinct=True,
            name="uq_library_folder_name",
        ),
        CheckConstraint("id <> parent AND btrim(name) <> ''", name="ck_library_folder"),
    )
    subject: Mapped[str] = mapped_column(String(255))
    parent: Mapped[UUID | None]
    name: Mapped[str] = mapped_column(String(120))


class FolderMember(Base):
    __tablename__ = "library_folder_member"
    __table_args__ = (
        ForeignKeyConstraint(
            ["subject", "folder"],
            ["library_folder.subject", "library_folder.id"],
            ondelete="CASCADE",
        ),
        Index("ix_library_folder_item", "subject", "item_id"),
    )
    subject: Mapped[str] = mapped_column(String(255), primary_key=True)
    folder: Mapped[UUID] = mapped_column(primary_key=True)
    item_id: Mapped[UUID] = mapped_column(
        ForeignKey("user_data_item.id", ondelete="CASCADE"), primary_key=True
    )


class FolderRecord(Base):
    __tablename__ = "library_folder_record"
    __table_args__ = (
        UniqueConstraint("subject", "revision", name="uq_library_folder_revision"),
    )
    subject: Mapped[str] = mapped_column(String(255), primary_key=True)
    operation_id: Mapped[UUID] = mapped_column(primary_key=True)
    revision: Mapped[int] = mapped_column(BigInteger)
    decision: Mapped[dict] = mapped_column(JSONB)
    receipt: Mapped[dict] = mapped_column(JSONB)
