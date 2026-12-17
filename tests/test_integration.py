"""Full-stack integration tests using the real docswallow.app.create_app() factory.

Exercises the /admin/docswallow/ and /api/ blueprints end to end through a real
Flask test client, verifying auth, CSRF, no-store headers, and the document
lifecycle (upload -> detail -> download -> review -> delete).

Uses a file-based SQLite database so the fixture-seeded data is visible to the
blueprint routes (each sqlite:///:memory: engine is a separate database).
"""

from __future__ import annotations

import os
import tempfile

import pytest
from sqlalchemy.orm import Session, close_all_sessions

import docswallow.admin_blueprint as admin_mod
import docswallow.api_blueprint as api_mod
from docswallow.app import create_app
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
    storage_root = tempfile.mkdtemp(prefix="docswallow-integration-")
    db_path = os.path.join(storage_root, "docswallow.db")
    os.environ["DOCSWALLOW_STORAGE_ROOT"] = storage_root
    os.environ["DOCSWALLOW_DATABASE_URL"] = f"sqlite:///{db_path}"

    engine = create_engine_from_url(f"sqlite:///{db_path}")
    init_db(engine)

    # Reset module-level engine caches so build_service() creates a fresh
    # engine bound to this test's database file (avoids cross-test leakage).
    admin_mod._engine = None
    api_mod._engine = None

    app = create_app()

    # Seed a workspace + collection + document through the service so the API
    # routes have real data to serve (no workspace API endpoint exists yet).
    sess = Session(engine)
    config = DocSwallowConfig(
        storage_root=storage_root,
        max_upload_bytes=10 * 1024 * 1024,
        allowed_mime_types=frozenset({"text/plain", "text/markdown", "application/pdf"}),
        allowed_extensions=frozenset({"txt", "md", "pdf"}),
        database_url=f"sqlite:///{db_path}",
        scan_uploads=False,
        default_retention_days=90,
        inbox_path=os.path.join(storage_root, "inbox"),
    )
    service = DocSwallowService(config, sess)
    ws = Workspace(name="Integration WS", owner="alice")
    service.session.add(ws)
    service.session.flush()
    coll = Collection(workspace_id=ws.id, name="Integration Coll")
    service.session.add(coll)
    service.session.flush()
    doc = Document(collection_id=coll.id, title="Integration Doc")
    service.session.add(doc)
    service.session.flush()
    storage = Storage(config)
    tmp = os.path.join(tempfile.mkdtemp(), "integration.txt")
    with open(tmp, "wb") as fh:
        fh.write(b"integration document bytes\n")
    stored = storage.store(tmp, "integration.txt", actor="alice")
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
    # Capture IDs while the session is still open (instances detach after close).
    seed = {"ws_id": ws.id, "coll_id": coll.id, "doc_id": doc.id}
    service.session.close()
    close_all_sessions()

    app.config["TEST_SEED"] = seed
    return app


@pytest.fixture
def client(app):
    return app.test_client()


def _auth(sess):
    sess["permissions"] = ["docswallow:read", "docswallow:write"]
    sess["csrf_token"] = "integration-csrf-token"


def test_index_requires_auth(client):
    resp = client.get("/admin/docswallow/")
    assert resp.status_code == 403


def test_index_allows_with_permission(client):
    with client.session_transaction() as sess:
        sess["permissions"] = ["docswallow:read"]
    resp = client.get("/admin/docswallow/")
    assert resp.status_code == 200
    assert b"DocSwallow" in resp.data
    assert b"DEMO / SYNTHETIC ONLY" in resp.data


def test_no_store_headers_on_admin(client):
    with client.session_transaction() as sess:
        _auth(sess)
    for path in [
        "/admin/docswallow/",
        "/admin/docswallow/collections",
        "/admin/docswallow/documents",
        "/admin/docswallow/search",
        "/admin/docswallow/audit",
    ]:
        resp = client.get(path)
        assert resp.headers.get("Cache-Control") == "private, no-store, no-cache, must-revalidate"
        assert resp.headers.get("Pragma") == "no-cache"
        assert resp.headers.get("Expires") == "0"


def test_list_collections_api(client):
    with client.session_transaction() as sess:
        sess["permissions"] = ["docswallow:read"]
    resp = client.get("/api/collections")
    assert resp.status_code == 200
    assert isinstance(resp.get_json(), list)


def test_list_documents_api(client):
    seed = client.application.config["TEST_SEED"]
    with client.session_transaction() as sess:
        sess["permissions"] = ["docswallow:read"]
    resp = client.get(f"/api/documents?collection_id={seed['coll_id']}")
    assert resp.status_code == 200
    data = resp.get_json()
    assert len(data["results"]) == 1
    assert data["results"][0]["title"] == "Integration Doc"
    assert data["results"][0]["collection"] == "Integration Coll"


def test_get_document_detail_api(client):
    seed = client.application.config["TEST_SEED"]
    with client.session_transaction() as sess:
        sess["permissions"] = ["docswallow:read"]
    resp = client.get(f"/api/documents/{seed['doc_id']}")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["title"] == "Integration Doc"
    assert data["citation"].startswith("doc=")


def test_download_original_api(client):
    seed = client.application.config["TEST_SEED"]
    with client.session_transaction() as sess:
        sess["permissions"] = ["docswallow:read"]
    resp = client.get(f"/api/documents/{seed['doc_id']}/original")
    assert resp.status_code == 200
    assert resp.data == b"integration document bytes\n"


def test_record_review_api(client):
    seed = client.application.config["TEST_SEED"]
    with client.session_transaction() as sess:
        _auth(sess)
    resp = client.post(
        f"/api/documents/{seed['doc_id']}/review",
        json={"decision": "approved"},
        headers={"X-CSRF-Token": "integration-csrf-token"},
    )
    assert resp.status_code == 201
    assert resp.get_json()["decision"] == "approved"


def test_delete_document_api(client):
    seed = client.application.config["TEST_SEED"]
    with client.session_transaction() as sess:
        _auth(sess)
    resp = client.delete(f"/api/documents/{seed['doc_id']}", headers={"X-CSRF-Token": "integration-csrf-token"})
    assert resp.status_code == 200


def test_csrf_protected_write_api(client):
    with client.session_transaction() as sess:
        sess["permissions"] = ["docswallow:read", "docswallow:write"]
    resp = client.post("/api/collections", json={"name": "X", "workspace_id": "w"})
    assert resp.status_code == 400
    assert "CSRF" in resp.get_json()["error"]


def test_permission_required_api(client):
    resp = client.get("/api/collections")
    assert resp.status_code == 403


def test_ocr_page_api(client):
    seed = client.application.config["TEST_SEED"]
    with client.session_transaction() as sess:
        _auth(sess)
    resp = client.post(
        f"/api/documents/{seed['doc_id']}/pages/1/ocr",
        headers={"X-CSRF-Token": "integration-csrf-token"},
    )
    assert resp.status_code == 422
    data = resp.get_json()
    assert data["page"] == 1
    assert data["ocr_text"] is None
    assert "OCR failed or page unreadable" in data["note"]
