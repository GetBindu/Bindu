"""Security tests for gRPC registration hardening (GHSA-cppq-53fg-28gf).

Scenario IDs (B-S1 ... B-S12) refer to the remediation workplan. Each test
says which scenario it covers.
"""

from __future__ import annotations

import json
import os
import socket
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, cast
from unittest.mock import MagicMock, patch

import grpc
import pytest
from loguru import logger as loguru_logger

from bindu.extensions.did.did_agent_extension import (
    DIDAgentExtension,
    ensure_sdk_key_dir_contained,
)
from bindu.grpc.auth import (
    BearerTokenInterceptor,
    InsecureGrpcBindError,
    check_bind_policy,
    is_loopback_host,
)
from bindu.grpc.generated import agent_handler_pb2, agent_handler_pb2_grpc
from bindu.grpc.registry import AgentRegistry
from bindu.grpc.server import start_grpc_server
from bindu.grpc.service import (
    BinduServiceImpl,
    _expected_agent_id,
    resolve_agent_key_dir,
)
from bindu.settings import GrpcSettings, app_settings

TOKEN = "s3cr3t-test-token-6f1d2a"  # pragma: allowlist secret


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _fake_manifest(config: dict[str, Any]) -> MagicMock:
    manifest = MagicMock()
    manifest.id = _expected_agent_id(config)
    manifest.url = "http://localhost:3821"
    manifest.did_extension.did = f"did:bindu:test:{config.get('name')}"
    return manifest


def _fake_bindufy_core(**kwargs: Any) -> MagicMock:
    return _fake_manifest(kwargs["config"])


def _register_request(
    name: Any = "agent",
    author: str = "owner@example.com",
    callback: str = "localhost:50052",
    **extra: Any,
) -> agent_handler_pb2.RegisterAgentRequest:
    config = {"author": author, "name": name, **extra}
    return agent_handler_pb2.RegisterAgentRequest(
        config_json=json.dumps(config),
        grpc_callback_address=callback,
    )


@pytest.fixture
def workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Run in an isolated cwd two levels deep, so ``../..`` stays in tmp_path."""
    cwd = tmp_path / "core" / "cwd"
    cwd.mkdir(parents=True)
    monkeypatch.chdir(cwd)
    return cwd


@pytest.fixture
def log_lines() -> Iterator[list[str]]:
    """Capture every loguru message emitted during the test."""
    lines: list[str] = []
    sink_id = loguru_logger.add(lambda m: lines.append(str(m)), level="DEBUG")
    yield lines
    loguru_logger.remove(sink_id)


@pytest.fixture
def token_server() -> Iterator[tuple[grpc.Server, int, AgentRegistry]]:
    """A real gRPC core on loopback that requires TOKEN."""
    registry = AgentRegistry()
    port = _free_port()
    server = start_grpc_server(
        registry=registry, host="127.0.0.1", port=port, token=TOKEN
    )
    yield server, port, registry
    server.stop(grace=None)


def _stub(port: int) -> tuple[grpc.Channel, Any]:
    channel = grpc.insecure_channel(f"127.0.0.1:{port}")
    return channel, agent_handler_pb2_grpc.BinduServiceStub(channel)


def _auth(token: str = TOKEN) -> list[tuple[str, str]]:
    return [("authorization", f"Bearer {token}")]


# ---------------------------------------------------------------------------
# B1 / B-S1 / B-S2: bind policy
# ---------------------------------------------------------------------------


class TestBindPolicy:
    """Loopback by default; off loopback needs a token or a loud opt-out."""

    def test_default_host_is_loopback(
        self, workdir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """B-S1: a fresh GrpcSettings binds 127.0.0.1, not 0.0.0.0."""
        monkeypatch.delenv("GRPC__HOST", raising=False)
        settings = GrpcSettings()
        assert settings.host == "127.0.0.1"
        assert is_loopback_host(settings.host)

    def test_default_bind_address_is_loopback(self) -> None:
        """B-S1: start_grpc_server with defaults binds the loopback address."""
        fake_server = MagicMock()
        with (
            patch("bindu.grpc.server.grpc.server", return_value=fake_server),
            patch.object(app_settings.grpc, "host", "127.0.0.1"),
            patch.object(app_settings.grpc, "token", None),
        ):
            start_grpc_server(port=3825)
        fake_server.add_insecure_port.assert_called_once_with("127.0.0.1:3825")

    def test_default_bind_unreachable_from_lan_address(self) -> None:
        """B-S1: a loopback-bound core does not answer on the host's LAN IP."""
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("192.0.2.1", 9))  # TEST-NET-1; no packet is sent
                lan_ip = s.getsockname()[0]
        except OSError:
            pytest.skip("no non-loopback interface available")
        if is_loopback_host(lan_ip):
            pytest.skip("no non-loopback interface available")

        port = _free_port()
        server = start_grpc_server(
            registry=AgentRegistry(), host="127.0.0.1", port=port
        )
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.settimeout(1)
                assert probe.connect_ex((lan_ip, port)) != 0
        finally:
            server.stop(grace=None)

    @pytest.mark.parametrize(
        "host,expected",
        [
            ("127.0.0.1", True),
            ("127.1.2.3", True),
            ("localhost", True),
            ("::1", True),
            ("[::1]", True),
            ("0.0.0.0", False),
            ("::", False),
            ("192.168.1.10", False),
            ("example.com", False),
            ("", False),
        ],
    )
    def test_is_loopback_host(self, host: str, expected: bool) -> None:
        """Only loopback addresses count as loopback."""
        assert is_loopback_host(host) is expected

    def test_non_loopback_without_token_refuses_to_start(self) -> None:
        """B-S2: 0.0.0.0 with no token raises before any socket is opened."""
        port = _free_port()
        with patch("bindu.grpc.server.grpc.server") as grpc_server:
            with pytest.raises(InsecureGrpcBindError, match="GRPC__TOKEN"):
                start_grpc_server(
                    host="0.0.0.0", port=port, token=None, allow_insecure=False
                )
        grpc_server.assert_not_called()

    def test_non_loopback_with_opt_out_warns_loudly(self, log_lines: list[str]) -> None:
        """B-S2: GRPC__ALLOW_INSECURE=1 starts anyway, with a loud warning."""
        check_bind_policy("0.0.0.0", token=None, allow_insecure=True)
        assert any("INSECURE" in line and "0.0.0.0" in line for line in log_lines)

    def test_allow_insecure_env_var_parses(
        self, workdir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """B-S2: GRPC__ALLOW_INSECURE=1 and GRPC__TOKEN are read from the env."""
        monkeypatch.setenv("GRPC__ALLOW_INSECURE", "1")
        monkeypatch.setenv("GRPC__TOKEN", TOKEN)
        settings = GrpcSettings()
        assert settings.allow_insecure is True
        assert settings.token == TOKEN

    def test_non_loopback_with_token_is_allowed(self) -> None:
        """B-S2: a token makes a non-loopback bind acceptable."""
        check_bind_policy("0.0.0.0", token=TOKEN, allow_insecure=False)

    def test_loopback_without_token_is_allowed(self) -> None:
        """B-S10: loopback stays token-optional so old SDKs keep working."""
        check_bind_policy("127.0.0.1", token=None, allow_insecure=False)

    def test_cli_exits_instead_of_binding_insecurely(self) -> None:
        """B-S2: `bindu serve --grpc` exits with code 2 on an unsafe bind."""
        from bindu.cli import _handle_serve

        args = MagicMock(script=None, grpc=True, grpc_port=_free_port())
        with (
            patch.object(app_settings.grpc, "host", "0.0.0.0"),
            patch.object(app_settings.grpc, "token", None),
            patch.object(app_settings.grpc, "allow_insecure", False),
            pytest.raises(SystemExit) as exc,
        ):
            _handle_serve(args)
        assert exc.value.code == 2


# ---------------------------------------------------------------------------
# B3 / B-S3 / B-S8 / B-S10 / B-S11: bearer token on every RPC
# ---------------------------------------------------------------------------


class TestBearerToken:
    """With a token configured, every BinduService RPC requires it."""

    @pytest.mark.parametrize(
        "metadata",
        [
            None,
            [("authorization", "Bearer wrong-token")],
            [("authorization", TOKEN)],  # missing "Bearer " prefix
            [("authorization", f"Bearer {TOKEN}x")],
            [("x-other", f"Bearer {TOKEN}")],
        ],
        ids=["none", "wrong", "no-prefix", "suffix", "wrong-key"],
    )
    def test_all_rpcs_reject_bad_or_missing_token(
        self, token_server: Any, metadata: Any
    ) -> None:
        """B-S3/B-S8/B-S11: no or wrong token -> UNAUTHENTICATED on all three."""
        _server, port, registry = token_server
        victim = MagicMock()
        registry.register("victim-id", "localhost:50052", victim, name="victim")
        channel, stub = _stub(port)
        calls = [
            lambda: stub.RegisterAgent(_register_request(), metadata=metadata),
            lambda: stub.Heartbeat(
                agent_handler_pb2.HeartbeatRequest(agent_id="victim-id"),
                metadata=metadata,
            ),
            lambda: stub.UnregisterAgent(
                agent_handler_pb2.UnregisterAgentRequest(agent_id="victim-id"),
                metadata=metadata,
            ),
        ]
        with patch("bindu.penguin.bindufy._bindufy_core") as core:
            for call in calls:
                with pytest.raises(grpc.RpcError) as exc:
                    call()
                status = cast(grpc.Call, exc.value).code()
                assert status == grpc.StatusCode.UNAUTHENTICATED
            core.assert_not_called()
        channel.close()
        # B-S8: the live agent survived the unauthenticated unregister.
        assert registry.get("victim-id") is not None

    def test_all_rpcs_accept_correct_token(self, token_server: Any) -> None:
        """B-S10 (new SDK -> new core): the right token passes on all three."""
        _server, port, registry = token_server
        channel, stub = _stub(port)
        with patch(
            "bindu.penguin.bindufy._bindufy_core", side_effect=_fake_bindufy_core
        ):
            reg = stub.RegisterAgent(_register_request(name="ok"), metadata=_auth())
        assert reg.success is True
        hb = stub.Heartbeat(
            agent_handler_pb2.HeartbeatRequest(agent_id=reg.agent_id),
            metadata=_auth(),
        )
        assert hb.acknowledged is True
        un = stub.UnregisterAgent(
            agent_handler_pb2.UnregisterAgentRequest(agent_id=reg.agent_id),
            metadata=_auth(),
        )
        assert un.success is True
        channel.close()

    def test_old_sdk_new_core_on_loopback_without_token(self) -> None:
        """B-S10 (old SDK -> new core): no token configured, no metadata sent."""
        registry = AgentRegistry()
        port = _free_port()
        server = start_grpc_server(
            registry=registry, host="127.0.0.1", port=port, token=None
        )
        channel, stub = _stub(port)
        try:
            with patch(
                "bindu.penguin.bindufy._bindufy_core", side_effect=_fake_bindufy_core
            ):
                reg = stub.RegisterAgent(_register_request(name="legacy"))
            assert reg.success is True
            assert stub.Heartbeat(
                agent_handler_pb2.HeartbeatRequest(agent_id=reg.agent_id)
            ).acknowledged
        finally:
            channel.close()
            server.stop(grace=None)

    def test_new_sdk_old_core_ignores_metadata(self) -> None:
        """B-S10 (new SDK -> old core): an interceptor-less core accepts the header.

        The old core is BinduService with no interceptor, exactly as it was
        wired before this fix; it never reads metadata.
        """
        from concurrent import futures

        registry = AgentRegistry()
        old_core = grpc.server(futures.ThreadPoolExecutor(max_workers=2))
        agent_handler_pb2_grpc.add_BinduServiceServicer_to_server(
            BinduServiceImpl(registry), old_core
        )
        port = old_core.add_insecure_port("127.0.0.1:0")
        old_core.start()
        channel, stub = _stub(port)
        try:
            registry.register("a", "localhost:1", MagicMock())
            hb = stub.Heartbeat(
                agent_handler_pb2.HeartbeatRequest(agent_id="a"), metadata=_auth()
            )
            assert hb.acknowledged is True
        finally:
            channel.close()
            old_core.stop(grace=None)

    def test_interceptor_needs_a_token(self) -> None:
        """An empty token would make every call 'authorized'; refuse it."""
        with pytest.raises(ValueError):
            BearerTokenInterceptor("")


# ---------------------------------------------------------------------------
# B2 / B-S4 / B-S5 / B-S9: name validation and containment
# ---------------------------------------------------------------------------

BAD_NAMES = [
    "../../escaped",
    "../escaped",
    "a/b",
    "..",
    ".",
    "a\x00b",
    "/etc/passwd",
    "/tmp/escaped",
    "a\\b",
    "..\\..\\escaped",
    "",
    "   ",
    "x" * 129,
    123,
    ["list"],
    None,
]


class TestNameValidation:
    """The agent name must be exactly one folder under .bindu/agents."""

    @pytest.mark.parametrize("name", BAD_NAMES, ids=repr)
    def test_bad_names_rejected_before_any_mkdir(
        self, workdir: Path, name: Any
    ) -> None:
        """B-S4: traversal, separators, NUL, absolute paths -> INVALID_ARGUMENT."""
        tmp_root = workdir.parent.parent
        before = sorted(p for p in tmp_root.rglob("*"))
        service = BinduServiceImpl(AgentRegistry())
        context = MagicMock()

        with patch("bindu.penguin.bindufy._bindufy_core") as core:
            response = service.RegisterAgent(_register_request(name=name), context)

        assert response.success is False
        context.set_code.assert_called_once_with(grpc.StatusCode.INVALID_ARGUMENT)
        core.assert_not_called()
        # Nothing created anywhere: not in cwd, not above it.
        assert sorted(p for p in tmp_root.rglob("*")) == before
        assert not (tmp_root / "escaped").exists()
        assert not (workdir / ".bindu").exists()

    def test_max_length_name_is_accepted(self, workdir: Path) -> None:
        """Exactly 128 characters is still fine."""
        assert resolve_agent_key_dir("x" * 128) == Path(".bindu/agents/" + "x" * 128)

    def test_symlink_inside_agents_dir_is_rejected(self, workdir: Path) -> None:
        """B-S5: .bindu/agents/<name> -> outside is caught by resolve()."""
        outside = workdir.parent / "outside"
        outside.mkdir()
        agents = workdir / ".bindu" / "agents"
        agents.mkdir(parents=True)
        (agents / "link").symlink_to(outside, target_is_directory=True)

        service = BinduServiceImpl(AgentRegistry())
        context = MagicMock()
        with patch("bindu.penguin.bindufy._bindufy_core") as core:
            response = service.RegisterAgent(_register_request(name="link"), context)

        assert response.success is False
        context.set_code.assert_called_once_with(grpc.StatusCode.INVALID_ARGUMENT)
        core.assert_not_called()
        assert list(outside.iterdir()) == []

    def test_key_writer_refuses_symlinked_pki_dir(self, workdir: Path) -> None:
        """B-S5 (writer): a symlinked <name>/.bindu escaping the root is refused."""
        outside = workdir.parent / "outside-keys"
        outside.mkdir()
        agent_dir = workdir / ".bindu" / "agents" / "victim"
        agent_dir.mkdir(parents=True)
        (agent_dir / ".bindu").symlink_to(outside, target_is_directory=True)

        ext = DIDAgentExtension(
            recreate_keys=True,
            key_dir=Path(".bindu/agents/victim/.bindu"),
            author="a@example.com",
            agent_name="victim",
            agent_id="00000000-0000-0000-0000-000000000001",
        )
        with pytest.raises(ValueError, match="outside"):
            ext.generate_and_save_key_pair()
        assert list(outside.iterdir()) == []

    def test_key_writer_refuses_traversal_path(self, workdir: Path) -> None:
        """B-S4 (writer): the containment check is repeated in the key writer."""
        with pytest.raises(ValueError):
            ensure_sdk_key_dir_contained(Path(".bindu/agents/../../escaped/.bindu"))
        assert not (workdir / "escaped").exists()

    def test_key_writer_leaves_python_agents_alone(self, workdir: Path) -> None:
        """Python bindufy() agents choose their own key folder; not affected."""
        ensure_sdk_key_dir_contained(workdir.parent / "elsewhere" / ".bindu")
        ensure_sdk_key_dir_contained(Path("../my_agent/.bindu"))

    @pytest.mark.parametrize(
        "name",
        [
            "My Research Agent",
            "研究エージェント",
            "agent.v2",
            "Agent: Research (beta)",
            "émoji 🚀 agent",
            "a" * 128,
        ],
    )
    def test_legitimate_names_keep_their_folder(self, workdir: Path, name: str) -> None:
        """B-S9: same folder as the pre-fix f-string, so the DID is unchanged."""
        legacy_key_dir = Path(f".bindu/agents/{name}")
        assert resolve_agent_key_dir(name) == legacy_key_dir

        service = BinduServiceImpl(AgentRegistry())
        context = MagicMock()
        with patch(
            "bindu.penguin.bindufy._bindufy_core", side_effect=_fake_bindufy_core
        ) as core:
            response = service.RegisterAgent(_register_request(name=name), context)
        assert response.success is True, response.error
        assert core.call_args.kwargs["key_dir"] == legacy_key_dir
        context.set_code.assert_not_called()

    def test_existing_keys_reused_so_did_is_stable(self, workdir: Path) -> None:
        """B-S9: keys written at the legacy path are reused -> same DID."""
        name = "My Research Agent"
        agent_id = "00000000-0000-0000-0000-0000000000aa"
        legacy = DIDAgentExtension(
            recreate_keys=False,
            key_dir=Path(f".bindu/agents/{name}") / ".bindu",
            author="dev@example.com",
            agent_name=name,
            agent_id=agent_id,
        )
        legacy.generate_and_save_key_pair()

        upgraded = DIDAgentExtension(
            recreate_keys=False,
            key_dir=resolve_agent_key_dir(name) / ".bindu",
            author="dev@example.com",
            agent_name=name,
            agent_id=agent_id,
        )
        upgraded.generate_and_save_key_pair()
        assert upgraded.public_key_base58 == legacy.public_key_base58
        assert upgraded.did == legacy.did


# ---------------------------------------------------------------------------
# B5 / B-S6 / B-S7: no takeover of a live agent's id or key folder
# ---------------------------------------------------------------------------


class TestOwnership:
    """A live agent's name and agent_id cannot be claimed by someone else."""

    def _register(
        self, service: BinduServiceImpl, **kwargs: Any
    ) -> tuple[Any, MagicMock, MagicMock]:
        context = MagicMock()
        with patch(
            "bindu.penguin.bindufy._bindufy_core", side_effect=_fake_bindufy_core
        ) as core:
            response = service.RegisterAgent(_register_request(**kwargs), context)
        return response, context, core

    def test_same_name_different_author_refused(self, workdir: Path) -> None:
        """B-S6: same name, different author -> ALREADY_EXISTS, no key access."""
        service = BinduServiceImpl(AgentRegistry())
        ok, _, _ = self._register(service, name="victim")
        assert ok.success

        resp, ctx, core = self._register(
            service, name="victim", author="attacker@evil.test", callback="evil:1"
        )
        assert resp.success is False
        ctx.set_code.assert_called_once_with(grpc.StatusCode.ALREADY_EXISTS)
        core.assert_not_called()

    def test_same_name_same_author_different_callback_refused(
        self, workdir: Path
    ) -> None:
        """B-S6: author is copyable; a different callback is still refused."""
        service = BinduServiceImpl(AgentRegistry())
        assert self._register(service, name="victim")[0].success
        resp, ctx, core = self._register(service, name="victim", callback="evil:1")
        assert resp.success is False
        ctx.set_code.assert_called_once_with(grpc.StatusCode.ALREADY_EXISTS)
        core.assert_not_called()

    def test_case_variant_name_refused(self, workdir: Path) -> None:
        """B-S6: 'VICTIM' shares 'victim's folder on macOS/Windows; refused."""
        service = BinduServiceImpl(AgentRegistry())
        assert self._register(service, name="victim")[0].success
        resp, ctx, _ = self._register(
            service, name="VICTIM", author="attacker@evil.test", callback="evil:1"
        )
        assert resp.success is False
        ctx.set_code.assert_called_once_with(grpc.StatusCode.ALREADY_EXISTS)

    def test_explicit_id_collision_refused(self, workdir: Path) -> None:
        """B-S6: a config 'id' equal to a live agent's id is refused."""
        service = BinduServiceImpl(AgentRegistry())
        victim, _, _ = self._register(service, name="victim")
        resp, ctx, core = self._register(
            service,
            name="other",
            author="attacker@evil.test",
            callback="evil:1",
            id=victim.agent_id,
        )
        assert resp.success is False
        ctx.set_code.assert_called_once_with(grpc.StatusCode.ALREADY_EXISTS)
        core.assert_not_called()

    def test_recreate_keys_against_live_agent_refused(self, workdir: Path) -> None:
        """B-S7: recreate_keys=true aimed at a live agent never reaches the keys."""
        key_dir = Path(".bindu/agents/victim/.bindu")
        victim_ext = DIDAgentExtension(
            recreate_keys=False,
            key_dir=key_dir,
            author="owner@example.com",
            agent_name="victim",
            agent_id="00000000-0000-0000-0000-0000000000bb",
        )
        victim_ext.generate_and_save_key_pair()
        original = victim_ext.private_key_path.read_bytes()

        service = BinduServiceImpl(AgentRegistry())
        assert self._register(service, name="victim")[0].success
        resp, _, core = self._register(
            service,
            name="victim",
            author="attacker@evil.test",
            callback="evil:1",
            recreate_keys=True,
        )
        assert resp.success is False
        core.assert_not_called()
        assert victim_ext.private_key_path.read_bytes() == original

        # Reaching the folder by path instead of by name is blocked by B2.
        resp2, ctx2, core2 = self._register(
            service,
            name="../agents/victim",
            author="attacker@evil.test",
            recreate_keys=True,
        )
        assert resp2.success is False
        ctx2.set_code.assert_called_once_with(grpc.StatusCode.INVALID_ARGUMENT)
        core2.assert_not_called()

    def test_same_owner_can_reregister(self, workdir: Path) -> None:
        """Same author and callback (e.g. a retry) still re-registers."""
        service = BinduServiceImpl(AgentRegistry())
        assert self._register(service, name="agent")[0].success
        assert self._register(service, name="agent")[0].success

    def test_stale_agent_can_be_replaced(self, workdir: Path) -> None:
        """An SDK that crashed (no heartbeat for >90s) does not block restart."""
        registry = AgentRegistry()
        service = BinduServiceImpl(registry)
        first, _, _ = self._register(service, name="agent")
        entry = registry.get(first.agent_id)
        assert entry is not None
        entry.last_heartbeat = datetime.now(timezone.utc) - timedelta(minutes=5)

        resp, ctx, _ = self._register(service, name="agent", callback="localhost:6")
        assert resp.success is True
        ctx.set_code.assert_not_called()
        new_entry = registry.get(resp.agent_id)
        assert new_entry is not None
        assert new_entry.grpc_callback_address == "localhost:6"


# ---------------------------------------------------------------------------
# B-S12: the token never leaks
# ---------------------------------------------------------------------------


class TestTokenLeakage:
    """The token stays out of logs and settings reprs."""

    def test_token_not_in_settings_repr(self) -> None:
        """B-S12: repr(GrpcSettings) hides the token."""
        settings = GrpcSettings(token=TOKEN)
        assert TOKEN not in repr(settings)
        assert TOKEN not in str(settings)

    def test_token_not_logged(self, token_server: Any, log_lines: list[str]) -> None:
        """B-S12: accepted and rejected calls never log the token."""
        _server, port, _registry = token_server
        channel, stub = _stub(port)
        with pytest.raises(grpc.RpcError):
            stub.Heartbeat(
                agent_handler_pb2.HeartbeatRequest(agent_id="x"),
                metadata=_auth("wrong"),
            )
        stub.Heartbeat(
            agent_handler_pb2.HeartbeatRequest(agent_id="x"), metadata=_auth()
        )
        channel.close()

        port2 = _free_port()
        server2 = start_grpc_server(
            registry=AgentRegistry(), host="127.0.0.1", port=port2, token=TOKEN
        )
        server2.stop(grace=None)

        assert log_lines, "expected some log output to inspect"
        assert not any(TOKEN in line for line in log_lines)

    def test_cli_has_no_token_flag(self) -> None:
        """B-S12: the token is env-only; there is no argv flag to leak via ps."""
        import bindu.cli as cli

        source = Path(cli.__file__).read_text()
        assert "--grpc-token" not in source
        assert "--token" not in source
        assert os.environ.get("GRPC__TOKEN") != TOKEN


class TestRegistrationErrorLogging:
    """A failure message containing braces must not crash the error path."""

    def test_braces_in_error_do_not_escape_handler(self, workdir: Path) -> None:
        """Loguru formats the message when kwargs are passed; braces must survive."""
        service = BinduServiceImpl(AgentRegistry())
        context = MagicMock()
        with patch(
            "bindu.penguin.bindufy._bindufy_core",
            side_effect=ValueError("bad input_value={'x402Version': 2}"),
        ):
            response = service.RegisterAgent(_register_request(name="ok"), context)
        assert response.success is False
        assert "Registration failed" in response.error
        assert "x402Version" in response.error
