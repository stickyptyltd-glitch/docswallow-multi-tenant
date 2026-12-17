from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Protocol

import numpy as np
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


class SentenceTransformerEmbeddingProvider:
    """Sentence-transformers backed embedding provider.

    Lazily loads a small sentence-transformers model on first use.
    Falls back to empty embeddings if the model cannot be loaded.
    """

    def __init__(self, model_name: str = "all-MiniLM-L6-v2"):
        self.model_name = model_name
        self._model = None

    def _load_model(self):
        if self._model is None:
            try:
                from sentence_transformers import SentenceTransformer
                self._model = SentenceTransformer(self.model_name)
            except Exception:
                self._model = False  # mark as unavailable
        return self._model or None

    def embed(self, text: str) -> list[float]:
        model = self._load_model()
        if model is None:
            return []
        try:
            vec = model.encode([text], convert_to_numpy=True)[0]
            return vec.tolist()
        except Exception:
            return []


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    va = np.array(a, dtype=np.float64)
    vb = np.array(b, dtype=np.float64)
    na = float(np.linalg.norm(va))
    nb = float(np.linalg.norm(vb))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return float(np.dot(va, vb) / (na * nb))


class RetrievalService:
    def __init__(self, session: Session, embedding_provider: Optional[EmbeddingProvider] = None):
        self.session = session
        self.embedding_provider = embedding_provider or NullEmbeddingProvider()

    def search(
        self,
        query: str,
        workspace_id: str,
        collection_id: str,
        actor: str,
        limit: int = 10,
    ) -> list[RetrievalResult]:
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
            .all()
        )

        provider = self.embedding_provider
        use_semantic = not isinstance(provider, NullEmbeddingProvider)

        # Pre-compute query vector once
        query_vec = provider.embed(query.strip()) if use_semantic else None

        # Group results by document, keeping the best element per document
        best_by_doc: dict[str, tuple] = {}
        for se, dv, doc in rows:
            existing = best_by_doc.get(doc.id)
            if existing is None:
                best_by_doc[doc.id] = (se, dv, doc)
            else:
                # Keep the element with more keyword matches
                prev_text = existing[0].text.lower()
                curr_text = se.text.lower()
                q_lower = query.strip().lower()
                prev_matches = sum(1 for term in q_lower.split() if term in prev_text)
                curr_matches = sum(1 for term in q_lower.split() if term in curr_text)
                if curr_matches > prev_matches:
                    best_by_doc[doc.id] = (se, dv, doc)

        results = []
        for doc_id, (se, dv, doc) in best_by_doc.items():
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

            # Better keyword scoring: count matching query terms in the text
            q_terms = [t for t in query.strip().lower().split() if t]
            text_lower = se.text.lower()
            title_lower = doc.title.lower()
            term_matches = sum(1 for t in q_terms if t in text_lower)
            title_match = 1 if any(t in title_lower for t in q_terms) else 0
            keyword_score = (term_matches / max(len(q_terms), 1)) * 0.7 + title_match * 0.3

            # Extract the best excerpt around the first matching term
            excerpt = self._best_excerpt(se.text, query.strip())

            semantic_score = 0.0
            if use_semantic and query_vec:
                text_vec = provider.embed(se.text)
                if query_vec and text_vec:
                    semantic_score = _cosine_similarity(query_vec, text_vec)

            # Hybrid: equal weight keyword + semantic
            if use_semantic:
                score = 0.5 * keyword_score + 0.5 * semantic_score
            else:
                score = keyword_score

            # Filter out very low quality results when semantic is available
            if use_semantic and score < 0.15:
                continue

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
                score=score,
                source_text_quote=se.text,
            ))

        if use_semantic:
            results.sort(key=lambda r: r.score, reverse=True)
        else:
            results.sort(key=lambda r: r.score, reverse=True)

        return results

    @staticmethod
    def _best_excerpt(text: str, query: str, window: int = 160) -> str:
        """Return the window of text around the best matching term."""
        if not text:
            return ""
        q_lower = query.lower()
        text_lower = text.lower()
        # Find the first occurrence of any query term
        best_pos = -1
        best_len = 0
        for term in q_lower.split():
            pos = text_lower.find(term)
            if pos != -1 and (best_pos == -1 or pos < best_pos):
                best_pos = pos
                best_len = len(term)
        if best_pos == -1:
            return text[:window]
        start = max(0, best_pos - window // 2)
        end = min(len(text), best_pos + window // 2 + best_len)
        excerpt = text[start:end]
        if start > 0:
            excerpt = "…" + excerpt
        if end < len(text):
            excerpt = excerpt + "…"
        return excerpt
