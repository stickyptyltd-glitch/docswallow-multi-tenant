from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional


@dataclass
class RetryPolicy:
    max_attempts: int = 3
    backoff_seconds: float = 1.0


@dataclass
class ConnectorConfig:
    connector_id: str
    source_type: str
    scopes: list[str] = field(default_factory=list)
    allowlist: list[str] = field(default_factory=list)
    retry_policy: RetryPolicy = field(default_factory=RetryPolicy)
    dead_letter_queue: list[Any] = field(default_factory=list)
    is_revoked: bool = False
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    last_sync: Optional[datetime] = None


@dataclass
class SyncRun:
    connector_id: str
    status: str = "pending"
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    records_processed: int = 0
    errors: list[str] = field(default_factory=list)
    audit_event_id: Optional[str] = None


class Connector(ABC):
    source_type: str = "base"
    scopes: list[str] = []
    allowed_hosts: list[str] = []

    def __init__(self, config: ConnectorConfig):
        self.config = config

    @abstractmethod
    def connect(self) -> bool:
        pass

    @abstractmethod
    def discover(self) -> list[Any]:
        pass

    @abstractmethod
    def ingest(self, record: Any) -> Any:
        pass

    @abstractmethod
    def revoke(self) -> None:
        pass

    @abstractmethod
    def health_check(self) -> bool:
        pass

    def validate_scope(self, scope: str) -> bool:
        return scope in (self.config.scopes or self.scopes)

    def host_allowed(self, host: str) -> bool:
        allow = self.config.allowlist or self.allowed_hosts
        return host in allow

    def is_revoked(self) -> bool:
        return self.config.is_revoked

    def run_sync(self) -> SyncRun:
        if self.config.is_revoked:
            run = SyncRun(connector_id=self.config.connector_id, status="blocked")
            run.errors.append("connector revoked")
            return run
        run = SyncRun(connector_id=self.config.connector_id, status="running", started_at=datetime.now(timezone.utc))
        try:
            records = self.discover()
            for r in records:
                self.ingest(r)
                run.records_processed += 1
            run.status = "completed"
        except Exception as e:
            run.status = "failed"
            run.errors.append(str(e))
        run.completed_at = datetime.now(timezone.utc)
        return run

    def on_document_deleted(self, document_id: str) -> None:
        self.config.dead_letter_queue.append({"action": "revoke", "document_id": document_id})

    def export_state(self) -> dict:
        return {"connector_id": self.config.connector_id, "source_type": self.config.source_type}

    def import_state(self, state: dict) -> None:
        pass

    def resolve_conflict(self, local: Any, remote: Any) -> Any:
        return local


_CONNECTORS: dict[str, Connector] = {}


def register_connector(connector: Connector) -> Connector:
    _CONNECTORS[connector.config.connector_id] = connector
    return connector


def get_connector(connector_id: str) -> Connector:
    if connector_id not in _CONNECTORS:
        raise KeyError(f"unknown connector: {connector_id}")
    return _CONNECTORS[connector_id]


def list_connectors() -> list[Connector]:
    return list(_CONNECTORS.values())


class StorageAdapter(ABC):
    @abstractmethod
    def put(self, key: str, data: bytes) -> str:
        pass

    @abstractmethod
    def get(self, key: str) -> bytes:
        pass

    @abstractmethod
    def delete(self, key: str) -> None:
        pass


class SearchAdapter(ABC):
    @abstractmethod
    def index(self, doc_id: str, text: str) -> None:
        pass

    @abstractmethod
    def search(self, query: str) -> list[str]:
        pass

    @abstractmethod
    def remove(self, doc_id: str) -> None:
        pass
