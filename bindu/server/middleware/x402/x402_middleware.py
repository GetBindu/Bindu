# |---------------------------------------------------------|
# |                                                         |
# |                 Give Feedback / Get Help                |
# | https://github.com/getbindu/Bindu/issues/new/choose    |
# |                                                         |
# |---------------------------------------------------------|
#
#  Thank you users! We ❤️ you! - 🌻

"""X402 Payment Middleware for Bindu (x402 SDK v2).

Pipeline on a protected request:

1. Parse the JSON-RPC body. A body that is not a JSON object → 402.
2. Method check — only methods listed in ``app_settings.x402.protected_methods``
   demand payment.
3. ``X-PAYMENT`` header decoded and parsed via the SDK's
   ``parse_payment_payload`` (handles both v1 and v2 payloads).
4. Match the payload to one of the agent's payment requirements.
5. **Replay-prevention**: claim ``(network, asset, nonce)`` in the nonce
   store before paying for verification. Replays are rejected here, not
   after the facilitator round-trip.
6. **Verification**: ``x402ResourceServer.verify_payment`` delegates the
   EIP-3009 signature recovery and on-chain balance check to the
   configured facilitator. We trust ``result.is_valid``; on False we
   reject without falling through.

Compared with the v0.2.1 middleware this rewrite removes the manual
Web3 connection pool, the manual ``balanceOf`` call, the
silent fall-through when no contract code is found at the asset
address, and the unused signature-verification branch — all of those
responsibilities now live in the facilitator and are exercised by the
SDK's verify path.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import Receive, Scope, Send

from x402 import X402_VERSION, PaymentPayload, PaymentRequired, PaymentRequirements
from x402.http.utils import safe_base64_decode
from x402.schemas.helpers import parse_payment_payload
from x402.server import x402ResourceServer

from bindu.common.models import AgentManifest, VerifyResponse
from bindu.extensions.x402 import X402AgentExtension
from bindu.settings import app_settings
from bindu.utils.logging import get_logger

from .nonce_store import NonceStore

logger = get_logger("bindu.server.middleware.x402")

PROTECTED_PATH = "/"  # A2A protocol endpoint
PROTECTED_METHOD = "POST"

# JSON-RPC methods that create and run a task. Only these reach the worker,
# which is where a verified payment is settled, so only these can be charged.
TASK_CREATING_METHODS = frozenset({"message/send", "message/stream"})

# Buffer added on top of `max_timeout_seconds` when we set the nonce TTL.
# Keeps the dedupe key alive a bit past the EIP-3009 validBefore window so
# that clock skew or a slow settlement doesn't free the slot prematurely.
NONCE_TTL_BUFFER_SECONDS = 60

# EIP-3009 nonces are bytes32: what the x402 SDK's ``create_nonce()`` emits.
_BYTES32_HEX = re.compile(r"0x[0-9a-fA-F]{64}")
# Top-level nonces (Permit2 style) are uint256, which the SDK writes in decimal.
_UINT256_DEC = re.compile(r"[0-9]{1,78}")

# Sentinel from _extract_nonce for a nonce in no format we accept.
_MALFORMED_NONCE = "<malformed>"

# Longest caller-supplied value written to the log, after repr().
_LOG_VALUE_MAX = 80


def _log_value(value: Any) -> str:
    """Render a caller-supplied value for the log: repr'd and truncated.

    ``repr`` escapes newlines and other control characters, so a value
    cannot start a new log line or pass itself off as a different entry.
    """
    text = repr(value)
    if len(text) > _LOG_VALUE_MAX:
        text = text[:_LOG_VALUE_MAX] + "..."
    return text


def check_protected_methods(
    protected_methods: list[str], method_handlers: Mapping[str, str]
) -> None:
    """Fail fast on a ``protected_methods`` value that cannot work as written.

    Raises ``ValueError`` for an empty list (payment would be on but nothing
    charged), for a name that is not a JSON-RPC method this agent serves
    (names are exact: case and spaces count), and for a method that does not
    run a task. A payment taken for such a method would be verified, its
    authorization used up, and never settled.

    Logs a warning for each task-creating method left out of the list, since
    it then runs without payment. That is allowed, for example to make
    ``message/stream`` free on purpose, but it should never happen by accident.
    """
    if not protected_methods:
        raise ValueError(
            "X402__PROTECTED_METHODS is empty, so this agent would charge for "
            "nothing although it has an execution_cost. List the methods to charge "
            'for, for example ["message/send", "message/stream"], or remove '
            "execution_cost to turn payments off."
        )

    unknown = [m for m in protected_methods if m not in method_handlers]
    if unknown:
        raise ValueError(
            f"X402__PROTECTED_METHODS lists unknown JSON-RPC method(s) {unknown!r}. "
            f"Names must match exactly; known methods: {sorted(method_handlers)}"
        )

    not_chargeable = [m for m in protected_methods if m not in TASK_CREATING_METHODS]
    if not_chargeable:
        raise ValueError(
            f"X402__PROTECTED_METHODS lists {not_chargeable!r}, which do not run a "
            f"task, so a payment for them would never be settled. Only "
            f"{sorted(TASK_CREATING_METHODS)} can be charged."
        )

    for method in sorted(TASK_CREATING_METHODS):
        if method in method_handlers and method not in protected_methods:
            logger.warning(
                "x402: payment is enabled, but {} is not in X402__PROTECTED_METHODS, "
                "so it runs tasks without payment.",
                method,
            )


def _route_path(request: Request) -> str:
    """Return the request path relative to where this app is mounted.

    Under ``Mount("/agent", ...)`` or ``--root-path /agent`` the full path is
    ``/agent/`` while the A2A route is ``/``. Comparing the full path to ``/``
    would skip the payment check for a mounted app.
    """
    path: str = request.scope["path"]
    root_path: str = request.scope.get("root_path", "")
    if root_path and path.startswith(root_path):
        path = path[len(root_path) :]
    return path or "/"


class X402Middleware(BaseHTTPMiddleware):
    """Enforce x402 payment for the A2A endpoint."""

    def __init__(
        self,
        app,
        manifest: AgentManifest,
        resource_server: x402ResourceServer,
        x402_ext: X402AgentExtension | None,
        payment_requirements: list[PaymentRequirements],
        nonce_store: NonceStore,
    ):
        """Wire the middleware to its ResourceServer, requirements list, and nonce store."""
        super().__init__(app)
        self.manifest = manifest
        self.x402_ext = x402_ext
        self._resource_server = resource_server
        self._payment_requirements = payment_requirements
        self._nonce_store = nonce_store
        self.protected_path = PROTECTED_PATH

        # Starlette builds the middleware stack while handling the lifespan
        # startup event. An exception here would be reported by uvicorn as
        # "lifespan unsupported" and the server would keep serving, so the
        # error is kept and reported as a failed startup in __call__.
        self._config_error: str | None = None
        if x402_ext:
            try:
                check_protected_methods(
                    app_settings.x402.protected_methods,
                    app_settings.agent.method_handlers,
                )
            except ValueError as e:
                self._config_error = str(e)
                logger.error("x402: refusing to start: {}", self._config_error)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Fail startup on a bad payment config; otherwise run the middleware."""
        if self._config_error is None:
            await super().__call__(scope, receive, send)
            return

        if scope["type"] == "lifespan":
            message = await receive()
            if message["type"] == "lifespan.startup":
                await send(
                    {"type": "lifespan.startup.failed", "message": self._config_error}
                )
            return

        # Without a lifespan (e.g. ``--lifespan off``) refuse every request
        # rather than serve the agent with a payment config that cannot work.
        response = JSONResponse(
            {"error": "Payment configuration error; see the agent's logs."},
            status_code=503,
        )
        if scope["type"] == "http":
            await response(scope, receive, send)
            return
        raise RuntimeError(self._config_error)

    async def dispatch(self, request: Request, call_next) -> Response:
        """Enforce x402 payment on protected methods; pass everything else through."""
        if (
            not self.x402_ext
            or _route_path(request) != self.protected_path
            or request.method != PROTECTED_METHOD
        ):
            return await call_next(request)

        # 1. Parse body. A body we cannot read as a JSON-RPC object is
        # refused here, never passed through unchecked.
        body = await request.body()
        try:
            request_data = json.loads(body.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            logger.info(
                "x402: rejecting request with unparseable body: {}", _log_value(str(e))
            )
            return self._create_402_response("Malformed JSON-RPC body")
        if not isinstance(request_data, dict):
            logger.info(
                "x402: rejecting request whose body is a JSON {}, not an object",
                type(request_data).__name__,
            )
            return self._create_402_response("Malformed JSON-RPC body")

        method = request_data.get("method", "")

        # Replace request with one that has a re-readable body.
        async def receive():
            return {"type": "http.request", "body": body}

        request = Request(request.scope, receive)

        if method not in app_settings.x402.protected_methods:
            logger.debug("x402: method {} does not require payment", _log_value(method))
            return await call_next(request)

        # 2. X-PAYMENT header presence.
        payment_header = request.headers.get("X-PAYMENT", "")
        if not payment_header:
            return self._create_402_response("X-PAYMENT header required")

        # 3. Decode and parse payload. The X-PAYMENT header is base64-encoded
        # JSON by convention; the SDK's `parse_payment_payload` itself takes
        # JSON bytes, so we decode first. Both steps' exceptions are caught
        # and surfaced as a 402.
        try:
            decoded = safe_base64_decode(payment_header)
            payload = parse_payment_payload(decoded.encode("utf-8"))
        except (ValueError, TypeError) as e:
            logger.warning("x402: invalid X-PAYMENT payload: {}", _log_value(str(e)))
            return self._create_402_response(f"Invalid X-PAYMENT header: {e}")

        if not isinstance(payload, PaymentPayload):
            # We only support v2 payloads on the verify side. A v1 payload
            # could be auto-upgraded in future via the SDK's compat shim,
            # but the v1 verification path is unsigned and stays disabled.
            return self._create_402_response(
                "x402 v1 payment payloads are no longer accepted; please re-sign with v2"
            )

        # 4. Match to one of the requirements we publish.
        requirement = self._resource_server.find_matching_requirements(
            self._payment_requirements, payload
        )
        if requirement is None:
            return self._create_402_response("No matching payment requirements found")

        # 5. Replay prevention — claim before verifying.
        # Doing the claim first means a replayed payload doesn't burn a
        # facilitator round-trip; doing it before settlement means we don't
        # rely on the on-chain contract to reject our replays.
        nonce = self._extract_nonce(payload)
        if not nonce:
            return self._create_402_response("Payment payload missing nonce")
        if nonce == _MALFORMED_NONCE:
            return self._create_402_response("Payment payload nonce is malformed")

        ttl = requirement.max_timeout_seconds + NONCE_TTL_BUFFER_SECONDS
        try:
            claimed = await self._nonce_store.claim(
                payload.get_network(), requirement.asset, nonce, ttl
            )
        except Exception:
            # The nonce store should fail loudly: a silent failure here would
            # collapse straight back into the replay vulnerability we're trying
            # to fix. Reject the request and let the operator investigate.
            logger.exception("x402: nonce store error; rejecting payment")
            return self._create_402_response(
                "Payment validation temporarily unavailable"
            )

        if not claimed:
            logger.warning(
                "x402: replay detected — nonce already used (network={}, asset={}, nonce={})",
                _log_value(payload.get_network()),
                requirement.asset,
                _log_value(nonce),
            )
            return self._create_402_response("Payment nonce already used (replay)")

        # 6. Verify via the configured facilitator. In v2 this performs the
        # EIP-3009 signature recovery, network/scheme match, amount check,
        # and on-chain balance check. We trust the structured response and
        # do NOT fall through on errors.
        try:
            result = await self._resource_server.verify_payment(payload, requirement)
        except Exception:
            logger.exception("x402: facilitator verify_payment raised")
            return self._create_402_response("Payment verification failed")

        if not result.is_valid:
            logger.warning(
                "x402: payment rejected by facilitator: {} (payer={})",
                _log_value(result.invalid_reason),
                _log_value(result.payer),
            )
            return self._create_402_response(
                f"Invalid payment: {result.invalid_reason or 'unknown reason'}"
            )

        logger.info(
            "x402: payment verified (payer={}, network={}, asset={})",
            _log_value(result.payer),
            _log_value(payload.get_network()),
            requirement.asset,
        )

        # Attach for the worker — settlement happens at task completion.
        request.state.payment_payload = payload
        request.state.payment_requirements = requirement
        request.state.verify_response = VerifyResponse(
            is_valid=True, invalid_reason=None
        )
        request.state.payer = result.payer

        return await call_next(request)

    @staticmethod
    def _extract_nonce(payload: PaymentPayload) -> str | None:
        """Pull the replay-prevention key out of the payload.

        For EIP-3009 (the only currently-supported scheme) the nonce lives
        at ``payload.payload["authorization"]["nonce"]`` and is a bytes32 hex
        string. For Permit2 it would be at the top level, a uint256 in
        decimal. We tolerate both shapes, and return ``_MALFORMED_NONCE`` for
        a nonce in neither format. Hex nonces are lower-cased so that the
        same nonce in a different case is caught as a replay.
        """
        scheme_payload = payload.payload or {}
        auth = scheme_payload.get("authorization")
        if isinstance(auth, dict) and "nonce" in auth:
            nonce = auth["nonce"]
            if isinstance(nonce, str) and _BYTES32_HEX.fullmatch(nonce):
                return nonce.lower()
            return _MALFORMED_NONCE
        if "nonce" in scheme_payload:
            nonce = scheme_payload["nonce"]
            if isinstance(nonce, str) and _BYTES32_HEX.fullmatch(nonce):
                return nonce.lower()
            if isinstance(nonce, str) and _UINT256_DEC.fullmatch(nonce):
                return nonce
            return _MALFORMED_NONCE
        return None

    def _create_402_response(self, error: str) -> JSONResponse:
        """Build a 402 Payment Required response using the v2 SDK type."""
        response_data = PaymentRequired(
            x402_version=X402_VERSION,
            accepts=self._payment_requirements,
            error=error,
        ).model_dump(by_alias=True)

        # Bindu-specific agent discovery metadata. Not part of the x402 spec,
        # but useful to clients that want to discover the agent card.
        agent_meta: dict[str, str] = {
            "name": self.manifest.name,
            "description": self.manifest.description or "",
            "agentCard": "/.well-known/agent.json",
        }
        if self.manifest.did_extension and self.manifest.did_extension.did:
            agent_meta["did"] = self.manifest.did_extension.did
        response_data["agent"] = agent_meta

        return JSONResponse(
            content=response_data,
            status_code=402,
            headers={"Content-Type": "application/json"},
        )
