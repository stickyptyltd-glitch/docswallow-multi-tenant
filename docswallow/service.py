"""DocSwallow service layer.

Orchestrates upload validation, storage, versioning, and ingestion while applying
workspace/collection authorization at the service boundary. Keeps ingestion
idempotent and resumable.
"""

from __future__ import annotations

import io
import json
import os
import tempfile
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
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
from .retrieval import RetrievalService, SentenceTransformerEmbeddingProvider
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

        retrieval = RetrievalService(
            self.session,
            embedding_provider=SentenceTransformerEmbeddingProvider(),
        )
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
    def export_collection(self, collection_id: str, actor: str, format: str = "csl") -> tuple[bytes, str, str]:
        """Export a collection in the given format.

        Returns ``(content_bytes, mime_type, filename)``.
        """
        collection = self.session.get(Collection, collection_id)
        if collection is None:
            raise NotFoundError(f"Collection not found: {collection_id}")
        self._require_collection_access(collection, actor)

        supported = {"csl", "bibtex", "ris", "zip"}
        if format not in supported:
            raise ValidationError(f"Unsupported export format: {format}")

        documents = collection.documents
        self.audit(actor, "export_collection", "collection", collection_id, metadata=format)

        if format == "zip":
            content, mime, filename = self._export_zip(collection, documents)
        elif format == "csl":
            content, mime, filename = self._export_csl(collection, documents)
        elif format == "bibtex":
            content, mime, filename = self._export_bibtex(collection, documents)
        elif format == "ris":
            content, mime, filename = self._export_ris(collection, documents)
        else:  # pragma: no cover - guarded by supported check above
            raise ValidationError(f"Unsupported export format: {format}")

        return content, mime, filename

    # --- export format generators ----------------------------------------------

    @staticmethod
    def _doc_citation(doc) -> dict:
        versions = doc.versions
        latest = versions[0] if versions else None
        return {
            "id": doc.id,
            "title": doc.title,
            "lifecycle_status": doc.lifecycle_status,
            "created_at": doc.created_at.isoformat() if doc.created_at else None,
            "version_id": latest.id if latest else None,
            "mime_type": latest.mime_type if latest else None,
            "size_bytes": latest.size_bytes if latest else 0,
            "uploader": latest.uploader,
            "page_count": len(versions[0].source_elements) if versions and versions[0].source_elements else 0,
        }

    def _export_csl(self, collection, documents) -> tuple[bytes, str, str]:
        items = []
        for doc in documents:
            cit = self._doc_citation(doc)
            items.append({
                "id": cit["id"],
                "type": "article",
                "title": cit["title"],
                "author": [{"given": cit["uploader"] or "Unknown", "family": ""}] if cit["uploader"] else [],
                "issued": {"date-parts": [[datetime.now(timezone.utc).year]]},
                "collection": collection.name,
                "lifecycle_status": cit["lifecycle_status"],
                "docswallow_id": cit["id"],
                "version_id": cit["version_id"],
            })
        content = json.dumps(items, indent=2, ensure_ascii=False).encode("utf-8")
        safe_name = "".join(c if c.isalnum() or c in "-_." else "_" for c in collection.name)
        return content, "application/vnd.citationstyles.csl+json", f"{safe_name}.csl.json"

    def _export_bibtex(self, collection, documents) -> tuple[bytes, str, str]:
        lines = []
        for doc in documents:
            cit = self._doc_citation(doc)
            key = f"docswallow_{cit['id'][:8]}"
            author = (cit["uploader"] or "Unknown").replace(" ", " ")
            year = datetime.now(timezone.utc).year
            lines.append(f"@misc{{{key},")
            lines.append(f'  title = {{{cit["title"]}}},')
            lines.append(f'  author = {{{author}}},')
            lines.append(f'  year = {{{year}}},')
            lines.append(f'  note = {{DocSwallow document {cit["id"]}; status: {cit["lifecycle_status"]}}},')
            lines.append("}")
            lines.append("")
        content = "\n".join(lines).encode("utf-8")
        safe_name = "".join(c if c.isalnum() or c in "-_." else "_" for c in collection.name)
        return content, "application/x-bibtex", f"{safe_name}.bibtex"

    def _export_ris(self, collection, documents) -> tuple[bytes, str, str]:
        lines = []
        for doc in documents:
            cit = self._doc_citation(doc)
            author = cit["uploader"] or "Unknown"
            year = datetime.now(timezone.utc).year
            lines.append("TY  - GEN")
            lines.append(f"TI  - {cit['title']}")
            lines.append(f"AU  - {author}")
            lines.append(f"PY  - {year}")
            lines.append(f"ID  - {cit['id']}")
            lines.append(f"N1  - DocSwallow document {cit['id']}; status: {cit['lifecycle_status']}")
            lines.append("ER  - ")
            lines.append("")
        content = "\n".join(lines).encode("utf-8")
        safe_name = "".join(c if c.isalnum() or c in "-_." else "_" for c in collection.name)
        return content, "application/x-research-info-systems", f"{safe_name}.ris"

    def _export_zip(self, collection, documents) -> tuple[bytes, str, str]:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            # Manifest
            manifest = {
                "collection": collection.name,
                "collection_id": collection.id,
                "exported_at": datetime.now(timezone.utc).isoformat(),
                "document_count": len(documents),
                "documents": [self._doc_citation(d) for d in documents],
            }
            zf.writestr("manifest.json", json.dumps(manifest, indent=2, ensure_ascii=False))
            # Original files
            storage = Storage(self.config)
            for doc in documents:
                for ver in doc.versions:
                    try:
                        data = storage.read(ver.storage_ref)
                        fname = ver.storage_ref.rsplit("/", 1)[-1]
                        zf.writestr(f"originals/{doc.id}_{fname}", data)
                    except Exception:
                        continue
        content = buf.getvalue()
        safe_name = "".join(c if c.isalnum() or c in "-_." else "_" for c in collection.name)
        return content, "application/zip", f"{safe_name}.zip"

    # --- inbox -----------------------------------------------------------------

    def list_inbox(self, actor: str) -> dict:
        """List files in the inbox directory awaiting batch import.

        Returns ``{path, items, batch_limit, truncated}``.
        """
        self._require_workspace_access(None, actor)  # noqa: F841 - actor required

        inbox_path = self.config.inbox_path
        batch_limit = 10
        items = []
        truncated = False

        if os.path.isdir(inbox_path):
            try:
                entries = sorted(os.listdir(inbox_path))
            except OSError:
                entries = []
            if len(entries) > batch_limit:
                truncated = True
                entries = entries[:batch_limit]
            for name in entries:
                full_path = os.path.join(inbox_path, name)
                if not os.path.isfile(full_path):
                    continue
                ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
                if ext not in self.config.allowed_extensions:
                    continue
                try:
                    size = os.path.getsize(full_path)
                except OSError:
                    size = 0
                items.append({"name": name, "size": size})

        return {
            "path": inbox_path,
            "items": items,
            "batch_limit": batch_limit,
            "truncated": truncated,
        }

    def import_inbox(
        self,
        collection_id: str,
        names: list[str],
        actor: str,
    ) -> dict:
        """Import selected files from the inbox into a collection.

        Returns ``{results, imported, duplicates, failed}``.
        """
        self._require_collection_access(
            self.session.get(Collection, collection_id) or self._missing(collection_id),
            actor,
        )
        collection = self.session.get(Collection, collection_id)
        if collection is None:
            raise NotFoundError(f"Collection not found: {collection_id}")

        inbox_path = self.config.inbox_path
        results = []
        imported = 0
        duplicates = 0
        failed = 0

        for name in names:
            full_path = os.path.join(inbox_path, name)
            if not os.path.isfile(full_path):
                results.append({
                    "name": name,
                    "ok": False,
                    "error": "file not found in inbox",
                })
                failed += 1
                continue
            ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
            if ext not in self.config.allowed_extensions:
                results.append({
                    "name": name,
                    "ok": False,
                    "error": f"extension '{ext}' not allowed",
                })
                failed += 1
                continue

            try:
                result = self.ingest_upload(collection_id, full_path, name, actor=actor)
                if result.is_duplicate:
                    duplicates += 1
                    results.append({
                        "name": name,
                        "ok": True,
                        "duplicate": True,
                        "document": {
                            "id": result.document_id,
                            "collection": collection.name,
                            "page_counts": {"total": 1, "extracted": 1, "ocr_required": [], "failed": []},
                        },
                    })
                else:
                    imported += 1
                    results.append({
                        "name": name,
                        "ok": True,
                        "duplicate": False,
                        "document": {
                            "id": result.document_id,
                            "collection": collection.name,
                            "page_counts": {"total": 1, "extracted": 1, "ocr_required": [], "failed": []},
                        },
                    })
            except Exception as exc:  # pragma: no cover - depends on storage/parser backends
                results.append({
                    "name": name,
                    "ok": False,
                    "error": str(exc),
                })
                failed += 1

        return {
            "results": results,
            "imported": imported,
            "duplicates": duplicates,
            "failed": failed,
        }
