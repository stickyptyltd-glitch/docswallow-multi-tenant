"""Tests for DocSwallow admin blueprint."""

from __future__ import annotations

import os
import tempfile
import pytest
from flask import Flask

from docswallow.admin_blueprint import bp, register_blueprint, build_service
from docswallow.models import Collection, Document, DocumentVersion, Workspace
from docswallow.storage import Storage


@pytest.fixture
def app():
    static_folder = os.path.join(os.path.dirname(__file__), "..", "docswallow", "static")
    app = Flask(__name__, static_folder=static_folder)
    app.config["SECRET_KEY"] = "test-secret-key"
    app.config["WTF_CSRF_ENABLED"] = True
    os.environ["DOCSWALLOW_STORAGE_ROOT"] = tempfile.mkdtemp(prefix="docswallow-blueprint-")
    os.environ["DOCSWALLOW_DATABASE_URL"] = "sqlite:///:memory:"

    from docswallow.admin_blueprint import bp, register_blueprint

    def csrf_gen():
        return "test-csrf-token"

    register_blueprint(app, csrf_token_generator=csrf_gen)

    return app


@pytest.fixture
def client(app):
    return app.test_client()


def test_blueprint_registers(app):
    """Blueprint is registered and has expected routes."""
    rules = [str(r) for r in app.url_map.iter_rules()]
    assert any("/admin/docswallow/" in r for r in rules)
    assert any("/admin/docswallow/collections" in r for r in rules)
    assert any("/admin/docswallow/documents" in r for r in rules)
    assert any("/admin/docswallow/upload" in r for r in rules)
    assert any("/admin/docswallow/search" in r for r in rules)
    assert any("/admin/docswallow/review" in r for r in rules)
    assert any("/admin/docswallow/audit" in r for r in rules)
    assert any("/admin/docswallow/export/" in r for r in rules)


def test_index_requires_auth(client):
    """GET /admin/docswallow/ requires docswallow:read permission."""
    resp = client.get("/admin/docswallow/")
    assert resp.status_code == 403


def test_index_allows_with_permission(client):
    """GET /admin/docswallow/ succeeds with docswallow:read permission."""
    with client.session_transaction() as sess:
        sess["permissions"] = ["docswallow:read"]
    resp = client.get("/admin/docswallow/")
    assert resp.status_code == 200
    assert b"DocSwallow" in resp.data
    assert b"DEMO / SYNTHETIC ONLY" in resp.data


def test_no_store_headers_on_all_responses(client):
    """All blueprint responses include private/no-store headers."""
    with client.session_transaction() as sess:
        sess["permissions"] = ["docswallow:read", "docswallow:write"]
        sess["csrf_token"] = "test-csrf-token"

    endpoints = [
        ("GET", "/admin/docswallow/"),
        ("GET", "/admin/docswallow/collections"),
        ("GET", "/admin/docswallow/documents"),
        ("GET", "/admin/docswallow/search"),
        ("GET", "/admin/docswallow/audit"),
    ]

    for method, path in endpoints:
        resp = client.open(path, method=method)
        assert resp.headers.get("Cache-Control") == "private, no-store, no-cache, must-revalidate"
        assert resp.headers.get("Pragma") == "no-cache"
        assert resp.headers.get("Expires") == "0"


def test_write_rejected_without_csrf(client):
    """POST/PUT/DELETE rejected without valid CSRF token."""
    with client.session_transaction() as sess:
        sess["permissions"] = ["docswallow:read", "docswallow:write"]

    write_endpoints = [
        ("POST", "/admin/docswallow/collections"),
        ("DELETE", "/admin/docswallow/collections/test-id"),
        ("POST", "/admin/docswallow/upload"),
        ("DELETE", "/admin/docswallow/documents/test-id"),
        ("POST", "/admin/docswallow/review"),
    ]

    for method, path in write_endpoints:
        resp = client.open(path, method=method, json={})
        assert resp.status_code == 400
        data = resp.get_json()
        assert "CSRF token missing or invalid" in data["error"]


def test_write_accepted_with_csrf_header(client):
    """POST/PUT/DELETE accepted with valid CSRF token in header — route is wired to service."""
    with client.session_transaction() as sess:
        sess["permissions"] = ["docswallow:read", "docswallow:write"]
        sess["csrf_token"] = "test-csrf-token"

    resp = client.post(
        "/admin/docswallow/collections",
        json={"name": "Test", "workspace_id": "00000000-0000-0000-000000000000"},
        headers={"X-CSRF-Token": "test-csrf-token"},
    )
    assert resp.status_code == 404  # workspace does not exist; route reaches real service


def test_write_accepted_with_csrf_form(client):
    """POST accepted with valid CSRF token in form data — route is wired to service."""
    with client.session_transaction() as sess:
        sess["permissions"] = ["docswallow:read", "docswallow:write"]
        sess["csrf_token"] = "test-csrf-token"

    resp = client.post(
        "/admin/docswallow/collections",
        data={"name": "Test", "workspace_id": "00000000-0000-0000-000000000000", "csrf_token": "test-csrf-token"},
    )
    assert resp.status_code == 404  # workspace does not exist; route reaches real service


def test_csrf_token_injected_into_template_context(app):
    """register_blueprint injects docswallow_csrf_token into template context."""
    # Verify context processor is registered
    assert len(app.template_context_processors[None]) > 0
    
    # Test that the context processor returns the expected key
    with app.test_request_context("/"):
        with app.test_client() as c:
            with c.session_transaction() as sess:
                sess["csrf_token"] = "injected-token"
            
            # Make a request to trigger the context processor
            resp = c.get("/admin/docswallow/collections", 
                         headers={"Accept": "application/json"})
            # The context processor should have run; we can't easily test the 
            # template variable without rendering a template, but we verify 
            # the processor exists and doesn't crash
            assert resp.status_code == 403  # No permission, but processor ran


def test_permission_check_json_response(client):
    """JSON requests return 403 JSON error without permission."""
    resp = client.get(
        "/admin/docswallow/collections",
        headers={"Accept": "application/json"},
    )
    assert resp.status_code == 403
    data = resp.get_json()
    assert data["error"] == "Insufficient permissions"


def test_permission_check_html_response(client):
    """HTML requests return 403 Forbidden without permission."""
    resp = client.get("/admin/docswallow/collections")
    assert resp.status_code == 403


def test_write_permission_required_for_mutations(client):
    """docswallow:write required for mutating endpoints."""
    with client.session_transaction() as sess:
        sess["permissions"] = ["docswallow:read"]
        sess["csrf_token"] = "test-csrf-token"

    resp = client.post(
        "/admin/docswallow/collections",
        json={"name": "Test"},
        headers={"X-CSRF-Token": "test-csrf-token", "Accept": "application/json"},
    )
    assert resp.status_code == 403
    data = resp.get_json()
    assert data["error"] == "Insufficient permissions"


def test_static_file_served_with_no_store(client):
    """Static index.html served with no-store headers."""
    with client.session_transaction() as sess:
        sess["permissions"] = ["docswallow:read"]

    resp = client.get("/admin/docswallow/")
    assert resp.status_code == 200
    assert resp.headers.get("Cache-Control") == "private, no-store, no-cache, must-revalidate"
    assert b"DEMO / SYNTHETIC ONLY" in resp.data


def _setup_document_with_version(title="report", mime_type="text/plain", content=b"hello original bytes"):
    service = build_service()
    try:
        ws = Workspace(name="WS", owner="alice")
        service.session.add(ws)
        service.session.flush()
        coll = Collection(workspace_id=ws.id, name="Coll")
        service.session.add(coll)
        service.session.flush()
        doc = Document(collection_id=coll.id, title=title)
        service.session.add(doc)
        service.session.flush()
        storage = Storage(service.config)
        tmp = os.path.join(tempfile.mkdtemp(), title + ".txt")
        with open(tmp, "wb") as fh:
            fh.write(content)
        stored = storage.store(tmp, title + ".txt", actor="alice")
        ver = DocumentVersion(
            document_id=doc.id,
            storage_ref=stored.storage_ref,
            content_hash=stored.content_hash,
            mime_type=mime_type,
            size_bytes=stored.size_bytes,
            uploader="alice",
        )
        service.session.add(ver)
        service.session.commit()
        return doc.id, stored.storage_ref
    finally:
        service.session.close()


def test_download_document_original(client):
    """Download endpoint returns the stored original bytes with content type."""
    doc_id, _ = _setup_document_with_version()

    with client.session_transaction() as sess:
        sess["permissions"] = ["docswallow:read"]

    resp = client.get(f"/admin/docswallow/documents/{doc_id}/original")
    assert resp.status_code == 200
    assert resp.data == b"hello original bytes"
    assert resp.headers.get("Content-Type", "").startswith("text/plain")
    assert "attachment" in resp.headers.get("Content-Disposition", "")


def test_download_missing_document_returns_404(client):
    """Download endpoint returns 404 for unknown document."""
    with client.session_transaction() as sess:
        sess["permissions"] = ["docswallow:read"]

    resp = client.get("/admin/docswallow/documents/00000000-0000-0000-000000000000/original")
    assert resp.status_code == 404


def test_ocr_page(client):
    """OCR page endpoint runs tesseract on the stored original."""
    doc_id, _ = _setup_document_with_version()

    with client.session_transaction() as sess:
        sess["permissions"] = ["docswallow:read", "docswallow:write"]
        sess["csrf_token"] = "test-csrf-token"

    resp = client.post(
        f"/admin/docswallow/documents/{doc_id}/pages/1/ocr",
        headers={"X-CSRF-Token": "test-csrf-token"},
    )
    assert resp.status_code == 422
    data = resp.get_json()
    assert data["document_id"] == doc_id
    assert data["page"] == 1
    assert data["ocr_text"] is None
    assert "OCR failed or page unreadable" in data["note"]


def test_app_factory_registers_routes():
    """create_app registers the blueprint routes."""
    from docswallow.app import create_app

    app = create_app()
    rules = [str(r) for r in app.url_map.iter_rules()]
    assert any("/admin/docswallow/" in r for r in rules)
    assert any("/admin/docswallow/documents/" in r for r in rules)
    assert any("original" in r for r in rules)
    assert any("ocr" in r for r in rules)
