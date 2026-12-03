"""Minimal tests for agent card utilities."""

import json
from unittest.mock import Mock
from uuid import uuid4

import pytest

from bindu.common.models import AgentManifest
from bindu.common.protocol.types import agent_card_ta
from bindu.server.applications import BinduApplication
from bindu.server.endpoints.agent_card import (
    HYDRA_SCHEME_NAME,
    MTLS_SCHEME_NAME,
    _serialize_extension,
    _serialize_extensions,
    create_agent_card,
)
from bindu.settings import app_settings


class TestAgentCardUtilities:
    """Test agent card utility functions."""

    def test_serialize_extension_did_type(self):
        """Test serializing DID extension."""
        mock_ext = Mock()
        mock_ext.did = "bindu:test:agent"
        mock_ext.author = "test@example.com"
        mock_ext.agent_name = "Test Agent"
        mock_ext.agent_id = "test-id"

        result = _serialize_extension(mock_ext)

        assert result is not None
        assert result["uri"] == "did:bindu:test:agent"
        assert result["params"]["author"] == "test@example.com"
        assert result["required"] is False

    def test_serialize_extension_dict_type(self):
        """Test serializing dict extension."""
        ext_dict = {"uri": "https://example.com/ext", "required": True}

        result = _serialize_extension(ext_dict)

        assert result == ext_dict

    def test_serialize_extension_unknown_type(self):
        """Test serializing unknown extension type returns None."""
        result = _serialize_extension("invalid")

        assert result is None

    def test_serialize_extensions_in_place(self):
        """Test serializing extensions list in capabilities."""
        mock_ext = Mock()
        mock_ext.did = "bindu:test"
        mock_ext.author = "test@example.com"
        mock_ext.agent_name = "Test"
        mock_ext.agent_id = "123"

        capabilities = {"extensions": [mock_ext, "invalid"]}

        _serialize_extensions(capabilities)

        assert len(capabilities["extensions"]) == 1
        first_ext = capabilities["extensions"][0]
        assert isinstance(first_ext, dict)
        assert first_ext["uri"] == "did:bindu:test"


# ---------------------------------------------------------------------------
# Security fields: the card lists what a client must present for POST /
# ---------------------------------------------------------------------------


def _manifest() -> Mock:
    manifest = Mock(spec=AgentManifest)
    manifest.id = uuid4()
    manifest.name = "card-agent"
    manifest.description = "test"
    manifest.skills = []
    manifest.private_skills = []
    manifest.capabilities = {}
    manifest.kind = "agent"
    manifest.num_history_sessions = 10
    manifest.extra_data = {}
    manifest.debug_mode = False
    manifest.debug_level = 1
    manifest.monitoring = False
    manifest.telemetry = False
    manifest.agent_trust = {}
    return manifest


def _app(
    monkeypatch,
    *,
    auth: bool,
    mtls_mode: str | None,
    serves_tls: bool = False,
    require_client_cert: bool = True,
) -> BinduApplication:
    monkeypatch.setattr(app_settings.auth, "enabled", auth)
    monkeypatch.setattr(app_settings.mtls, "enabled", mtls_mode is not None)
    monkeypatch.setattr(app_settings.mtls, "require_client_cert", require_client_cert)
    if mtls_mode is not None:
        monkeypatch.setattr(app_settings.mtls, "mode", mtls_mode)
    monkeypatch.setattr(
        app_settings.hydra, "public_url", "https://hydra.test.example.com/"
    )
    # bindufy passes the mTLS extension only when it serves TLS from it.
    return BinduApplication(
        manifest=_manifest(),
        url="http://localhost:3860",
        auth_enabled=auth,
        mtls_extension=Mock() if serves_tls else None,
    )


def _card_json(monkeypatch, **kwargs) -> dict:
    app = _app(monkeypatch, **kwargs)
    return json.loads(agent_card_ta.dump_json(create_agent_card(app), by_alias=True))


class TestAgentCardSecurityFields:
    def test_auth_off_advertises_no_schemes(self, monkeypatch):
        card = _card_json(monkeypatch, auth=False, mtls_mode=None)

        assert "securitySchemes" not in card
        assert "security" not in card

    def test_hydra_on_advertises_oauth2_client_credentials(self, monkeypatch):
        card = _card_json(monkeypatch, auth=True, mtls_mode=None)

        scheme = card["securitySchemes"][HYDRA_SCHEME_NAME]
        assert scheme["type"] == "oauth2"
        assert "Bearer" in scheme["description"]
        flow = scheme["flows"]["clientCredentials"]
        # Trailing slash on public_url must not produce '//oauth2/token'.
        assert flow["tokenUrl"] == "https://hydra.test.example.com/oauth2/token"
        assert {"agent:read", "agent:write"} <= set(flow["scopes"])
        assert card["security"] == [{HYDRA_SCHEME_NAME: []}]

    def test_hybrid_with_required_cert_requires_both(self, monkeypatch):
        """TLS served with a required client cert, plus Hydra: one AND requirement."""
        card = _card_json(monkeypatch, auth=True, mtls_mode="hybrid", serves_tls=True)

        assert card["securitySchemes"][MTLS_SCHEME_NAME]["type"] == "mutualTLS"
        assert card["security"] == [{HYDRA_SCHEME_NAME: [], MTLS_SCHEME_NAME: []}]

    def test_hybrid_with_optional_cert_lists_only_oauth2(self, monkeypatch):
        """MTLS__REQUIRE_CLIENT_CERT=false: the cert is optional, so not listed."""
        card = _card_json(
            monkeypatch,
            auth=True,
            mtls_mode="hybrid",
            serves_tls=True,
            require_client_cert=False,
        )

        assert set(card["securitySchemes"]) == {HYDRA_SCHEME_NAME}
        assert card["security"] == [{HYDRA_SCHEME_NAME: []}]

    def test_hybrid_over_plain_http_lists_only_oauth2(self, monkeypatch):
        """No TLS served: nothing asks for a cert, so mutualTLS is not listed."""
        card = _card_json(monkeypatch, auth=True, mtls_mode="hybrid")

        assert set(card["securitySchemes"]) == {HYDRA_SCHEME_NAME}

    def test_mtls_only_with_auth_on_advertises_nothing(self, monkeypatch):
        """mtls mode skips Hydra while AUTH__ENABLED=true makes POST / demand a
        token: no credential succeeds, so the card lists no scheme at all."""
        card = _card_json(monkeypatch, auth=True, mtls_mode="mtls", serves_tls=True)

        assert "securitySchemes" not in card
        assert "security" not in card

    def test_mtls_only_with_auth_off_lists_the_required_cert(self, monkeypatch):
        """The cert is all a client needs to connect; the request then succeeds."""
        card = _card_json(monkeypatch, auth=False, mtls_mode="mtls", serves_tls=True)

        assert set(card["securitySchemes"]) == {MTLS_SCHEME_NAME}
        assert card["security"] == [{MTLS_SCHEME_NAME: []}]

    @pytest.mark.parametrize("mtls_mode", [None, "off"])
    def test_mtls_off_with_auth_off_advertises_nothing(self, monkeypatch, mtls_mode):
        card = _card_json(monkeypatch, auth=False, mtls_mode=mtls_mode)

        assert "securitySchemes" not in card
        assert "security" not in card

    def test_private_card_carries_the_same_fields(self, monkeypatch):
        from bindu.server.endpoints.private_agent_card import (
            _create_private_agent_card,
        )

        app = _app(monkeypatch, auth=True, mtls_mode="hybrid", serves_tls=True)
        public = json.loads(
            agent_card_ta.dump_json(create_agent_card(app), by_alias=True)
        )
        private = json.loads(
            agent_card_ta.dump_json(_create_private_agent_card(app), by_alias=True)
        )

        assert private["securitySchemes"] == public["securitySchemes"]
        assert private["security"] == public["security"]
