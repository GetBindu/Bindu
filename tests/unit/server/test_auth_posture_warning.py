"""Startup log line when callers get no per-caller identity.

Only Hydra gives a caller an owner for tasks and contexts. Without it every
caller is anonymous and shares one task/context namespace. The server must
still start (public pay-per-call x402 agents run this way on purpose), but it
has to say so: informational on loopback, a warning on any other bind. mTLS
authenticates the transport but does not change this.

Bindu logs through loguru, which pytest's ``caplog`` does not see, so the
``loguru_records`` fixture adds a temporary loguru sink instead.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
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
    markers = ("no per-caller identity", "skips the hydra middleware")
    return [r for r in records if any(m in r["message"].lower() for m in markers)]


def _levels(records: list[dict]) -> list[str]:
    return [r["level"].name for r in _posture_records(records)]


class TestIsLoopbackHost:
    @pytest.mark.parametrize("host", ["localhost", "LOCALHOST", "127.0.0.1", "::1"])
    def test_loopback(self, host):
        assert _is_loopback_host(host) is True

    @pytest.mark.parametrize(
        "host",
        ["0.0.0.0", "::", "10.0.0.5", "agent.example.com", "agent.localhost", "", None],
    )
    def test_not_loopback(self, host):
        assert _is_loopback_host(host) is False


class TestAuthPostureLine:
    def test_loopback_bind_logs_info_without_promising_safety(
        self, auth_off, loguru_records
    ):
        app = BinduApplication(manifest=_manifest(), url="http://localhost:3860")

        app._log_auth_posture()

        posture = _posture_records(loguru_records)
        assert len(posture) == 1
        assert posture[0]["level"].name == "INFO"
        message = posture[0]["message"]
        assert "loopback" in message
        assert "not a security boundary" in message
        assert "web page" in message
        assert "ngrok" in message and "ssh -R" in message
        assert "fine" not in message.lower()

    @pytest.mark.parametrize(
        "url", ["http://0.0.0.0:3861", "https://agent.example.com", "http://[::]:3861"]
    )
    def test_public_bind_logs_loud_warning(self, auth_off, loguru_records, url):
        app = BinduApplication(manifest=_manifest(), url=url)

        app._log_auth_posture()

        posture = _posture_records(loguru_records)
        assert len(posture) == 1
        record = posture[0]
        assert record["level"].name == "WARNING"
        message = record["message"]
        assert "SECURITY" in message
        assert "no per-caller identity" in message
        assert "tasks/list" in message and "contexts/list" in message
        assert "AUTH__ENABLED=true" in message
        assert "mTLS" not in message

    def test_malformed_url_logs_loud_warning(self, auth_off, loguru_records):
        """urlparse raises on 'http://[::1'; that must not break startup."""
        app = BinduApplication(manifest=_manifest(), url="http://[::1")

        app._log_auth_posture()

        assert _levels(loguru_records) == ["WARNING"]

    def test_tunnel_url_assigned_after_init_counts(self, auth_off, loguru_records):
        """bindufy swaps app.url to the tunnel URL after construction; the
        loopback bind is then public, so the warning must be the loud one."""
        app = BinduApplication(manifest=_manifest(), url="http://localhost:3860")
        app.url = "https://abc123.tunnel.example.com"

        app._log_auth_posture()

        assert _levels(loguru_records) == ["WARNING"]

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

    @pytest.mark.parametrize("mode", ["mtls", "hybrid"])
    def test_mtls_without_hydra_still_warns(self, monkeypatch, loguru_records, mode):
        """mTLS authenticates the transport, but the peer DID never becomes the
        task owner, so callers are still anonymous to each other."""
        monkeypatch.setattr(app_settings.auth, "enabled", False)
        monkeypatch.setattr(app_settings.mtls, "enabled", True)
        monkeypatch.setattr(app_settings.mtls, "mode", mode)
        app = BinduApplication(manifest=_manifest(), url="http://0.0.0.0:3861")

        app._log_auth_posture()

        assert app._mtls_auth_active is True
        assert app._hydra_auth_active is False
        posture = _posture_records(loguru_records)
        assert [r["level"].name for r in posture] == ["WARNING"]
        message = posture[0]["message"]
        assert "no per-caller identity" in message
        assert "authenticates the transport" in message
        assert "does not separate callers' tasks" in message

    def test_mtls_on_loopback_still_logs_info(self, monkeypatch, loguru_records):
        monkeypatch.setattr(app_settings.auth, "enabled", False)
        monkeypatch.setattr(app_settings.mtls, "enabled", True)
        monkeypatch.setattr(app_settings.mtls, "mode", "mtls")
        app = BinduApplication(manifest=_manifest(), url="http://127.0.0.1:3860")

        app._log_auth_posture()

        posture = _posture_records(loguru_records)
        assert [r["level"].name for r in posture] == ["INFO"]
        assert "authenticates the transport" in posture[0]["message"]

    def test_mtls_mode_off_counts_as_no_auth(self, monkeypatch, loguru_records):
        monkeypatch.setattr(app_settings.auth, "enabled", False)
        monkeypatch.setattr(app_settings.mtls, "enabled", True)
        monkeypatch.setattr(app_settings.mtls, "mode", "off")
        app = BinduApplication(manifest=_manifest(), url="http://0.0.0.0:3861")

        app._log_auth_posture()

        assert _levels(loguru_records) == ["WARNING"]

    def test_mtls_only_mode_with_auth_on_warns_every_call_is_rejected(
        self, monkeypatch, loguru_records
    ):
        """AUTH__ENABLED=true + MTLS__MODE=mtls skips Hydra, so POST / can
        never see a token identity and answers 401 to everyone."""
        monkeypatch.setattr(app_settings.auth, "enabled", True)
        monkeypatch.setattr(app_settings.mtls, "enabled", True)
        monkeypatch.setattr(app_settings.mtls, "mode", "mtls")
        app = BinduApplication(manifest=_manifest(), url="http://0.0.0.0:3861")

        app._log_auth_posture()

        posture = _posture_records(loguru_records)
        assert [r["level"].name for r in posture] == ["WARNING"]
        assert "401" in posture[0]["message"]


class TestAuthEnabledArgumentMismatch:
    def test_auth_enabled_without_settings_raises(self, auth_off):
        """Hydra would check tokens, but the A2A endpoint would still treat
        every caller as anonymous; refuse to build that app."""
        with pytest.raises(ValueError, match="AUTH__ENABLED=true"):
            BinduApplication(
                manifest=_manifest(), url="http://localhost:3860", auth_enabled=True
            )

    def test_auth_enabled_with_settings_builds(self, monkeypatch):
        monkeypatch.setattr(app_settings.auth, "enabled", True)
        monkeypatch.setattr(app_settings.mtls, "enabled", False)

        app = BinduApplication(
            manifest=_manifest(), url="http://localhost:3860", auth_enabled=True
        )

        assert app._hydra_auth_active is True


class TestServerStillStarts:
    @pytest.mark.parametrize(
        ("url", "level"),
        [("http://localhost:3860", "INFO"), ("http://0.0.0.0:3861", "WARNING")],
    )
    def test_lifespan_logs_and_serves(self, auth_off, loguru_records, url, level):
        app = BinduApplication(manifest=_manifest(), url=url)

        with TestClient(app) as client:
            response = client.get("/health")

        assert response.status_code == 200
        assert _levels(loguru_records) == [level]

    def test_custom_lifespan_still_logs(self, auth_off, loguru_records):
        """A caller-supplied lifespan replaces the default one; the posture
        line must still be logged, once, and the custom lifespan must run."""
        ran: list[str] = []

        @asynccontextmanager
        async def custom_lifespan(app):
            ran.append("startup")
            yield
            ran.append("shutdown")

        app = BinduApplication(
            manifest=_manifest(), url="http://0.0.0.0:3861", lifespan=custom_lifespan
        )

        with TestClient(app):
            pass

        assert ran == ["startup", "shutdown"]
        assert _levels(loguru_records) == ["WARNING"]
