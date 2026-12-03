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
# Security fields (F2): the card advertises exactly the auth the app installed
# ---------------------------------------------------------------------------


def _manifest() -> Mock:
    manifest = Mock(spec=AgentManifest)
    manifest.id = uuid4()
    manifest.name = "card-agent"
    manifest.description = "test"
    manifest.skills = []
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


def _card_json(monkeypatch, *, auth: bool, mtls_mode: str | None) -> dict:
    monkeypatch.setattr(app_settings.auth, "enabled", auth)
    monkeypatch.setattr(app_settings.mtls, "enabled", mtls_mode is not None)
    if mtls_mode is not None:
        monkeypatch.setattr(app_settings.mtls, "mode", mtls_mode)
    monkeypatch.setattr(
        app_settings.hydra, "public_url", "https://hydra.test.example.com/"
    )
    app = BinduApplication(manifest=_manifest(), url="http://localhost:3860")
    return json.loads(agent_card_ta.dump_json(create_agent_card(app), by_alias=True))


class TestAgentCardSecurityFields:
    def test_auth_off_advertises_no_schemes(self, monkeypatch):
        """F-S4: auth off -> no securitySchemes / security (accurate)."""
        card = _card_json(monkeypatch, auth=False, mtls_mode=None)

        assert "securitySchemes" not in card
        assert "security" not in card

    def test_hydra_on_advertises_oauth2_client_credentials(self, monkeypatch):
        """F-S3: auth on -> OAuth2 scheme with the Hydra token URL."""
        card = _card_json(monkeypatch, auth=True, mtls_mode=None)

        scheme = card["securitySchemes"][HYDRA_SCHEME_NAME]
        assert scheme["type"] == "oauth2"
        assert "Bearer" in scheme["description"]
        flow = scheme["flows"]["clientCredentials"]
        # Trailing slash on public_url must not produce '//oauth2/token'.
        assert flow["tokenUrl"] == "https://hydra.test.example.com/oauth2/token"
        assert {"agent:read", "agent:write"} <= set(flow["scopes"])
        assert card["security"] == [{HYDRA_SCHEME_NAME: []}]

    def test_hybrid_mtls_requires_both(self, monkeypatch):
        """Hybrid mode runs Hydra and mTLS: one requirement object (AND)."""
        card = _card_json(monkeypatch, auth=True, mtls_mode="hybrid")

        assert card["securitySchemes"][MTLS_SCHEME_NAME]["type"] == "mutualTLS"
        assert card["security"] == [{HYDRA_SCHEME_NAME: [], MTLS_SCHEME_NAME: []}]

    def test_mtls_only_advertises_only_mtls(self, monkeypatch):
        """mtls-only mode skips Hydra, so the card must not ask for a token."""
        card = _card_json(monkeypatch, auth=True, mtls_mode="mtls")

        assert set(card["securitySchemes"]) == {MTLS_SCHEME_NAME}
        assert card["security"] == [{MTLS_SCHEME_NAME: []}]

    @pytest.mark.parametrize("mtls_mode", [None, "off"])
    def test_mtls_off_with_auth_off_advertises_nothing(self, monkeypatch, mtls_mode):
        card = _card_json(monkeypatch, auth=False, mtls_mode=mtls_mode)

        assert "securitySchemes" not in card
        assert "security" not in card
