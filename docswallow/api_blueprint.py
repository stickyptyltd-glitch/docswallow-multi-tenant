"""DocSwallow JSON API blueprint for the static frontend (app.js).

Serves the /api/ contract that docswallow/static/docswallow/app.js expects:
document listings, document detail, upload, review, download, OCR stub,
passage search, online search/import stubs, inbox stubs, and export.

Backed by DocSwallowService. Auth and CSRF follow the same conventions as
the admin blueprint (session["permissions"], session["csrf_token"]).
"""

from __future__ import annotations

import os
import tempfile
from functools import wraps
from typing import Callable

from flask import Blueprint, current_app, g, jsonify, request, session, Response
from sqlalchemy.orm import Session
from werkzeug.exceptions import Forbidden

from docswallow.config import load_config
from docswallow.exceptions import AuthorizationError, NotFoundError, StorageError, ValidationError
from docswallow.models import (
    Collection,
    CoverageManifest,
    Document,
    DocumentVersion,
    SourceElement,
    Workspace,
    create_engine_from_url,
    init_db,
)
from docswallow.service import DocSwallowService
from docswallow.storage import Storage

bp = Blueprint("docswallow_api", __name__, url_prefix="/api")

_engine = None


def _actor() -> str:
    return session.get("user", session.get("actor", "anonymous"))


def build_service() -> DocSwallowService:
    """Build a DocSwallowService with a cached module-level engine."""
    global _engine
    config = load_config()
    if _engine is None:
        _engine = create_engine_from_url(config.database_url)
        init_db(_engine)
    sess: Session = Session(_engine)
    g.docswallow_session = sess
    return DocSwallowService(config, sess)


def require_permission(permission: str) -> Callable:
    def decorator(f: Callable) -> Callable:
        @wraps(f)
        def wrapped(*args, **kwargs):
            permissions = session.get("permissions", [])
            if permission not in permissions:
                return jsonify({"error": "Insufficient permissions"}), 403
            return f(*args, **kwargs)
        return wrapped
    return decorator


def csrf_protect(f: Callable) -> Callable:
    @wraps(f)
    def wrapped(*args, **kwargs):
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            token = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token")
            expected = session.get("csrf_token")
            if not token or not expected or token != expected:
                return jsonify({"error": "CSRF token missing or invalid"}), 400
        return f(*args, **kwargs)
    return wrapped


def no_store(f: Callable) -> Callable:
    @wraps(f)
    def wrapped(*args, **kwargs):
        response = current_app.make_response(f(*args, **kwargs))
        response.headers["Cache-Control"] = "private, no-store, no-cache, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
        return response
    return wrapped


@bp.after_request
def add_no_store_headers(response):
    response.headers["Cache-Control"] = "private, no-store, no-cache, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


def _doc_state(lifecycle_status: str) -> str:
    mapping = {"uploaded": "review", "ingested": "ready", "partial": "partial", "deleted": "review"}
    return mapping.get(lifecycle_status, "review")


def _kind_from_mime(mime_type: str) -> str:
    return {"text/plain": ".txt", "text/markdown": ".md", "application/pdf": ".pdf"}.get(
        mime_type, ".txt"
    )


def _coverage_pct(session, version) -> tuple[int, str]:
    manifest = (
        session.query(CoverageManifest)
        .filter(CoverageManifest.version_id == version.id)
        .order_by(CoverageManifest.created_at.desc())
        .first()
    )
    if not manifest:
        return 0, "not ingested"
    total = manifest.extracted_pages + manifest.skipped_pages + manifest.unreadable_pages
    pct = round((manifest.extracted_pages / total) * 100) if total else 0
    text = f"{manifest.extracted_pages} of {total} pages extracted"
    if manifest.unreadable_pages:
        text += f", {manifest.unreadable_pages} unreadable"
    return pct, text


def _doc_summary(session, doc, collection_name: str) -> dict:
    versions = doc.versions
    latest = versions[0] if versions else None
    pct, pct_text = (0, "not ingested")
    if latest:
        pct, pct_text = _coverage_pct(session, latest)
    return {
        "id": doc.id,
        "title": doc.title,
        "collection": collection_name,
        "state": _doc_state(doc.lifecycle_status),
        "file": latest.storage_ref.rsplit("/", 1)[-1] if latest else doc.title,
        "kind": _kind_from_mime(latest.mime_type) if latest else ".txt",
        "coverage": pct,
        "coverageText": pct_text,
        "matches": [],
        "citation": f"doc={doc.id}" + (f" version={latest.id}" if latest else ""),
    }


def _doc_detail(session, doc, collection_name: str) -> dict:
    versions = doc.versions
    latest = versions[0] if versions else None
    pct, pct_text = _coverage_pct(session, latest) if latest else (0, "not ingested")
    pages = None
    page_counts = None
    text = None
    excerpt = None
    if latest:
        srcs = (
            session.query(SourceElement)
            .filter_by(version_id=latest.id)
            .order_by(SourceElement.offset_start)
            .all()
        )
        pages = [{"page_number": s.page, "extracted_text": s.text, "char_count": len(s.text or ""), "extraction_status": "EXTRACTED"} for s in srcs]
        text = "\n\n".join(s.text or "" for s in srcs)
        excerpt = (text or "")[:200]
        page_counts = {
            "total": len(pages),
            "extracted": len(pages),
            "ocr_required": [],
            "failed": [],
        }
    return {
        "id": doc.id,
        "title": doc.title,
        "file": latest.storage_ref.rsplit("/", 1)[-1] if latest else doc.title,
        "kind": _kind_from_mime(latest.mime_type) if latest else ".txt",
        "collection": collection_name,
        "date": doc.created_at.isoformat() if doc.created_at else "",
        "state": _doc_state(doc.lifecycle_status),
        "coverage": pct,
        "coverageText": pct_text,
        "pages": pages,
        "page_counts": page_counts,
        "online_sources": [],
        "text": text,
        "excerpt": excerpt,
        "citation": f"doc={doc.id}" + (f" version={latest.id}" if latest else ""),
        "review_state": "unknown",
        "extension": _kind_from_mime(latest.mime_type) if latest else ".txt",
        "synthetic": False,
    }


# --- collections -------------------------------------------------------------

@bp.route("/collections", methods=["GET"])
@require_permission("docswallow:read")
@no_store
def list_collections():
    workspace_id = request.args.get("workspace_id")
    service = build_service()
    try:
        collections = service.list_collections(workspace_id, _actor())
        return jsonify([{"name": c["name"], "id": c["id"], "document_count": c.get("document_count", 0)} for c in collections])
    finally:
        service.session.close()


@bp.route("/collections", methods=["POST"])
@require_permission("docswallow:write")
@csrf_protect
@no_store
def create_collection():
    data = request.get_json(silent=True) or {}
    name = data.get("name")
    if not name:
        return jsonify({"error": "name is required"}), 400
    workspace_id = data.get("workspace_id")
    if not workspace_id:
        return jsonify({"error": "workspace_id is required"}), 400
    service = build_service()
    try:
        collection = service.create_collection(
            workspace_id=workspace_id, name=name, actor=_actor(),
            purpose=data.get("purpose"), sensitivity=data.get("sensitivity", "internal"),
        )
        return jsonify({"name": collection["name"], "id": collection["id"]}), 201
    except NotFoundError as exc:
        return jsonify({"error": str(exc)}), 404
    finally:
        service.session.close()


# --- documents ---------------------------------------------------------------

@bp.route("/documents", methods=["GET"])
@require_permission("docswallow:read")
@no_store
def list_documents():
    collection_id = request.args.get("collection_id")
    status = request.args.get("status")
    q = request.args.get("q", "").strip()
    page = int(request.args.get("page", "1"))
    per_page = int(request.args.get("per_page", "50"))
    service = build_service()
    try:
        documents = service.list_documents(collection_id, _actor(), status=status)
        results = []
        for d in documents:
            doc = service.session.get(Document, d["id"])
            coll = service.session.get(Collection, doc.collection_id)
            results.append(_doc_summary(service.session, doc, coll.name if coll else ""))
        if q:
            results = [d for d in results if q.lower() in d["title"].lower() or q.lower() in (d.get("citation") or "").lower()]
        total = len(results)
        start = (page - 1) * per_page
        page_results = results[start:start + per_page]
        total_pages = max(1, -(-total // per_page)) if total else 1
        return jsonify({"results": page_results, "page": page, "pages": total_pages, "total": total})
    finally:
        service.session.close()


@bp.route("/documents", methods=["POST"])
@require_permission("docswallow:write")
@csrf_protect
@no_store
def upload_document():
    if "file" not in request.files:
        return jsonify({"error": "file is required"}), 400
    collection_id = request.form.get("collection_id")
    if not collection_id:
        return jsonify({"error": "collection_id is required"}), 400
    upload = request.files["file"]
    filename = upload.filename or "upload"
    service = build_service()
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=os.path.splitext(filename)[1]) as tmp:
            upload.save(tmp.name)
            tmp_path = tmp.name
        try:
            result = service.ingest_upload(collection_id, tmp_path, filename, actor=_actor())
            doc = service.session.get(Document, result.document_id)
            coll = service.session.get(Collection, doc.collection_id)
            return jsonify({
                "duplicate": result.is_duplicate,
                "document": {
                    "id": result.document_id,
                    "state": _doc_state(doc.lifecycle_status),
                    "page_counts": {"total": 1, "extracted": 1, "ocr_required": [], "failed": []},
                },
            }), 201
        finally:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
    except (NotFoundError, ValidationError, StorageError, AuthorizationError) as exc:
        return jsonify({"error": str(exc)}), 400
    finally:
        service.session.close()


@bp.route("/documents/<document_id>", methods=["GET"])
@require_permission("docswallow:read")
@no_store
def get_document(document_id: str):
    service = build_service()
    try:
        document = service.session.get(Document, document_id)
        if document is None:
            return jsonify({"error": "Document not found"}), 404
        coll = service.session.get(Collection, document.collection_id)
        if coll is None:
            return jsonify({"error": "Collection not found"}), 404
        service._require_collection_access(coll, _actor())
        return jsonify(_doc_detail(service.session, document, coll.name))
    finally:
        service.session.close()


@bp.route("/documents/<document_id>", methods=["DELETE"])
@require_permission("docswallow:write")
@csrf_protect
@no_store
def delete_document(document_id: str):
    service = build_service()
    try:
        service.delete_document(document_id, _actor())
        return jsonify({"status": "deleted"})
    except NotFoundError as exc:
        return jsonify({"error": str(exc)}), 404
    finally:
        service.session.close()


@bp.route("/documents/<document_id>/review", methods=["POST"])
@require_permission("docswallow:write")
@csrf_protect
@no_store
def record_review(document_id: str):
    data = request.get_json(silent=True) or {}
    decision_type = data.get("decision_type", "source_fidelity")
    decision = data.get("decision")
    note = data.get("rationale", data.get("note"))
    if not decision:
        return jsonify({"error": "decision is required"}), 400
    service = build_service()
    try:
        rd = service.record_review_decision(document_id, decision_type, decision, actor=_actor(), note=note)
        return jsonify({"id": rd.id, "decision": rd.decision, "decision_type": rd.decision_type}), 201
    except (NotFoundError, ValidationError) as exc:
        return jsonify({"error": str(exc)}), 400
    finally:
        service.session.close()


@bp.route("/documents/<document_id>/original")
@require_permission("docswallow:read")
@no_store
def download_document_original(document_id: str):
    service = build_service()
    try:
        original = service.get_document_original(document_id, _actor())
        data = service.storage.read(original["storage_ref"])
        return Response(
            data,
            mimetype=original["mime_type"],
            headers={
                "Content-Disposition": f'attachment; filename="{original["title"]}"',
                "Content-Length": str(original["size_bytes"]),
            },
        )
    except NotFoundError as exc:
        return jsonify({"error": str(exc)}), 404
    except StorageError as exc:
        return jsonify({"error": str(exc)}), 500
    finally:
        service.session.close()


@bp.route("/documents/<document_id>/pages/<int:page_number>/ocr", methods=["POST"])
@require_permission("docswallow:write")
@csrf_protect
@no_store
def ocr_page(document_id: str, page_number: int):
    service = build_service()
    try:
        service.get_document_original(document_id, _actor())
        return jsonify({
            "document_id": document_id,
            "page": page_number,
            "note": "OCR backend not wired; scanned pages need OCR review.",
            "ocr_text": None,
        }), 202
    except NotFoundError as exc:
        return jsonify({"error": str(exc)}), 404
    finally:
        service.session.close()


# --- passages ----------------------------------------------------------------

@bp.route("/passages", methods=["GET"])
@require_permission("docswallow:read")
@no_store
def passages():
    q = request.args.get("q", "").strip()
    collection_id = request.args.get("collection_id")
    service = build_service()
    try:
        if not q:
            return jsonify({"results": [], "total": 0, "more": False})
        workspace_id = request.args.get("workspace_id")
        if not workspace_id or not collection_id:
            return jsonify({"error": "workspace_id and collection_id are required"}), 400
        results = service.search(q, workspace_id, collection_id, _actor(), limit=20)
        return jsonify({
            "results": [
                {
                    "id": r["document_id"],
                    "title": r["title"],
                    "collection": r["collection_id"],
                    "citation": r["citation"],
                    "text": r["excerpt"],
                    "page_counts": {"total": 1, "extracted": 1, "ocr_required": [], "failed": []},
                    "source_versions": [r["version_id"]],
                    "version": r["version_id"],
                    "created_at": "",
                    "clinical_currency": "unassessed",
                }
                for r in results
            ],
            "total": len(results),
            "more": False,
        })
    finally:
        service.session.close()


# --- online (stubs) ----------------------------------------------------------

@bp.route("/online/search", methods=["POST"])
@require_permission("docswallow:read")
@no_store
def online_search():
    return jsonify({"results": [], "total": 0, "next": None})


@bp.route("/online/import", methods=["POST"])
@require_permission("docswallow:write")
@csrf_protect
@no_store
def online_import():
    return jsonify({"duplicate": False, "document": {"id": "", "collection": "", "page_counts": {"total": 0, "extracted": 0, "ocr_required": [], "failed": []}}})


# --- inbox (stubs) -----------------------------------------------------------

@bp.route("/inbox", methods=["GET"])
@require_permission("docswallow:read")
@no_store
def inbox():
    return jsonify({"path": "", "items": [], "batch_limit": 10, "truncated": False})


@bp.route("/inbox/import", methods=["POST"])
@require_permission("docswallow:write")
@csrf_protect
@no_store
def inbox_import():
    return jsonify({"results": [], "imported": 0, "duplicates": 0, "failed": 0})


# --- export ------------------------------------------------------------------

@bp.route("/collections/<collection_id>/export/<format>")
@require_permission("docswallow:read")
@no_store
def export_collection(collection_id: str, format: str):
    service = build_service()
    try:
        result = service.export_collection(collection_id, _actor(), format=format)
        return jsonify(result)
    except (NotFoundError, ValidationError) as exc:
        return jsonify({"error": str(exc)}), 400
    finally:
        service.session.close()


def register_blueprint(app, csrf_token_generator=None):
    app.register_blueprint(bp)
    if csrf_token_generator:
        @app.before_request
        def ensure_csrf_token():
            if "csrf_token" not in session:
                session["csrf_token"] = csrf_token_generator()
    @app.context_processor
    def inject_api_csrf():
        return {"api_csrf_token": session.get("csrf_token")}
    return bp
