"""Tests for TXT/Markdown and PDF ingestion via the parser registry."""

from __future__ import annotations

from docswallow.config import DocSwallowConfig
from docswallow.models import (
    Collection,
    CoverageManifest,
    Document,
    DocumentVersion,
    ProcessingRun,
    SourceElement,
    Workspace,
)
from docswallow.parsers import get_parser, run_parser
from docswallow.storage import Storage


def _make_version(session, mime_type="text/plain", content_hash="d" * 64):
    ws = Workspace(name="W", owner="eve")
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
        content_hash=content_hash,
        mime_type=mime_type,
        size_bytes=5,
        uploader="eve",
    )
    session.add(ver)
    session.flush()
    return ver


def _cfg():
    return DocSwallowConfig(
        storage_root="/tmp",
        max_upload_bytes=10**6,
        allowed_mime_types=frozenset({"text/plain", "text/markdown", "application/pdf"}),
        allowed_extensions=frozenset({"txt", "md", "pdf"}),
        database_url="sqlite:///:memory:",
        scan_uploads=False,
        default_retention_days=90,
    )


def test_txt_ingest_creates_elements_and_coverage(session, txt_file):
    ver = _make_version(session)

    orig_read = Storage.read

    def fake_read(self, storage_ref):
        with open(txt_file, "rb") as fh:
            return fh.read()

    Storage.read = fake_read
    try:
        parser = get_parser("txtmarkdown")
        result = run_parser(parser, open(txt_file, "rb").read(), ver, session, actor="eve")
    finally:
        Storage.read = orig_read

    assert result.source_element_count == 3
    assert result.coverage["extracted_pages"] == 3
    assert result.processing_run_id is not None

    elements = session.query(SourceElement).all()
    assert len(elements) == 3
    assert elements[0].page == 1
    assert elements[0].offset_start == 0

    runs = session.query(ProcessingRun).all()
    assert len(runs) == 1
    assert runs[0].status == "completed"
    assert runs[0].parser == "txtmarkdown"

    manifests = session.query(CoverageManifest).all()
    assert len(manifests) == 1


def test_txt_reprocessing_creates_new_run_without_overwriting(session, txt_file):
    ver = _make_version(session)

    data = open(txt_file, "rb").read()
    orig_read = Storage.read

    def fake_read(self, storage_ref):
        return data

    Storage.read = fake_read
    try:
        parser = get_parser("txtmarkdown")
        r1 = run_parser(parser, data, ver, session, actor="eve", replay_id="run-1")
        r2 = run_parser(parser, data, ver, session, actor="eve", replay_id="run-2")
    finally:
        Storage.read = orig_read

    assert r1.processing_run_id != r2.processing_run_id
    runs = session.query(ProcessingRun).all()
    assert len(runs) == 2
    # Source elements accumulate (not wiped).
    assert session.query(SourceElement).count() == 6
    manifests = session.query(CoverageManifest).all()
    assert len(manifests) == 2


def test_pdf_parser_reports_unreadable_on_bad_bytes(session):
    """PDF parser must never silently treat unextractable bytes as complete.

    Garbage (non-PDF) bytes make pdfminer fail; the parser reports the page as
    unreadable (omission detection) instead of inventing content.
    """
    ver = _make_version(session, mime_type="application/pdf", content_hash="e" * 64)

    data = b"this is not a pdf file at all"
    orig_read = Storage.read

    def fake_read(self, storage_ref):
        return data

    Storage.read = fake_read
    try:
        parser = get_parser("pdfminer")
        result = run_parser(parser, data, ver, session, actor="eve")
    finally:
        Storage.read = orig_read

    assert result.source_element_count == 0
    assert result.coverage["unreadable_pages"] == 1
    assert result.coverage["extracted_pages"] == 0

    manifests = session.query(CoverageManifest).all()
    assert len(manifests) == 1
    assert manifests[0].unreadable_pages == 1


def test_parser_registry_lists_parsers():
    from docswallow.parsers import parser_names

    names = parser_names()
    assert "txtmarkdown" in names
    assert "pdfminer" in names
    assert "ocr" in names
