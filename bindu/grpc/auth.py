"""Bearer-token authentication for the BinduService gRPC port (3774).

Whoever can call this port administers the core: it can register agents
(choosing their name, and so their DID key folder), heartbeat them, and
unregister any of them. Two rules decide who that is:

1. Bind policy (checked at startup by :func:`check_bind_policy`): a loopback
   bind may run without a token, which makes every local user an
   administrator (a warning says so). Any other bind needs ``GRPC__TOKEN``
   of at least 32 characters, or the explicit ``GRPC__ALLOW_INSECURE=1``
   opt-out, which logs a loud warning.
2. Call policy (:class:`BearerTokenInterceptor`): when a token is configured,
   every RPC must carry ``authorization: Bearer <token>`` metadata. Anything
   else gets ``UNAUTHENTICATED`` before the servicer runs.

The token is one shared secret for the whole port, compared in constant
time and never logged. It does not tell one agent's owner from another.
"""

from __future__ import annotations

import hmac
import ipaddress
from typing import Any, Callable

import grpc

from bindu.grpc.registry import LogThrottle
from bindu.utils.logging import get_logger

logger = get_logger("bindu.grpc.auth")

# Unauthenticated calls can arrive in a loop: one line per method per 10 s.
_THROTTLED = LogThrottle(logger)

AUTHORIZATION_METADATA_KEY = "authorization"
BEARER_PREFIX = "Bearer "


#: Shortest token accepted on a non-loopback bind. The TypeScript SDK's
#: per-launch token is 43 characters (32 random bytes, base64url).
MIN_TOKEN_LENGTH = 32


class InsecureGrpcBindError(RuntimeError):
    """Raised when the gRPC port would be exposed off loopback without a token."""


def normalize_token(raw: Any) -> str | None:
    """Return the configured token stripped of whitespace, or None if empty.

    Accepts a plain string or a pydantic ``SecretStr``. A token that is only
    whitespace counts as no token at all.
    """
    if raw is None:
        return None
    value = raw.get_secret_value() if hasattr(raw, "get_secret_value") else raw
    value = str(value).strip()
    return value or None


def is_loopback_host(host: str) -> bool:
    """Return True when ``host`` only accepts connections from this machine.

    ``localhost`` and any loopback IP (``127.0.0.0/8``, ``::1``) count.
    Wildcards (``0.0.0.0``, ``::``), LAN addresses and other hostnames do not.
    """
    value = host.strip()
    if value.startswith("[") and value.endswith("]"):
        value = value[1:-1]
    if value.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


def check_bind_policy(
    host: str,
    token: str | None,
    allow_insecure: bool,
    has_server_credentials: bool = False,
) -> None:
    """Refuse to expose the registration port without authentication.

    Args:
        host: Address the gRPC server will bind.
        token: Configured bearer token, or None.
        allow_insecure: Operator opt-out (``GRPC__ALLOW_INSECURE=1``).
        has_server_credentials: True when mTLS server credentials are wired,
            which authenticates callers by certificate instead.

    Raises:
        InsecureGrpcBindError: Non-loopback bind with a token shorter than
            ``MIN_TOKEN_LENGTH``, or with no token, no mTLS and no opt-out.
    """
    token = normalize_token(token)
    loopback = is_loopback_host(host)
    if token:
        if not loopback and len(token) < MIN_TOKEN_LENGTH:
            raise InsecureGrpcBindError(
                f"GRPC__TOKEN is too short ({len(token)} characters) for a gRPC "
                f"port bound to {host!r}. Use at least {MIN_TOKEN_LENGTH} random "
                "characters, for example the output of "
                "`openssl rand -base64 32`."
            )
        return
    if has_server_credentials:
        return
    if loopback:
        logger.warning(
            f"gRPC registration port on {host} has no GRPC__TOKEN: any user or "
            "process on this machine can register, heartbeat and unregister "
            "agents on this core. Set GRPC__TOKEN to a long random secret "
            "(SDKs send it as 'authorization: Bearer <token>') to restrict it."
        )
        return
    if allow_insecure:
        logger.warning(
            f"!!! INSECURE: gRPC registration port bound to {host} WITHOUT a token. "
            "Anyone who can reach this port can register agents, reuse DID keys "
            "and unregister live agents. Set GRPC__TOKEN, or bind 127.0.0.1. "
            "(GRPC__ALLOW_INSECURE is set, so starting anyway.) !!!"
        )
        return
    raise InsecureGrpcBindError(
        f"Refusing to bind the gRPC registration port to {host!r} without "
        "authentication. Set GRPC__TOKEN to a long random secret (SDKs send it "
        "as 'authorization: Bearer <token>'), or bind GRPC__HOST=127.0.0.1. "
        "To start anyway on a network you fully control, set "
        "GRPC__ALLOW_INSECURE=1."
    )


def _deny(request: Any, context: grpc.ServicerContext) -> Any:
    context.abort(
        grpc.StatusCode.UNAUTHENTICATED,
        "Missing or invalid bearer token (expected 'authorization: Bearer <token>')",
    )


def _deny_stream(request: Any, context: grpc.ServicerContext) -> Any:
    _deny(request, context)
    yield  # pragma: no cover - abort raises before this


def _denying_handler(handler: grpc.RpcMethodHandler) -> grpc.RpcMethodHandler:
    """Build a handler of the same streaming shape that rejects the call."""
    # The grpc ABCs do not declare these attributes; concrete handlers do.
    request_streaming = getattr(handler, "request_streaming", False)
    response_streaming = getattr(handler, "response_streaming", False)
    if request_streaming and response_streaming:
        return grpc.stream_stream_rpc_method_handler(_deny_stream)
    if request_streaming:
        return grpc.stream_unary_rpc_method_handler(_deny)
    if response_streaming:
        return grpc.unary_stream_rpc_method_handler(_deny_stream)
    return grpc.unary_unary_rpc_method_handler(_deny)


class BearerTokenInterceptor(grpc.ServerInterceptor):
    """Reject every call that lacks ``authorization: Bearer <token>``."""

    def __init__(self, token: str) -> None:  # noqa: D107
        if not token:
            raise ValueError("BearerTokenInterceptor needs a non-empty token")
        self._expected = f"{BEARER_PREFIX}{token}".encode()

    def _authorized(self, metadata: Any) -> bool:
        for key, value in metadata or ():
            if key.lower() != AUTHORIZATION_METADATA_KEY:
                continue
            presented = value.encode() if isinstance(value, str) else bytes(value)
            if hmac.compare_digest(presented, self._expected):
                return True
        return False

    def intercept_service(
        self,
        continuation: Callable[[grpc.HandlerCallDetails], grpc.RpcMethodHandler],
        handler_call_details: grpc.HandlerCallDetails,
    ) -> grpc.RpcMethodHandler:
        """Pass authorized calls through; answer the rest with UNAUTHENTICATED."""
        handler = continuation(handler_call_details)
        if handler is None:
            return handler
        metadata = getattr(handler_call_details, "invocation_metadata", ())
        if self._authorized(metadata):
            return handler
        method = str(getattr(handler_call_details, "method", "?"))
        _THROTTLED.warning(
            f"unauthenticated:{method}",
            f"Rejected unauthenticated gRPC call to {method}",
        )
        return _denying_handler(handler)
