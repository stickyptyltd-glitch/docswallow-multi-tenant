"""DocSwallow admin blueprint for TrueKindred integration.

Provides the /admin/docswallow route structure with least-privilege permission checks,
CSRF protection for writes, private/no-store response headers, and reuse of
existing theme/navigation. This module is transferable to the TrueKindred host app.
"""

from __future__ import annotations

import os
from functools import wraps
from typing import Callable

from flask import Blueprint, current_app, g, jsonify, request, session, Response
from sqlalchemy.orm import Session
from werkzeug.exceptions import Forbidden

from docswallow.config import load_config
from docswallow.exceptions import AuthorizationError, NotFoundError, StorageError, ValidationError
from docswallow.models import create_engine_from_url, init_db
from docswallow.service import DocSwallowService

bp = Blueprint("docswallow_admin", __name__, url_prefix="/admin/docswallow")

_engine = None


def _actor() -> str:
    return session.get("user", session.get("actor", "anonymous"))


def build_service() -> DocSwallowService:
    """Build a DocSwallowService from config, caching the engine for reuse.

    The engine is cached at module level so an in-memory SQLite database
    persists across requests within a process. Each call creates a fresh
    Session bound to that engine.
    """
    global _engine
    config = load_config()
    if _engine is None:
        _engine = create_engine_from_url(config.database_url)
        init_db(_engine)
    sess: Session = Session(_engine)
    g.docswallow_session = sess
    return DocSwallowService(config, sess)


def require_permission(permission: str) -> Callable:
    """Decorator to enforce least-privilege permission check."""

    def decorator(f: Callable) -> Callable:
        @wraps(f)
        def wrapped(*args, **kwargs):
            permissions = session.get("permissions", [])
            if permission not in permissions:
                if request.is_json or request.headers.get("Accept") == "application/json":
                    return jsonify({"error": "Insufficient permissions"}), 403
                raise Forbidden("Insufficient permissions")
            return f(*args, **kwargs)

        return wrapped

    return decorator


def no_store(f: Callable) -> Callable:
    """Decorator to add private/no-store response headers."""

    @wraps(f)
    def wrapped(*args, **kwargs):
        response = current_app.make_response(f(*args, **kwargs))
        response.headers["Cache-Control"] = "private, no-store, no-cache, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
        return response

    return wrapped


def csrf_protect(f: Callable) -> Callable:
    """Decorator to enforce CSRF token validation for write operations."""

    @wraps(f)
    def wrapped(*args, **kwargs):
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            token = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token")
            expected = session.get("csrf_token")
            if not token or not expected or token != expected:
                if request.is_json or request.headers.get("Accept") == "application/json":
                    return jsonify({"error": "CSRF token missing or invalid"}), 400
                raise Forbidden("CSRF token missing or invalid")
        return f(*args, **kwargs)

    return wrapped


@bp.after_request
def add_no_store_headers(response):
    """Apply no-store headers to all blueprint responses."""
    response.headers["Cache-Control"] = "private, no-store, no-cache, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


@bp.route("/")
@require_permission("docswallow:read")
@no_store
def index():
    """DocSwallow admin dashboard — serves the static demo interface.

    [DEMO] This endpoint serves synthetic/sample content only.
    Real content requires Stage 3+ service endpoints.
    """
    from flask import send_from_directory
    return send_from_directory(current_app.static_folder, "docswallow/index.html")


@bp.route("/collections")
@require_permission("docswallow:read")
@no_store
def list_collections():
    """List workspaces and collections."""
    workspace_id = request.args.get("workspace_id")
    service = build_service()
    try:
        collections = service.list_collections(workspace_id, _actor())
        return jsonify({"collections": collections})
    finally:
        service.session.close()


@bp.route("/collections", methods=["POST"])
@require_permission("docswallow:write")
@csrf_protect
@no_store
def create_collection():
    """Create a new collection."""
    if request.is_json:
        data = request.get_json(silent=True) or {}
    else:
        data = request.form
    name = data.get("name")
    if not name:
        return jsonify({"error": "name is required"}), 400
    workspace_id = data.get("workspace_id")
    if not workspace_id:
        return jsonify({"error": "workspace_id is required"}), 400
    service = build_service()
    try:
        collection = service.create_collection(
            workspace_id=workspace_id,
            name=name,
            actor=_actor(),
            purpose=data.get("purpose"),
            sensitivity=data.get("sensitivity", "internal"),
        )
        return jsonify(collection), 201
    except NotFoundError as exc:
        return jsonify({"error": str(exc)}), 404
    finally:
        service.session.close()


@bp.route("/collections/<collection_id>")
@require_permission("docswallow:read")
@no_store
def get_collection(collection_id: str):
    """Get collection details."""
    service = build_service()
    try:
        collection = service.get_collection(collection_id, _actor())
        return jsonify(collection)
    except NotFoundError as exc:
        return jsonify({"error": str(exc)}), 404
    finally:
        service.session.close()


@bp.route("/collections/<collection_id>", methods=["DELETE"])
@require_permission("docswallow:write")
@csrf_protect
@no_store
def delete_collection(collection_id: str):
    """Delete a collection."""
    service = build_service()
    try:
        service.delete_collection(collection_id, _actor())
        return jsonify({"status": "deleted"})
    except NotFoundError as exc:
        return jsonify({"error": str(exc)}), 404
    finally:
        service.session.close()


@bp.route("/documents")
@require_permission("docswallow:read")
@no_store
def list_documents():
    """List documents with filters."""
    collection_id = request.args.get("collection_id")
    status = request.args.get("status")
    service = build_service()
    try:
        documents = service.list_documents(collection_id, _actor(), status=status)
        return jsonify({"documents": documents})
    finally:
        service.session.close()


@bp.route("/documents/<document_id>")
@require_permission("docswallow:read")
@no_store
def get_document(document_id: str):
    """Get document details with versions."""
    service = build_service()
    try:
        document = service.get_document(document_id, _actor())
        return jsonify(document)
    except NotFoundError as exc:
        return jsonify({"error": str(exc)}), 404
    finally:
        service.session.close()


@bp.route("/documents/<document_id>", methods=["DELETE"])
@require_permission("docswallow:write")
@csrf_protect
@no_store
def delete_document(document_id: str):
    """Delete a document."""
    service = build_service()
    try:
        service.delete_document(document_id, _actor())
        return jsonify({"status": "deleted"})
    except NotFoundError as exc:
        return jsonify({"error": str(exc)}), 404
    finally:
        service.session.close()


@bp.route("/upload", methods=["POST"])
@require_permission("docswallow:write")
@csrf_protect
@no_store
def upload_document():
    """Upload and ingest a document."""
    collection_id = request.form.get("collection_id")
    if not collection_id:
        return jsonify({"error": "collection_id is required"}), 400
    if "file" not in request.files:
        return jsonify({"error": "file is required"}), 400
    upload = request.files["file"]
    filename = upload.filename or "upload"
    service = build_service()
    try:
        import tempfile
        with tempfile.NamedTemporaryFile(delete=False, suffix=os.path.splitext(filename)[1]) as tmp:
            upload.save(tmp.name)
            tmp_path = tmp.name
        try:
            result = service.ingest_upload(collection_id, tmp_path, filename, actor=_actor())
            return jsonify({
                "document_id": result.document_id,
                "version_id": result.version_id,
                "upload_event_id": result.upload_event_id,
                "processing_run_id": result.processing_run_id,
                "is_duplicate": result.is_duplicate,
                "is_new_document": result.is_new_document,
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


@bp.route("/search")
@require_permission("docswallow:read")
@no_store
def search():
    """Search documents and passages."""
    query = request.args.get("q", "").strip()
    workspace_id = request.args.get("workspace_id")
    collection_id = request.args.get("collection_id")
    limit = int(request.args.get("limit", "10"))
    if not workspace_id or not collection_id:
        return jsonify({"error": "workspace_id and collection_id are required"}), 400
    service = build_service()
    try:
        results = service.search(query, workspace_id, collection_id, _actor(), limit=limit)
        return jsonify({"results": results})
    except NotFoundError as exc:
        return jsonify({"error": str(exc)}), 404
    finally:
        service.session.close()


@bp.route("/review", methods=["POST"])
@require_permission("docswallow:write")
@csrf_protect
@no_store
def record_review():
    """Record a review decision."""
    data = request.get_json(silent=True) or {}
    document_id = data.get("document_id")
    decision_type = data.get("decision_type")
    decision = data.get("decision")
    note = data.get("note")
    if not document_id or not decision_type or not decision:
        return jsonify({"error": "document_id, decision_type, and decision are required"}), 400
    service = build_service()
    try:
        rd = service.record_review_decision(
            document_id, decision_type, decision, actor=_actor(), note=note
        )
        return jsonify({
            "id": rd.id,
            "document_id": rd.document_id,
            "decision_type": rd.decision_type,
            "decision": rd.decision,
            "note": rd.note,
            "created_at": rd.created_at.isoformat() if rd.created_at else None,
        }), 201
    except (NotFoundError, ValidationError) as exc:
        return jsonify({"error": str(exc)}), 400
    finally:
        service.session.close()


@bp.route("/audit")
@require_permission("docswallow:read")
@no_store
def audit_log():
    """Retrieve audit events."""
    object_type = request.args.get("object_type")
    object_id = request.args.get("object_id")
    limit = int(request.args.get("limit", "50"))
    service = build_service()
    try:
        events = service.get_audit_events(_actor(), object_type=object_type, object_id=object_id, limit=limit)
        return jsonify({"events": events})
    finally:
        service.session.close()


@bp.route("/export/<collection_id>")
@require_permission("docswallow:read")
@no_store
def export_collection(collection_id: str):
    """Export collection data."""
    format = request.args.get("format", "csl")
    service = build_service()
    try:
        content, mime, filename = service.export_collection(collection_id, _actor(), format=format)
        return Response(
            content,
            mimetype=mime,
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Content-Length": str(len(content)),
            },
        )
    except (NotFoundError, ValidationError) as exc:
        return jsonify({"error": str(exc)}), 400
    finally:
        service.session.close()


@bp.route("/documents/<document_id>/original")
@require_permission("docswallow:read")
@no_store
def download_document_original(document_id: str):
    """Download the stored original bytes for a document."""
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
    """Run OCR on a specific page of a document."""
    from docswallow.parsers_ocr import ocr_page as ocr_page_helper
    service = build_service()
    try:
        original = service.get_document_original(document_id, _actor())
        data = service.storage.read(original["storage_ref"])
        text = ocr_page_helper(data, page_number)
        if text is None:
            return jsonify({
                "document_id": document_id,
                "page": page_number,
                "note": "OCR failed or page unreadable.",
                "ocr_text": None,
            }), 422
        return jsonify({
            "document_id": document_id,
            "page": page_number,
            "ocr_text": text,
        }), 200
    except NotFoundError as exc:
        return jsonify({"error": str(exc)}), 404
    except StorageError as exc:
        return jsonify({"error": str(exc)}), 500
    finally:
        service.session.close()


def register_blueprint(app, csrf_token_generator=None):
    """Register the blueprint with the Flask application.

    Args:
        app: Flask application instance.
        csrf_token_generator: Optional callable that returns a CSRF token string.
            If provided, the token will be stored in session before each request.
    """
    app.register_blueprint(bp)

    if csrf_token_generator:
        @app.before_request
        def ensure_csrf_token():
            if "csrf_token" not in session:
                session["csrf_token"] = csrf_token_generator()

    @app.context_processor
    def inject_docswallow_csrf():
        return {"docswallow_csrf_token": session.get("csrf_token")}

    return bp
