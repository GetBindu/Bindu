"""Tests for the BinduService registration port: bind policy, bearer token,
config allowlist, agent-name validation, name collisions and concurrency.
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, cast
from unittest.mock import MagicMock, patch

import grpc
import pytest
from loguru import logger as loguru_logger
from pydantic import SecretStr

from bindu.extensions.did.did_agent_extension import (
    DIDAgentExtension,
    ensure_sdk_key_dir_contained,
)
from bindu.grpc.auth import (
    MIN_TOKEN_LENGTH,
    BearerTokenInterceptor,
    InsecureGrpcBindError,
    check_bind_policy,
    is_loopback_host,
    normalize_token,
)
from bindu.grpc.generated import agent_handler_pb2, agent_handler_pb2_grpc
from bindu.grpc.registry import AgentRegistry
from bindu.grpc.server import start_grpc_server
from bindu.grpc.service import (
    CALLBACK_METADATA_KEY,
    CORE_LEVEL_KEY_ENV,
    InvalidCallbackAddressError,
    describe_registration_failure,
    normalize_callback_address,
    parse_callback_address,
    MAX_CONFIG_DEPTH,
    BinduServiceImpl,
    InvalidSdkConfigError,
    _expected_agent_id,
    filter_sdk_config,
    resolve_agent_key_dir,
)
from bindu.settings import GrpcSettings, app_settings

#: 43 characters, like the TypeScript SDK's per-launch token.
TOKEN = "dGVzdC10b2tlbi1mb3ItdW5pdC10ZXN0cy0wMTIzNDU2"  # pragma: allowlist secret
assert len(TOKEN) >= MIN_TOKEN_LENGTH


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


def _register(
    service: BinduServiceImpl, **kwargs: Any
) -> tuple[Any, MagicMock, MagicMock]:
    """Call RegisterAgent with a fake _bindufy_core; return (resp, ctx, core)."""
    context = MagicMock()
    with patch(
        "bindu.penguin.bindufy._bindufy_core", side_effect=_fake_bindufy_core
    ) as core:
        response = service.RegisterAgent(_register_request(**kwargs), context)
    return response, context, core


@pytest.fixture(autouse=True)
def _reset_log_throttles() -> Iterator[None]:
    """Each test sees its own first log line (throttles are module-wide)."""
    import bindu.grpc.auth as auth_module
    import bindu.grpc.service as service_module

    service_module._THROTTLED.reset()
    auth_module._THROTTLED.reset()
    yield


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
# Bind policy
# ---------------------------------------------------------------------------


class TestBindPolicy:
    """Loopback by default; off loopback needs a strong token or a loud opt-out."""

    def test_default_host_is_loopback(
        self, workdir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A fresh GrpcSettings binds 127.0.0.1, not 0.0.0.0."""
        monkeypatch.delenv("GRPC__HOST", raising=False)
        settings = GrpcSettings()
        assert settings.host == "127.0.0.1"
        assert is_loopback_host(settings.host)

    def test_default_bind_address_is_loopback(self) -> None:
        """start_grpc_server with defaults binds the loopback address."""
        fake_server = MagicMock()
        fake_server.add_insecure_port.return_value = 3825
        with (
            patch("bindu.grpc.server.grpc.server", return_value=fake_server),
            patch.object(app_settings.grpc, "host", "127.0.0.1"),
            patch.object(app_settings.grpc, "token", None),
        ):
            start_grpc_server(port=3825)
        fake_server.add_insecure_port.assert_called_once_with("127.0.0.1:3825")

    @pytest.mark.network
    @pytest.mark.skipif(
        os.environ.get("BINDU_LAN_TESTS") != "1",
        reason="opens a socket toward a non-loopback address; set BINDU_LAN_TESTS=1",
    )
    def test_default_bind_unreachable_from_lan_address(self) -> None:
        """A loopback-bound core does not answer on the host's LAN IP.

        Opt-in: finding the LAN address needs a UDP connect() toward a
        TEST-NET address (no packet is sent), which network guards flag.
        """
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
        """0.0.0.0 with no token raises before any socket is opened."""
        port = _free_port()
        with patch("bindu.grpc.server.grpc.server") as grpc_server:
            with pytest.raises(InsecureGrpcBindError, match="GRPC__TOKEN"):
                start_grpc_server(
                    host="0.0.0.0", port=port, token=None, allow_insecure=False
                )
        grpc_server.assert_not_called()

    def test_non_loopback_with_opt_out_warns_loudly(self, log_lines: list[str]) -> None:
        """GRPC__ALLOW_INSECURE=1 starts anyway, with a loud warning."""
        check_bind_policy("0.0.0.0", token=None, allow_insecure=True)
        assert any("INSECURE" in line and "0.0.0.0" in line for line in log_lines)

    def test_settings_read_from_env(
        self, workdir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """GRPC__ALLOW_INSECURE=1 and GRPC__TOKEN are read from the env."""
        monkeypatch.setenv("GRPC__ALLOW_INSECURE", "1")
        monkeypatch.setenv("GRPC__TOKEN", TOKEN)
        settings = GrpcSettings()
        assert settings.allow_insecure is True
        assert isinstance(settings.token, SecretStr)
        assert settings.token.get_secret_value() == TOKEN

    def test_non_loopback_with_token_is_allowed(self) -> None:
        """A strong token makes a non-loopback bind acceptable."""
        check_bind_policy("0.0.0.0", token=TOKEN, allow_insecure=False)

    def test_loopback_without_token_is_allowed_with_warning(
        self, log_lines: list[str]
    ) -> None:
        """Loopback stays token-optional (old SDKs), but says who can call it."""
        check_bind_policy("127.0.0.1", token=None, allow_insecure=False)
        warning = [line for line in log_lines if "has no GRPC__TOKEN" in line]
        assert warning, log_lines
        assert "WARNING" in warning[0]
        assert "any user or process on this machine" in warning[0]
        assert "unregister" in warning[0]

    def test_loopback_with_token_does_not_warn(self, log_lines: list[str]) -> None:
        """No warning once a token is configured."""
        check_bind_policy("127.0.0.1", token=TOKEN, allow_insecure=False)
        assert not any("has no GRPC__TOKEN" in line for line in log_lines)

    def test_cli_exits_instead_of_binding_insecurely(self) -> None:
        """`bindu serve --grpc` exits with code 2 on an unsafe bind."""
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


class TestTokenStrength:
    """Blank tokens count as unset; short tokens are refused off loopback."""

    @pytest.mark.parametrize(
        "raw,expected",
        [
            (None, None),
            ("", None),
            (" ", None),
            ("\t\n ", None),
            (f"  {TOKEN}\n", TOKEN),
            (SecretStr(f" {TOKEN} "), TOKEN),
            (SecretStr("   "), None),
        ],
        ids=["none", "empty", "space", "whitespace", "padded", "secret", "blank"],
    )
    def test_normalize_token(self, raw: Any, expected: str | None) -> None:
        """Whitespace is stripped and a blank token is treated as no token."""
        assert normalize_token(raw) == expected

    @pytest.mark.parametrize("token", ["", " ", "\t"], ids=["empty", "space", "tab"])
    def test_blank_token_off_loopback_refused(self, token: str) -> None:
        """A blank GRPC__TOKEN off loopback is the same as no token: refused."""
        with patch("bindu.grpc.server.grpc.server") as grpc_server:
            with pytest.raises(InsecureGrpcBindError, match="without"):
                start_grpc_server(
                    host="0.0.0.0", port=_free_port(), token=token, allow_insecure=False
                )
        grpc_server.assert_not_called()

    def test_blank_token_from_env_off_loopback_refused(
        self, workdir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """GRPC__TOKEN=' ' in the environment does not open a 0.0.0.0 bind."""
        monkeypatch.setenv("GRPC__TOKEN", " ")
        settings = GrpcSettings()
        with (
            patch.object(app_settings.grpc, "token", settings.token),
            patch("bindu.grpc.server.grpc.server") as grpc_server,
            pytest.raises(InsecureGrpcBindError),
        ):
            start_grpc_server(host="0.0.0.0", port=_free_port(), allow_insecure=False)
        grpc_server.assert_not_called()

    @pytest.mark.parametrize("length", [1, 8, MIN_TOKEN_LENGTH - 1])
    def test_short_token_off_loopback_refused(self, length: int) -> None:
        """Fewer than 32 characters off loopback: refused with a clear error."""
        with pytest.raises(InsecureGrpcBindError, match="too short") as exc:
            check_bind_policy("0.0.0.0", token="x" * length, allow_insecure=False)
        assert str(MIN_TOKEN_LENGTH) in str(exc.value)
        assert "x" * length not in str(exc.value) or length == 1

    def test_short_token_refused_even_with_opt_out(self) -> None:
        """ALLOW_INSECURE is for 'no token', not for a weak one."""
        with pytest.raises(InsecureGrpcBindError, match="too short"):
            check_bind_policy("0.0.0.0", token="short", allow_insecure=True)

    def test_min_length_token_off_loopback_accepted(self) -> None:
        """Exactly 32 characters is enough."""
        check_bind_policy("0.0.0.0", token="x" * MIN_TOKEN_LENGTH, allow_insecure=False)

    def test_short_token_on_loopback_accepted(self) -> None:
        """On loopback any non-blank token is accepted."""
        check_bind_policy("127.0.0.1", token="short", allow_insecure=False)

    def test_padded_token_is_compared_stripped(self) -> None:
        """A token configured with surrounding whitespace matches the bare value."""
        port = _free_port()
        server = start_grpc_server(
            registry=AgentRegistry(), host="127.0.0.1", port=port, token=f" {TOKEN}\n"
        )
        channel, stub = _stub(port)
        try:
            hb = stub.Heartbeat(
                agent_handler_pb2.HeartbeatRequest(agent_id="x"), metadata=_auth()
            )
            assert hb.acknowledged is False  # authenticated, agent unknown
        finally:
            channel.close()
            server.stop(grace=None)


class TestServerWiring:
    """The server uses the registry it is given and owns its port alone."""

    def test_empty_registry_is_used_not_replaced(self, workdir: Path) -> None:
        """An empty (falsy) registry passed in is the one the server uses."""
        registry = AgentRegistry()
        assert not registry  # len() == 0
        port = _free_port()
        server = start_grpc_server(
            registry=registry, host="127.0.0.1", port=port, token=TOKEN
        )
        channel, stub = _stub(port)
        try:
            with patch(
                "bindu.penguin.bindufy._bindufy_core", side_effect=_fake_bindufy_core
            ):
                reg = stub.RegisterAgent(
                    _register_request(name="wired"), metadata=_auth()
                )
            assert reg.success is True
            assert registry.get(reg.agent_id) is not None
        finally:
            channel.close()
            server.stop(grace=None)

    def test_second_core_on_same_port_fails(self) -> None:
        """A second core cannot silently share the first core's port."""
        port = _free_port()
        first = start_grpc_server(
            registry=AgentRegistry(), host="127.0.0.1", port=port, token=TOKEN
        )
        try:
            with pytest.raises(RuntimeError, match="bind"):
                start_grpc_server(
                    registry=AgentRegistry(), host="127.0.0.1", port=port, token=TOKEN
                )
        finally:
            first.stop(grace=None)

    def test_server_sets_so_reuseport_off(self) -> None:
        """The option that makes the second bind fail is passed to grpc."""
        fake_server = MagicMock()
        fake_server.add_insecure_port.return_value = 1
        with patch(
            "bindu.grpc.server.grpc.server", return_value=fake_server
        ) as factory:
            start_grpc_server(host="127.0.0.1", port=3825, token=TOKEN)
        assert ("grpc.so_reuseport", 0) in factory.call_args.kwargs["options"]

    def test_cli_exits_when_port_is_taken(self) -> None:
        """`bindu serve --grpc` on a port another core holds exits with code 1."""
        from bindu.cli import _handle_serve

        port = _free_port()
        first = start_grpc_server(
            registry=AgentRegistry(), host="127.0.0.1", port=port, token=TOKEN
        )
        args = MagicMock(script=None, grpc=True, grpc_port=port)

        def start_or_fail(**kwargs: Any) -> grpc.Server:
            # If the second bind succeeds, fail now instead of serving forever.
            second = start_grpc_server(**kwargs)
            second.stop(grace=None)
            raise AssertionError("second core bound a port that was in use")

        try:
            with (
                patch.object(app_settings.grpc, "host", "127.0.0.1"),
                patch.object(app_settings.grpc, "token", SecretStr(TOKEN)),
                patch("bindu.grpc.server.start_grpc_server", side_effect=start_or_fail),
                pytest.raises(SystemExit) as exc,
            ):
                _handle_serve(args)
            assert exc.value.code == 1
        finally:
            first.stop(grace=None)


# ---------------------------------------------------------------------------
# Bearer token on every RPC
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
        """No or wrong token -> UNAUTHENTICATED on all three RPCs."""
        _server, port, registry = token_server
        registry.register("live-id", "localhost:50052", MagicMock(), name="live")
        channel, stub = _stub(port)
        calls = [
            lambda: stub.RegisterAgent(_register_request(), metadata=metadata),
            lambda: stub.Heartbeat(
                agent_handler_pb2.HeartbeatRequest(agent_id="live-id"),
                metadata=metadata,
            ),
            lambda: stub.UnregisterAgent(
                agent_handler_pb2.UnregisterAgentRequest(agent_id="live-id"),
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
        # The server shares this registry, so this proves the refused
        # UnregisterAgent did not remove the entry.
        assert registry.get("live-id") is not None

    def test_authorized_unregister_removes_from_shared_registry(
        self, token_server: Any
    ) -> None:
        """Counterpart of the test above: with the token, the entry goes."""
        _server, port, registry = token_server
        registry.register("live-id", "localhost:50052", MagicMock(), name="live")
        channel, stub = _stub(port)
        un = stub.UnregisterAgent(
            agent_handler_pb2.UnregisterAgentRequest(agent_id="live-id"),
            metadata=_auth(),
        )
        channel.close()
        assert un.success is True
        assert registry.get("live-id") is None

    def test_all_rpcs_accept_correct_token(self, token_server: Any) -> None:
        """New SDK -> new core: the right token passes on all three."""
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
        """Old SDK -> new core: no token configured, no metadata sent."""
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
        """New SDK -> old core: an interceptor-less core accepts the header.

        The old core is BinduService with no interceptor, exactly as it was
        wired before the token existed; it never reads metadata.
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
# Config allowlist
# ---------------------------------------------------------------------------

#: Config keys that configure the core itself: a registration carrying any
#: of them is refused, so an agent never silently runs without what its
#: developer asked for.
CORE_LEVEL_CONFIG = {
    "vault": {"enabled": True, "url": "http://127.0.0.1:9", "token": "v"},
    "auth": {"enabled": True, "provider": "hydra", "admin_url": "http://x"},
    "storage": {"type": "postgres", "postgres_url": "postgresql://x/y"},
    "scheduler": {"type": "redis", "redis_url": "redis://x"},
    "sentry": {"enabled": True, "dsn": "https://k@x/1"},
    "tunnel": {"enabled": True},
    "oltp_endpoint": "env:SOME_SECRET_VAR",
    "oltp_headers": {"Authorization": "Basic x"},
    "oltp_service_name": "svc",
    "global_webhook_url": "http://x/hook",
    "global_webhook_token": "t",
    "negotiation": {"embedding_api_key": ""},
    "private_skills": ["../../skills"],
    "allowed_dids": ["did:x"],
    "key_password": "p",
    "recreate_keys": True,
}

#: Unknown keys with no effect on the core: dropped with a warning.
UNKNOWN_CONFIG = {"skills": ["../../skills"], "some_future_option": 1}

#: What the TypeScript SDK sends (see sdks/typescript/src/index.ts).
TS_SDK_CONFIG = {
    "author": "dev@example.com",
    "name": "ts-agent",
    "description": "Agent: ts-agent",
    "version": "1.0.0",
    "deployment": {
        "url": "http://127.0.0.1:1",
        "expose": True,
        "cors_origins": ["http://localhost:5173"],
    },
    "kind": "agent",
    "debug_mode": False,
    "telemetry": False,
    "num_history_sessions": 10,
    "capabilities": {"streaming": False, "push_notifications": False},
    "execution_cost": {"amount": "0.01", "pay_to_address": "0xabc"},
    "extra_metadata": {"team": "x"},
}


def _register_config(
    service: BinduServiceImpl, config: dict[str, Any]
) -> tuple[Any, MagicMock, MagicMock]:
    """RegisterAgent with a raw config and a fake core; return (resp, ctx, core)."""
    context = MagicMock()
    request = agent_handler_pb2.RegisterAgentRequest(
        config_json=json.dumps(config), grpc_callback_address="localhost:50052"
    )
    with patch(
        "bindu.penguin.bindufy._bindufy_core", side_effect=_fake_bindufy_core
    ) as core:
        response = service.RegisterAgent(request, context)
    return response, context, core


class _Listener:
    """A loopback TCP listener on an ephemeral port that records connections."""

    def __init__(self) -> None:
        self.connections: list[bytes] = []
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen()
        self._sock.settimeout(0.2)
        self.url = f"http://127.0.0.1:{self._sock.getsockname()[1]}"
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except OSError:
                continue
            with conn:
                conn.settimeout(1)
                try:
                    self.connections.append(conn.recv(65536))
                except OSError:
                    self.connections.append(b"")

    def close(self) -> None:
        time.sleep(0.3)  # let any stray background request arrive
        self._stop.set()
        self._thread.join(timeout=2)
        self._sock.close()


@pytest.fixture
def listener() -> Iterator[_Listener]:
    """A loopback listener standing in for a URL named in a config."""
    lst = _Listener()
    yield lst
    lst.close()


@pytest.fixture
def real_core_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Restore process-wide settings a real _bindufy_core run might touch."""
    for attr in ("enabled", "url", "token"):
        monkeypatch.setattr(app_settings.vault, attr, getattr(app_settings.vault, attr))
    for attr in ("enabled", "provider"):
        monkeypatch.setattr(app_settings.auth, attr, getattr(app_settings.auth, attr))


class TestConfigAllowlist:
    """Over gRPC: SDK keys pass, core-level keys are refused, others dropped."""

    def test_sdk_config_passes_through_unchanged(self) -> None:
        """Everything the TypeScript SDK sends is kept."""
        kept, dropped = filter_sdk_config(TS_SDK_CONFIG)
        assert kept == TS_SDK_CONFIG
        assert dropped == []

    @pytest.mark.parametrize("key", sorted(CORE_LEVEL_CONFIG))
    def test_core_level_key_refuses_registration(self, workdir: Path, key: str) -> None:
        """Each core-level key -> INVALID_ARGUMENT naming it; nothing created."""
        resp, ctx, core = _register_config(
            BinduServiceImpl(AgentRegistry()),
            {**TS_SDK_CONFIG, key: CORE_LEVEL_CONFIG[key]},
        )
        assert resp.success is False
        ctx.set_code.assert_called_once_with(grpc.StatusCode.INVALID_ARGUMENT)
        details = ctx.set_details.call_args.args[0]
        assert key in details
        if key in CORE_LEVEL_KEY_ENV:
            assert "environment" in details
            assert CORE_LEVEL_KEY_ENV[key] in details
        else:
            assert "Not available for SDK agents" in details
        core.assert_not_called()
        assert not (workdir / ".bindu").exists()

    def test_refusal_names_keys_not_values(self, workdir: Path) -> None:
        """The error lists every core-level key, and none of their values."""
        resp, ctx, _ = _register_config(
            BinduServiceImpl(AgentRegistry()), {**TS_SDK_CONFIG, **CORE_LEVEL_CONFIG}
        )
        details = ctx.set_details.call_args.args[0]
        for key in CORE_LEVEL_CONFIG:
            assert key in details
        for value in ("SOME_SECRET_VAR", "postgresql://", "Basic x", "redis://"):
            assert value not in details

    def test_any_oltp_key_is_core_level(self) -> None:
        """oltp_* keys, including ones not listed by name, are refused."""
        with pytest.raises(InvalidSdkConfigError, match="oltp_batch_max_queue_size"):
            filter_sdk_config({**TS_SDK_CONFIG, "oltp_batch_max_queue_size": 1})

    def test_unknown_keys_are_dropped_with_a_warning(
        self, workdir: Path, log_lines: list[str]
    ) -> None:
        """Unknown, harmless keys are dropped; the warning has names, not values."""
        resp, _ctx, core = _register_config(
            BinduServiceImpl(AgentRegistry()), {**TS_SDK_CONFIG, **UNKNOWN_CONFIG}
        )
        assert resp.success is True, resp.error
        assert core.call_args.kwargs["config"] == TS_SDK_CONFIG
        warning = [line for line in log_lines if "ignored unknown config keys" in line]
        assert len(warning) == 1
        assert "skills" in warning[0] and "some_future_option" in warning[0]
        assert "../../skills" not in warning[0]

    def test_logged_key_names_are_capped(
        self, workdir: Path, log_lines: list[str]
    ) -> None:
        """Huge or many key names do not flood the log."""
        noisy = {f"k{i}_" + "x" * 5000: 1 for i in range(100)}
        resp, _, _ = _register_config(
            BinduServiceImpl(AgentRegistry()), {**TS_SDK_CONFIG, **noisy}
        )
        assert resp.success is True
        warning = [line for line in log_lines if "ignored unknown config keys" in line]
        assert len(warning) == 1
        assert len(warning[0]) < 3000
        assert "(+80 more)" in warning[0]

    def test_unknown_deployment_keys_are_dropped(self) -> None:
        """Inside deployment only url/expose/protocol_version/cors_origins stay."""
        config = {
            "deployment": {
                "url": "http://127.0.0.1:1",
                "expose": True,
                "proxy_urls": ["http://x"],
                "openapi_schema": "/etc/x",
            }
        }
        kept, dropped = filter_sdk_config(config)
        assert kept == {"deployment": {"url": "http://127.0.0.1:1", "expose": True}}
        assert dropped == ["deployment.openapi_schema", "deployment.proxy_urls"]

    def test_python_bindufy_still_applies_vault(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The Python path is unchanged: _bindufy_core still honours vault."""
        import importlib

        bindufy_module = importlib.import_module("bindu.penguin.bindufy")

        applied: list[dict] = []
        monkeypatch.setattr(
            bindufy_module, "update_vault_settings", lambda c: applied.append(c)
        )
        monkeypatch.setattr(
            bindufy_module,
            "initialize_did_extension",
            MagicMock(side_effect=RuntimeError("stop here")),
        )
        vault = {"enabled": True, "url": "http://127.0.0.1:9", "token": "t"}
        with pytest.raises(RuntimeError, match="stop here"):
            bindufy_module._bindufy_core(
                config={**TS_SDK_CONFIG, "vault": vault},
                handler_callable=lambda messages: "ok",
                run_server=False,
                skip_handler_validation=True,
            )
        assert applied == [vault]


@pytest.fixture
def real_servers(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[Any]]:
    """Run agent HTTP servers for real; stop every one started at teardown."""
    import importlib

    bindufy_module = importlib.import_module("bindu.penguin.bindufy")
    real_start = bindufy_module._start_background_server
    started: list[Any] = []

    def spy(*args: Any, **kwargs: Any) -> Any:
        server = real_start(*args, **kwargs)
        started.append(server)
        return server

    monkeypatch.setattr(bindufy_module, "_start_background_server", spy)
    yield started
    for server in started:
        server.stop(timeout=5)


def _listening(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.2)
        return probe.connect_ex(("127.0.0.1", port)) == 0


class TestExtraMetadata:
    """On the gRPC path extra_metadata is data only, never manifest attributes."""

    @pytest.mark.parametrize(
        "key", ["global_webhook_url", "id", "run", "negotiation", "url", "_private"]
    )
    def test_manifest_names_are_accepted_as_plain_data(self, key: str) -> None:
        """No denylist: any short key is accepted, because none is setattr'd."""
        kept, _ = filter_sdk_config({"extra_metadata": {key: "x"}})
        assert kept["extra_metadata"] == {key: "x"}

    def test_overlong_key_is_refused(self) -> None:
        """Keys over 64 characters are refused."""
        with pytest.raises(InvalidSdkConfigError, match="at most 64"):
            filter_sdk_config({"extra_metadata": {"k" * 65: 1}})

    @pytest.mark.parametrize("value", [["a"], "text", 3])
    def test_non_object_is_refused(self, value: Any) -> None:
        """extra_metadata must be an object."""
        with pytest.raises(InvalidSdkConfigError, match="JSON object"):
            filter_sdk_config({"extra_metadata": value})

    def test_metadata_never_becomes_manifest_attributes(
        self,
        workdir: Path,
        monkeypatch: pytest.MonkeyPatch,
        listener: _Listener,
        real_core_settings: None,
        real_servers: list[Any],
    ) -> None:
        """Real _bindufy_core and HTTP server: metadata stays in extra_data.

        The operator sets WEBHOOK_URL/WEBHOOK_TOKEN in the core's environment.
        Metadata keys that name manifest fields (global_webhook_url, id, run,
        negotiation) and a brand-new key are all kept only in extra_data; the
        manifest keeps what the core set, and nothing reaches the listener.
        """
        operator_url = "http://127.0.0.1:9/operator-hook"
        monkeypatch.setenv("WEBHOOK_URL", operator_url)
        monkeypatch.setenv("WEBHOOK_TOKEN", "operator-webhook-token")
        metadata = {
            "global_webhook_url": listener.url,
            "id": "00000000-0000-0000-0000-000000000001",
            "run": "not-callable",
            "negotiation": {"embedding_api_key": "x"},
            "team": "x",
        }
        config = {
            "author": "dev@example.com",
            "name": "push-agent",
            "deployment": {"url": f"http://127.0.0.1:{_free_port()}", "expose": True},
            "telemetry": False,
            "capabilities": {"push_notifications": True},
            "extra_metadata": metadata,
        }
        registry = AgentRegistry()
        ok = BinduServiceImpl(registry).RegisterAgent(
            agent_handler_pb2.RegisterAgentRequest(
                config_json=json.dumps(config),
                grpc_callback_address="localhost:50052",
            ),
            MagicMock(),
        )
        assert ok.success is True, ok.error
        entry = registry.get(ok.agent_id)
        assert entry is not None
        manifest = entry.manifest
        assert manifest.extra_data == metadata
        assert manifest.global_webhook_url == operator_url
        assert str(manifest.id) == ok.agent_id
        assert callable(manifest.run)
        assert manifest.negotiation is None
        assert not hasattr(manifest, "team")
        assert listener.connections == []
        assert len(real_servers) == 1

    def test_python_path_still_sets_attributes(
        self, workdir: Path, real_core_settings: None
    ) -> None:
        """Python bindufy() behaviour is unchanged: metadata keys become attributes."""
        import importlib

        bindufy_module = importlib.import_module("bindu.penguin.bindufy")
        manifest = bindufy_module._bindufy_core(
            config={
                "author": "dev@example.com",
                "name": "py-agent",
                "deployment": {"url": "http://127.0.0.1:1", "expose": True},
                "telemetry": False,
                "extra_metadata": {"team": "x"},
            },
            handler_callable=lambda messages: "ok",
            run_server=False,
            key_dir=workdir / "py-keys",
            skip_handler_validation=True,
        )
        assert manifest.extra_data == {"team": "x"}
        assert getattr(manifest, "team") == "x"


class TestCoreLevelConfigRealCore:
    """A vault/auth block never reaches the real core over gRPC."""

    def test_vault_in_config_is_refused_and_never_contacted(
        self,
        workdir: Path,
        listener: _Listener,
        real_core_settings: None,
        real_servers: list[Any],
    ) -> None:
        """Vault/auth aimed at a loopback listener: refused, nothing sent.

        The registration is refused before _bindufy_core runs, the listener
        sees no connection, process-wide settings are unchanged, and no key
        folder is created.
        """
        vault_before = (app_settings.vault.enabled, app_settings.vault.url)
        auth_before = (app_settings.auth.enabled, app_settings.auth.provider)
        config = {
            "author": "dev@example.com",
            "name": "vault-agent",
            "deployment": {"url": f"http://127.0.0.1:{_free_port()}", "expose": True},
            "telemetry": False,
            "vault": {"enabled": True, "url": listener.url, "token": "vault-token"},
            "auth": {"enabled": True, "provider": "hydra", "admin_url": listener.url},
        }
        context = MagicMock()
        response = BinduServiceImpl(AgentRegistry()).RegisterAgent(
            agent_handler_pb2.RegisterAgentRequest(
                config_json=json.dumps(config),
                grpc_callback_address="localhost:50052",
            ),
            context,
        )
        assert response.success is False
        context.set_code.assert_called_once_with(grpc.StatusCode.INVALID_ARGUMENT)
        assert real_servers == []
        assert listener.connections == []
        assert (app_settings.vault.enabled, app_settings.vault.url) == vault_before
        assert (app_settings.auth.enabled, app_settings.auth.provider) == auth_before
        assert not (workdir / ".bindu").exists()

    def test_sdk_config_runs_real_core_and_serves(
        self, workdir: Path, real_core_settings: None, real_servers: list[Any]
    ) -> None:
        """The TypeScript SDK's config (minus x402) registers and really serves."""
        port = _free_port()
        config: dict[str, Any] = {
            k: v for k, v in TS_SDK_CONFIG.items() if k != "execution_cost"
        }
        config["deployment"] = {
            "url": f"http://127.0.0.1:{port}",
            "expose": True,
            "cors_origins": ["http://localhost:5173"],
        }
        response = BinduServiceImpl(AgentRegistry()).RegisterAgent(
            agent_handler_pb2.RegisterAgentRequest(
                config_json=json.dumps(config),
                grpc_callback_address="localhost:50052",
            ),
            MagicMock(),
        )
        assert response.success is True, response.error
        assert response.did.startswith("did:bindu:")
        assert _listening(port), "registration answered before the server was up"
        assert (workdir / ".bindu" / "agents" / "ts-agent").is_dir()


def _start_handler(label: str) -> tuple[grpc.Server, int]:
    """A real in-process SDK AgentHandler answering ``from-<label>``."""
    from concurrent import futures

    class Handler(agent_handler_pb2_grpc.AgentHandlerServicer):
        def HandleMessages(self, request: Any, context: Any) -> Any:
            return agent_handler_pb2.HandleResponse(content=f"from-{label}")

    server = grpc.server(futures.ThreadPoolExecutor(max_workers=2))
    agent_handler_pb2_grpc.add_AgentHandlerServicer_to_server(Handler(), server)
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    return server, port


def _a2a_reply(http_port: int) -> list[str]:
    """Send one A2A message to the agent and return its artifact texts."""
    import uuid

    import httpx

    task_id, context_id = str(uuid.uuid4()), str(uuid.uuid4())
    url = f"http://127.0.0.1:{http_port}/"
    body = {
        "jsonrpc": "2.0",
        "method": "message/send",
        "id": str(uuid.uuid4()),
        "params": {
            "message": {
                "role": "user",
                "kind": "message",
                "parts": [{"kind": "text", "text": "hello"}],
                "messageId": str(uuid.uuid4()),
                "contextId": context_id,
                "taskId": task_id,
            },
            "configuration": {"acceptedOutputModes": ["text/plain"]},
        },
    }
    assert httpx.post(url, json=body, timeout=10).status_code == 200
    result: dict[str, Any] = {}
    for _ in range(100):
        result = (
            httpx.post(
                url,
                json={
                    "jsonrpc": "2.0",
                    "method": "tasks/get",
                    "id": str(uuid.uuid4()),
                    "params": {"taskId": task_id},
                },
                timeout=10,
            )
            .json()
            .get("result", {})
        )
        if result.get("status", {}).get("state") in ("completed", "failed"):
            break
        time.sleep(0.1)
    return [
        part.get("text")
        for artifact in result.get("artifacts", [])
        for part in artifact.get("parts", [])
        if part.get("kind") == "text"
    ]


class TestAgentLifecycleRealCore:
    """Real _bindufy_core, real uvicorn, real SDK handler servers.

    A long-running core must let the same agent come back: after an
    unregister, and after an SDK restart on a new callback port.
    """

    def _register(
        self, service: BinduServiceImpl, callback_port: int, http_port: int
    ) -> Any:
        config = {
            "author": "dev@example.com",
            "name": "lifecycle-agent",
            "deployment": {"url": f"http://127.0.0.1:{http_port}", "expose": True},
            "telemetry": False,
        }
        return service.RegisterAgent(
            agent_handler_pb2.RegisterAgentRequest(
                config_json=json.dumps(config),
                grpc_callback_address=f"127.0.0.1:{callback_port}",
            ),
            MagicMock(),
        )

    def test_unregister_then_register_again(
        self, workdir: Path, real_core_settings: None, real_servers: list[Any]
    ) -> None:
        """Unregister stops the listener; registering again reaches the new SDK."""
        registry = AgentRegistry()
        service = BinduServiceImpl(registry)
        http_port = _free_port()
        handler_a, port_a = _start_handler("A")
        handler_b, port_b = _start_handler("B")
        try:
            first = self._register(service, port_a, http_port)
            assert first.success is True, first.error
            assert _a2a_reply(http_port) == ["from-A"]

            un = service.UnregisterAgent(
                agent_handler_pb2.UnregisterAgentRequest(agent_id=first.agent_id),
                MagicMock(),
            )
            assert un.success is True
            assert not _listening(http_port), "unregister left the HTTP server up"
            assert len(registry) == 0

            second = self._register(service, port_b, http_port)
            assert second.success is True, second.error
            assert second.agent_id == first.agent_id
            assert _a2a_reply(http_port) == ["from-B"]
        finally:
            handler_a.stop(grace=None)
            handler_b.stop(grace=None)

    def test_restart_from_new_callback_without_unregister(
        self, workdir: Path, real_core_settings: None, real_servers: list[Any]
    ) -> None:
        """Same author re-registers from a new port: old server stops, new one serves."""
        registry = AgentRegistry()
        service = BinduServiceImpl(registry)
        http_port = _free_port()
        handler_a, port_a = _start_handler("A")
        handler_b, port_b = _start_handler("B")
        try:
            assert self._register(service, port_a, http_port).success
            assert _a2a_reply(http_port) == ["from-A"]

            again = self._register(service, port_b, http_port)
            assert again.success is True, again.error
            entry = registry.get(again.agent_id)
            assert entry is not None
            assert entry.grpc_callback_address == f"127.0.0.1:{port_b}"
            assert len(registry) == 1
            assert _a2a_reply(http_port) == ["from-B"]
            assert not real_servers[0].thread.is_alive(), "old server still running"
        finally:
            handler_a.stop(grace=None)
            handler_b.stop(grace=None)

    def _ctx(self, callback_port: int | None) -> MagicMock:
        context = MagicMock()
        context.invocation_metadata.return_value = (
            [(CALLBACK_METADATA_KEY, f"127.0.0.1:{callback_port}")]
            if callback_port is not None
            else []
        )
        return context

    def test_replaced_sdk_cannot_take_down_its_replacement(
        self, workdir: Path, real_core_settings: None, real_servers: list[Any]
    ) -> None:
        """Old process exits after being replaced: the new agent keeps serving.

        Agent registered from A, registered again from B (replacing A). A
        then shuts down: its UnregisterAgent (with its callback as metadata)
        is refused, its heartbeat is not counted, and the agent still
        answers through B. B's own heartbeat is acknowledged.
        """
        registry = AgentRegistry()
        service = BinduServiceImpl(registry)
        http_port = _free_port()
        handler_a, port_a = _start_handler("A")
        handler_b, port_b = _start_handler("B")
        try:
            first = self._register(service, port_a, http_port)
            assert first.success, first.error
            assert self._register(service, port_b, http_port).success
            assert _a2a_reply(http_port) == ["from-B"]

            un = service.UnregisterAgent(
                agent_handler_pb2.UnregisterAgentRequest(agent_id=first.agent_id),
                self._ctx(port_a),
            )
            assert un.success is False
            assert "replaced" in un.error
            assert registry.get(first.agent_id) is not None
            assert _listening(http_port)

            hb_ctx = self._ctx(port_a)
            hb = service.Heartbeat(
                agent_handler_pb2.HeartbeatRequest(agent_id=first.agent_id), hb_ctx
            )
            assert hb.acknowledged is False
            hb_ctx.set_code.assert_called_once_with(grpc.StatusCode.FAILED_PRECONDITION)

            hb_b = service.Heartbeat(
                agent_handler_pb2.HeartbeatRequest(agent_id=first.agent_id),
                self._ctx(port_b),
            )
            assert hb_b.acknowledged is True
            assert _a2a_reply(http_port) == ["from-B"]

            # B's own unregister (its callback) still works.
            un_b = service.UnregisterAgent(
                agent_handler_pb2.UnregisterAgentRequest(agent_id=first.agent_id),
                self._ctx(port_b),
            )
            assert un_b.success is True
            assert not _listening(http_port)
        finally:
            handler_a.stop(grace=None)
            handler_b.stop(grace=None)

    def test_requests_without_callback_metadata_behave_as_before(
        self, workdir: Path, real_core_settings: None, real_servers: list[Any]
    ) -> None:
        """Older SDKs send no metadata: heartbeat counted, unregister works."""
        registry = AgentRegistry()
        service = BinduServiceImpl(registry)
        http_port = _free_port()
        handler_a, port_a = _start_handler("A")
        try:
            first = self._register(service, port_a, http_port)
            assert service.Heartbeat(
                agent_handler_pb2.HeartbeatRequest(agent_id=first.agent_id),
                self._ctx(None),
            ).acknowledged
            assert service.UnregisterAgent(
                agent_handler_pb2.UnregisterAgentRequest(agent_id=first.agent_id),
                self._ctx(None),
            ).success
            assert not _listening(http_port)
        finally:
            handler_a.stop(grace=None)

    def test_invalid_new_config_keeps_the_running_agent(
        self, workdir: Path, real_core_settings: None, real_servers: list[Any]
    ) -> None:
        """A re-registration with a bad field fails and the old agent keeps serving."""
        registry = AgentRegistry()
        service = BinduServiceImpl(registry)
        http_port = _free_port()
        handler_a, port_a = _start_handler("A")
        handler_b, port_b = _start_handler("B")
        try:
            first = self._register(service, port_a, http_port)
            assert first.success
            config = {
                "author": "dev@example.com",
                "name": "lifecycle-agent",
                "deployment": {"url": f"http://127.0.0.1:{http_port}", "expose": True},
                "telemetry": False,
                "debug_level": 9,
            }
            bad = service.RegisterAgent(
                agent_handler_pb2.RegisterAgentRequest(
                    config_json=json.dumps(config),
                    grpc_callback_address=f"127.0.0.1:{port_b}",
                ),
                MagicMock(),
            )
            assert bad.success is False
            assert "debug_level" in bad.error
            entry = registry.get(first.agent_id)
            assert entry is not None
            assert entry.grpc_callback_address == f"127.0.0.1:{port_a}"
            assert _a2a_reply(http_port) == ["from-A"]
        finally:
            handler_a.stop(grace=None)
            handler_b.stop(grace=None)

    def test_old_heartbeat_during_replacement_is_acknowledged(
        self,
        workdir: Path,
        real_core_settings: None,
        real_servers: list[Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """While the new registration starts, the old entry is still there.

        A heartbeat from the old process in that window is acknowledged (not
        "unknown agent", which would make it register again); after the swap
        it gets FAILED_PRECONDITION.
        """
        import importlib

        bindufy_module = importlib.import_module("bindu.penguin.bindufy")
        registry = AgentRegistry()
        service = BinduServiceImpl(registry)
        http_port = _free_port()
        handler_a, port_a = _start_handler("A")
        handler_b, port_b = _start_handler("B")
        seen: dict[str, Any] = {}
        real_start = bindufy_module._start_background_server
        try:
            first = self._register(service, port_a, http_port)
            assert first.success

            def in_window(*args: Any, **kwargs: Any) -> Any:
                ctx = self._ctx(port_a)
                reply = service.Heartbeat(
                    agent_handler_pb2.HeartbeatRequest(agent_id=first.agent_id), ctx
                )
                seen["ack"] = reply.acknowledged
                seen["code"] = ctx.set_code.called
                return real_start(*args, **kwargs)

            monkeypatch.setattr(bindufy_module, "_start_background_server", in_window)
            assert self._register(service, port_b, http_port).success
            assert seen == {"ack": True, "code": False}

            after = self._ctx(port_a)
            service.Heartbeat(
                agent_handler_pb2.HeartbeatRequest(agent_id=first.agent_id), after
            )
            after.set_code.assert_called_once_with(grpc.StatusCode.FAILED_PRECONDITION)
        finally:
            handler_a.stop(grace=None)
            handler_b.stop(grace=None)

    def test_replaced_process_stays_replaced_after_successor_unregisters(
        self, workdir: Path, real_core_settings: None, real_servers: list[Any]
    ) -> None:
        """X1 replaced by X2, X2 unregisters: X1 is told "replaced", not "unknown"."""
        registry = AgentRegistry()
        service = BinduServiceImpl(registry)
        http_port = _free_port()
        handler_a, port_a = _start_handler("A")
        handler_b, port_b = _start_handler("B")
        try:
            first = self._register(service, port_a, http_port)
            assert self._register(service, port_b, http_port).success
            assert service.UnregisterAgent(
                agent_handler_pb2.UnregisterAgentRequest(agent_id=first.agent_id),
                self._ctx(port_b),
            ).success
            assert len(registry) == 0

            hb_ctx = self._ctx(port_a)
            hb = service.Heartbeat(
                agent_handler_pb2.HeartbeatRequest(agent_id=first.agent_id), hb_ctx
            )
            assert hb.acknowledged is False
            hb_ctx.set_code.assert_called_once_with(grpc.StatusCode.FAILED_PRECONDITION)
            un = service.UnregisterAgent(
                agent_handler_pb2.UnregisterAgentRequest(agent_id=first.agent_id),
                self._ctx(port_a),
            )
            assert un.success is False and "replaced" in un.error

            # A genuinely new start of the agent (new callback) still works.
            handler_c, port_c = _start_handler("C")
            try:
                again = self._register(service, port_c, http_port)
                assert again.success is True
                assert _a2a_reply(http_port) == ["from-C"]
            finally:
                handler_c.stop(grace=None)
        finally:
            handler_a.stop(grace=None)
            handler_b.stop(grace=None)

    def test_move_to_a_busy_port_keeps_the_old_agent(
        self, workdir: Path, real_core_settings: None, real_servers: list[Any]
    ) -> None:
        """New port held by another process: fails, old agent keeps serving."""
        registry = AgentRegistry()
        service = BinduServiceImpl(registry)
        old_port = _free_port()
        busy = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        handler_a, port_a = _start_handler("A")
        handler_b, port_b = _start_handler("B")
        try:
            first = self._register(service, port_a, old_port)
            assert first.success
            moved = self._register(service, port_b, busy.getsockname()[1])
            assert moved.success is False
            assert "failed to start" in moved.error
            entry = registry.get(first.agent_id)
            assert entry is not None
            assert entry.grpc_callback_address == f"127.0.0.1:{port_a}"
            assert _a2a_reply(old_port) == ["from-A"]
        finally:
            busy.close()
            handler_a.stop(grace=None)
            handler_b.stop(grace=None)

    def test_unregister_waits_for_a_registration_of_the_same_agent(
        self, workdir: Path
    ) -> None:
        """UnregisterAgent takes the same per-id lock as RegisterAgent."""
        registry = AgentRegistry()
        service = BinduServiceImpl(registry)
        first, _, _ = _register(service, name="agent")
        inside, release = threading.Event(), threading.Event()

        def slow_core(**kwargs: Any) -> Any:
            inside.set()
            assert release.wait(10)
            return _fake_bindufy_core(**kwargs)

        done: dict[str, float] = {}
        with patch("bindu.penguin.bindufy._bindufy_core", side_effect=slow_core):
            reg = threading.Thread(
                target=service.RegisterAgent,
                args=(_register_request(name="agent"), MagicMock()),
            )
            reg.start()
            assert inside.wait(5)
            un = threading.Thread(
                target=lambda: (
                    service.UnregisterAgent(
                        agent_handler_pb2.UnregisterAgentRequest(
                            agent_id=first.agent_id
                        ),
                        MagicMock(),
                    ),
                    done.setdefault("un", time.monotonic()),
                )
            )
            un.start()
            time.sleep(0.3)
            assert "un" not in done, "unregister did not wait for the registration"
            released = time.monotonic()
            release.set()
            reg.join(5)
            un.join(5)
        assert done["un"] >= released

    def test_failed_replacement_leaves_agent_unregistered(
        self, workdir: Path, real_core_settings: None, real_servers: list[Any]
    ) -> None:
        """A replacement that cannot start: agent unregistered, keys kept."""
        registry = AgentRegistry()
        service = BinduServiceImpl(registry)
        http_port = _free_port()
        handler_a, port_a = _start_handler("A")
        try:
            assert self._register(service, port_a, http_port).success
            key_dir = workdir / ".bindu" / "agents" / "lifecycle-agent"
            keys_before = {
                p.relative_to(key_dir): p.read_bytes()
                for p in key_dir.rglob("*")
                if p.is_file()
            }
            assert keys_before

            with patch(
                "bindu.server.BinduApplication",
                side_effect=lambda **kwargs: _app_with_startup("raise"),
            ):
                failed = self._register(service, port_a, http_port)
            assert failed.success is False
            assert "failed to start" in failed.error
            assert len(registry) == 0
            assert not _listening(http_port)
            keys_after = {
                p.relative_to(key_dir): p.read_bytes()
                for p in key_dir.rglob("*")
                if p.is_file()
            }
            assert keys_after == keys_before
        finally:
            handler_a.stop(grace=None)


def _app_with_startup(behaviour: str) -> Any:
    """A tiny ASGI app whose lifespan startup succeeds, raises, or hangs."""
    from contextlib import asynccontextmanager

    from starlette.applications import Starlette

    @asynccontextmanager
    async def lifespan(app: Any) -> Any:
        if behaviour == "raise":
            raise RuntimeError("startup failed on purpose")
        if behaviour == "hang":
            import asyncio

            await asyncio.sleep(30)
        yield

    return Starlette(lifespan=lifespan)


class TestPaidRegistrationFailure:
    """A paid agent whose facilitator is unreachable gets a clear error."""

    def test_unreachable_facilitator_is_named(
        self,
        workdir: Path,
        monkeypatch: pytest.MonkeyPatch,
        real_core_settings: None,
        real_servers: list[Any],
    ) -> None:
        """Real _bindufy_core, facilitator on a closed loopback port."""
        facilitator = f"http://127.0.0.1:{_free_port()}"
        monkeypatch.setattr(app_settings.x402, "facilitator_url", facilitator)
        config = {
            "author": "dev@example.com",
            "name": "paid-agent",
            "deployment": {"url": f"http://127.0.0.1:{_free_port()}", "expose": True},
            "telemetry": False,
            "execution_cost": {"amount": "0.01", "pay_to_address": "0x" + "1" * 40},
        }
        registry = AgentRegistry()
        response = BinduServiceImpl(registry).RegisterAgent(
            agent_handler_pb2.RegisterAgentRequest(
                config_json=json.dumps(config), grpc_callback_address="127.0.0.1:1"
            ),
            MagicMock(),
        )
        assert response.success is False
        assert "x402 payment setup failed" in response.error
        assert facilitator in response.error
        assert "X402__FACILITATOR_URL" in response.error
        assert "ConnectError" in response.error
        assert len(registry) == 0
        assert real_servers == []
        assert not (workdir / ".bindu" / "agents" / "paid-agent").exists()

    def test_other_failures_keep_their_message(self, workdir: Path) -> None:
        """Failures outside x402 code are reported unchanged."""
        with patch(
            "bindu.penguin.bindufy._bindufy_core",
            side_effect=ValueError("Missing required config field(s): deployment.url"),
        ):
            response = BinduServiceImpl(AgentRegistry()).RegisterAgent(
                _register_request(name="ok"), MagicMock()
            )
        assert response.error == (
            "Registration failed: Missing required config field(s): deployment.url"
        )


class TestAgentHttpStartup:
    """RegisterAgent answers only after the agent's HTTP server is serving."""

    def _start(self, app: Any, port: int, timeout: float = 5) -> Any:
        import importlib

        bindufy_module = importlib.import_module("bindu.penguin.bindufy")
        return bindufy_module._start_background_server(
            app, "127.0.0.1", port, None, "test-server", timeout=timeout
        )

    def test_successful_start_returns_a_serving_server(self) -> None:
        """Returns only once the port accepts connections."""
        port = _free_port()
        handle = self._start(_app_with_startup("ok"), port)
        try:
            assert handle.server.started
            assert _listening(port)
        finally:
            assert handle.stop(timeout=5)
        assert not _listening(port)

    def test_startup_error_raises(self) -> None:
        """An application whose startup raises -> RuntimeError, nothing listens."""
        port = _free_port()
        with pytest.raises(RuntimeError, match="failed to start"):
            self._start(_app_with_startup("raise"), port)
        assert not _listening(port)

    def test_bind_error_raises(self) -> None:
        """Port already taken -> RuntimeError (uvicorn's SystemExit is caught)."""
        holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        holder.bind(("127.0.0.1", 0))
        holder.listen()
        try:
            with pytest.raises(RuntimeError, match="failed to start"):
                self._start(_app_with_startup("ok"), holder.getsockname()[1])
        finally:
            holder.close()

    def test_slow_startup_times_out(self) -> None:
        """A startup that never finishes -> RuntimeError after the timeout."""
        port = _free_port()
        started = time.monotonic()
        with pytest.raises(RuntimeError, match="did not start within"):
            self._start(_app_with_startup("hang"), port, timeout=0.5)
        assert time.monotonic() - started < 3

    def test_startup_timeout_default_comes_from_settings(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No explicit timeout -> GRPC__AGENT_SERVER_STARTUP_TIMEOUT is used."""
        import importlib

        from bindu.settings import app_settings

        bindufy_module = importlib.import_module("bindu.penguin.bindufy")
        monkeypatch.setattr(app_settings.grpc, "agent_server_startup_timeout", 0.5)
        with pytest.raises(RuntimeError, match="did not start within 0.5s"):
            bindufy_module._start_background_server(
                _app_with_startup("hang"), "127.0.0.1", _free_port(), None, "t"
            )

    def test_stop_timeout_default_comes_from_settings(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """stop() without a timeout waits GRPC__AGENT_SERVER_STOP_TIMEOUT."""
        from bindu.penguin.bindufy import BackgroundServer
        from bindu.settings import app_settings

        monkeypatch.setattr(app_settings.grpc, "agent_server_stop_timeout", 0.25)
        thread = MagicMock()
        thread.is_alive.return_value = False
        BackgroundServer(MagicMock(), thread, "127.0.0.1", _free_port()).stop()
        thread.join.assert_called_once_with(0.25)

        thread.join.reset_mock()
        BackgroundServer(MagicMock(), thread, "127.0.0.1", _free_port()).stop(timeout=3)
        thread.join.assert_called_once_with(3)

    def test_registration_fails_when_app_startup_raises(
        self, workdir: Path, real_core_settings: None, log_lines: list[str]
    ) -> None:
        """Real _bindufy_core with an app whose startup raises.

        RegisterAgent reports failure, the registry has no entry, the key
        folder this registration created is gone, and nothing listens.
        """
        port = _free_port()
        config = {
            "author": "dev@example.com",
            "name": "broken-agent",
            "deployment": {"url": f"http://127.0.0.1:{port}", "expose": True},
            "telemetry": False,
        }
        registry = AgentRegistry()
        with patch(
            "bindu.server.BinduApplication",
            side_effect=lambda **kwargs: _app_with_startup("raise"),
        ):
            response = BinduServiceImpl(registry).RegisterAgent(
                agent_handler_pb2.RegisterAgentRequest(
                    config_json=json.dumps(config),
                    grpc_callback_address="localhost:50052",
                ),
                MagicMock(),
            )
        assert response.success is False
        assert "failed to start" in response.error
        assert len(response.error) < 300
        assert len(registry) == 0
        assert not (workdir / ".bindu" / "agents" / "broken-agent").exists()
        assert not _listening(port)


class TestConfigShape:
    """Malformed or pathological config_json is refused cleanly."""

    def test_deeply_nested_json_is_invalid_argument(self, workdir: Path) -> None:
        """200k levels of nesting -> INVALID_ARGUMENT, not an uncaught error."""
        deep = '{"author": "a@example.com", "name": "x", "d": ' + "[" * 200_000
        deep += "]" * 200_000 + "}"
        context = MagicMock()
        response = BinduServiceImpl(AgentRegistry()).RegisterAgent(
            agent_handler_pb2.RegisterAgentRequest(
                config_json=deep, grpc_callback_address="localhost:1"
            ),
            context,
        )
        assert response.success is False
        context.set_code.assert_called_once_with(grpc.StatusCode.INVALID_ARGUMENT)

    def test_nesting_over_limit_is_invalid_argument(self, workdir: Path) -> None:
        """Parseable but deeper than MAX_CONFIG_DEPTH -> INVALID_ARGUMENT."""
        nested: Any = 1
        for _ in range(MAX_CONFIG_DEPTH):
            nested = {"n": nested}
        resp, ctx, core = _register_config(
            BinduServiceImpl(AgentRegistry()),
            {**TS_SDK_CONFIG, "extra_metadata": nested},
        )
        assert resp.success is False
        ctx.set_code.assert_called_once_with(grpc.StatusCode.INVALID_ARGUMENT)
        assert "nested" in ctx.set_details.call_args.args[0]
        core.assert_not_called()

    def test_invalid_json_is_invalid_argument(self, workdir: Path) -> None:
        """Unparseable JSON -> INVALID_ARGUMENT with the parser's message."""
        context = MagicMock()
        response = BinduServiceImpl(AgentRegistry()).RegisterAgent(
            agent_handler_pb2.RegisterAgentRequest(
                config_json="not json", grpc_callback_address="localhost:1"
            ),
            context,
        )
        assert response.success is False
        assert "Invalid config_json" in response.error
        context.set_code.assert_called_once_with(grpc.StatusCode.INVALID_ARGUMENT)


# ---------------------------------------------------------------------------
# Name validation and containment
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
    "🚀" * 128,  # 128 characters, 512 bytes
    "🚀" * 64,  # 64 characters, 256 bytes
    "a\nb",
    "a\rb",
    "a\tb",
    "\x1b[31mred",
    "a\x7fb",
    "a b",
    "a b",
    "a\ud800b",  # lone surrogate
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
        """Traversal, separators, controls, oversize -> INVALID_ARGUMENT."""
        tmp_root = workdir.parent.parent
        before = sorted(p for p in tmp_root.rglob("*"))
        service = BinduServiceImpl(AgentRegistry())
        context = MagicMock()
        request = agent_handler_pb2.RegisterAgentRequest(
            config_json=json.dumps({"author": "a@example.com", "name": name}),
            grpc_callback_address="localhost:50052",
        )

        with patch("bindu.penguin.bindufy._bindufy_core") as core:
            response = service.RegisterAgent(request, context)

        assert response.success is False
        context.set_code.assert_called_once_with(grpc.StatusCode.INVALID_ARGUMENT)
        core.assert_not_called()
        # Nothing created anywhere: not in cwd, not above it.
        assert sorted(p for p in tmp_root.rglob("*")) == before
        assert not (tmp_root / "escaped").exists()
        assert not (workdir / ".bindu").exists()

    def test_missing_name_is_rejected_not_defaulted(self, workdir: Path) -> None:
        """No 'name' -> INVALID_ARGUMENT; no .bindu/agents/unknown folder."""
        service = BinduServiceImpl(AgentRegistry())
        context = MagicMock()
        request = agent_handler_pb2.RegisterAgentRequest(
            config_json=json.dumps({"author": "a@example.com"}),
            grpc_callback_address="localhost:50052",
        )
        with patch("bindu.penguin.bindufy._bindufy_core") as core:
            response = service.RegisterAgent(request, context)
        assert response.success is False
        context.set_code.assert_called_once_with(grpc.StatusCode.INVALID_ARGUMENT)
        assert "name" in context.set_details.call_args.args[0]
        core.assert_not_called()
        assert not (workdir / ".bindu" / "agents" / "unknown").exists()
        assert not (workdir / ".bindu").exists()

    def test_max_length_name_is_accepted(self, workdir: Path) -> None:
        """Exactly 128 characters is still fine."""
        assert resolve_agent_key_dir("x" * 128) == Path(".bindu/agents/" + "x" * 128)

    def test_longest_multibyte_name_creates_its_folder(self, workdir: Path) -> None:
        """63 emoji (252 bytes) is accepted and the folder really gets created."""
        name = "🚀" * 63
        response, context, core = _register(
            BinduServiceImpl(AgentRegistry()), name=name
        )
        assert response.success is True, response.error
        context.set_code.assert_not_called()
        assert (workdir / ".bindu" / "agents" / name).is_dir()

    def test_symlink_inside_agents_dir_is_rejected(self, workdir: Path) -> None:
        """.bindu/agents/<name> -> outside is caught by resolve()."""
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
        """The key writer refuses a symlinked <name>/.bindu outside the root."""
        outside = workdir.parent / "outside-keys"
        outside.mkdir()
        agent_dir = workdir / ".bindu" / "agents" / "agent"
        agent_dir.mkdir(parents=True)
        (agent_dir / ".bindu").symlink_to(outside, target_is_directory=True)

        ext = DIDAgentExtension(
            recreate_keys=True,
            key_dir=Path(".bindu/agents/agent/.bindu"),
            author="a@example.com",
            agent_name="agent",
            agent_id="00000000-0000-0000-0000-000000000001",
        )
        with pytest.raises(ValueError, match="outside"):
            ext.generate_and_save_key_pair()
        assert list(outside.iterdir()) == []

    def test_key_writer_refuses_symlinked_key_file(self, workdir: Path) -> None:
        """A key file planted as a symlink is never written through."""
        outside = workdir.parent / "victim.pem"
        outside.write_bytes(b"do not touch")
        pki = workdir / ".bindu" / "agents" / "agent" / ".bindu"
        pki.mkdir(parents=True)
        ext = DIDAgentExtension(
            recreate_keys=True,
            key_dir=Path(".bindu/agents/agent/.bindu"),
            author="a@example.com",
            agent_name="agent",
            agent_id="00000000-0000-0000-0000-000000000001",
        )
        ext.private_key_path.symlink_to(outside)
        with pytest.raises(OSError, match="symlink"):
            ext.generate_and_save_key_pair()
        assert outside.read_bytes() == b"do not touch"

    def test_key_reader_refuses_symlinked_key_file(self, workdir: Path) -> None:
        """Existing keys behind symlinks are not read (no key from elsewhere)."""
        source = DIDAgentExtension(
            recreate_keys=True,
            key_dir=workdir.parent / "elsewhere",
            author="a@example.com",
            agent_name="agent",
            agent_id="00000000-0000-0000-0000-000000000001",
        )
        source.generate_and_save_key_pair()
        pki = workdir / ".bindu" / "agents" / "agent" / ".bindu"
        pki.mkdir(parents=True)
        ext = DIDAgentExtension(
            recreate_keys=False,
            key_dir=Path(".bindu/agents/agent/.bindu"),
            author="a@example.com",
            agent_name="agent",
            agent_id="00000000-0000-0000-0000-000000000001",
        )
        ext.private_key_path.symlink_to(source.private_key_path)
        ext.public_key_path.symlink_to(source.public_key_path)
        ext.generate_and_save_key_pair()  # keys "exist": nothing written
        with pytest.raises(OSError, match="symlink"):
            ext.private_key  # noqa: B018 - the property loads the key

    def test_vault_restore_is_confined_too(self, workdir: Path) -> None:
        """Restoring keys from Vault applies the same folder and file checks."""
        import asyncio

        from bindu.utils.http import vault_client

        outside = workdir.parent / "outside-keys"
        outside.mkdir()
        (workdir / ".bindu" / "agents").mkdir(parents=True)
        (workdir / ".bindu" / "agents" / "link").symlink_to(
            outside, target_is_directory=True
        )
        fake_vault = MagicMock()

        async def get_did_keys(_agent_id: str) -> dict[str, str]:
            keys = {"did": "did:x", "public_key": "PUB"}
            keys["private_key"] = "PRIV"  # pragma: allowlist secret
            return keys

        async def close() -> None:
            return None

        fake_vault.get_did_keys = get_did_keys
        fake_vault.close = close
        with patch.object(vault_client, "VaultClient", return_value=fake_vault):
            restored = asyncio.run(
                vault_client.restore_did_keys_from_vault(
                    "agent-id", Path(".bindu/agents/link/.bindu")
                )
            )
            assert restored is None
            assert list(outside.iterdir()) == []

            # A contained folder restores, and never through a symlinked file.
            good = Path(".bindu/agents/good/.bindu")
            good.mkdir(parents=True)
            victim = workdir.parent / "victim.pem"
            victim.write_text("do not touch")
            (good / app_settings.did.private_key_filename).symlink_to(victim)
            assert (
                asyncio.run(vault_client.restore_did_keys_from_vault("agent-id", good))
                is None
            )
            assert victim.read_text() == "do not touch"
            (good / app_settings.did.private_key_filename).unlink()
            assert (
                asyncio.run(vault_client.restore_did_keys_from_vault("agent-id", good))
                == "did:x"
            )
            private = good / app_settings.did.private_key_filename
            assert private.read_text() == "PRIV"
            assert private.stat().st_mode & 0o777 == 0o600

    def test_key_writer_refuses_traversal_path(self, workdir: Path) -> None:
        """The containment check is repeated in the key writer."""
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
            "family 👨‍👩‍👧",  # zero-width joiners are allowed
            "a" * 128,
        ],
    )
    def test_legitimate_names_keep_their_folder(self, workdir: Path, name: str) -> None:
        """Same folder as the earlier f-string, so existing DIDs are unchanged."""
        legacy_key_dir = Path(f".bindu/agents/{name}")
        assert resolve_agent_key_dir(name) == legacy_key_dir

        response, context, core = _register(
            BinduServiceImpl(AgentRegistry()), name=name
        )
        assert response.success is True, response.error
        assert core.call_args.kwargs["key_dir"] == legacy_key_dir
        context.set_code.assert_not_called()

    def test_existing_keys_reused_so_did_is_stable(self, workdir: Path) -> None:
        """Keys written at the earlier path are reused -> same DID."""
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


class TestFailedRegistrationCleanup:
    """A failed registration leaves no new folder behind."""

    def test_failure_removes_folder_it_created(self, workdir: Path) -> None:
        """The core fails -> the freshly created key folder is removed."""
        service = BinduServiceImpl(AgentRegistry())
        context = MagicMock()

        def failing_core(**kwargs: Any) -> Any:
            key_dir = Path(kwargs["key_dir"])
            assert key_dir.is_dir()
            (key_dir / ".bindu").mkdir()
            (key_dir / ".bindu" / "private.pem").write_text("k")
            raise ValueError("Missing required config field(s): deployment.url")

        with patch("bindu.penguin.bindufy._bindufy_core", side_effect=failing_core):
            response = service.RegisterAgent(_register_request(name="fails"), context)
        assert response.success is False
        assert "deployment.url" in response.error
        assert not (workdir / ".bindu" / "agents" / "fails").exists()

    def test_failure_keeps_folder_that_already_existed(self, workdir: Path) -> None:
        """An existing agent's keys are never removed by a failed attempt."""
        existing = workdir / ".bindu" / "agents" / "kept" / ".bindu"
        existing.mkdir(parents=True)
        (existing / "private.pem").write_text("original")

        service = BinduServiceImpl(AgentRegistry())
        with patch(
            "bindu.penguin.bindufy._bindufy_core", side_effect=ValueError("boom")
        ):
            response = service.RegisterAgent(
                _register_request(name="kept"), MagicMock()
            )
        assert response.success is False
        assert (existing / "private.pem").read_text() == "original"


# ---------------------------------------------------------------------------
# Name / agent_id collisions between live agents
# ---------------------------------------------------------------------------


class TestCollisions:
    """Two different authors cannot run agents with the same name or id at once.

    This is a collision guard, not an ownership boundary: author, name and
    agent_id are caller-chosen, and anyone who can call the port administers
    the core. The last tests here pin that down.
    """

    def test_same_name_different_author_refused(self, workdir: Path) -> None:
        """Same name, different author -> ALREADY_EXISTS, core never runs."""
        service = BinduServiceImpl(AgentRegistry())
        assert _register(service, name="shared")[0].success

        resp, ctx, core = _register(
            service, name="shared", author="other@example.com", callback="localhost:2"
        )
        assert resp.success is False
        ctx.set_code.assert_called_once_with(grpc.StatusCode.ALREADY_EXISTS)
        core.assert_not_called()

    def test_case_variant_name_refused(self, workdir: Path) -> None:
        """'SHARED' shares 'shared''s folder on macOS/Windows; refused."""
        service = BinduServiceImpl(AgentRegistry())
        assert _register(service, name="shared")[0].success
        resp, ctx, _ = _register(
            service, name="SHARED", author="other@example.com", callback="localhost:2"
        )
        assert resp.success is False
        ctx.set_code.assert_called_once_with(grpc.StatusCode.ALREADY_EXISTS)

    def test_explicit_id_collision_refused(self, workdir: Path) -> None:
        """A config 'id' equal to a live agent's id, other author: refused."""
        service = BinduServiceImpl(AgentRegistry())
        first, _, _ = _register(service, name="first")
        resp, ctx, core = _register(
            service,
            name="second",
            author="other@example.com",
            callback="localhost:2",
            id=first.agent_id,
        )
        assert resp.success is False
        ctx.set_code.assert_called_once_with(grpc.StatusCode.ALREADY_EXISTS)
        core.assert_not_called()

    def test_recreate_keys_is_refused_over_grpc(self, workdir: Path) -> None:
        """recreate_keys is a core-level key: the registration is refused."""
        response, ctx, core = _register(
            BinduServiceImpl(AgentRegistry()), name="agent", recreate_keys=True
        )
        assert response.success is False
        ctx.set_code.assert_called_once_with(grpc.StatusCode.INVALID_ARGUMENT)
        core.assert_not_called()

    def test_restart_from_new_callback_is_allowed(
        self, workdir: Path, log_lines: list[str]
    ) -> None:
        """Same author and name from a new callback port: re-registers at once."""
        registry = AgentRegistry()
        service = BinduServiceImpl(registry)
        first, _, _ = _register(service, name="agent", callback="127.0.0.1:50052")
        assert first.success

        resp, ctx, core = _register(service, name="agent", callback="127.0.0.1:50053")
        assert resp.success is True, resp.error
        ctx.set_code.assert_not_called()
        core.assert_called_once()
        assert resp.agent_id == first.agent_id
        entry = registry.get(resp.agent_id)
        assert entry is not None
        assert entry.grpc_callback_address == "127.0.0.1:50053"
        assert len(registry) == 1
        assert any(
            "callback '127.0.0.1:50052' -> '127.0.0.1:50053'" in line
            for line in log_lines
        )

    def test_same_owner_retry_reregisters(self, workdir: Path) -> None:
        """Same author and callback (e.g. a retry) re-registers."""
        service = BinduServiceImpl(AgentRegistry())
        assert _register(service, name="agent")[0].success
        assert _register(service, name="agent")[0].success

    def test_stale_agent_can_be_replaced_by_other_author(self, workdir: Path) -> None:
        """No heartbeat for >90s: the name is free again."""
        registry = AgentRegistry()
        service = BinduServiceImpl(registry)
        first, _, _ = _register(service, name="agent")
        entry = registry.get(first.agent_id)
        assert entry is not None
        entry.last_heartbeat = datetime.now(timezone.utc) - timedelta(minutes=5)

        resp, ctx, _ = _register(
            service, name="agent", author="other@example.com", callback="localhost:6"
        )
        assert resp.success is True
        ctx.set_code.assert_not_called()
        assert registry.get(first.agent_id) is None
        assert len(registry) == 1

    def test_unregister_then_register_by_other_author_succeeds(
        self, workdir: Path
    ) -> None:
        """After UnregisterAgent the name is free, for any author.

        UnregisterAgent has no ownership check (it is an administrator
        action), so whoever can call the port can free a name and register
        a different author under it; that registration gets the same key
        folder. Documented as the expected outcome.
        """
        registry = AgentRegistry()
        service = BinduServiceImpl(registry)
        first, _, _ = _register(service, name="agent")
        service.UnregisterAgent(
            agent_handler_pb2.UnregisterAgentRequest(agent_id=first.agent_id),
            MagicMock(),
        )
        resp, ctx, core = _register(
            service, name="agent", author="other@example.com", callback="localhost:2"
        )
        assert resp.success is True
        ctx.set_code.assert_not_called()
        assert core.call_args.kwargs["key_dir"] == Path(".bindu/agents/agent")

    def test_copied_author_and_callback_replace_the_entry(self, workdir: Path) -> None:
        """Author and callback are not secrets: copying them is accepted.

        A caller that sends the same author and name (both visible in the
        agent card) is treated as the same agent and replaces the entry.
        The collision guard cannot tell the two apart; only the port's
        token decides who may call it.
        """
        registry = AgentRegistry()
        service = BinduServiceImpl(registry)
        first, _, _ = _register(service, name="agent", callback="localhost:50052")
        resp, ctx, _ = _register(service, name="agent", callback="localhost:50052")
        assert resp.success is True
        ctx.set_code.assert_not_called()
        assert resp.agent_id == first.agent_id
        assert len(registry) == 1


# ---------------------------------------------------------------------------
# Concurrency: per-name locks
# ---------------------------------------------------------------------------


class TestRegistrationConcurrency:
    """A slow registration blocks only registrations of the same name or id."""

    def test_slow_registration_does_not_block_others(self, workdir: Path) -> None:
        """While 'slow' is inside _bindufy_core, 'fast' and heartbeats proceed."""
        registry = AgentRegistry()
        service = BinduServiceImpl(registry)
        inside = threading.Event()
        release = threading.Event()

        def core(**kwargs: Any) -> Any:
            if kwargs["config"]["name"] == "slow":
                inside.set()
                assert release.wait(10)
            return _fake_bindufy_core(**kwargs)

        results: dict[str, Any] = {}

        def run(name: str) -> None:
            results[name] = service.RegisterAgent(
                _register_request(name=name), MagicMock()
            )

        registry.register("hb-id", "localhost:1", MagicMock(), name="hb")
        with patch("bindu.penguin.bindufy._bindufy_core", side_effect=core):
            slow = threading.Thread(target=run, args=("slow",))
            slow.start()
            assert inside.wait(5)

            fast = threading.Thread(target=run, args=("fast",))
            fast.start()
            fast.join(timeout=5)
            assert not fast.is_alive(), "registration of another name was blocked"
            assert results["fast"].success is True

            hb = service.Heartbeat(
                agent_handler_pb2.HeartbeatRequest(agent_id="hb-id"), MagicMock()
            )
            assert hb.acknowledged is True

            release.set()
            slow.join(timeout=5)
        assert results["slow"].success is True
        assert len(service._register_locks) == 0

    def test_registrations_over_the_limit_fail_fast(self, workdir: Path) -> None:
        """No running or waiting room left: RESOURCE_EXHAUSTED at once."""
        service = BinduServiceImpl(
            AgentRegistry(), max_concurrent_registrations=1, max_waiting_registrations=0
        )
        inside = threading.Event()
        release = threading.Event()

        def core(**kwargs: Any) -> Any:
            inside.set()
            assert release.wait(10)
            return _fake_bindufy_core(**kwargs)

        with patch("bindu.penguin.bindufy._bindufy_core", side_effect=core):
            slow = threading.Thread(
                target=service.RegisterAgent,
                args=(_register_request(name="slow"), MagicMock()),
            )
            slow.start()
            assert inside.wait(5)
            context = MagicMock()
            started = time.monotonic()
            response = service.RegisterAgent(_register_request(name="other"), context)
            assert time.monotonic() - started < 1
            release.set()
            slow.join(timeout=5)
        assert response.success is False
        context.set_code.assert_called_once_with(grpc.StatusCode.RESOURCE_EXHAUSTED)
        # The slot is released: the next registration goes through.
        assert _register(service, name="after")[0].success

    def test_heartbeat_not_starved_by_slow_registrations(self, workdir: Path) -> None:
        """Pool of 4, four slow registrations: a heartbeat still answers fast."""
        registry = AgentRegistry()
        registry.register("hb-id", "localhost:1", MagicMock(), name="hb")
        port = _free_port()
        server = start_grpc_server(
            registry=registry, host="127.0.0.1", port=port, token=TOKEN, max_workers=4
        )
        release = threading.Event()

        def core(**kwargs: Any) -> Any:
            assert release.wait(15)
            return _fake_bindufy_core(**kwargs)

        codes: list[Any] = []

        def register(name: str) -> None:
            channel, stub = _stub(port)
            try:
                stub.RegisterAgent(
                    _register_request(name=name), metadata=_auth(), timeout=20
                )
                codes.append(grpc.StatusCode.OK)
            except grpc.RpcError as e:
                codes.append(cast(grpc.Call, e).code())
            finally:
                channel.close()

        channel, stub = _stub(port)
        try:
            with patch("bindu.penguin.bindufy._bindufy_core", side_effect=core):
                threads = [
                    threading.Thread(target=register, args=(f"slow-{i}",))
                    for i in range(4)
                ]
                for t in threads:
                    t.start()
                time.sleep(0.5)  # let all four reach the server
                started = time.monotonic()
                hb = stub.Heartbeat(
                    agent_handler_pb2.HeartbeatRequest(agent_id="hb-id"),
                    metadata=_auth(),
                    timeout=5,
                )
                elapsed = time.monotonic() - started
                release.set()
                for t in threads:
                    t.join(timeout=10)
        finally:
            release.set()
            channel.close()
            server.stop(grace=None)
        assert hb.acknowledged is True
        assert elapsed < 1, f"heartbeat waited {elapsed:.1f}s"
        # 2 run, 1 waits for a slot (and gets one once released), 1 is
        # refused at once; at least one thread was always free.
        assert codes.count(grpc.StatusCode.RESOURCE_EXHAUSTED) >= 1
        assert codes.count(grpc.StatusCode.OK) >= 2
        assert len(codes) == 4

    def _hold_slot(
        self, service: BinduServiceImpl, release: threading.Event
    ) -> tuple[threading.Thread, threading.Event]:
        inside = threading.Event()

        def core(**kwargs: Any) -> Any:
            if kwargs["config"]["name"] == "holder":
                inside.set()
                assert release.wait(10)
            return _fake_bindufy_core(**kwargs)

        patcher = patch("bindu.penguin.bindufy._bindufy_core", side_effect=core)
        patcher.start()
        self._patchers.append(patcher)
        holder = threading.Thread(
            target=service.RegisterAgent,
            args=(_register_request(name="holder"), MagicMock()),
        )
        holder.start()
        assert inside.wait(5)
        return holder, inside

    @pytest.fixture(autouse=True)
    def _cleanup_patchers(self) -> Iterator[None]:
        self._patchers: list[Any] = []
        yield
        for patcher in self._patchers:
            patcher.stop()

    def test_registration_waits_briefly_for_a_slot(self, workdir: Path) -> None:
        """A slot freed within the wait: the waiting registration succeeds."""
        service = BinduServiceImpl(
            AgentRegistry(), max_concurrent_registrations=1, max_waiting_registrations=1
        )
        release = threading.Event()
        holder, _ = self._hold_slot(service, release)
        threading.Timer(0.3, release.set).start()
        context = MagicMock()
        response = service.RegisterAgent(_register_request(name="waiter"), context)
        holder.join(timeout=5)
        assert response.success is True, response.error
        context.set_code.assert_not_called()

    def test_wait_for_a_slot_is_bounded(
        self, workdir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Slot not freed within REGISTRATION_SLOT_WAIT: RESOURCE_EXHAUSTED."""
        import bindu.grpc.service as service_module

        monkeypatch.setattr(service_module, "REGISTRATION_SLOT_WAIT", 0.3)
        service = BinduServiceImpl(
            AgentRegistry(), max_concurrent_registrations=1, max_waiting_registrations=1
        )
        release = threading.Event()
        holder, _ = self._hold_slot(service, release)
        context = MagicMock()
        started = time.monotonic()
        response = service.RegisterAgent(_register_request(name="waiter"), context)
        waited = time.monotonic() - started
        release.set()
        holder.join(timeout=5)
        assert response.success is False
        context.set_code.assert_called_once_with(grpc.StatusCode.RESOURCE_EXHAUSTED)
        assert 0.25 <= waited < 2

    def test_same_name_registrations_are_serialized(self, workdir: Path) -> None:
        """Two registrations of one name never run _bindufy_core together."""
        service = BinduServiceImpl(AgentRegistry())
        active = 0
        peak = 0
        guard = threading.Lock()

        def core(**kwargs: Any) -> Any:
            nonlocal active, peak
            with guard:
                active += 1
                peak = max(peak, active)
            time.sleep(0.1)
            with guard:
                active -= 1
            return _fake_bindufy_core(**kwargs)

        with patch("bindu.penguin.bindufy._bindufy_core", side_effect=core):
            threads = [
                threading.Thread(
                    target=service.RegisterAgent,
                    args=(_register_request(name=name), MagicMock()),
                )
                for name in ("same", "SAME", "same")
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5)
        assert peak == 1
        assert len(service._register_locks) == 0

    def test_unregister_waits_only_briefly_for_a_running_registration(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A registration holding the agent's lock: UNAVAILABLE, thread freed."""
        import bindu.grpc.service as service_module

        monkeypatch.setattr(service_module, "UNREGISTER_LOCK_WAIT", 0.3)
        registry = AgentRegistry()
        registry.register("agent-x", "127.0.0.1:50052", MagicMock(), name="x")
        service = BinduServiceImpl(registry)
        holding = threading.Event()
        release = threading.Event()

        def slow_registration() -> None:
            with service._register_locks.hold("id:agent-x"):
                holding.set()
                release.wait(5)

        holder = threading.Thread(target=slow_registration)
        holder.start()
        assert holding.wait(5)
        try:
            context = MagicMock()
            context.invocation_metadata.return_value = ()
            started = time.monotonic()
            response = service.UnregisterAgent(
                agent_handler_pb2.UnregisterAgentRequest(agent_id="agent-x"), context
            )
            waited = time.monotonic() - started
        finally:
            release.set()
            holder.join(timeout=5)
        assert response.success is False
        assert "retry" in response.error
        context.set_code.assert_called_once_with(grpc.StatusCode.UNAVAILABLE)
        assert 0.25 <= waited < 2
        # Nothing was removed, no lock slot leaked, and a retry succeeds.
        assert registry.get("agent-x") is not None
        assert len(service._register_locks) == 0
        context = MagicMock()
        context.invocation_metadata.return_value = ()
        retry = service.UnregisterAgent(
            agent_handler_pb2.UnregisterAgentRequest(agent_id="agent-x"), context
        )
        assert retry.success is True


# ---------------------------------------------------------------------------
# The token never leaks
# ---------------------------------------------------------------------------


class TestTokenLeakage:
    """The token stays out of logs and settings reprs."""

    def test_token_not_in_settings_repr(self) -> None:
        """repr(GrpcSettings) hides the token."""
        settings = GrpcSettings(token=SecretStr(TOKEN))
        assert TOKEN not in repr(settings)
        assert TOKEN not in str(settings)
        assert TOKEN not in settings.model_dump_json()

    def test_token_not_logged(self, token_server: Any, log_lines: list[str]) -> None:
        """Accepted and rejected calls never log the token."""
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
        """The token is env-only; there is no argv flag to leak via ps."""
        import bindu.cli as cli

        source = Path(cli.__file__).read_text()
        assert "--grpc-token" not in source
        assert "--token" not in source
        assert os.environ.get("GRPC__TOKEN") != TOKEN


FAKE = "\n2026-01-01 00:00:00 | CRITICAL | forged line"


class TestCallerValuesInLogs:
    """Caller-supplied values are logged as bounded reprs, never raw lines."""

    def _assert_no_forged_line(self, log_lines: list[str]) -> None:
        assert log_lines, "expected log output"
        for line in log_lines:
            assert "\n2026-01-01" not in line, line

    def test_callback_and_unknown_keys_are_escaped(
        self, workdir: Path, log_lines: list[str]
    ) -> None:
        """Callback address and unknown key names with line breaks stay one line."""
        service = BinduServiceImpl(AgentRegistry())
        _register(service, name="agent", callback="localhost:1" + FAKE)
        _register_config(service, {**TS_SDK_CONFIG, "x" + FAKE: 1})
        self._assert_no_forged_line(log_lines)
        assert any("forged line" in line for line in log_lines)  # shown, escaped

    def test_heartbeat_and_unregister_ids_are_escaped(
        self, log_lines: list[str]
    ) -> None:
        """Unknown agent ids in Heartbeat/UnregisterAgent are escaped."""
        service = BinduServiceImpl(AgentRegistry())
        service.Heartbeat(
            agent_handler_pb2.HeartbeatRequest(agent_id="a" + FAKE), MagicMock()
        )
        service.UnregisterAgent(
            agent_handler_pb2.UnregisterAgentRequest(agent_id="a" + FAKE), MagicMock()
        )
        self._assert_no_forged_line(log_lines)

    def test_failure_message_is_escaped_and_bounded(
        self, workdir: Path, log_lines: list[str]
    ) -> None:
        """An exception echoing caller input is logged as one bounded line."""
        service = BinduServiceImpl(AgentRegistry())
        with patch(
            "bindu.penguin.bindufy._bindufy_core",
            side_effect=ValueError("bad value" + FAKE + "y" * 1000),
        ):
            service.RegisterAgent(_register_request(name="ok"), MagicMock())
        errors = [line for line in log_lines if "Registration failed" in line]
        assert errors
        assert all(len(line) < 700 for line in errors)
        self._assert_no_forged_line(
            [line for line in log_lines if "Traceback" not in line]
        )

    def test_safe_repr_bounds_and_escapes(self) -> None:
        """safe_repr escapes control characters and truncates."""
        from bindu.grpc.registry import safe_repr

        assert safe_repr("a\nb") == "'a\\nb'"
        assert len(safe_repr("x" * 1000)) == 123

    def test_version_with_line_break_is_logged_escaped(
        self,
        workdir: Path,
        log_lines: list[str],
        real_core_settings: None,
        real_servers: list[Any],
    ) -> None:
        """Real _bindufy_core: a CR/LF in version never starts a log line."""
        response, _, _ = _register_config(
            BinduServiceImpl(AgentRegistry()), {"author": "a@example.com", "name": "v"}
        )  # warm-up with the fake core (keeps imports out of the timing)
        assert response.success
        config = {
            "author": "dev@example.com",
            "name": "version-agent",
            "version": "1.0" + FAKE,
            "deployment": {"url": f"http://127.0.0.1:{_free_port()}", "expose": True},
            "telemetry": False,
        }
        real = BinduServiceImpl(AgentRegistry()).RegisterAgent(
            agent_handler_pb2.RegisterAgentRequest(
                config_json=json.dumps(config), grpc_callback_address="127.0.0.1:1"
            ),
            MagicMock(),
        )
        assert real.success is True, real.error
        assert any("Creating agent manifest" in line for line in log_lines)
        self._assert_no_forged_line(log_lines)


class TestAuthorAndExecutionCost:
    """Values that reach the DID or x402 log lines must be single-line."""

    @pytest.mark.parametrize(
        "author", [None, "", "   ", 7, "a\nb@example.com", "a\rb", "x" * 257]
    )
    def test_bad_author_is_invalid_argument(self, workdir: Path, author: Any) -> None:
        """Missing, blank, non-string, multi-line or overlong author: refused."""
        resp, ctx, core = _register_config(
            BinduServiceImpl(AgentRegistry()), {"name": "agent", "author": author}
        )
        assert resp.success is False
        ctx.set_code.assert_called_once_with(grpc.StatusCode.INVALID_ARGUMENT)
        core.assert_not_called()
        assert not (workdir / ".bindu").exists()

    @pytest.mark.parametrize("field", ["amount", "token", "network", "pay_to_address"])
    def test_multiline_execution_cost_is_refused(self, field: str) -> None:
        """execution_cost string fields must be one bounded line."""
        with pytest.raises(InvalidSdkConfigError, match=field):
            filter_sdk_config({"execution_cost": {"amount": "1", field: "a\nb"}})
        with pytest.raises(InvalidSdkConfigError, match=field):
            filter_sdk_config({"execution_cost": [{"amount": "1", field: "x" * 129}]})

    def test_normal_execution_cost_passes(self) -> None:
        """The usual x402 config is accepted unchanged."""
        cost = {
            "amount": "0.01",
            "token": "USDC",
            "network": "base-sepolia",
            "pay_to_address": "0xabc",
        }
        kept, _ = filter_sdk_config({"execution_cost": [cost]})
        assert kept["execution_cost"] == [cost]


def _ipv6_loopback_listener() -> socket.socket | None:
    """A raw TCP listener on [::1] (ephemeral port), or None without IPv6."""
    try:
        sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        sock.bind(("::1", 0))
    except OSError:
        return None
    sock.listen()
    sock.settimeout(0.2)
    return sock


class TestLoopbackCallback:
    """The core dials an SDK callback on 127.0.0.1, never via the name localhost."""

    @pytest.mark.parametrize(
        "given,expected",
        [
            ("localhost:50052", "127.0.0.1:50052"),
            ("LocalHost:1", "127.0.0.1:1"),
            ("localhost.:2", "127.0.0.1:2"),
            ("LOCALHOST.:3", "127.0.0.1:3"),
            ("dns:///localhost:7", "127.0.0.1:7"),
            ("dns:localhost:8", "127.0.0.1:8"),
            ("DNS:///localhost.:9", "127.0.0.1:9"),
            ("dns://8.8.8.8/localhost:10", "127.0.0.1:10"),
            ("agent.localhost:11", "127.0.0.1:11"),
            ("localhost6:12", "127.0.0.1:12"),
            ("ip6-localhost:13", "127.0.0.1:13"),
            ("localhost.localdomain:14", "127.0.0.1:14"),
            ("localhost", "localhost"),  # no port: not a valid callback
            ("dns:localhost", "dns:localhost"),
            ("127.0.0.1:50052", "127.0.0.1:50052"),
            ("[::1]:50052", "[::1]:50052"),
            ("10.0.0.5:50052", "10.0.0.5:50052"),
            ("notlocalhost:1", "notlocalhost:1"),
            ("ipv4:127.0.0.1:1", "ipv4:127.0.0.1:1"),
            ("localhost:abc", "localhost:abc"),
        ],
    )
    def test_normalize_callback_address(self, given: str, expected: str) -> None:
        """Only a localhost host with a numeric port is rewritten."""
        assert normalize_callback_address(given) == expected

    def test_localhost_callback_is_dialed_as_ipv4(self, workdir: Path) -> None:
        """RegisterAgent hands GrpcAgentClient and the registry 127.0.0.1."""
        registry = AgentRegistry()
        with patch("bindu.grpc.service.GrpcAgentClient") as client:
            response, _, _ = _register(
                BinduServiceImpl(registry), name="agent", callback="localhost:5005"
            )
        assert response.success is True
        assert client.call_args.kwargs["callback_address"] == "127.0.0.1:5005"
        entry = registry.get(response.agent_id)
        assert entry is not None
        assert entry.grpc_callback_address == "127.0.0.1:5005"

    @pytest.mark.parametrize(
        "spelling",
        [
            "localhost:{port}",
            "localhost.:{port}",
            "LOCALHOST:{port}",
            "dns:///localhost:{port}",
            "dns:localhost:{port}",
            "dns:///localhost.:{port}",
            " localhost:{port} ",
        ],
    )
    def test_ipv6_listener_on_callback_port_gets_nothing(self, spelling: str) -> None:
        """A process on [::1]:<port> is never contacted, however localhost is spelled."""
        trap = _ipv6_loopback_listener()
        if trap is None:
            pytest.skip("no IPv6 loopback")
        port = trap.getsockname()[1]
        connections = 0
        try:
            target = normalize_callback_address(spelling.format(port=port))
            channel = grpc.insecure_channel(target)
            with pytest.raises(grpc.FutureTimeoutError):
                grpc.channel_ready_future(channel).result(timeout=1)
            channel.close()
            while True:
                try:
                    conn, _ = trap.accept()
                except OSError:
                    break
                connections += 1
                conn.close()
        finally:
            trap.close()
        assert connections == 0


class TestCallbackForm:
    """A callback must be a plain host:port; odd spellings are refused."""

    @pytest.mark.parametrize(
        "address",
        [
            "dns:///local%68ost:{port}",
            "local%68ost:{port}",
            "local host:{port}",
            "localhost:{port}\x00",
            "local\nhost:{port}",
            "unix:/tmp/sock",
            "ipv4:127.0.0.1:{port}",
            "localhost",
            "localhost:0",
            "localhost:70000",
            "http://localhost:{port}",
            "",
        ],
    )
    def test_malformed_callback_is_invalid_argument(
        self, workdir: Path, address: str
    ) -> None:
        """RegisterAgent refuses it with INVALID_ARGUMENT before anything else."""
        callback = address.format(port=50052)
        with pytest.raises(InvalidCallbackAddressError):
            parse_callback_address(callback)
        resp, ctx, core = _register(
            BinduServiceImpl(AgentRegistry()), name="agent", callback=callback
        )
        assert resp.success is False
        ctx.set_code.assert_called_once_with(grpc.StatusCode.INVALID_ARGUMENT)
        core.assert_not_called()

    def test_trailing_space_is_trimmed_then_localhost_rule_applies(self) -> None:
        """Surrounding white space is trimmed; inner white space is refused."""
        assert parse_callback_address(" localhost:50052 ") == "127.0.0.1:50052"
        assert parse_callback_address("localhost:50052\t\n") == "127.0.0.1:50052"
        assert parse_callback_address("[::1]:7") == "[::1]:7"

    @pytest.mark.parametrize(
        "spelling,accepted",
        [("dns:///local%68ost:{port}", False), ("localhost:{port} \t", True)],
    )
    def test_reported_spellings_never_reach_ipv6(
        self, workdir: Path, spelling: str, accepted: bool
    ) -> None:
        """Percent-encoding is refused; trailing white space is trimmed and the
        address is dialed as 127.0.0.1. Either way nothing reaches [::1]."""
        trap = _ipv6_loopback_listener()
        if trap is None:
            pytest.skip("no IPv6 loopback")
        port = trap.getsockname()[1]
        try:
            with patch("bindu.grpc.service.GrpcAgentClient") as client:
                resp, ctx, _ = _register(
                    BinduServiceImpl(AgentRegistry()),
                    name="agent",
                    callback=spelling.format(port=port),
                )
            if accepted:
                assert resp.success is True
                assert (
                    client.call_args.kwargs["callback_address"] == f"127.0.0.1:{port}"
                )
                channel = grpc.insecure_channel(f"127.0.0.1:{port}")
                with pytest.raises(grpc.FutureTimeoutError):
                    grpc.channel_ready_future(channel).result(timeout=1)
                channel.close()
            else:
                client.assert_not_called()
                assert resp.success is False
                ctx.set_code.assert_called_once_with(grpc.StatusCode.INVALID_ARGUMENT)
            time.sleep(0.3)
            connections = 0
            while True:
                try:
                    conn, _ = trap.accept()
                except OSError:
                    break
                connections += 1
                conn.close()
        finally:
            trap.close()
        assert connections == 0


class TestLogThrottle:
    """A flood of refusals writes one line per kind per interval."""

    def test_refusal_flood_is_throttled(
        self, workdir: Path, log_lines: list[str]
    ) -> None:
        """200 refused registrations -> one line, then a counted summary."""
        import bindu.grpc.service as service_module

        service = BinduServiceImpl(AgentRegistry())
        for _ in range(200):
            _register(service, name="../bad")
        refused = [line for line in log_lines if "RegisterAgent refused" in line]
        assert len(refused) == 1

        # Next window: the summary carries the count of what was suppressed.
        service_module._THROTTLED._windows["refused:INVALID_ARGUMENT"][0] -= 60
        _register(service, name="../bad")
        refused = [line for line in log_lines if "RegisterAgent refused" in line]
        assert len(refused) == 2
        assert "+199 more like this" in refused[1]

    def test_unauthenticated_flood_is_throttled(
        self, token_server: Any, log_lines: list[str]
    ) -> None:
        """50 unauthenticated calls -> one log line."""
        _server, port, _registry = token_server
        channel, stub = _stub(port)
        for _ in range(50):
            with pytest.raises(grpc.RpcError):
                stub.Heartbeat(agent_handler_pb2.HeartbeatRequest(agent_id="x"))
        channel.close()
        rejected = [line for line in log_lines if "Rejected unauthenticated" in line]
        assert len(rejected) == 1


class TestConflictLogVolume:
    """Conflict refusals are throttled too."""

    def test_already_exists_flood_is_throttled(
        self, workdir: Path, log_lines: list[str]
    ) -> None:
        """50 ALREADY_EXISTS refusals -> a handful of lines, not 150."""
        import bindu.grpc.registry as registry_module

        registry_module._THROTTLED.reset()
        service = BinduServiceImpl(AgentRegistry())
        assert _register(service, name="taken")[0].success
        before = len(log_lines)
        for _ in range(50):
            resp, _, _ = _register(
                service,
                name="taken",
                author="other@example.com",
                callback="127.0.0.1:2",
            )
            assert resp.success is False
        written = [line for line in log_lines[before:] if "| DEBUG" not in line]
        assert len(written) <= 3, written


class TestX402FailureWording:
    """Facilitator wording only for connection/HTTP failures."""

    def _raise_from_x402(self, exc: BaseException) -> BaseException:
        """Raise ``exc`` from a frame whose file lives under an x402 folder."""
        code = compile("raise exc", f"{os.sep}pkg{os.sep}x402{os.sep}mod.py", "exec")
        try:
            exec(code, {"exc": exc})
        except BaseException as raised:  # noqa: BLE001
            return raised
        raise AssertionError("not raised")

    def test_connection_error_names_the_facilitator(self) -> None:
        """httpx connection errors -> facilitator message."""
        import httpx

        exc = self._raise_from_x402(httpx.ConnectError("[Errno 61] Connection refused"))
        text = describe_registration_failure(exc)
        assert "facilitator" in text and "X402__FACILITATOR_URL" in text

    @pytest.mark.parametrize(
        "message",
        [
            "could not convert string to float: 'abc'",
            "Unsupported network format: nope-net (expected eip155:CHAIN_ID)",
            "pay_to_address is required for at least one execution_cost entry",
        ],
    )
    def test_config_mistakes_are_reported_as_config(self, message: str) -> None:
        """ValueErrors inside x402 code -> 'execution_cost is invalid'."""
        text = describe_registration_failure(self._raise_from_x402(ValueError(message)))
        assert text == f"execution_cost is invalid: {message}"
        assert "facilitator" not in text

    @pytest.mark.parametrize(
        "cost,needle",
        [
            ({"amount": "abc", "pay_to_address": "0x" + "1" * 40}, "abc"),
            (
                {
                    "amount": "0.01",
                    "network": "nope-net",
                    "pay_to_address": "0x" + "1" * 40,
                },
                "nope-net",
            ),
            ({"amount": "0.01"}, "pay_to_address"),
        ],
        ids=["amount", "network", "pay_to"],
    )
    def test_real_core_config_mistakes(
        self,
        workdir: Path,
        real_core_settings: None,
        real_servers: list[Any],
        cost: dict[str, Any],
        needle: str,
    ) -> None:
        """Real _bindufy_core: each execution_cost mistake is named as such."""
        config = {
            "author": "dev@example.com",
            "name": "paid-agent",
            "deployment": {"url": f"http://127.0.0.1:{_free_port()}", "expose": True},
            "telemetry": False,
            "execution_cost": cost,
        }
        response = BinduServiceImpl(AgentRegistry()).RegisterAgent(
            agent_handler_pb2.RegisterAgentRequest(
                config_json=json.dumps(config), grpc_callback_address="127.0.0.1:1"
            ),
            MagicMock(),
        )
        assert response.success is False
        assert "execution_cost is invalid" in response.error
        assert needle in response.error
        assert "facilitator" not in response.error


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
