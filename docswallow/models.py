"""DocSwallow data model.

Additive schema isolated from any host application tables. Uses plain SQLAlchemy
2.0 so the service can be tested and integrated into the host Flask app without
assuming Flask-SQLAlchemy.
"""

from __future__ import annotations

import datetime as _dt
import uuid
from typing import Optional

from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


def _utcnow() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


def _new_id() -> str:
    return str(uuid.uuid4())


class Workspace(Base):
    __tablename__ = "docswallow_workspaces"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_id)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    owner: Mapped[str] = mapped_column(String(255), nullable=False)
    purpose: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    sensitivity: Mapped[str] = mapped_column(String(64), nullable=False, default="internal")
    retention_policy: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[_dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )

    collections: Mapped[list["Collection"]] = relationship(
        back_populates="workspace", cascade="all, delete-orphan"
    )


class Collection(Base):
    __tablename__ = "docswallow_collections"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_id)
    workspace_id: Mapped[str] = mapped_column(
        ForeignKey("docswallow_workspaces.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    purpose: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    sensitivity: Mapped[str] = mapped_column(String(64), nullable=False, default="internal")
    created_at: Mapped[_dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )

    workspace: Mapped["Workspace"] = relationship(back_populates="collections")
    documents: Mapped[list["Document"]] = relationship(
        back_populates="collection", cascade="all, delete-orphan"
    )

    __table_args__ = (
        UniqueConstraint("workspace_id", "name", name="uq_collection_workspace_name"),
    )


class Document(Base):
    __tablename__ = "docswallow_documents"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_id)
    collection_id: Mapped[str] = mapped_column(
        ForeignKey("docswallow_collections.id", ondelete="CASCADE"), nullable=False
    )
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    lifecycle_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="uploaded"
    )
    created_at: Mapped[_dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    updated_at: Mapped[_dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow
    )

    collection: Mapped["Collection"] = relationship(back_populates="documents")
    versions: Mapped[list["DocumentVersion"]] = relationship(
        back_populates="document", cascade="all, delete-orphan", order_by="desc(DocumentVersion.created_at)"
    )

    @property
    def latest_version(self) -> Optional["DocumentVersion"]:
        if not self.versions:
            return None
        return self.versions[0]


class DocumentVersion(Base):
    __tablename__ = "docswallow_document_versions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_id)
    document_id: Mapped[str] = mapped_column(
        ForeignKey("docswallow_documents.id", ondelete="CASCADE"), nullable=False
    )
    # Immutable reference to stored original bytes.
    storage_ref: Mapped[str] = mapped_column(String(1024), nullable=False)
    # SHA-256 of the source bytes.
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    mime_type: Mapped[str] = mapped_column(String(128), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    uploader: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    source_metadata: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[_dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )

    document: Mapped["Document"] = relationship(back_populates="versions")
    processing_runs: Mapped[list["ProcessingRun"]] = relationship(
        back_populates="version", cascade="all, delete-orphan"
    )
    source_elements: Mapped[list["SourceElement"]] = relationship(
        back_populates="version", cascade="all, delete-orphan"
    )
    coverage_manifests: Mapped[list["CoverageManifest"]] = relationship(
        back_populates="version", cascade="all, delete-orphan"
    )


class UploadEvent(Base):
    __tablename__ = "docswallow_upload_events"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_id)
    document_id: Mapped[Optional[str]] = mapped_column(
        ForeignKey("docswallow_documents.id", ondelete="SET NULL"), nullable=True
    )
    version_id: Mapped[Optional[str]] = mapped_column(
        ForeignKey("docswallow_document_versions.id", ondelete="SET NULL"), nullable=True
    )
    filename: Mapped[str] = mapped_column(String(512), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(128), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)  # accepted, rejected, duplicate
    reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    actor: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_at: Mapped[_dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )


class ProcessingRun(Base):
    __tablename__ = "docswallow_processing_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_id)
    version_id: Mapped[str] = mapped_column(
        ForeignKey("docswallow_document_versions.id", ondelete="CASCADE"), nullable=False
    )
    parser: Mapped[str] = mapped_column(String(128), nullable=False)
    parser_version: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False)  # queued, running, completed, failed
    started_at: Mapped[Optional[_dt.datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[Optional[_dt.datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # Replay identity allows resuming/reprocessing without overwriting earlier runs.
    replay_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, index=True)

    version: Mapped["DocumentVersion"] = relationship(back_populates="processing_runs")


class SourceElement(Base):
    __tablename__ = "docswallow_source_elements"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_id)
    version_id: Mapped[str] = mapped_column(
        ForeignKey("docswallow_document_versions.id", ondelete="CASCADE"), nullable=False
    )
    text: Mapped[str] = mapped_column(Text, nullable=False)
    page: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    section: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    offset_start: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    offset_end: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    version: Mapped["DocumentVersion"] = relationship(back_populates="source_elements")


class CoverageManifest(Base):
    __tablename__ = "docswallow_coverage_manifests"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_id)
    version_id: Mapped[str] = mapped_column(
        ForeignKey("docswallow_document_versions.id", ondelete="CASCADE"), nullable=False
    )
    extracted_pages: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    skipped_pages: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    unreadable_pages: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    low_confidence_regions: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    manifest: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # JSON detail
    created_at: Mapped[_dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )

    version: Mapped["DocumentVersion"] = relationship(back_populates="coverage_manifests")


class ReviewDecision(Base):
    __tablename__ = "docswallow_review_decisions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_id)
    document_id: Mapped[str] = mapped_column(
        ForeignKey("docswallow_documents.id", ondelete="CASCADE"), nullable=False
    )
    # source-fidelity and clinical-currency are kept distinct.
    decision_type: Mapped[str] = mapped_column(String(32), nullable=False)  # source_fidelity | clinical_currency
    decision: Mapped[str] = mapped_column(String(32), nullable=False)  # approved | needs_correction | pending
    actor: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[_dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )


class AuditEvent(Base):
    __tablename__ = "docswallow_audit_events"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_id)
    actor: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    action: Mapped[str] = mapped_column(String(128), nullable=False)
    object_type: Mapped[str] = mapped_column(String(64), nullable=False)
    object_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    created_at: Mapped[_dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    # Never log document text or secrets.
    event_metadata: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


def create_engine_from_url(database_url: str):
    return create_engine(database_url, future=True)


def init_db(engine) -> None:
    Base.metadata.create_all(engine)
