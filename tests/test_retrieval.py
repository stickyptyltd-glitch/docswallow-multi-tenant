import uuid

from docswallow.models import (
    Collection,
    CoverageManifest,
    Document,
    DocumentVersion,
    ReviewDecision,
    SourceElement,
    Workspace,
)
from docswallow.retrieval import RetrievalService


def _setup(session, status="uploaded", deleted=False, other=False):
    ws = Workspace(name="ws", owner="u")
    session.add(ws)
    session.flush()
    coll = Collection(workspace_id=ws.id, name="coll")
    session.add(coll)
    session.flush()
    other_ws = None
    other_coll = None
    if other:
        other_ws = Workspace(name="ws2", owner="u")
        session.add(other_ws)
        session.flush()
        other_coll = Collection(workspace_id=other_ws.id, name="coll2")
        session.add(other_coll)
        session.flush()
    doc = Document(collection_id=coll.id, title="Doc Title", lifecycle_status="deleted" if deleted else status)
    session.add(doc)
    session.flush()
    ver = DocumentVersion(document_id=doc.id, storage_ref="ref", content_hash="h", mime_type="text/plain", size_bytes=10)
    session.add(ver)
    session.flush()
    se = SourceElement(version_id=ver.id, text="needle text here", page=1, section="s")
    session.add(se)
    session.flush()
    cm = CoverageManifest(version_id=ver.id, extracted_pages=1, skipped_pages=0, unreadable_pages=0, low_confidence_regions=0)
    session.add(cm)
    session.flush()
    rd = ReviewDecision(document_id=doc.id, decision_type="source_fidelity", decision="approved", actor="r")
    session.add(rd)
    session.flush()
    return ws, coll, doc, ver, other_ws, other_coll


def test_lexical_search(session):
    ws, coll, doc, ver, _, _ = _setup(session)
    svc = RetrievalService(session)
    res = svc.search("needle", ws.id, coll.id, "actor")
    assert len(res) == 1
    assert res[0].document_id == doc.id
    assert res[0].citation.startswith("doc=")
    assert res[0].review_state == "approved"
    assert res[0].coverage is not None
    assert res[0].source_text_quote == "needle text here"


def test_collection_isolation(session):
    ws, coll, doc, ver, other_ws, other_coll = _setup(session, other=True)
    # put a doc in other collection with same text
    odoc = Document(collection_id=other_coll.id, title="Other", lifecycle_status="uploaded")
    session.add(odoc)
    session.flush()
    over = DocumentVersion(document_id=odoc.id, storage_ref="r2", content_hash="h2", mime_type="text/plain", size_bytes=5)
    session.add(over)
    session.flush()
    ose = SourceElement(version_id=over.id, text="needle other")
    session.add(ose)
    session.flush()
    svc = RetrievalService(session)
    res = svc.search("needle", ws.id, coll.id, "actor")
    assert all(r.collection_id == coll.id for r in res)
    assert len(res) == 1


def test_abstention_empty_query(session):
    ws, coll, _, _, _, _ = _setup(session)
    svc = RetrievalService(session)
    assert svc.search("", ws.id, coll.id, "actor") == []
    assert svc.search("   ", ws.id, coll.id, "actor") == []


def test_deletion_invalidation(session):
    ws, coll, doc, ver, _, _ = _setup(session, deleted=True)
    svc = RetrievalService(session)
    res = svc.search("needle", ws.id, coll.id, "actor")
    assert res == []


def test_authorization_rejection(session):
    ws, coll, _, _, _, _ = _setup(session)
    svc = RetrievalService(session)
    try:
        svc.search("needle", ws.id, coll.id, "")
        raised = False
    except PermissionError:
        raised = True
    assert raised
