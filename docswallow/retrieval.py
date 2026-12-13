from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Protocol

from sqlalchemy import or_
from sqlalchemy.orm import Session

from docswallow.models import (
    Collection,
    CoverageManifest,
    Document,
    DocumentVersion,
    ReviewDecision,
    SourceElement,
    Workspace,
)


@dataclass
class RetrievalResult:
    document_id: str
    version_id: str
    title: str
    collection_id: str
    excerpt: str
    citation: str
    review_state: str
    coverage: Optional[str]
    score: float
    source_text_quote: str


class EmbeddingProvider(Protocol):
    def embed(self, text: str) -> list[float]: ...


class NullEmbeddingProvider:
    def embed(self, text: str) -> list[float]:
        return []


class RetrievalService:
    def __init__(self, session: Session, embedding_provider: Optional[EmbeddingProvider] = None):
        self.session = session
        self.embedding_provider = embedding_provider or NullEmbeddingProvider()

    def search(self, query: str, workspace_id: str, collection_id: str, actor: str, limit: int = 10) -> list[RetrievalResult]:
        if not actor:
            raise PermissionError("actor required")
        if not query or not query.strip():
            return []
        like = f"%{query.strip()}%"
        rows = (
            self.session.query(SourceElement, DocumentVersion, Document)
            .join(DocumentVersion, SourceElement.version_id == DocumentVersion.id)
            .join(Document, DocumentVersion.document_id == Document.id)
            .join(Collection, Document.collection_id == Collection.id)
            .join(Workspace, Collection.workspace_id == Workspace.id)
            .filter(Workspace.id == workspace_id)
            .filter(Document.collection_id == collection_id)
            .filter(Collection.workspace_id == workspace_id)
            .filter(Document.lifecycle_status != "deleted")
            .filter(or_(SourceElement.text.ilike(like), Document.title.ilike(like)))
            .limit(limit)
            .all()
        )
        results = []
        for se, dv, doc in rows:
            review = (
                self.session.query(ReviewDecision)
                .filter(ReviewDecision.document_id == doc.id)
                .order_by(ReviewDecision.created_at.desc())
                .first()
            )
            review_state = review.decision if review else "unknown"
            manifest = (
                self.session.query(CoverageManifest)
                .filter(CoverageManifest.version_id == dv.id)
                .order_by(CoverageManifest.created_at.desc())
                .first()
            )
            coverage = None
            if manifest:
                coverage = f"extracted={manifest.extracted_pages} skipped={manifest.skipped_pages} unreadable={manifest.unreadable_pages} low_conf={manifest.low_confidence_regions}"
            excerpt = se.text[:200]
            citation = f"doc={doc.id} version={dv.id} page={se.page} section={se.section}"
            results.append(RetrievalResult(
                document_id=doc.id,
                version_id=dv.id,
                title=doc.title,
                collection_id=doc.collection_id,
                excerpt=excerpt,
                citation=citation,
                review_state=review_state,
                coverage=coverage,
                score=1.0,
                source_text_quote=se.text,
            ))
        return results
