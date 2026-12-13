"""DocSwallow document ingestion service."""

from .config import DocSwallowConfig, load_config
from .exceptions import (
    AuthorizationError,
    DocSwallowError,
    IngestionError,
    NotFoundError,
    StorageError,
    ValidationError,
)
from .ingestion import bootstrap_database
from .models import Base, init_db
from .parsers import IngestionResult, get_parser, parser_names, run_parser
from .service import DocSwallowService, UploadResult
from .storage import Storage, StoredObject

# Import concrete parsers so they self-register with the parser registry.
from . import parsers_ocr  # noqa: F401
from . import parsers_pdf  # noqa: F401
from . import parsers_txtmd  # noqa: F401

__all__ = [
    "DocSwallowConfig",
    "load_config",
    "DocSwallowService",
    "UploadResult",
    "Storage",
    "StoredObject",
    "IngestionResult",
    "get_parser",
    "parser_names",
    "run_parser",
    "bootstrap_database",
    "Base",
    "init_db",
    "DocSwallowError",
    "ValidationError",
    "StorageError",
    "IngestionError",
    "NotFoundError",
    "AuthorizationError",
]
