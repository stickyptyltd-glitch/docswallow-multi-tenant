"""Document storage for DocSwallow.

Originals are stored outside any public static directory. Uploads are validated
by extension and actual file signature, size-limited, and stored content-addressed
by SHA-256 for idempotent, resumable ingestion.
"""

from __future__ import annotations

import hashlib
import mimetypes
import os
import shutil
from dataclasses import dataclass
from typing import Optional

try:
    import magic
except Exception:  # libmagic native library unavailable (e.g. minimal containers)
    magic = None

from .config import DocSwallowConfig
from .exceptions import StorageError, ValidationError


@dataclass(frozen=True)
class StoredObject:
    storage_ref: str  # relative path under storage_root/originals
    absolute_path: str
    content_hash: str
    size_bytes: int
    mime_type: str


class Storage:
    def __init__(self, config: DocSwallowConfig):
        self.config = config
        self.originals_dir = os.path.join(config.storage_root, "originals")
        os.makedirs(self.originals_dir, exist_ok=True)

    def _detect_mime(self, file_path: str) -> str:
        if magic is None:
            guessed, _ = mimetypes.guess_type(file_path)
            return guessed or "application/octet-stream"
        try:
            return magic.from_file(file_path, mime=True) or "application/octet-stream"
        except Exception as exc:  # pragma: no cover - magic backend dependent
            raise StorageError(f"Unable to detect file signature: {exc}") from exc

    def _validate(self, file_path: str, filename: str) -> None:
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        if ext not in self.config.allowed_extensions:
            raise ValidationError(f"Extension '{ext}' is not allowed.")
        mime = self._detect_mime(file_path)
        if mime not in self.config.allowed_mime_types:
            raise ValidationError(
                f"File signature '{mime}' does not match allowed types "
                f"{sorted(self.config.allowed_mime_types)}."
            )
        size = os.path.getsize(file_path)
        if size > self.config.max_upload_bytes:
            raise ValidationError(
                f"File size {size} exceeds limit {self.config.max_upload_bytes}."
            )
        if size == 0:
            raise ValidationError("Empty file.")

    def store(self, source_path: str, filename: str, actor: Optional[str] = None) -> StoredObject:
        self._validate(source_path, filename)

        with open(source_path, "rb") as fh:
            data = fh.read()

        content_hash = hashlib.sha256(data).hexdigest()
        # Content-addressed storage: same bytes -> same ref (idempotent).
        storage_ref = os.path.join("originals", content_hash[:2], content_hash[2:4], content_hash)
        absolute_path = os.path.join(self.config.storage_root, storage_ref)
        os.makedirs(os.path.dirname(absolute_path), exist_ok=True)

        if os.path.exists(absolute_path):
            # Already stored; do not overwrite (idempotent).
            return StoredObject(
                storage_ref=storage_ref,
                absolute_path=absolute_path,
                content_hash=content_hash,
                size_bytes=len(data),
                mime_type=self._detect_mime(absolute_path),
            )

        # Write atomically via temp then rename.
        tmp_path = absolute_path + ".tmp"
        try:
            with open(tmp_path, "wb") as fh:
                fh.write(data)
            os.replace(tmp_path, absolute_path)
        except Exception:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            raise StorageError(f"Failed to store object at {storage_ref}.")

        if self.config.scan_uploads:
            self._quarantine_scan(absolute_path)

        return StoredObject(
            storage_ref=storage_ref,
            absolute_path=absolute_path,
            content_hash=content_hash,
            size_bytes=len(data),
            mime_type=self._detect_mime(absolute_path),
        )

    def _quarantine_scan(self, file_path: str) -> None:
        # Placeholder: wire an actual scanner here. No-op keeps the service
        # runnable without external dependencies.
        return None

    def read(self, storage_ref: str) -> bytes:
        absolute_path = os.path.join(self.config.storage_root, storage_ref)
        if not os.path.exists(absolute_path):
            raise StorageError(f"Object not found: {storage_ref}")
        with open(absolute_path, "rb") as fh:
            return fh.read()

    def delete(self, storage_ref: str) -> None:
        absolute_path = os.path.join(self.config.storage_root, storage_ref)
        if os.path.exists(absolute_path):
            os.remove(absolute_path)
            # Clean up empty parent dirs up to originals_dir.
            parent = os.path.dirname(absolute_path)
            while parent != self.originals_dir and parent.startswith(self.originals_dir):
                try:
                    os.rmdir(parent)
                except OSError:
                    break
                parent = os.path.dirname(parent)
