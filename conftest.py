"""Pytest fixtures for DocSwallow service tests."""

from __future__ import annotations

import os
import tempfile

import pytest
from sqlalchemy.orm import Session, close_all_sessions

try:
    from sqlalchemy.orm import clear_compiled_cache
except ImportError:  # pragma: no cover - SQLAlchemy 2.0 removed this
    def clear_compiled_cache():  # type: ignore[no-redef]
        pass

from docswallow.config import DocSwallowConfig
from docswallow.models import Base, create_engine_from_url, init_db
from docswallow.service import DocSwallowService


@pytest.fixture
def config():
    return DocSwallowConfig(
        storage_root=tempfile.mkdtemp(prefix="docswallow-storage-"),
        max_upload_bytes=10 * 1024 * 1024,
        allowed_mime_types=frozenset({"text/plain", "text/markdown"}),
        allowed_extensions=frozenset({"txt", "md"}),
        database_url="sqlite:///:memory:",
        scan_uploads=False,
        default_retention_days=90,
        inbox_path=tempfile.mkdtemp(prefix="docswallow-inbox-"),
    )


@pytest.fixture
def session(config):
    engine = create_engine_from_url(config.database_url)
    init_db(engine)
    session = Session(engine)
    yield session
    session.close()
    close_all_sessions()
    clear_compiled_cache()
    engine.dispose()


@pytest.fixture
def service(config, session):
    return DocSwallowService(config, session)


@pytest.fixture
def txt_file():
    path = os.path.join(tempfile.mkdtemp(prefix="docswallow-upload-"), "sample.txt")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("Section one.\n\nSection two.\n\nSection three.\n")
    return path


@pytest.fixture
def md_file():
    path = os.path.join(tempfile.mkdtemp(prefix="docswallow-upload-"), "sample.md")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("# Heading\n\nSome markdown text.\n\n## Sub\n\nMore text.\n")
    return path
