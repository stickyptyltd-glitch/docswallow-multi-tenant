"""DocSwallow service layer.

Orchestrates upload validation, storage, versioning, and ingestion while applying
workspace/collection authorization at the service boundary. Keeps ingestion
idempotent and resumable.
"""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from typing import Optional

from sqlalchemy.orm import Session

from .config import DocSwallowConfig
from .exceptions import AuthorizationError, IngestionError, NotFoundError, ValidationError
from .models import (
    AuditEvent,
    Collection,
    CoverageManifest,
    Document,
    DocumentVersion,
    ProcessingRun,
    ReviewDecision,
    SourceElement,
    UploadEvent,
    Workspace,
)
from .parsers import get_parser, run_parser
from .retrieval import RetrievalService
from .storage import Storage


@dataclass(frozen=True)
class UploadResult:
    document_id: str
    version_id: str
    upload_event_id: str
    processing_run_id: Optional[str]
    is_duplicate: bool
    is_new_document: bool


class DocSwallowService:
    def __init__(self, config: DocSwallowConfig, session: Session):
        self.config = config
        self.session = session
        self.storage = Storage(config)

    # --- authorization helpers -------------------------------------------------
    def _require_workspace_access(self, workspace: Workspace, actor: str) -> None:
        # Placeholder: host app injects real RBAC. Here we require a non-empty actor.
        if not actor:
            raise AuthorizationError("Actor is required for DocSwallow actions.")

    def _require_collection_access(self, collection: Collection, actor: str) -> None:
        self._require_workspace_access(collection.workspace, actor)

    def _select_parser(self, mime_type: str):
        mapping = {
            "text/plain": "txtmarkdown",
            "text/markdown": "txtmarkdown",
            "application/pdf": "pdfminer",
        }
        name = mapping.get(mime_type)
        if name is None:
            raise ValidationError(f"No parser registered for MIME type '{mime_type}'.")
        return get_parser(name)

    # --- upload + ingest -------------------------------------------------------
    def ingest_upload(
        self,
        collection_id: str,
        source_path: str,
        filename: str,
        actor: str,
    ) -> UploadResult:
        self._require_collection_access(
            self.session.get(Collection, collection_id) or self._missing(collection_id), actor
        )

        collection = self.session.get(Collection, collection_id)
        if collection is None:
            raise NotFoundError(f"Collection not found: {collection_id}")

        # Validate + store original bytes (content-addressed, idempotent).
        stored = self.storage.store(source_path, filename, actor=actor)

        # Check for duplicate by content hash across all versions.
        existing_version = (
            self.session.query(DocumentVersion)
            .filter_by(content_hash=stored.content_hash)
            .first()
        )
        is_duplicate = existing_version is not None

        upload_event = UploadEvent(
            document_id=None,
            version_id=existing_version.id if is_duplicate else None,
            filename=filename,
            mime_type=stored.mime_type,
            size_bytes=stored.size_bytes,
            status="duplicate" if is_duplicate else "accepted",
            reason=None if not is_duplicate else "Identical content already ingested.",
            actor=actor,
        )
        self.session.add(upload_event)
        self.session.flush()

        if is_duplicate:
            return UploadResult(
                document_id=existing_version.document_id,
                version_id=existing_version.id,
                upload_event_id=upload_event.id,
                processing_run_id=None,
                is_duplicate=True,
                is_new_document=False,
            )

        # Determine document: reuse if a document with same title exists in collection,
        # else create a new document.
        title = filename.rsplit(".", 1)[0] if "." in filename else filename
        document = (
            self.session.query(Document)
            .filter_by(collection_id=collection.id, title=title)
            .first()
        )
        is_new_document = document is None
        if document is None:
            document = Document(
                collection_id=collection.id,
                title=title,
                lifecycle_status="uploaded",
            )
            self.session.add(document)
            self.session.flush()

        version = DocumentVersion(
            document_id=document.id,
            storage_ref=stored.storage_ref,
            content_hash=stored.content_hash,
            mime_type=stored.mime_type,
            size_bytes=stored.size_bytes,
            uploader=actor,
        )
        self.session.add(version)
        self.session.flush()

        # Link upload event to the new version/document.
        upload_event.document_id = document.id
        upload_event.version_id = version.id

        # Ingest (creates ProcessingRun, SourceElements, CoverageManifest).
        parser = self._select_parser(version.mime_type)
        raw = Storage(self.config).read(version.storage_ref)
        result = run_parser(parser, raw, version, self.session, actor=actor)

        document.lifecycle_status = "ingested"
        self.session.flush()
        self.session.commit()

        return UploadResult(
            document_id=document.id,
            version_id=version.id,
            upload_event_id=upload_event.id,
            processing_run_id=result.processing_run_id,
            is_duplicate=False,
            is_new_document=is_new_document,
        )

    # --- review decisions ------------------------------------------------------
    def record_review_decision(
        self,
        document_id: str,
        decision_type: str,
        decision: str,
        actor: str,
        note: Optional[str] = None,
    ) -> ReviewDecision:
        allowed_types = {"source_fidelity", "clinical_currency"}
        allowed_decisions = {"approved", "needs_correction", "pending"}
        if decision_type not in allowed_types:
            raise ValidationError(f"Invalid decision_type: {decision_type}")
        if decision not in allowed_decisions:
            raise ValidationError(f"Invalid decision: {decision}")

        document = self.session.get(Document, document_id)
        if document is None:
            raise NotFoundError(f"Document not found: {document_id}")

        rd = ReviewDecision(
            document_id=document_id,
            decision_type=decision_type,
            decision=decision,
            actor=actor,
            note=note,
        )
        self.session.add(rd)
        self.session.flush()
        self.session.commit()
        return rd

    # --- audit -----------------------------------------------------------------
    def audit(self, actor: Optional[str], action: str, object_type: str, object_id: Optional[str] = None, metadata: Optional[str] = None) -> None:
        from .models import AuditEvent

        self.session.add(
            AuditEvent(
                actor=actor,
                action=action,
                object_type=object_type,
                object_id=object_id,
                metadata=metadata,
            )
        )
        self.session.flush()
        self.session.commit()

    @staticmethod
    def _missing(collection_id: str) -> Collection:
        raise NotFoundError(f"Collection not found: {collection_id}")

    # --- workspaces ------------------------------------------------------------
    def list_workspaces(self, actor: str) -> list[dict]:
        self._require_workspace_access(None, actor)  # noqa: F841 - actor required
        rows = self.session.query(Workspace).order_by(Workspace.created_at.desc()).all()
        return [
            {
                "id": ws.id,
                "name": ws.name,
                "owner": ws.owner,
                "purpose": ws.purpose,
                "sensitivity": ws.sensitivity,
                "retention_policy": ws.retention_policy,
                "created_at": ws.created_at.isoformat() if ws.created_at else None,
            }
            for ws in rows
        ]

    # --- collections -----------------------------------------------------------
    def list_collections(self, workspace_id: str | None, actor: str) -> list[dict]:
        query = self.session.query(Collection)
        if workspace_id is not None:
            query = query.filter_by(workspace_id=workspace_id)
        rows = query.order_by(Collection.created_at.desc()).all()
        return [
            {
                "id": c.id,
                "workspace_id": c.workspace_id,
                "name": c.name,
                "purpose": c.purpose,
                "sensitivity": c.sensitivity,
                "created_at": c.created_at.isoformat() if c.created_at else None,
            }
            for c in rows
        ]

    def create_collection(
        self,
        workspace_id: str,
        name: str,
        actor: str,
        purpose: str | None = None,
        sensitivity: str = "internal",
    ) -> dict:
        workspace = self.session.get(Workspace, workspace_id)
        if workspace is None:
            raise NotFoundError(f"Workspace not found: {workspace_id}")
        self._require_workspace_access(workspace, actor)

        collection = Collection(
            workspace_id=workspace_id,
            name=name,
            purpose=purpose,
            sensitivity=sensitivity,
        )
        self.session.add(collection)
        self.session.flush()
        self.audit(actor, "create_collection", "collection", collection.id)
        return {
            "id": collection.id,
            "workspace_id": collection.workspace_id,
            "name": collection.name,
            "purpose": collection.purpose,
            "sensitivity": collection.sensitivity,
            "created_at": collection.created_at.isoformat() if collection.created_at else None,
        }

    def get_collection(self, collection_id: str, actor: str) -> dict:
        collection = self.session.get(Collection, collection_id)
        if collection is None:
            raise NotFoundError(f"Collection not found: {collection_id}")
        self._require_collection_access(collection, actor)
        documents = [
            {
                "id": d.id,
                "title": d.title,
                "lifecycle_status": d.lifecycle_status,
                "created_at": d.created_at.isoformat() if d.created_at else None,
            }
            for d in collection.documents
        ]
        return {
            "id": collection.id,
            "workspace_id": collection.workspace_id,
            "name": collection.name,
            "purpose": collection.purpose,
            "sensitivity": collection.sensitivity,
            "document_count": len(documents),
            "documents": documents,
            "created_at": collection.created_at.isoformat() if collection.created_at else None,
        }

    def delete_collection(self, collection_id: str, actor: str) -> None:
        collection = self.session.get(Collection, collection_id)
        if collection is None:
            raise NotFoundError(f"Collection not found: {collection_id}")
        self._require_collection_access(collection, actor)
        self.session.delete(collection)
        self.session.flush()
        self.audit(actor, "delete_collection", "collection", collection_id)

    # --- documents -------------------------------------------------------------
    def list_documents(
        self,
        collection_id: str | None,
        actor: str,
        status: str | None = None,
    ) -> list[dict]:
        query = self.session.query(Document)
        if collection_id is not None:
            collection = self.session.get(Collection, collection_id)
            if collection is None:
                raise NotFoundError(f"Collection not found: {collection_id}")
            self._require_collection_access(collection, actor)
            query = query.filter_by(collection_id=collection_id)
        if status is not None:
            query = query.filter_by(lifecycle_status=status)
        rows = query.order_by(Document.created_at.desc()).all()
        return [
            {
                "id": d.id,
                "collection_id": d.collection_id,
                "title": d.title,
                "lifecycle_status": d.lifecycle_status,
                "created_at": d.created_at.isoformat() if d.created_at else None,
            }
            for d in rows
        ]

    def get_document(self, document_id: str, actor: str) -> dict:
        document = self.session.get(Document, document_id)
        if document is None:
            raise NotFoundError(f"Document not found: {document_id}")
        self._require_collection_access(document.collection, actor)
        versions = [
            {
                "id": v.id,
                "storage_ref": v.storage_ref,
                "content_hash": v.content_hash,
                "mime_type": v.mime_type,
                "size_bytes": v.size_bytes,
                "uploader": v.uploader,
                "created_at": v.created_at.isoformat() if v.created_at else None,
            }
            for v in document.versions
        ]
        return {
            "id": document.id,
            "collection_id": document.collection_id,
            "title": document.title,
            "lifecycle_status": document.lifecycle_status,
            "versions": versions,
            "created_at": document.created_at.isoformat() if document.created_at else None,
        }

    def get_document_original(self, document_id: str, actor: str) -> dict:
        document = self.session.get(Document, document_id)
        if document is None:
            raise NotFoundError(f"Document not found: {document_id}")
        self._require_collection_access(document.collection, actor)
        if not document.versions:
            raise NotFoundError(f"No stored version for document: {document_id}")
        version = document.latest_version
        return {
            "storage_ref": version.storage_ref,
            "mime_type": version.mime_type,
            "size_bytes": version.size_bytes,
            "title": document.title,
        }

    def delete_document(self, document_id: str, actor: str) -> None:
        document = self.session.get(Document, document_id)
        if document is None:
            raise NotFoundError(f"Document not found: {document_id}")
        self._require_collection_access(document.collection, actor)
        self.session.delete(document)
        self.session.flush()
        self.audit(actor, "delete_document", "document", document_id)

    # --- search ----------------------------------------------------------------
    def search(
        self,
        query: str,
        workspace_id: str,
        collection_id: str,
        actor: str,
        limit: int = 10,
    ) -> list[dict]:
        workspace = self.session.get(Workspace, workspace_id)
        if workspace is None:
            raise NotFoundError(f"Workspace not found: {workspace_id}")
        self._require_workspace_access(workspace, actor)
        collection = self.session.get(Collection, collection_id)
        if collection is None or collection.workspace_id != workspace_id:
            raise NotFoundError(f"Collection not found: {collection_id}")
        self._require_collection_access(collection, actor)

        retrieval = RetrievalService(self.session)
        results = retrieval.search(query, workspace_id, collection_id, actor, limit=limit)
        return [
            {
                "document_id": r.document_id,
                "version_id": r.version_id,
                "title": r.title,
                "collection_id": r.collection_id,
                "excerpt": r.excerpt,
                "citation": r.citation,
                "review_state": r.review_state,
                "coverage": r.coverage,
                "score": r.score,
                "source_text_quote": r.source_text_quote,
            }
            for r in results
        ]

    # --- audit -----------------------------------------------------------------
    def get_audit_events(
        self,
        actor: str,
        object_type: str | None = None,
        object_id: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        self._require_workspace_access(None, actor)  # noqa: F841 - actor required
        query = self.session.query(AuditEvent).filter_by(actor=actor)
        if object_type is not None:
            query = query.filter_by(object_type=object_type)
        if object_id is not None:
            query = query.filter_by(object_id=object_id)
        rows = query.order_by(AuditEvent.created_at.desc()).limit(limit).all()
        return [
            {
                "id": e.id,
                "actor": e.actor,
                "action": e.action,
                "object_type": e.object_type,
                "object_id": e.object_id,
                "created_at": e.created_at.isoformat() if e.created_at else None,
            }
            for e in rows
        ]

    # --- export ----------------------------------------------------------------
    def export_collection(self, collection_id: str, actor: str, format: str = "csl") -> dict:
        collection = self.session.get(Collection, collection_id)
        if collection is None:
            raise NotFoundError(f"Collection not found: {collection_id}")
        self._require_collection_access(collection, actor)

        supported = {"csl", "bibtex", "ris", "zip"}
        if format not in supported:
            raise ValidationError(f"Unsupported export format: {format}")

        documents = [
            {
                "id": d.id,
                "title": d.title,
                "lifecycle_status": d.lifecycle_status,
            }
            for d in collection.documents
        ]
        self.audit(actor, "export_collection", "collection", collection_id, metadata=format)
        return {
            "collection_id": collection_id,
            "collection_name": collection.name,
            "format": format,
            "document_count": len(documents),
            "documents": documents,
        }
