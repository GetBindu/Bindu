"""gRPC server for the Bindu core — accepts SDK registrations on port 3774.

This module starts a gRPC server that implements BinduService. External
SDKs (TypeScript, Kotlin, Rust) connect to this server to register their
agents via RegisterAgent.

The server uses a ThreadPoolExecutor for concurrent request handling.
It is started either:
  - By the `bindu serve --grpc` CLI command (standalone mode)
  - By BinduApplication lifespan when grpc.enabled=True (integrated mode)

Usage:
    from bindu.grpc.server import start_grpc_server
    from bindu.grpc.registry import AgentRegistry

    registry = AgentRegistry()
    server = start_grpc_server(registry)
    server.wait_for_termination()  # blocks
"""

from __future__ import annotations

from concurrent import futures

import grpc

from bindu.grpc.auth import (
    BearerTokenInterceptor,
    check_bind_policy,
    normalize_token,
)
from bindu.grpc.generated import agent_handler_pb2_grpc
from bindu.grpc.registry import AgentRegistry
from bindu.grpc.service import BinduServiceImpl
from bindu.settings import app_settings
from bindu.utils.logging import get_logger

logger = get_logger("bindu.grpc.server")


def start_grpc_server(
    registry: AgentRegistry | None = None,
    host: str | None = None,
    port: int | None = None,
    max_workers: int | None = None,
    server_credentials: grpc.ServerCredentials | None = None,
    token: str | None = None,
    allow_insecure: bool | None = None,
) -> grpc.Server:
    """Start the Bindu gRPC server for SDK agent registration.

    Creates a gRPC server that serves BinduService, allowing external SDKs
    to register agents via RegisterAgent RPC.

    Args:
        registry: Agent registry instance. Creates a new one if None.
        host: Bind host. Defaults to app_settings.grpc.host.
        port: Bind port. Defaults to app_settings.grpc.port (3774).
        max_workers: Thread pool size. Defaults to app_settings.grpc.max_workers.
        server_credentials: Optional mTLS credentials produced by
            ``MTLSAgentExtension.build_grpc_server_credentials``. When provided,
            the gRPC port is bound over TLS with mutual-auth verification.
            When None, the server falls back to ``add_insecure_port`` — used
            for SDK-on-the-same-host setups where the bus is over localhost.
        token: Bearer token every call must present. Defaults to
            app_settings.grpc.token (``GRPC__TOKEN``). Whitespace is stripped;
            blank means unset. When unset, calls are not authenticated, which
            is only allowed on a loopback bind (and logs a warning).
        allow_insecure: Permit a non-loopback bind without a token. Defaults
            to app_settings.grpc.allow_insecure (``GRPC__ALLOW_INSECURE``).

    Returns:
        The started grpc.Server instance. Call wait_for_termination() to block,
        or stop() to shut down.

    Raises:
        InsecureGrpcBindError: The bind is off loopback with a token shorter
            than 32 characters, or with no token, no mTLS credentials and no
            ``allow_insecure`` opt-out.
        RuntimeError: The port could not be bound (for example, another core
            already listens on it).
    """
    # `is None`, not `or`: an empty AgentRegistry is falsy (it has __len__).
    if registry is None:
        registry = AgentRegistry()
    host = host or app_settings.grpc.host
    port = port or app_settings.grpc.port
    max_workers = max_workers or app_settings.grpc.max_workers
    token = normalize_token(token if token is not None else app_settings.grpc.token)
    if allow_insecure is None:
        allow_insecure = app_settings.grpc.allow_insecure

    # Fail closed before opening any socket.
    check_bind_policy(
        host,
        token,
        allow_insecure,
        has_server_credentials=server_credentials is not None,
    )
    interceptors = [BearerTokenInterceptor(token)] if token else []

    # Create gRPC server with thread pool
    server = grpc.server(
        futures.ThreadPoolExecutor(max_workers=max_workers),
        options=[
            (
                "grpc.max_receive_message_length",
                app_settings.grpc.max_message_length,
            ),
            (
                "grpc.max_send_message_length",
                app_settings.grpc.max_message_length,
            ),
            # A second core on the same port must fail to bind, not silently
            # share the port (and its callers) with the first one.
            ("grpc.so_reuseport", 0),
        ],
        interceptors=interceptors,
    )

    # Register BinduService
    agent_handler_pb2_grpc.add_BinduServiceServicer_to_server(
        # At most half the pool registers at once, and at most one less than
        # the pool is inside RegisterAgent (running or waiting for a slot),
        # so Heartbeat and UnregisterAgent always have a worker.
        BinduServiceImpl(
            registry,
            max_concurrent_registrations=max(1, max_workers // 2),
            max_waiting_registrations=max(
                0, max_workers - 1 - max(1, max_workers // 2)
            ),
        ),
        server,
    )

    # Bind to address. mTLS-enabled deployments pass server_credentials so the
    # gRPC port can't be downgraded relative to the HTTP A2A port.
    bind_address = f"{host}:{port}"
    if server_credentials is not None:
        bound_port = server.add_secure_port(bind_address, server_credentials)
        scheme = "grpcs"
    else:
        bound_port = server.add_insecure_port(bind_address)
        scheme = "grpc"
    if bound_port == 0:
        # Older grpcio returns 0 instead of raising when the bind fails.
        raise RuntimeError(f"Failed to bind gRPC server to {bind_address}")

    # Start serving
    server.start()
    logger.info(
        f"gRPC server started on {scheme}://{bind_address} "
        f"(bearer token {'required' if token else 'not configured'})"
    )
    logger.info(
        "Waiting for SDK agent registrations... "
        "(TypeScript, Kotlin, Rust agents can now connect)"
    )

    return server
