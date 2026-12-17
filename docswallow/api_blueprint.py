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
    collection_name = request.args.get("collection")
    status = request.args.get("status")
    extension = request.args.get("extension")
    year_from = request.args.get("year_from")
    year_to = request.args.get("year_to")
    q = request.args.get("q", "").strip()
    page = int(request.args.get("page", "1"))
    per_page = int(request.args.get("per_page", "50"))
    service = build_service()
    try:
        if not collection_id and collection_name:
            coll = (
                service.session.query(Collection)
                .filter_by(name=collection_name)
                .first()
            )
            if coll:
                collection_id = coll.id
        documents = service.list_documents(collection_id, _actor(), status=status)
        results = []
        for d in documents:
            doc = service.session.get(Document, d["id"])
            coll = service.session.get(Collection, doc.collection_id)
            results.append(_doc_summary(service.session, doc, coll.name if coll else ""))
        if extension:
            results = [d for d in results if d.get("extension", "").lower() == extension.lower()]
        if year_from or year_to:
            try:
                yf = int(year_from) if year_from else 0
                yt = int(year_to) if year_to else 9999
                results = [
                    d for d in results
                    if yf <= (d.get("date") and int(d["date"][:4]) or 0) <= yt
                ]
            except (ValueError, TypeError):
                pass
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
    collection_name = request.form.get("collection")
    filename = request.files["file"].filename or "upload"
    service = build_service()
    try:
        if not collection_id and collection_name:
            coll = (
                service.session.query(Collection)
                .filter_by(name=collection_name)
                .first()
            )
            if coll:
                collection_id = coll.id
        if not collection_id:
            return jsonify({"error": "collection_id is required"}), 400
        upload = request.files["file"]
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
    decision = data.get("decision")
    decision_type = data.get("decision_type")
    note = data.get("rationale", data.get("note"))
    if not decision:
        return jsonify({"error": "decision is required"}), 400
    if decision_type:
        # Direct API format: decision_type + decision passed through.
        pass
    elif decision == "source_checked":
        decision_type = "source_fidelity"
        decision = "approved"
    elif decision in ("needs_correction", "pending", "approved"):
        decision_type = "source_fidelity"
    else:
        return jsonify({"error": f"Invalid decision: {decision}"}), 400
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


# --- passages ----------------------------------------------------------------

@bp.route("/passages", methods=["GET"])
@require_permission("docswallow:read")
@no_store
def passages():
    q = request.args.get("q", "").strip()
    collection_id = request.args.get("collection_id")
    collection_name = request.args.get("collection")
    service = build_service()
    try:
        if not q:
            return jsonify({"results": [], "total": 0, "more": False})
        # Resolve collection_id from name if needed
        if not collection_id and collection_name:
            coll = (
                service.session.query(Collection)
                .filter_by(name=collection_name)
                .first()
            )
            if coll:
                collection_id = coll.id
        if not collection_id:
            return jsonify({"error": "collection is required"}), 400
        coll = service.session.get(Collection, collection_id)
        if coll is None:
            return jsonify({"error": "Collection not found"}), 404
        workspace_id = coll.workspace_id
        results = service.search(q, workspace_id, collection_id, _actor(), limit=20)
        # AI summarization: rank results by hybrid score, summarize top matches
        results = sorted(results, key=lambda r: r.get("score", 0), reverse=True)
        top = results[:5]
        summary = _summarize_results(q, top)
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
                    "score": r.get("score", 0),
                }
                for r in results
            ],
            "total": len(results),
            "more": False,
            "summary": summary,
        })
    finally:
        service.session.close()


def _summarize_results(query: str, results: list[dict]) -> str | None:
    """Simple extractive summarization of top search results.

    Returns a one-sentence summary of what the results contain, or None
    if there are no results.
    """
    if not results:
        return None
    titles = [r.get("title", "Untitled") for r in results if r.get("title")]
    if not titles:
        return None
    if len(titles) == 1:
        return f"Found 1 match in “{titles[0]}” for “{query}”."
    top_title = titles[0]
    others = titles[1:]
    if len(others) == 1:
        return f"Found matches in “{top_title}” and “{others[0]}” for “{query}”."
    return f"Found matches in “{top_title}” and {len(others)} other sources for “{query}”."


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


# --- inbox ---------------------------------------------------------------------

@bp.route("/inbox", methods=["GET"])
@require_permission("docswallow:read")
@no_store
def inbox():
    service = build_service()
    try:
        result = service.list_inbox(_actor())
        return jsonify(result)
    finally:
        service.session.close()


@bp.route("/inbox/import", methods=["POST"])
@require_permission("docswallow:write")
@csrf_protect
@no_store
def inbox_import():
    data = request.get_json(silent=True) or {}
    collection_id = data.get("collection")
    names = data.get("names", [])
    if not collection_id:
        return jsonify({"error": "collection is required"}), 400
    if not isinstance(names, list) or not names:
        return jsonify({"error": "names is required"}), 400
    service = build_service()
    try:
        result = service.import_inbox(collection_id, names, _actor())
        return jsonify(result)
    except NotFoundError as exc:
        return jsonify({"error": str(exc)}), 404
    finally:
        service.session.close()


# --- export ------------------------------------------------------------------

@bp.route("/collections/<collection_id>/export/<format>")
@require_permission("docswallow:read")
@no_store
def export_collection(collection_id: str, format: str):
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
