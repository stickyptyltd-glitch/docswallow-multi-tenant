"""DocSwallow service configuration.

Isolated, additive configuration for the DocSwallow document ingestion service.
Values may be overridden by environment variables or the host Flask app config.
"""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class DocSwallowConfig:
    # Storage root for original document bytes, kept outside any public static dir.
    storage_root: str
    # Maximum upload size in bytes.
    max_upload_bytes: int
    # Allowed MIME types validated against actual file signature.
    allowed_mime_types: frozenset[str]
    # Allowed file extensions.
    allowed_extensions: frozenset[str]
    # Database URL for SQLAlchemy.
    database_url: str
    # Whether to scan/quarantine uploads (no-op placeholder until a scanner is wired).
    scan_uploads: bool
    # Retention default in days.
    default_retention_days: int
    # Directory of files awaiting batch import (inbox). Defaults to <storage_root>/inbox.
    inbox_path: str


def load_config() -> DocSwallowConfig:
    storage_root = os.environ.get(
        "DOCSWALLOW_STORAGE_ROOT", "/var/lib/docswallow/storage"
    )
    return DocSwallowConfig(
        storage_root=storage_root,
        max_upload_bytes=int(os.environ.get("DOCSWALLOW_MAX_UPLOAD_BYTES", "10485760")),
        allowed_mime_types=frozenset(
            {
                "text/plain",
                "text/markdown",
                "application/pdf",
            }
        ),
        allowed_extensions=frozenset({"txt", "md", "pdf"}),
        database_url=os.environ.get(
            "DOCSWALLOW_DATABASE_URL", "sqlite:///:memory:"
        ),
        scan_uploads=os.environ.get("DOCSWALLOW_SCAN_UPLOADS", "0") == "1",
        default_retention_days=int(
            os.environ.get("DOCSWALLOW_DEFAULT_RETENTION_DAYS", "90")
        ),
        inbox_path=os.environ.get(
            "DOCSWALLOW_INBOX_PATH", os.path.join(storage_root, "inbox")
        ),
    )
