"""TXT/Markdown ingestion for DocSwallow.

Parses plain-text and Markdown uploads into source elements with page/section/offset
provenance, produces a deterministic coverage manifest, and records a ProcessingRun.
Reprocessing creates a new ProcessingRun; earlier extractions and review history are
never overwritten or erased.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

from sqlalchemy.orm import Session

from .config import DocSwallowConfig
from .exceptions import IngestionError
from .models import (
    Base,
    CoverageManifest,
    Document,
    DocumentVersion,
    ProcessingRun,
    SourceElement,
    init_db,
)


@dataclass(frozen=True)
class IngestionResult:
    version_id: str
    processing_run_id: str
    source_element_count: int
    coverage: dict


class TXTMarkdownIngestor:
    parser = "txtmarkdown"
    parser_version = "1.0.0"

    def __init__(self, config: DocSwallowConfig, session: Session):
        self.config = config
        self.session = session

    def ingest(
        self,
        version: DocumentVersion,
        actor: Optional[str] = None,
        replay_id: Optional[str] = None,
    ) -> IngestionResult:
        raw = self._read_version_bytes(version)
        text = raw.decode("utf-8", errors="replace")

        # Deterministic page/section splitting: treat blank-line blocks as sections,
        # each section as one "page" for provenance.
        sections = self._split_sections(text)

        source_elements: list[SourceElement] = []
        offset = 0
        for page_no, section_text in enumerate(sections, start=1):
            stripped = section_text.strip()
            if not stripped:
                continue
            element = SourceElement(
                version_id=version.id,
                text=stripped,
                page=page_no,
                section=None,
                offset_start=offset,
                offset_end=offset + len(stripped),
            )
            self.session.add(element)
            source_elements.append(element)
            offset += len(stripped) + 1  # account for separator

        self.session.flush()

        coverage = self._build_coverage(source_elements, sections)

        run = ProcessingRun(
            version_id=version.id,
            parser=self.parser,
            parser_version=self.parser_version,
            status="completed",
            started_at=None,
            completed_at=None,
            error=None,
            replay_id=replay_id,
        )
        self.session.add(run)
        self.session.flush()

        import json

        manifest = CoverageManifest(
            version_id=version.id,
            extracted_pages=coverage["extracted_pages"],
            skipped_pages=coverage["skipped_pages"],
            unreadable_pages=coverage["unreadable_pages"],
            low_confidence_regions=coverage["low_confidence_regions"],
            manifest=json.dumps(coverage["detail"]),
        )
        self.session.add(manifest)
        self.session.flush()

        return IngestionResult(
            version_id=version.id,
            processing_run_id=run.id,
            source_element_count=len(source_elements),
            coverage=coverage,
        )

    def _read_version_bytes(self, version: DocumentVersion) -> bytes:
        from .storage import Storage

        storage = Storage(self.config)
        return storage.read(version.storage_ref)

    @staticmethod
    def _split_sections(text: str) -> list[str]:
        # Split on one or more blank lines. Preserves reading order.
        raw_sections = re.split(r"\n\s*\n", text)
        return [s for s in raw_sections]

    @staticmethod
    def _build_coverage(
        source_elements: list[SourceElement], sections: list[str]
    ) -> dict:
        non_empty = [s for s in sections if s.strip()]
        extracted = len(source_elements)
        skipped = max(0, len(non_empty) - extracted)
        return {
            "extracted_pages": extracted,
            "skipped_pages": skipped,
            "unreadable_pages": 0,
            "low_confidence_regions": 0,
            "detail": {
                "parser": "txtmarkdown",
                "total_sections": len(sections),
                "non_empty_sections": len(non_empty),
                "extracted_elements": extracted,
            },
        }


def bootstrap_database(database_url: str) -> None:
    from .models import create_engine_from_url

    engine = create_engine_from_url(database_url)
    init_db(engine)
