"""Tests for DocSwallow service layer."""

from __future__ import annotations

import json
import os

import pytest

from docswallow.exceptions import NotFoundError, ValidationError
from docswallow.models import (
    AuditEvent,
    Collection,
    Document,
    DocumentVersion,
    Workspace,
)


def test_ingest_upload_creates_document_and_version(service, session, txt_file):
    ws = Workspace(name="W", owner="alice")
    session.add(ws)
    session.flush()
    coll = Collection(workspace_id=ws.id, name="C")
    session.add(coll)
    session.flush()

    result = service.ingest_upload(coll.id, txt_file, "sample.txt", actor="alice")

    assert result.is_new_document is True
    assert result.is_duplicate is False
    assert result.document_id is not None
    assert result.version_id is not None
    assert result.processing_run_id is not None

    doc = session.get(Document, result.document_id)
    assert doc.title == "sample"
    assert doc.lifecycle_status == "ingested"

    ver = session.get(DocumentVersion, result.version_id)
    assert ver.content_hash is not None
    assert ver.uploader == "alice"


def test_duplicate_upload_is_idempotent(service, session, txt_file):
    ws = Workspace(name="W", owner="bob")
    session.add(ws)
    session.flush()
    coll = Collection(workspace_id=ws.id, name="C")
    session.add(coll)
    session.flush()

    r1 = service.ingest_upload(coll.id, txt_file, "sample.txt", actor="bob")
    r2 = service.ingest_upload(coll.id, txt_file, "sample.txt", actor="bob")

    assert r2.is_duplicate is True
    assert r2.version_id == r1.version_id
    assert r2.processing_run_id is None  # no new processing for duplicates


def test_missing_collection_raises(service, session, txt_file):
    with pytest.raises(NotFoundError):
        service.ingest_upload("00000000-0000-0000-0000-000000000000", txt_file, "x.txt", actor="bob")


def test_record_review_decision(service, session, txt_file):
    ws = Workspace(name="W", owner="carol")
    session.add(ws)
    session.flush()
    coll = Collection(workspace_id=ws.id, name="C")
    session.add(coll)
    session.flush()
    doc = Document(collection_id=coll.id, title="Doc")
    session.add(doc)
    session.flush()

    rd = service.record_review_decision(
        doc.id, "source_fidelity", "approved", actor="carol", note="looks good"
    )
    assert rd.decision_type == "source_fidelity"
    assert rd.decision == "approved"
    assert rd.note == "looks good"

    with pytest.raises(ValidationError):
        service.record_review_decision(doc.id, "bogus", "approved", actor="carol")


def test_review_decision_types_kept_distinct(service, session, txt_file):
    ws = Workspace(name="W", owner="dave")
    session.add(ws)
    session.flush()
    coll = Collection(workspace_id=ws.id, name="C")
    session.add(coll)
    session.flush()
    doc = Document(collection_id=coll.id, title="Doc")
    session.add(doc)
    session.flush()

    sf = service.record_review_decision(doc.id, "source_fidelity", "pending", actor="dave")
    cc = service.record_review_decision(doc.id, "clinical_currency", "pending", actor="dave")
    assert sf.decision_type != cc.decision_type


def test_audit_records_action(service, session):
    service.audit(actor="alice", action="upload", object_type="document", object_id="doc-1")

    events = session.query(AuditEvent).all()
    assert len(events) == 1
    assert events[0].action == "upload"
    assert events[0].actor == "alice"


def _make_workspace(session, name="W", owner="alice"):
    ws = Workspace(name=name, owner=owner)
    session.add(ws)
    session.flush()
    return ws


def _make_collection(session, workspace, name="C"):
    coll = Collection(workspace_id=workspace.id, name=name)
    session.add(coll)
    session.flush()
    return coll


def test_list_workspaces(service, session):
    _make_workspace(session, "Alpha", "alice")
    _make_workspace(session, "Beta", "bob")

    result = service.list_workspaces("alice")
    assert len(result) == 2
    names = {w["name"] for w in result}
    assert names == {"Alpha", "Beta"}
    assert result[0]["owner"] in ("alice", "bob")


def test_list_collections(service, session):
    ws = _make_workspace(session)
    _make_collection(session, ws, "Coll A")
    _make_collection(session, ws, "Coll B")

    result = service.list_collections(ws.id, "alice")
    assert len(result) == 2
    assert all(c["workspace_id"] == ws.id for c in result)
    names = {c["name"] for c in result}
    assert names == {"Coll A", "Coll B"}


def test_create_and_get_collection(service, session):
    ws = _make_workspace(session)

    created = service.create_collection(
        ws.id, "New Coll", actor="alice", purpose="research", sensitivity="restricted"
    )
    assert created["name"] == "New Coll"
    assert created["workspace_id"] == ws.id
    assert created["sensitivity"] == "restricted"

    fetched = service.get_collection(created["id"], "alice")
    assert fetched["name"] == "New Coll"
    assert fetched["document_count"] == 0


def test_create_collection_missing_workspace_raises(service, session):
    with pytest.raises(NotFoundError):
        service.create_collection("00000000-0000-0000-000000000000", "X", actor="alice")


def test_delete_collection(service, session):
    ws = _make_workspace(session)
    coll = _make_collection(session, ws, "To Delete")

    service.delete_collection(coll.id, "alice")
    with pytest.raises(NotFoundError):
        service.get_collection(coll.id, "alice")


def test_list_documents(service, session):
    ws = _make_workspace(session)
    coll = _make_collection(session, ws, "Coll")
    doc = Document(collection_id=coll.id, title="Doc One", lifecycle_status="ingested")
    session.add(doc)
    session.flush()

    result = service.list_documents(coll.id, "alice")
    assert len(result) == 1
    assert result[0]["title"] == "Doc One"
    assert result[0]["lifecycle_status"] == "ingested"


def test_get_document(service, session):
    ws = _make_workspace(session)
    coll = _make_collection(session, ws, "Coll")
    doc = Document(collection_id=coll.id, title="Doc One")
    session.add(doc)
    session.flush()

    result = service.get_document(doc.id, "alice")
    assert result["title"] == "Doc One"
    assert result["collection_id"] == coll.id
    assert result["versions"] == []


def test_delete_document(service, session):
    ws = _make_workspace(session)
    coll = _make_collection(session, ws, "Coll")
    doc = Document(collection_id=coll.id, title="Doc One")
    session.add(doc)
    session.flush()

    service.delete_document(doc.id, "alice")
    with pytest.raises(NotFoundError):
        service.get_document(doc.id, "alice")


def test_search_requires_workspace_and_collection(service, session):
    with pytest.raises(NotFoundError):
        service.search("q", "nope-ws", "nope-coll", "alice")


def test_search_returns_results(service, session, txt_file):
    ws = _make_workspace(session)
    coll = _make_collection(session, ws, "Coll")
    result = service.ingest_upload(coll.id, txt_file, "sample.txt", actor="alice")

    results = service.search("Section", ws.id, coll.id, "alice", limit=10)
    assert len(results) >= 1
    assert results[0]["document_id"] == result.document_id


def test_get_audit_events(service, session):
    service.audit(actor="alice", action="upload", object_type="document", object_id="d1")
    service.audit(actor="bob", action="review", object_type="document", object_id="d2")

    events = service.get_audit_events("alice")
    assert len(events) == 1
    assert events[0]["actor"] == "alice"

    events = service.get_audit_events("alice", object_type="document", object_id="d1")
    assert len(events) == 1
    assert events[0]["action"] == "upload"


def test_export_collection(service, session):
    ws = _make_workspace(session)
    coll = _make_collection(session, ws, "Export Coll")

    content, mime, filename = service.export_collection(coll.id, "alice", format="csl")
    assert mime == "application/vnd.citationstyles.csl+json"
    assert filename.endswith(".csl.json")
    data = json.loads(content)
    assert isinstance(data, list)
    assert len(data) == 0


def test_export_collection_unsupported_format_raises(service, session):
    ws = _make_workspace(session)
    coll = _make_collection(session, ws, "Coll")

    with pytest.raises(ValidationError):
        service.export_collection(coll.id, "alice", format="xml")


def test_export_collection_zip(service, session):
    ws = _make_workspace(session)
    coll = _make_collection(session, ws, "Zip Coll")

    content, mime, filename = service.export_collection(coll.id, "alice", format="zip")
    assert mime == "application/zip"
    assert filename.endswith(".zip")
    assert b"manifest.json" in content


def test_list_inbox_empty(service, session, config):
    ws = _make_workspace(session)
    coll = _make_collection(session, ws, "Inbox Coll")
    result = service.list_inbox("alice")
    assert result["path"] == config.inbox_path
    assert result["items"] == []
    assert result["batch_limit"] == 10
    assert result["truncated"] is False


def test_list_inbox_with_files(service, session, config):
    ws = _make_workspace(session)
    coll = _make_collection(session, ws, "Inbox Coll")
    # Create some files in the inbox
    os.makedirs(config.inbox_path, exist_ok=True)
    with open(os.path.join(config.inbox_path, "doc1.txt"), "w") as f:
        f.write("hello world")
    with open(os.path.join(config.inbox_path, "doc2.md"), "w") as f:
        f.write("# heading")
    # Non-allowed extension should be skipped
    with open(os.path.join(config.inbox_path, "doc3.exe"), "w") as f:
        f.write("binary")
    # Subdirectory should be skipped
    os.makedirs(os.path.join(config.inbox_path, "subdir"), exist_ok=True)

    result = service.list_inbox("alice")
    names = [item["name"] for item in result["items"]]
    assert "doc1.txt" in names
    assert "doc2.md" in names
    assert "doc3.exe" not in names
    assert result["truncated"] is False


def test_list_inbox_truncated(service, session, config):
    ws = _make_workspace(session)
    coll = _make_collection(session, ws, "Inbox Coll")
    os.makedirs(config.inbox_path, exist_ok=True)
    for i in range(15):
        with open(os.path.join(config.inbox_path, f"doc{i:02d}.txt"), "w") as f:
            f.write("content")

    result = service.list_inbox("alice")
    assert len(result["items"]) == 10
    assert result["truncated"] is True


def test_import_inbox(service, session, config):
    ws = _make_workspace(session)
    coll = _make_collection(session, ws, "Import Coll")
    os.makedirs(config.inbox_path, exist_ok=True)
    with open(os.path.join(config.inbox_path, "import1.txt"), "w") as f:
        f.write("import content one")
    with open(os.path.join(config.inbox_path, "import2.md"), "w") as f:
        f.write("# import content two")

    result = service.import_inbox(coll.id, ["import1.txt", "import2.md"], "alice")
    assert result["imported"] == 2
    assert result["duplicates"] == 0
    assert result["failed"] == 0
    assert len(result["results"]) == 2
    for r in result["results"]:
        assert r["ok"] is True
        assert r["duplicate"] is False


def test_import_inbox_duplicate(service, session, config):
    ws = _make_workspace(session)
    coll = _make_collection(session, ws, "Dup Coll")
    os.makedirs(config.inbox_path, exist_ok=True)
    with open(os.path.join(config.inbox_path, "dup.txt"), "w") as f:
        f.write("duplicate content")

    # Import once
    service.import_inbox(coll.id, ["dup.txt"], "alice")
    # Import again - should be duplicate
    result = service.import_inbox(coll.id, ["dup.txt"], "alice")
    assert result["imported"] == 0
    assert result["duplicates"] == 1
    assert result["failed"] == 0
    assert result["results"][0]["duplicate"] is True


def test_import_inbox_missing_file(service, session, config):
    ws = _make_workspace(session)
    coll = _make_collection(session, ws, "Missing Coll")

    result = service.import_inbox(coll.id, ["nonexistent.txt"], "alice")
    assert result["imported"] == 0
    assert result["duplicates"] == 0
    assert result["failed"] == 1
    assert result["results"][0]["ok"] is False
    assert "not found" in result["results"][0]["error"]


def test_import_inbox_bad_extension(service, session, config):
    ws = _make_workspace(session)
    coll = _make_collection(session, ws, "BadExt Coll")
    os.makedirs(config.inbox_path, exist_ok=True)
    with open(os.path.join(config.inbox_path, "bad.exe"), "w") as f:
        f.write("binary")

    result = service.import_inbox(coll.id, ["bad.exe"], "alice")
    assert result["failed"] == 1
    assert result["results"][0]["ok"] is False
    assert "extension" in result["results"][0]["error"].lower()
