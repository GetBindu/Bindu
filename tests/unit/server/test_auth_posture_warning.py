"""Startup log line when callers get no per-caller identity.

Only Hydra gives a caller an owner for tasks and contexts. Without it every
caller is anonymous and shares one task/context namespace. The server must
still start (public pay-per-call x402 agents run this way on purpose), but it
has to say so: informational on loopback, a warning on any other bind, where
anonymous list calls are refused unless the operator opts in. mTLS
authenticates the transport but does not change this.

Bindu logs through loguru, which pytest's ``caplog`` does not see, so the
``loguru_records`` fixture adds a temporary loguru sink instead.
"""

from __future__ import annotations

import importlib
import os
import subprocess
import sys
import textwrap
from contextlib import asynccontextmanager
from unittest.mock import Mock

import pytest
from loguru import logger as loguru_logger
from starlette.testclient import TestClient

from bindu.common.models import AgentManifest
from bindu.server.applications import (
    AuthConfigurationError,
    BinduApplication,
    _is_loopback_host,
    _url_for_log,
)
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
    monkeypatch.setattr(app_settings.auth, "allow_anonymous_list", False)
    monkeypatch.setattr(app_settings.mtls, "enabled", False)


def _manifest() -> Mock:
    manifest = Mock(spec=AgentManifest)
    manifest.name = "test-agent"
    manifest.capabilities = {}
    manifest.did_extension = Mock(did="did:bindu:test:agent")
    return manifest


def _posture_records(records: list[dict]) -> list[dict]:
    return [r for r in records if "no per-caller identity" in r["message"].lower()]


def _set_mtls(monkeypatch, mode: str | None) -> None:
    monkeypatch.setattr(app_settings.mtls, "enabled", mode is not None)
    if mode is not None:
        monkeypatch.setattr(app_settings.mtls, "mode", mode)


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
        assert "tasks/list and contexts/list work here" in message
        assert "refused to anonymous callers" in message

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
        assert "tasks/list and contexts/list calls are refused" in message
        assert "AUTH__ALLOW_ANONYMOUS_LIST=true would return" in message
        assert "knows a task or context id" in message
        assert "AUTH__ENABLED=true" in message
        assert "owner identity" in message
        assert "own namespace" not in message
        assert "mTLS" not in message

    def test_public_bind_with_opt_in_says_lists_are_shared(
        self, auth_off, monkeypatch, loguru_records
    ):
        monkeypatch.setattr(app_settings.auth, "allow_anonymous_list", True)
        app = BinduApplication(manifest=_manifest(), url="http://0.0.0.0:3861")

        app._log_auth_posture()

        message = _posture_records(loguru_records)[0]["message"]
        assert "AUTH__ALLOW_ANONYMOUS_LIST=true is set" in message
        assert "return every caller's rows" in message
        assert "are refused" not in message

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


# Each mode's advice, and what happens when the operator follows it.
# (mTLS mode or None for "MTLS__ENABLED=false", advised settings).
ADVICE_BY_MODE = [
    (None, {"auth": True, "mtls_mode": None}),
    ("off", {"auth": True, "mtls_mode": "off"}),
    ("hybrid", {"auth": True, "mtls_mode": "hybrid"}),
    ("mtls", {"auth": True, "mtls_mode": "hybrid"}),
]


class TestAuthPostureAdvice:
    @pytest.mark.parametrize("url", ["http://localhost:3860", "http://0.0.0.0:3861"])
    @pytest.mark.parametrize("mode", [None, "off", "hybrid"])
    def test_advice_is_auth_enabled_when_hydra_can_run(
        self, monkeypatch, loguru_records, mode, url
    ):
        monkeypatch.setattr(app_settings.auth, "enabled", False)
        _set_mtls(monkeypatch, mode)
        app = BinduApplication(manifest=_manifest(), url=url)

        app._log_auth_posture()

        message = _posture_records(loguru_records)[0]["message"]
        assert "Set AUTH__ENABLED=true" in message
        assert "MTLS__MODE=hybrid" not in message

    @pytest.mark.parametrize("url", ["http://localhost:3860", "http://0.0.0.0:3861"])
    def test_advice_in_mtls_mode_names_hybrid(self, monkeypatch, loguru_records, url):
        """mtls mode skips Hydra, so AUTH__ENABLED=true alone would reject
        every call; the advice must switch the mode too."""
        monkeypatch.setattr(app_settings.auth, "enabled", False)
        _set_mtls(monkeypatch, "mtls")
        app = BinduApplication(manifest=_manifest(), url=url)

        app._log_auth_posture()

        message = _posture_records(loguru_records)[0]["message"]
        assert "Set MTLS__MODE=hybrid together with AUTH__ENABLED=true" in message

    @pytest.mark.parametrize(("mode", "advised"), ADVICE_BY_MODE)
    def test_following_the_advice_gives_callers_an_identity(
        self, monkeypatch, loguru_records, mode, advised
    ):
        monkeypatch.setattr(app_settings.auth, "enabled", advised["auth"])
        _set_mtls(monkeypatch, advised["mtls_mode"])

        app = BinduApplication(manifest=_manifest(), url="http://0.0.0.0:3861")
        app._log_auth_posture()

        assert app._caller_identity_active is True
        assert _posture_records(loguru_records) == []


class TestAuthConfigurationErrors:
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

    def test_auth_on_with_mtls_only_mode_raises(self, monkeypatch):
        """mtls mode skips Hydra while AUTH__ENABLED=true makes POST / demand
        a token identity: every call would get 401, so refuse to build it."""
        monkeypatch.setattr(app_settings.auth, "enabled", True)
        _set_mtls(monkeypatch, "mtls")

        with pytest.raises(AuthConfigurationError) as excinfo:
            BinduApplication(manifest=_manifest(), url="http://localhost:3860")

        message = str(excinfo.value)
        assert "MTLS__MODE=mtls" in message
        assert "MTLS__MODE=hybrid with AUTH__ENABLED=true" in message
        assert "cannot serve authenticated A2A calls in this release" in message
        # Turning auth off is not a way out: the cert bootstrap then has no
        # Hydra credentials. The message must not offer it.
        assert "AUTH__ENABLED=false" not in message

    def test_configuration_errors_are_value_errors(self):
        assert issubclass(AuthConfigurationError, ValueError)


class TestBindufyRefusesEarly:
    def test_mtls_mode_with_auth_on_refused_before_side_effects(
        self, monkeypatch, tmp_path
    ):
        """The refusal must come before DID keys, Hydra registration or the
        certificate bootstrap, so a refused start leaves nothing behind."""
        # bindu.penguin re-exports the function under the module's name.
        bindufy_module = importlib.import_module("bindu.penguin.bindufy")

        monkeypatch.setattr(app_settings.auth, "enabled", True)
        _set_mtls(monkeypatch, "mtls")
        did_setup = Mock(side_effect=AssertionError("DID keys created"))
        hydra = Mock(side_effect=AssertionError("Hydra client registered"))
        bootstrap = Mock(side_effect=AssertionError("certificate bootstrapped"))
        monkeypatch.setattr(bindufy_module, "initialize_did_extension", did_setup)
        monkeypatch.setattr(bindufy_module, "_register_in_hydra", hydra)
        monkeypatch.setattr(bindufy_module, "initialize_mtls_extension", bootstrap)

        config = {
            "author": "test@example.com",
            "name": "early-check-agent",
            "description": "configuration check",
            "deployment": {"url": "http://localhost:3860", "expose": True},
            "skills": [],
        }
        with pytest.raises(AuthConfigurationError, match="MTLS__MODE=hybrid"):
            bindufy_module.bindufy(
                config, lambda messages: "ok", run_server=False, key_dir=tmp_path
            )

        did_setup.assert_not_called()
        hydra.assert_not_called()
        bootstrap.assert_not_called()
        assert list(tmp_path.iterdir()) == []


_PLANTED = "PLANTED-SECRET"

_REFUSED_AGENT = textwrap.dedent(
    f"""
    from bindu.penguin.bindufy import bindufy

    config = {{
        "author": "test@example.com",
        "name": "refusal-agent",
        "description": "configuration refusal",
        "deployment": {{"url": "http://localhost:3866", "expose": True}},
        "skills": [],
        "key_password": "{_PLANTED}-key-password",
        "global_webhook_url": "http://127.0.0.1:3869/hook",
        "global_webhook_token": "{_PLANTED}-webhook-token",
    }}
    bindufy(config, lambda messages: "ok")
    """
)


class TestBindufyRefusalExit:
    def test_refusal_exits_with_one_line_and_no_secrets(self, tmp_path):
        """A refused start through real bindufy() must not print a traceback:
        its locals panels would show the config and the environment's
        secrets. It exits non-zero with one line that gives the reason."""
        script = tmp_path / "agent.py"
        script.write_text(_REFUSED_AGENT)
        env = {
            **os.environ,
            "AUTH__ENABLED": "true",
            "MTLS__ENABLED": "true",
            "MTLS__MODE": "mtls",
            # Locals panels on, so a traceback would print the secrets.
            "LOGGING__SHOW_LOCALS": "true",
            "OPENAI_API_KEY": f"{_PLANTED}-model-key",
            # Nothing listens here; nothing must be contacted anyway.
            "HYDRA__ADMIN_URL": "http://127.0.0.1:3869",
            "HYDRA__PUBLIC_URL": "http://127.0.0.1:3869",
        }

        result = subprocess.run(
            [sys.executable, str(script)],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )

        output = result.stdout + result.stderr
        assert result.returncode != 0, output
        assert "refusing to start" in result.stderr, output
        assert "MTLS__MODE=hybrid with AUTH__ENABLED=true" in result.stderr
        assert "Traceback" not in output
        assert _PLANTED not in output
        assert len(output.splitlines()) <= 5, output


class TestUrlInPostureLine:
    def test_plain_url_unchanged(self):
        assert _url_for_log("http://0.0.0.0:3861") == "http://0.0.0.0:3861"
        assert _url_for_log("http://[::1]:3860") == "http://[::1]:3860"

    @pytest.mark.parametrize("bad", ["\n", "\r", "\x1b[31m", "\u2028"])
    def test_control_characters_cannot_forge_lines(self, auth_off, loguru_records, bad):
        url = f"https://agent.example.com{bad}[12:00:00] INFO forged line"
        app = BinduApplication(manifest=_manifest(), url=url)

        app._log_auth_posture()

        message = _posture_records(loguru_records)[0]["message"]
        assert bad not in message
        assert repr(url) in message

    def test_long_url_truncated(self, auth_off, loguru_records):
        url = "https://agent.example.com/" + "a" * 5000
        app = BinduApplication(manifest=_manifest(), url=url)

        app._log_auth_posture()

        message = _posture_records(loguru_records)[0]["message"]
        assert "a" * 5000 not in message
        assert len(message) < 2000

    def test_markup_in_url_is_escaped(self):
        assert _url_for_log("https://x.example.com/[bold]x") == (
            "https://x.example.com/\\[bold]x"
        )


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
