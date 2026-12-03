"""Startup warning when the A2A server runs without inbound auth (F1).

With auth off every caller is anonymous and shares one task/context
namespace. The server must still start (public pay-per-call x402 agents run
this way on purpose), but it has to say so: informational on loopback, a
warning on any other bind.

Bindu logs through loguru, which pytest's ``caplog`` does not see, so the
``loguru_records`` fixture adds a temporary loguru sink instead.
"""

from __future__ import annotations

from unittest.mock import Mock

import pytest
from loguru import logger as loguru_logger
from starlette.testclient import TestClient

from bindu.common.models import AgentManifest
from bindu.server.applications import BinduApplication, _is_loopback_host
from bindu.settings import app_settings


@pytest.fixture
def loguru_records():
    records: list[dict] = []
    sink_id = loguru_logger.add(
        lambda message: records.append(message.record), level="DEBUG"
    )
    yield records
    loguru_logger.remove(sink_id)


@pytest.fixture
def auth_off(monkeypatch):
    monkeypatch.setattr(app_settings.auth, "enabled", False)
    monkeypatch.setattr(app_settings.mtls, "enabled", False)


def _manifest() -> Mock:
    manifest = Mock(spec=AgentManifest)
    manifest.name = "test-agent"
    manifest.capabilities = {}
    manifest.did_extension = Mock(did="did:bindu:test:agent")
    return manifest


def _posture_records(records: list[dict]) -> list[dict]:
    return [r for r in records if "authentication is off" in r["message"].lower()]


class TestIsLoopbackHost:
    @pytest.mark.parametrize(
        "host", ["localhost", "LOCALHOST", "agent.localhost", "127.0.0.1", "::1"]
    )
    def test_loopback(self, host):
        assert _is_loopback_host(host) is True

    @pytest.mark.parametrize(
        "host", ["0.0.0.0", "::", "10.0.0.5", "agent.example.com", "", None]
    )
    def test_not_loopback(self, host):
        assert _is_loopback_host(host) is False


class TestAuthPostureWarning:
    def test_loopback_bind_logs_info_not_warning(self, auth_off, loguru_records):
        """F-S1: auth off on loopback -> one informational line."""
        app = BinduApplication(manifest=_manifest(), url="http://localhost:3860")

        app._log_auth_posture()

        posture = _posture_records(loguru_records)
        assert len(posture) == 1
        assert posture[0]["level"].name == "INFO"
        assert "loopback" in posture[0]["message"]

    @pytest.mark.parametrize(
        "url", ["http://0.0.0.0:3861", "https://agent.example.com", "http://[::]:3861"]
    )
    def test_public_bind_logs_loud_warning(self, auth_off, loguru_records, url):
        """F-S2: auth off beyond loopback -> a warning that names the risk."""
        app = BinduApplication(manifest=_manifest(), url=url)

        app._log_auth_posture()

        posture = _posture_records(loguru_records)
        assert len(posture) == 1
        record = posture[0]
        assert record["level"].name == "WARNING"
        message = record["message"]
        assert "SECURITY" in message
        assert "tasks/list" in message and "contexts/list" in message
        assert "AUTH__ENABLED=true" in message

    def test_tunnel_url_assigned_after_init_counts(self, auth_off, loguru_records):
        """bindufy swaps app.url to the tunnel URL after construction; the
        loopback bind is then public, so the warning must be the loud one."""
        app = BinduApplication(manifest=_manifest(), url="http://localhost:3860")
        app.url = "https://abc123.tunnel.example.com"

        app._log_auth_posture()

        posture = _posture_records(loguru_records)
        assert [r["level"].name for r in posture] == ["WARNING"]

    def test_logged_only_once(self, auth_off, loguru_records):
        app = BinduApplication(manifest=_manifest(), url="http://0.0.0.0:3861")

        app._log_auth_posture()
        app._log_auth_posture()

        assert len(_posture_records(loguru_records)) == 1

    def test_no_line_when_hydra_auth_on(self, monkeypatch, loguru_records):
        monkeypatch.setattr(app_settings.auth, "enabled", True)
        monkeypatch.setattr(app_settings.mtls, "enabled", False)
        app = BinduApplication(manifest=_manifest(), url="http://0.0.0.0:3861")

        app._log_auth_posture()

        assert app._hydra_auth_active is True
        assert _posture_records(loguru_records) == []

    def test_no_line_when_mtls_only(self, monkeypatch, loguru_records):
        monkeypatch.setattr(app_settings.auth, "enabled", False)
        monkeypatch.setattr(app_settings.mtls, "enabled", True)
        monkeypatch.setattr(app_settings.mtls, "mode", "mtls")
        app = BinduApplication(manifest=_manifest(), url="http://0.0.0.0:3861")

        app._log_auth_posture()

        assert app._mtls_auth_active is True
        assert app._hydra_auth_active is False
        assert _posture_records(loguru_records) == []

    def test_mtls_mode_off_counts_as_no_auth(self, monkeypatch, loguru_records):
        monkeypatch.setattr(app_settings.auth, "enabled", False)
        monkeypatch.setattr(app_settings.mtls, "enabled", True)
        monkeypatch.setattr(app_settings.mtls, "mode", "off")
        app = BinduApplication(manifest=_manifest(), url="http://0.0.0.0:3861")

        app._log_auth_posture()

        assert [r["level"].name for r in _posture_records(loguru_records)] == [
            "WARNING"
        ]


class TestServerStillStarts:
    @pytest.mark.parametrize(
        ("url", "level"),
        [("http://localhost:3860", "INFO"), ("http://0.0.0.0:3861", "WARNING")],
    )
    def test_lifespan_logs_and_serves(self, auth_off, loguru_records, url, level):
        """F-S1/F-S2: the lifespan emits the line and the server keeps serving."""
        app = BinduApplication(manifest=_manifest(), url=url)

        with TestClient(app) as client:
            response = client.get("/health")

        assert response.status_code == 200
        assert [r["level"].name for r in _posture_records(loguru_records)] == [level]
