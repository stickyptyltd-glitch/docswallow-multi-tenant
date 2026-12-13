"""Tests for DocSwallow data models."""

from __future__ import annotations

from sqlalchemy.orm import Session

from docswallow.models import (
    Collection,
    CoverageManifest,
    Document,
    DocumentVersion,
    ProcessingRun,
    ReviewDecision,
    SourceElement,
    UploadEvent,
    Workspace,
    init_db,
)


def test_workspace_collection_document_crud(session: Session):
    ws = Workspace(name="Research", owner="alice", purpose="clinical research", sensitivity="restricted")
    session.add(ws)
    session.flush()

    coll = Collection(workspace_id=ws.id, name="Papers", purpose="literature", sensitivity="internal")
    session.add(coll)
    session.flush()

    doc = Document(collection_id=coll.id, title="Safety principles", lifecycle_status="uploaded")
    session.add(doc)
    session.flush()

    assert ws.id is not None
    assert coll.workspace_id == ws.id
    assert doc.collection_id == coll.id
    assert doc.lifecycle_status == "uploaded"

    # Relationship navigation.
    assert len(ws.collections) == 1
    assert len(coll.documents) == 1


def test_version_and_source_elements(session: Session):
    ws = Workspace(name="W", owner="bob")
    session.add(ws)
    session.flush()
    coll = Collection(workspace_id=ws.id, name="C")
    session.add(coll)
    session.flush()
    doc = Document(collection_id=coll.id, title="Doc")
    session.add(doc)
    session.flush()

    ver = DocumentVersion(
        document_id=doc.id,
        storage_ref="originals/ab/cd/hash",
        content_hash="a" * 64,
        mime_type="text/plain",
        size_bytes=10,
        uploader="bob",
    )
    session.add(ver)
    session.flush()

    el = SourceElement(
        version_id=ver.id,
        text="hello world",
        page=1,
        section=None,
        offset_start=0,
        offset_end=11,
    )
    session.add(el)
    session.flush()

    assert ver.content_hash == "a" * 64
    assert len(ver.source_elements) == 1
    assert ver.source_elements[0].text == "hello world"
    assert doc.latest_version is ver


def test_coverage_manifest_and_review_decision(session: Session):
    ws = Workspace(name="W", owner="carol")
    session.add(ws)
    session.flush()
    coll = Collection(workspace_id=ws.id, name="C")
    session.add(coll)
    session.flush()
    doc = Document(collection_id=coll.id, title="Doc")
    session.add(doc)
    session.flush()
    ver = DocumentVersion(
        document_id=doc.id,
        storage_ref="x",
        content_hash="b" * 64,
        mime_type="text/plain",
        size_bytes=1,
    )
    session.add(ver)
    session.flush()

    manifest = CoverageManifest(
        version_id=ver.id,
        extracted_pages=3,
        skipped_pages=0,
        unreadable_pages=0,
        low_confidence_regions=0,
        manifest="{}",
    )
    session.add(manifest)

    decision = ReviewDecision(
        document_id=doc.id,
        decision_type="source_fidelity",
        decision="pending",
        actor="carol",
    )
    session.add(decision)
    session.flush()

    assert manifest.extracted_pages == 3
    assert decision.decision_type == "source_fidelity"
    assert decision.decision == "pending"


def test_upload_event_duplicate_tracking(session: Session):
    ws = Workspace(name="W", owner="dave")
    session.add(ws)
    session.flush()
    coll = Collection(workspace_id=ws.id, name="C")
    session.add(coll)
    session.flush()
    doc = Document(collection_id=coll.id, title="Doc")
    session.add(doc)
    session.flush()
    ver = DocumentVersion(
        document_id=doc.id,
        storage_ref="x",
        content_hash="c" * 64,
        mime_type="text/plain",
        size_bytes=1,
    )
    session.add(ver)
    session.flush()

    event = UploadEvent(
        document_id=doc.id,
        version_id=ver.id,
        filename="a.txt",
        mime_type="text/plain",
        size_bytes=1,
        status="duplicate",
        reason="same hash",
        actor="dave",
    )
    session.add(event)
    session.flush()

    assert event.status == "duplicate"
    assert event.version_id == ver.id
