"""Tests for DocSwallow retrieval layer (keyword + semantic hybrid search)."""

from __future__ import annotations

from sqlalchemy.orm import Session

from docswallow.models import (
    Collection,
    CoverageManifest,
    Document,
    DocumentVersion,
    SourceElement,
    Workspace,
)
from docswallow.retrieval import (
    RetrievalResult,
    RetrievalService,
    SentenceTransformerEmbeddingProvider,
    _cosine_similarity,
)


class FakeEmbeddingProvider:
    """Deterministic fake embedding provider for hybrid scoring tests."""

    vectors: dict[str, list[float]]

    def __init__(self, vectors: dict[str, list[float]]):
        self.vectors = vectors

    def embed(self, text: str) -> list[float]:
        return self.vectors.get(text, [])


def _seed_retrieval_data(session: Session):
    ws = Workspace(name="WS", owner="alice")
    session.add(ws)
    session.flush()
    coll = Collection(workspace_id=ws.id, name="Coll")
    session.add(coll)
    session.flush()
    doc = Document(collection_id=coll.id, title="Health Report")
    session.add(doc)
    session.flush()
    ver = DocumentVersion(
        document_id=doc.id,
        storage_ref="originals/ab/cd/hash1",
        content_hash="hash1",
        mime_type="text/plain",
        size_bytes=100,
        uploader="alice",
    )
    session.add(ver)
    session.flush()
    el1 = SourceElement(
        version_id=ver.id,
        text="Diabetes management guidelines for rural clinics",
        page=1,
        section=None,
        offset_start=0,
        offset_end=47,
    )
    el2 = SourceElement(
        version_id=ver.id,
        text="Quarterly budget review and procurement planning",
        page=2,
        section=None,
        offset_start=48,
        offset_end=98,
    )
    session.add(el1)
    session.add(el2)
    session.flush()
    manifest = CoverageManifest(
        version_id=ver.id,
        extracted_pages=2,
        skipped_pages=0,
        unreadable_pages=0,
        low_confidence_regions=0,
        manifest='{"parser": "txtmarkdown"}',
    )
    session.add(manifest)
    session.commit()
    return doc.id, coll.id, ws.id


def test_null_embedding_provider_returns_empty():
    provider = RetrievalService.__init__.__defaults__  # noqa
    from docswallow.retrieval import NullEmbeddingProvider
    p = NullEmbeddingProvider()
    assert p.embed("anything") == []


def test_cosine_similarity():
    assert abs(_cosine_similarity([1.0, 0.0], [1.0, 0.0]) - 1.0) < 1e-9
    assert abs(_cosine_similarity([1.0, 0.0], [0.0, 1.0]) - 0.0) < 1e-9
    assert _cosine_similarity([], []) == 0.0
    assert _cosine_similarity([1.0], []) == 0.0
    assert abs(_cosine_similarity([1.0, 1.0], [2.0, 2.0]) - 1.0) < 1e-9


def test_search_uses_null_embedding_by_default(session):
    doc_id, coll_id, ws_id = _seed_retrieval_data(session)
    service = RetrievalService(session)
    results = service.search("diabetes", ws_id, coll_id, actor="alice")
    assert len(results) == 1  # deduplicated by document
    assert results[0].document_id == doc_id
    assert results[0].title == "Health Report"
    # Keyword-only scoring: not binary 1.0 anymore
    assert 0 < results[0].score <= 1.0


def test_search_hybrid_ranks_semantic_higher(session):
    doc_id, coll_id, ws_id = _seed_retrieval_data(session)
    query = "report"
    vectors = {
        query: [1.0, 0.0],
        "Diabetes management guidelines for rural clinics": [1.0, 0.0],
        "Quarterly budget review and procurement planning": [0.0, 1.0],
    }
    provider = FakeEmbeddingProvider(vectors)
    service = RetrievalService(session, embedding_provider=provider)
    results = service.search(query, ws_id, coll_id, actor="alice")
    assert len(results) == 1  # deduplicated by document
    assert results[0].source_text_quote.startswith("Diabetes")


def test_search_hybrid_uses_default_when_no_semantic_match(session):
    doc_id, coll_id, ws_id = _seed_retrieval_data(session)
    query = "report"
    vectors = {
        query: [1.0, 0.0],
        "Diabetes management guidelines for rural clinics": [0.0, 0.0],
        "Quarterly budget review and procurement planning": [0.0, 0.0],
    }
    provider = FakeEmbeddingProvider(vectors)
    service = RetrievalService(session, embedding_provider=provider)
    results = service.search(query, ws_id, coll_id, actor="alice")
    assert len(results) == 1  # deduplicated by document
    # Keyword match in title "Health Report" for query "report"
    assert results[0].score > 0


def test_search_deduplicates_by_document(session):
    """Two elements in the same document should return one result."""
    doc_id, coll_id, ws_id = _seed_retrieval_data(session)
    service = RetrievalService(session)
    results = service.search("report", ws_id, coll_id, actor="alice")
    assert len(results) == 1
    assert results[0].document_id == doc_id


def test_search_returns_multiple_documents(session, config):
    """Results from different documents should all be returned."""
    ws = Workspace(name="WS2", owner="alice")
    session.add(ws)
    session.flush()
    coll = Collection(workspace_id=ws.id, name="Coll2")
    session.add(coll)
    session.flush()
    # Document 1
    doc1 = Document(collection_id=coll.id, title="Alpha Report")
    session.add(doc1)
    session.flush()
    ver1 = DocumentVersion(
        document_id=doc1.id,
        storage_ref="originals/ab/cd/hash1",
        content_hash="hash1",
        mime_type="text/plain",
        size_bytes=100,
        uploader="alice",
    )
    session.add(ver1)
    session.flush()
    el1 = SourceElement(
        version_id=ver1.id,
        text="Alpha report on health outcomes",
        page=1,
        section=None,
        offset_start=0,
        offset_end=27,
    )
    session.add(el1)
    # Document 2
    doc2 = Document(collection_id=coll.id, title="Beta Study")
    session.add(doc2)
    session.flush()
    ver2 = DocumentVersion(
        document_id=doc2.id,
        storage_ref="originals/ef/gh/hash2",
        content_hash="hash2",
        mime_type="text/plain",
        size_bytes=100,
        uploader="alice",
    )
    session.add(ver2)
    session.flush()
    el2 = SourceElement(
        version_id=ver2.id,
        text="Beta study on health outcomes",
        page=1,
        section=None,
        offset_start=0,
        offset_end=27,
    )
    session.add(el2)
    session.commit()

    service = RetrievalService(session)
    results = service.search("health", ws.id, coll.id, actor="alice")
    assert len(results) == 2  # both documents returned
    doc_ids = {r.document_id for r in results}
    assert doc_ids == {doc1.id, doc2.id}


def test_sentence_transformer_provider_lazy_loads():
    provider = SentenceTransformerEmbeddingProvider()
    assert provider._model is None
    # Calling embed will try to download the model; if offline, returns []
    vec = provider.embed("hello world")
    assert isinstance(vec, list)


def test_search_empty_query_returns_empty(session):
    _, coll_id, ws_id = _seed_retrieval_data(session)
    service = RetrievalService(session)
    results = service.search("", ws_id, coll_id, actor="alice")
    assert results == []


def test_search_missing_actor_raises(session):
    service = RetrievalService(session)
    try:
        service.search("test", "ws", "coll", actor="")
        assert False, "Expected PermissionError"
    except PermissionError:
        pass
