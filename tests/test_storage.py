"""Tests for DocSwallow storage layer."""

from __future__ import annotations

import os

import pytest

from docswallow.exceptions import StorageError, ValidationError
from docswallow.storage import Storage


def test_store_valid_txt(tmp_path, config):
    storage = Storage(config)
    src = tmp_path / "hello.txt"
    src.write_text("hello world\n", encoding="utf-8")

    stored = storage.store(str(src), "hello.txt", actor="alice")

    assert stored.size_bytes == 12
    assert stored.content_hash is not None
    assert stored.mime_type == "text/plain"
    assert os.path.exists(stored.absolute_path)
    assert storage.read(stored.storage_ref) == b"hello world\n"


def test_store_duplicate_is_idempotent(tmp_path, config):
    storage = Storage(config)
    src = tmp_path / "dup.txt"
    src.write_text("identical bytes\n", encoding="utf-8")

    first = storage.store(str(src), "dup.txt", actor="alice")
    second = storage.store(str(src), "dup.txt", actor="bob")

    assert first.storage_ref == second.storage_ref
    assert first.absolute_path == second.absolute_path
    assert first.content_hash == second.content_hash


def test_store_rejects_bad_extension(tmp_path, config):
    storage = Storage(config)
    src = tmp_path / "bad.exe"
    src.write_text("not allowed\n", encoding="utf-8")

    with pytest.raises(ValidationError):
        storage.store(str(src), "bad.exe", actor="alice")


def test_store_rejects_bad_signature(tmp_path, config):
    storage = Storage(config)
    # Rename a binary-ish file to .txt but content isn't text/plain per magic.
    src = tmp_path / "trick.txt"
    src.write_bytes(b"\x89PNG\r\n\x1a\nfake", )

    with pytest.raises(ValidationError):
        storage.store(str(src), "trick.txt", actor="alice")


def test_store_rejects_empty_file(tmp_path, config):
    storage = Storage(config)
    src = tmp_path / "empty.txt"
    src.write_text("", encoding="utf-8")

    with pytest.raises(ValidationError):
        storage.store(str(src), "empty.txt", actor="alice")


def test_read_missing_raises(config):
    storage = Storage(config)
    with pytest.raises(StorageError):
        storage.read("originals/does/not/exist")
