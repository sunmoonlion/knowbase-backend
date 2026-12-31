"""KnowBase's versioned business vocabulary. No user facts or execution rights."""

from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class SemanticSource(Base):
    __tablename__ = "semantic_source"
    source: Mapped[str] = mapped_column(String(64), primary_key=True)
    revision: Mapped[str] = mapped_column(String(64), primary_key=True)
    digest: Mapped[str] = mapped_column(String(64))
    snapshot: Mapped[dict[str, object]] = mapped_column(JSONB)
    imported_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    __table_args__ = (
        CheckConstraint("digest ~ '^[0-9a-f]{64}$'", name="ck_semantic_source_digest"),
        CheckConstraint(
            "jsonb_typeof(snapshot) = 'object'", name="ck_semantic_source_snapshot"
        ),
    )


class SemanticConcept(Base):
    __tablename__ = "semantic_concept"
    source: Mapped[str] = mapped_column(String(64), primary_key=True)
    revision: Mapped[str] = mapped_column(String(64), primary_key=True)
    code: Mapped[str] = mapped_column(String(160), primary_key=True)
    kind: Mapped[str] = mapped_column(String(32))
    label: Mapped[str] = mapped_column(String(256))
    attributes: Mapped[dict[str, object]] = mapped_column(JSONB)
    __table_args__ = (
        Index("ix_semantic_kind", "kind", "source", "revision", "code"),
        Index(
            "ix_semantic_attributes",
            "attributes",
            postgresql_using="gin",
            postgresql_ops={"attributes": "jsonb_path_ops"},
        ),
        ForeignKeyConstraint(
            ["source", "revision"],
            ["semantic_source.source", "semantic_source.revision"],
        ),
        CheckConstraint("label <> '' AND code <> ''", name="ck_semantic_concept_name"),
        CheckConstraint(
            "jsonb_typeof(attributes) = 'object'", name="ck_semantic_concept_attributes"
        ),
    )


class SemanticLabel(Base):
    __tablename__ = "semantic_label"
    source: Mapped[str] = mapped_column(String(64), primary_key=True)
    revision: Mapped[str] = mapped_column(String(64), primary_key=True)
    code: Mapped[str] = mapped_column(String(160), primary_key=True)
    normalized: Mapped[str] = mapped_column(String(256), primary_key=True)
    __table_args__ = (
        ForeignKeyConstraint(
            ["source", "revision", "code"],
            [
                "semantic_concept.source",
                "semantic_concept.revision",
                "semantic_concept.code",
            ],
        ),
        Index("ix_semantic_label_lookup", "normalized", "source", "revision"),
    )


class SemanticPreset(Base):
    __tablename__ = "semantic_preset"
    source: Mapped[str] = mapped_column(String(64), primary_key=True)
    revision: Mapped[str] = mapped_column(String(64), primary_key=True)
    preset: Mapped[str] = mapped_column(String(64), primary_key=True)
    code: Mapped[str] = mapped_column(String(160))
    shape: Mapped[dict[str, object]] = mapped_column(JSONB)
    __table_args__ = (
        ForeignKeyConstraint(
            ["source", "revision", "code"],
            [
                "semantic_concept.source",
                "semantic_concept.revision",
                "semantic_concept.code",
            ],
        ),
        CheckConstraint(
            "jsonb_typeof(shape) = 'object'", name="ck_semantic_preset_shape"
        ),
    )


class SemanticRelease(Base):
    __tablename__ = "semantic_release"
    release_id: Mapped[str] = mapped_column(String(96), primary_key=True)
    digest: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    __table_args__ = (
        CheckConstraint("digest ~ '^[0-9a-f]{64}$'", name="ck_semantic_release_digest"),
    )


class SemanticReleaseSource(Base):
    __tablename__ = "semantic_release_source"
    release_id: Mapped[str] = mapped_column(
        ForeignKey("semantic_release.release_id"), primary_key=True
    )
    source: Mapped[str] = mapped_column(String(64), primary_key=True)
    revision: Mapped[str] = mapped_column(String(64))
    __table_args__ = (
        UniqueConstraint(
            "release_id", "source", "revision", name="uq_semantic_release_revision"
        ),
        ForeignKeyConstraint(
            ["source", "revision"],
            ["semantic_source.source", "semantic_source.revision"],
        ),
        Index("ix_semantic_release_ref", "source", "revision"),
    )


class SemanticIndex(Base):
    """The applications and uses can evolve independently of concept meanings."""

    __tablename__ = "semantic_index"
    release_id: Mapped[str] = mapped_column(
        ForeignKey("semantic_release.release_id"), primary_key=True
    )
    edition: Mapped[str] = mapped_column(String(64), primary_key=True)
    digest: Mapped[str] = mapped_column(String(64))
    indexed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


def _index_keys() -> tuple[ForeignKeyConstraint, ...]:
    return (
        ForeignKeyConstraint(
            ["release_id", "edition"],
            ["semantic_index.release_id", "semantic_index.edition"],
        ),
        ForeignKeyConstraint(
            ["release_id", "source", "revision"],
            [
                "semantic_release_source.release_id",
                "semantic_release_source.source",
                "semantic_release_source.revision",
            ],
        ),
        ForeignKeyConstraint(
            ["source", "revision", "code"],
            [
                "semantic_concept.source",
                "semantic_concept.revision",
                "semantic_concept.code",
            ],
        ),
    )


class SemanticUse(Base):
    __tablename__ = "semantic_use"
    release_id: Mapped[str] = mapped_column(String(96), primary_key=True)
    edition: Mapped[str] = mapped_column(String(64), primary_key=True)
    source: Mapped[str] = mapped_column(String(64), primary_key=True)
    revision: Mapped[str] = mapped_column(String(64))
    code: Mapped[str] = mapped_column(String(160), primary_key=True)
    application: Mapped[str] = mapped_column(String(48), primary_key=True)
    purpose: Mapped[str] = mapped_column(String(64), primary_key=True)
    stage: Mapped[str] = mapped_column(String(16))
    __table_args__ = (
        *_index_keys(),
        CheckConstraint(
            "stage IN ('contract','planned')", name="ck_semantic_use_stage"
        ),
        Index(
            "ix_semantic_use_purpose", "release_id", "edition", "purpose", "application"
        ),
        Index("ix_semantic_use_app", "release_id", "edition", "application"),
    )


class SemanticReference(Base):
    __tablename__ = "semantic_reference"
    release_id: Mapped[str] = mapped_column(String(96), primary_key=True)
    edition: Mapped[str] = mapped_column(String(64), primary_key=True)
    application: Mapped[str] = mapped_column(String(48), primary_key=True)
    location: Mapped[str] = mapped_column(String(256), primary_key=True)
    purpose: Mapped[str] = mapped_column(String(64))
    artifact_digest: Mapped[str] = mapped_column(String(64))
    source: Mapped[str] = mapped_column(String(64))
    revision: Mapped[str] = mapped_column(String(64))
    code: Mapped[str] = mapped_column(String(160))
    __table_args__ = (
        *_index_keys(),
        CheckConstraint(
            "artifact_digest ~ '^[0-9a-f]{64}$'", name="ck_semantic_reference_digest"
        ),
        Index(
            "ix_semantic_reference_target", "release_id", "edition", "source", "code"
        ),
    )
