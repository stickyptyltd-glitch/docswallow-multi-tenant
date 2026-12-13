import pytest

from docswallow.connectors import (
    Connector, ConnectorConfig, SyncRun, register_connector, get_connector,
    RetryPolicy,
)


class FakeConnector(Connector):
    source_type = "fake"

    def __init__(self, config, records=None):
        super().__init__(config)
        self.records = records or []
        self.revoked = False
        self.connected = False

    def connect(self):
        self.connected = True
        return True

    def discover(self):
        if self.config.is_revoked:
            raise RuntimeError("revoked")
        return list(self.records)

    def ingest(self, record):
        return record

    def revoke(self):
        self.config.is_revoked = True
        self.revoked = True

    def health_check(self):
        return not self.config.is_revoked


def make_config(**kw):
    base = dict(connector_id="c1", source_type="fake", scopes=["read"], allowlist=["host.example"])
    base.update(kw)
    return ConnectorConfig(**base)


def test_registration():
    c = FakeConnector(make_config())
    register_connector(c)
    assert get_connector("c1") is c


def test_scope_validation():
    c = FakeConnector(make_config(scopes=["read", "write"]))
    assert c.validate_scope("read")
    assert not c.validate_scope("admin")


def test_allowlist_enforcement():
    c = FakeConnector(make_config(allowlist=["host.example"]))
    assert c.host_allowed("host.example")
    assert not c.host_allowed("evil.example")


def test_revocation_blocks_sync():
    c = FakeConnector(make_config())
    register_connector(c)
    c.revoke()
    run = c.run_sync()
    assert run.status == "blocked"
    assert "revoked" in " ".join(run.errors)


def test_sync_run_recording():
    c = FakeConnector(make_config(), records=[1, 2, 3])
    register_connector(c)
    c.connect()
    run = c.run_sync()
    assert run.status == "completed"
    assert run.records_processed == 3
    assert run.started_at is not None
    assert run.completed_at is not None


def test_deletion_propagation_hook():
    c = FakeConnector(make_config())
    c.on_document_deleted("doc-42")
    assert any(e.get("document_id") == "doc-42" for e in c.config.dead_letter_queue)


def test_get_unknown_raises():
    with pytest.raises(KeyError):
        get_connector("nope")
