"""Tests for DocSwallow /api/ blueprint."""

from __future__ import annotations

import json
import os
import tempfile

import pytest
from flask import Flask
from sqlalchemy.orm import Session, close_all_sessions

import docswallow.api_blueprint as api_mod
from docswallow.api_blueprint import bp, register_blueprint
from docswallow.config import DocSwallowConfig
from docswallow.models import (
    Collection,
    Document,
    DocumentVersion,
    Workspace,
    create_engine_from_url,
    init_db,
)
from docswallow.service import DocSwallowService
from docswallow.storage import Storage


@pytest.fixture
def app():
    storage_root = tempfile.mkdtemp(prefix="docswallow-api-")
    db_path = os.path.join(storage_root, "docswallow.db")
    static_folder = os.path.join(os.path.dirname(__file__), "..", "docswallow", "static")
    app = Flask(__name__, static_folder=static_folder)
    app.config["SECRET_KEY"] = "test-secret-key"
    app.config["WTF_CSRF_ENABLED"] = True
    os.environ["DOCSWALLOW_STORAGE_ROOT"] = storage_root
    os.environ["DOCSWALLOW_DATABASE_URL"] = f"sqlite:///{db_path}"

    def csrf_gen():
        return "test-csrf-token"

    register_blueprint(app, csrf_token_generator=csrf_gen)
    # Use a shared engine so test data and API routes see the same DB.
    # File-based SQLite (not :memory:) so the module-level cached engine and
    # the fixture engine reference the same database file.
    engine = create_engine_from_url(f"sqlite:///{db_path}")
    init_db(engine)
    api_mod._engine = engine
    return app


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def service(app):
    """DocSwallowService bound to the same engine the API blueprint uses."""
    sess = Session(api_mod._engine)
    config = DocSwallowConfig(
        storage_root=os.environ["DOCSWALLOW_STORAGE_ROOT"],
        max_upload_bytes=10 * 1024 * 1024,
        allowed_mime_types=frozenset({"text/plain", "text/markdown", "application/pdf"}),
        allowed_extensions=frozenset({"txt", "md", "pdf"}),
        database_url="sqlite:///:memory:",
        scan_uploads=False,
        default_retention_days=90,
        inbox_path=os.path.join(os.environ["DOCSWALLOW_STORAGE_ROOT"], "inbox"),
    )
    return DocSwallowService(config, sess)


def _auth(sess):
    sess["permissions"] = ["docswallow:read", "docswallow:write"]
    sess["csrf_token"] = "test-csrf-token"


def _make_doc(service, title="report.txt", content=b"hello original bytes"):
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
    tmp = os.path.join(tempfile.mkdtemp(), title)
    with open(tmp, "wb") as fh:
        fh.write(content)
    stored = storage.store(tmp, title, actor="alice")
    ver = DocumentVersion(
        document_id=doc.id,
        storage_ref=stored.storage_ref,
        content_hash=stored.content_hash,
        mime_type="text/plain",
        size_bytes=stored.size_bytes,
        uploader="alice",
    )
    service.session.add(ver)
    service.session.commit()
    try:
        os.remove(tmp)
    except OSError:
        pass
    return doc.id, coll.id


def test_blueprint_registers_routes(app):
    rules = [str(r) for r in app.url_map.iter_rules()]
    assert any("/api/collections" in r for r in rules)
    assert any("/api/documents" in r for r in rules)
    assert any("/api/passages" in r for r in rules)
    assert any("/api/online/search" in r for r in rules)
    assert any("/api/inbox" in r for r in rules)


def test_list_collections_empty(client):
    with client.session_transaction() as sess:
        sess["permissions"] = ["docswallow:read"]
    resp = client.get("/api/collections")
    assert resp.status_code == 200
    assert resp.get_json() == []


def test_create_collection_missing_name(client):
    with client.session_transaction() as sess:
        _auth(sess)
    resp = client.post("/api/collections", json={}, headers={"X-CSRF-Token": "test-csrf-token"})
    assert resp.status_code == 400


def test_create_collection_missing_workspace(client):
    with client.session_transaction() as sess:
        _auth(sess)
    resp = client.post(
        "/api/collections",
        json={"name": "New Coll", "workspace_id": "00000000-0000-0000-000000000000"},
        headers={"X-CSRF-Token": "test-csrf-token"},
    )
    assert resp.status_code == 404


def test_list_documents(client, service):
    doc_id, coll_id = _make_doc(service)
    with client.session_transaction() as sess:
        sess["permissions"] = ["docswallow:read"]
    resp = client.get(f"/api/documents?collection_id={coll_id}")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["results"][0]["title"] == "report.txt"
    assert data["results"][0]["collection"] == "Coll"
    assert data["results"][0]["state"] == "review"


def test_get_document_detail(client, service):
    doc_id, coll_id = _make_doc(service)
    with client.session_transaction() as sess:
        sess["permissions"] = ["docswallow:read"]
    resp = client.get(f"/api/documents/{doc_id}")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["title"] == "report.txt"
    assert data["state"] == "review"
    assert data["citation"].startswith("doc=")


def test_download_original(client, service):
    doc_id, _ = _make_doc(service)
    with client.session_transaction() as sess:
        sess["permissions"] = ["docswallow:read"]
    resp = client.get(f"/api/documents/{doc_id}/original")
    assert resp.status_code == 200
    assert resp.data == b"hello original bytes"


def test_download_missing(client):
    with client.session_transaction() as sess:
        sess["permissions"] = ["docswallow:read"]
    resp = client.get("/api/documents/00000000-0000-0000-000000000000/original")
    assert resp.status_code == 404


def test_record_review(client, service):
    doc_id, _ = _make_doc(service)
    with client.session_transaction() as sess:
        _auth(sess)
    resp = client.post(
        f"/api/documents/{doc_id}/review",
        json={"decision": "approved"},
        headers={"X-CSRF-Token": "test-csrf-token"},
    )
    assert resp.status_code == 201
    assert resp.get_json()["decision"] == "approved"


def test_record_review_missing_decision(client, service):
    doc_id, _ = _make_doc(service)
    with client.session_transaction() as sess:
        _auth(sess)
    resp = client.post(
        f"/api/documents/{doc_id}/review",
        json={},
        headers={"X-CSRF-Token": "test-csrf-token"},
    )
    assert resp.status_code == 400


def test_delete_document(client, service):
    doc_id, _ = _make_doc(service)
    with client.session_transaction() as sess:
        _auth(sess)
    resp = client.delete(f"/api/documents/{doc_id}", headers={"X-CSRF-Token": "test-csrf-token"})
    assert resp.status_code == 200


def test_ocr_page(client, service):
    """OCR page endpoint runs tesseract on the stored original."""
    doc_id, _ = _make_doc(service)
    with client.session_transaction() as sess:
        _auth(sess)
    resp = client.post(
        f"/api/documents/{doc_id}/pages/1/ocr",
        headers={"X-CSRF-Token": "test-csrf-token"},
    )
    assert resp.status_code == 422
    data = resp.get_json()
    assert data["page"] == 1
    assert data["ocr_text"] is None
    assert "OCR failed or page unreadable" in data["note"]


def test_passages_empty(client):
    with client.session_transaction() as sess:
        sess["permissions"] = ["docswallow:read"]
    resp = client.get("/api/passages?q=")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["results"] == []
    assert data["total"] == 0


def test_online_search_stub(client):
    with client.session_transaction() as sess:
        sess["permissions"] = ["docswallow:read"]
    resp = client.post(
        "/api/online/search",
        json={"source": "literature", "query": "rural health"},
        headers={"X-CSRF-Token": "test-csrf-token"},
    )
    assert resp.status_code == 200
    assert resp.get_json() == {"results": [], "total": 0, "next": None}


def test_inbox(client, service):
    _, coll_id = _make_doc(service)
    os.makedirs(service.config.inbox_path, exist_ok=True)
    with open(os.path.join(service.config.inbox_path, "inbox1.txt"), "w") as f:
        f.write("inbox content")
    with client.session_transaction() as sess:
        sess["permissions"] = ["docswallow:read"]
    resp = client.get("/api/inbox")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["batch_limit"] == 10
    assert data["truncated"] is False
    names = [item["name"] for item in data["items"]]
    assert "inbox1.txt" in names


def test_inbox_import(client, service):
    doc_id, coll_id = _make_doc(service)
    os.makedirs(service.config.inbox_path, exist_ok=True)
    with open(os.path.join(service.config.inbox_path, "import1.txt"), "w") as f:
        f.write("import content")
    with client.session_transaction() as sess:
        _auth(sess)
    resp = client.post(
        "/api/inbox/import",
        json={"collection": coll_id, "names": ["import1.txt"]},
        headers={"X-CSRF-Token": "test-csrf-token"},
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["imported"] == 1
    assert data["duplicates"] == 0
    assert data["failed"] == 0


def test_inbox_import_duplicate(client, service):
    doc_id, coll_id = _make_doc(service)
    os.makedirs(service.config.inbox_path, exist_ok=True)
    with open(service.config.inbox_path + "/dup.txt", "w") as f:
        f.write("dup content")
    with client.session_transaction() as sess:
        _auth(sess)
    # Import once
    client.post(
        "/api/inbox/import",
        json={"collection": coll_id, "names": ["dup.txt"]},
        headers={"X-CSRF-Token": "test-csrf-token"},
    )
    # Import again - duplicate
    resp = client.post(
        "/api/inbox/import",
        json={"collection": coll_id, "names": ["dup.txt"]},
        headers={"X-CSRF-Token": "test-csrf-token"},
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["duplicates"] == 1
    assert data["imported"] == 0


def test_inbox_import_missing_collection(client, service):
    with client.session_transaction() as sess:
        _auth(sess)
    resp = client.post(
        "/api/inbox/import",
        json={"collection": "00000000-0000-0000-000000000000", "names": ["x.txt"]},
        headers={"X-CSRF-Token": "test-csrf-token"},
    )
    assert resp.status_code == 404


def test_export_collection(client, service):
    _, coll_id = _make_doc(service)
    with client.session_transaction() as sess:
        sess["permissions"] = ["docswallow:read"]
    resp = client.get(f"/api/collections/{coll_id}/export/csl")
    assert resp.status_code == 200
    assert resp.headers.get("Content-Type", "").startswith("application/vnd.citationstyles.csl+json")
    assert "attachment" in resp.headers.get("Content-Disposition", "")
    data = resp.get_data()
    parsed = json.loads(data)
    assert isinstance(parsed, list)


def test_csrf_protected_write(client):
    with client.session_transaction() as sess:
        sess["permissions"] = ["docswallow:read", "docswallow:write"]
    resp = client.post("/api/collections", json={"name": "X", "workspace_id": "w"})
    assert resp.status_code == 400
    assert "CSRF" in resp.get_json()["error"]


def test_permission_required(client):
    resp = client.get("/api/collections")
    assert resp.status_code == 403


# Minimal valid PDF (magic detects application/pdf).
_MINIMAL_PDF = (
    b"%PDF-1.4\n"
    b"1 0 obj\n"
    b"<< /Type /Catalog /Pages 2 0 R >>\n"
    b"endobj\n"
    b"2 0 obj\n"
    b"<< /Type /Pages /Kids [] /Count 0 >>\n"
    b"endobj\n"
    b"xref\n"
    b"0 3\n"
    b"0000000000 65535 f \n"
    b"0000000009 00000 n \n"
    b"0000000058 00000 n \n"
    b"trailer\n"
    b"<< /Size 3 /Root 1 0 R >>\n"
    b"startxref\n"
    b"118\n"
    b"%%EOF\n"
)


def _make_workspace_and_collection(service):
    ws = Workspace(name="WS", owner="alice")
    service.session.add(ws)
    service.session.flush()
    coll = Collection(workspace_id=ws.id, name="Coll")
    service.session.add(coll)
    service.session.flush()
    service.session.commit()
    return ws.id, coll.id


def test_upload_and_download_pdf(client, service):
    """PDF upload is accepted (magic signature + extension) and download returns original bytes."""
    _, coll_id = _make_workspace_and_collection(service)

    with client.session_transaction() as sess:
        _auth(sess)

    tmp = os.path.join(tempfile.mkdtemp(), "sample.pdf")
    with open(tmp, "wb") as fh:
        fh.write(_MINIMAL_PDF)

    try:
        with open(tmp, "rb") as fh:
            data = {
                "file": (fh, "sample.pdf"),
                "collection_id": coll_id,
            }
            resp = client.post(
                "/api/documents",
                data=data,
                content_type="multipart/form-data",
                headers={"X-CSRF-Token": "test-csrf-token"},
            )
        assert resp.status_code == 201, resp.get_json()
        body = resp.get_json()
        assert body["duplicate"] is False
        doc_id = body["document"]["id"]
    finally:
        os.remove(tmp)

    with client.session_transaction() as sess:
        sess["permissions"] = ["docswallow:read"]

    resp = client.get(f"/api/documents/{doc_id}/original")
    assert resp.status_code == 200
    assert resp.data == _MINIMAL_PDF
    assert resp.headers.get("Content-Type", "").startswith("application/pdf")


def test_upload_rejects_pdf_mismatched_signature(client, service):
    """A .pdf file whose actual signature isn't an allowed MIME type is rejected."""
    _, coll_id = _make_workspace_and_collection(service)

    with client.session_transaction() as sess:
        _auth(sess)

    # PNG bytes with a .pdf extension -> magic detects image/png, not allowed.
    tmp = os.path.join(tempfile.mkdtemp(), "trick.pdf")
    with open(tmp, "wb") as fh:
        fh.write(b"\x89PNG\r\n\x1a\nfake")

    try:
        with open(tmp, "rb") as fh:
            resp = client.post(
                "/api/documents",
                data={"file": (fh, "trick.pdf"), "collection_id": coll_id},
                content_type="multipart/form-data",
                headers={"X-CSRF-Token": "test-csrf-token"},
            )
        assert resp.status_code == 400
        assert "signature" in resp.get_json()["error"].lower()
    finally:
        os.remove(tmp)

