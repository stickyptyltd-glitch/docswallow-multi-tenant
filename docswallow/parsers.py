"""Pluggable document parsers for DocSwallow.

Parsers are replaceable backends that turn stored document bytes into source
elements with page/section/offset provenance and a deterministic coverage
manifest. Register a parser by subclassing :class:`Parser` and decorating with
:func:`register_parser`.
"""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from typing import Optional

from .models import CoverageManifest, ProcessingRun, SourceElement


def _coverage_detail_json(detail, parser_instance: Parser) -> str:
    if isinstance(detail, str):
        return detail
    return json.dumps(detail or parser_instance.manifest_detail)


class Parser(ABC):
    """Base class for document parsers.

    ``parser`` is a short stable identifier; ``parser_version`` is recorded on
    each ProcessingRun so extraction lineage is reproducible.
    """

    parser: str = "base"
    parser_version: str = "0.0.0"

    @abstractmethod
    def parse(self, data: bytes) -> tuple[list[dict], dict]:
        """Parse raw bytes.

        Returns ``(elements, coverage)`` where each element dict has keys
        ``text``, ``page``, ``section``, ``offset_start``, ``offset_end`` and
        coverage has keys ``extracted_pages``, ``skipped_pages``,
        ``unreadable_pages``, ``low_confidence_regions``, ``detail``.
        """

    @property
    def manifest_detail(self) -> str:
        return json.dumps(
            {"parser": self.parser, "parser_version": self.parser_version}
        )


_PARSERS: dict[str, Parser] = {}


def register_parser(parser: Parser) -> Parser:
    _PARSERS[parser.parser] = parser
    return parser


def get_parser(name: str) -> Parser:
    if name not in _PARSERS:
        raise KeyError(f"No parser registered for '{name}'. Available: {sorted(_PARSERS)}")
    return _PARSERS[name]


def parser_names() -> list[str]:
    return sorted(_PARSERS)


class IngestionResult:
    def __init__(
        self,
        version_id: str,
        processing_run_id: str,
        source_element_count: int,
        coverage: dict,
    ):
        self.version_id = version_id
        self.processing_run_id = processing_run_id
        self.source_element_count = source_element_count
        self.coverage = coverage


def run_parser(
    parser: Parser,
    data: bytes,
    version,
    session,
    actor: Optional[str] = None,
    replay_id: Optional[str] = None,
) -> IngestionResult:
    """Execute a parser against stored bytes and persist run/elements/manifest.

    Each call creates a new ProcessingRun; earlier extractions and review
    history are never overwritten or erased.
    """
    parser_instance = parser()
    elements, coverage = parser_instance.parse(data)

    source_element_count = 0
    offset = 0
    for element in elements:
        text = element.get("text", "") or ""
        src = SourceElement(
            version_id=version.id,
            text=text,
            page=element.get("page"),
            section=element.get("section"),
            offset_start=element.get("offset_start", offset),
            offset_end=element.get("offset_end", offset + len(text)),
        )
        session.add(src)
        source_element_count += 1
        offset = element.get("offset_end", offset + len(text))

    session.flush()

    run = ProcessingRun(
        version_id=version.id,
        parser=parser.parser,
        parser_version=parser.parser_version,
        status="completed",
        started_at=None,
        completed_at=None,
        error=None,
        replay_id=replay_id,
    )
    session.add(run)
    session.flush()

    manifest = CoverageManifest(
        version_id=version.id,
        extracted_pages=coverage.get("extracted_pages", 0),
        skipped_pages=coverage.get("skipped_pages", 0),
        unreadable_pages=coverage.get("unreadable_pages", 0),
        low_confidence_regions=coverage.get("low_confidence_regions", 0),
        manifest=_coverage_detail_json(coverage.get("detail"), parser_instance),
    )
    session.add(manifest)
    session.flush()

    return IngestionResult(
        version_id=version.id,
        processing_run_id=run.id,
        source_element_count=source_element_count,
        coverage=coverage,
    )
