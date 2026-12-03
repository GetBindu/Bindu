# |---------------------------------------------------------|
# |                                                         |
# |                 Give Feedback / Get Help                |
# | https://github.com/getbindu/Bindu/issues/new/choose    |
# |                                                         |
# |---------------------------------------------------------|
#
#  Thank you users! We ❤️ you! - 🌻

"""Payment endpoints for x402 payment flow.

Provides REST API endpoints for payment session management:
- POST /api/start-payment-session: Start a new payment session; returns the
  session id (for the payer's browser link) and a poll token (for the creator)
- GET /payment-capture: Browser page to capture payment (session id only)
- GET /api/payment-status/{session_id}: Get payment status and token; requires
  the poll token in the X-Payment-Poll-Token header
"""

from __future__ import annotations

import base64
import binascii
import html
import ipaddress
import json
import re
import secrets
import time
from typing import Callable

from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response

from x402 import PaymentPayload, PaymentRequired, PaymentRequirements
from x402.http.constants import PAYMENT_SIGNATURE_HEADER, X_PAYMENT_HEADER
from x402.http.paywall import create_paywall, evm_paywall
from x402.http.utils import safe_base64_decode
from x402.mechanisms.evm.eip712 import hash_eip3009_authorization
from x402.mechanisms.evm.erc6492 import is_eoa_signature, parse_erc6492_signature
from x402.mechanisms.evm.types import ExactEIP3009Payload
from x402.mechanisms.evm.utils import get_evm_chain_id, hex_to_bytes
from x402.mechanisms.evm.verify import verify_eoa_signature
from x402.schemas.helpers import parse_payment_payload
from x402.schemas.payments import ResourceInfo
from x402.server import x402ResourceServer

from bindu.server.applications import BinduApplication
from bindu.server.middleware.x402.payment_session_manager import (
    ClientSessionLimitExceeded,
    SessionLimitExceeded,
    TokenStorageFull,
    redact_session_id,
)
from bindu.utils.logging import get_logger
from .utils import handle_endpoint_errors, validate_manifest, validate_payment_manager

logger = get_logger("bindu.server.endpoints.payment_sessions")

# Constants
PAYMENT_WAIT_TIMEOUT_SECONDS = 300  # 5 minutes

# Request header carrying the poll token on GET /api/payment-status/{id}.
# A header rather than a query parameter, so it stays out of access logs.
POLL_TOKEN_HEADER = "X-Payment-Poll-Token"

# Shown on the capture page for an unknown session. Sessions are removed
# when they expire, so an expired link lands here.
EXPIRED_LINK_MESSAGE = (
    "This payment link has expired or is not valid. Please request a new payment link."
)

# Status API answer for an unknown session and for a missing or wrong poll
# token alike.
_SESSION_NOT_FOUND = {"error": "Session not found or expired"}

# Shown to the browser when a payment cannot be read or is not valid for
# this agent. Parser error text quotes the submitted values, so only the
# error type and locations are logged.
INVALID_PAYMENT_MESSAGE = "Invalid payment payload."

# Shown when a session already holds a payment and a different one arrives.
ALREADY_USED_MESSAGE = (
    "This payment link has already been used. Your payment was not recorded. "
    "Please request a new payment link."
)

# The x402 client sends uint256 fields of the authorization as decimal-digit
# strings; anything else is refused.
_UINT256_STRING = re.compile(r"[0-9]{1,78}")
# EIP-3009 nonce: 32 bytes as 0x-prefixed hex, as the x402 client creates it.
_NONCE = re.compile(r"0x[0-9a-fA-F]{64}")
# Like the facilitator, require some time left before validBefore.
_VALID_BEFORE_MARGIN_SECONDS = 6

# A v2 exact-EVM payment payload is about 0.9 KB (1.2 KB base64); an SVM one
# carrying a maximum-size Solana transaction about 2.1 KB (2.8 KB base64).
# Larger payloads are rejected before parsing.
MAX_PAYMENT_PAYLOAD_BYTES = 4 * 1024

# Longest parse-error description written to the log.
MAX_LOGGED_ERROR_CHARS = 200

# Field names shown in logged validation-error locations; anything else
# (for example a key taken from the payload) is replaced by "?".
_SAFE_LOC_PART = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,39}")

# Refuse framing by other origins. frame-ancestors restricts nothing else,
# so it is safe on the x402 library's paywall page too.
_FRAME_HEADERS = {
    "Content-Security-Policy": "frame-ancestors 'none'",
    "X-Frame-Options": "DENY",
}

# Responses that carry the session's payment token must not be cached.
_NO_STORE_HEADERS = {"Cache-Control": "no-store"}

# Matches a payload against the agent's requirements with the same rules as
# the x402 middleware. Matching is local: no facilitator is configured.
_REQUIREMENT_MATCHER = x402ResourceServer()


def _client_key(request: Request) -> str:
    """Key for the per-client session limit: the client address.

    IPv6 clients are keyed on their /64, since one host usually controls a
    whole /64. Behind a reverse proxy this is the proxy's address unless
    uvicorn is told to trust its forwarded-for header.
    """
    host = request.client.host if request.client else ""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return str(address.ipv4_mapped)
        return str(ipaddress.IPv6Network((int(address) >> 64 << 64, 64)))
    return str(address)


@handle_endpoint_errors("start payment session")
async def start_payment_session_endpoint(
    app: BinduApplication, request: Request
) -> Response:
    """Start a new payment session.

    Returns:
        Session details including browser_url to complete payment and the
        poll_token needed to read the session's status. The poll token is
        returned only here; send it in the X-Payment-Poll-Token header.
    """
    error_resp = validate_payment_manager(app)
    if error_resp:
        return error_resp

    # Ensure manifest exists
    error_resp = validate_manifest(app)
    if error_resp:
        return error_resp

    assert app._payment_session_manager is not None  # Validated above
    try:
        session, poll_token = app._payment_session_manager.create_session(
            client_key=_client_key(request)
        )
    except ClientSessionLimitExceeded as e:
        return JSONResponse(
            content={"error": "Too many active payment sessions for this client"},
            status_code=429,
            headers={"Retry-After": str(e.retry_after_seconds)},
        )
    except SessionLimitExceeded as e:
        logger.warning("Payment session limit reached; refusing new session")
        return JSONResponse(
            content={"error": "Too many active payment sessions, try again later"},
            status_code=503,
            headers={"Retry-After": str(e.retry_after_seconds)},
        )

    # Construct browser URL using app's base URL
    browser_url = f"{app.manifest.url}/payment-capture?session_id={session.session_id}"

    return JSONResponse(
        content={
            "session_id": session.session_id,
            "poll_token": poll_token,
            "browser_url": browser_url,
            "expires_at": session.expires_at.isoformat(),
            "status": session.status,
        },
        headers=_NO_STORE_HEADERS,
    )


@handle_endpoint_errors("payment capture")
async def payment_capture_endpoint(app: BinduApplication, request: Request) -> Response:
    """Browser page to capture payment.

    Shows paywall UI and captures payment token when completed.
    """
    if app._payment_session_manager is None:
        return _html_response(
            _get_error_html, "Payment sessions not enabled", status_code=503
        )

    session_id = request.query_params.get("session_id")
    if not session_id:
        return _html_response(_get_error_html, "Session ID required", status_code=400)

    # Verify session exists
    session = app._payment_session_manager.get_session(session_id)
    if session is None:
        return _html_response(_get_error_html, EXPIRED_LINK_MESSAGE, status_code=404)

    # Only GET may change session state; HEAD (auto-routed here by
    # Starlette) may not.
    payment_token = ""
    if request.method == "GET":
        # Payment from a header (as x402 clients send it) or query param.
        payment_token = (
            request.headers.get(PAYMENT_SIGNATURE_HEADER, "")
            or request.headers.get(X_PAYMENT_HEADER, "")
            or request.query_params.get("payment", "")
        )

    if len(payment_token.encode("utf-8")) > MAX_PAYMENT_PAYLOAD_BYTES:
        return _html_response(
            _get_error_html, "Payment payload too large.", status_code=413
        )

    if payment_token:
        # Payment completed - capture token. A payment that cannot be read
        # or would not settle changes nothing: the session stays pending
        # for the real payer.
        try:
            parsed = parse_payment_payload(_decode_payment(payment_token))
            if not isinstance(parsed, PaymentPayload):
                # v1 payloads are no longer supported on the verify side
                # (middleware rejects them); reject here too for consistency.
                raise ValueError("v1 payment payloads are no longer accepted")
        except Exception as e:
            # One line, no traceback, no submitted values.
            logger.warning(
                "Payment capture rejected for session {}: {}",
                redact_session_id(session_id),
                _describe_parse_error(e),
            )
            return _html_response(
                _get_error_html, INVALID_PAYMENT_MESSAGE, status_code=400
            )

        token = parsed.model_dump_json(by_alias=True).encode("utf-8")

        if session.is_completed():
            # The same payment again (a retry) gets the success page; a
            # different one was not recorded and must not be told otherwise.
            # Compared as stored JSON content: key order may differ between
            # sends, and storing turns non-finite numbers into null. A
            # session whose stored authorization has lapsed is pending again
            # (get_session reopens it), so a fresh payment does not land here.
            stored_token = session.payment_token
            assert stored_token is not None  # is_completed() checked it
            if json.loads(token) == json.loads(stored_token):
                return _html_response(_get_success_html, session_id, status_code=200)
            return _html_response(
                _get_error_html, ALREADY_USED_MESSAGE, status_code=409
            )

        # Only a payment signed for this agent's price may complete the
        # session.
        requirement = _REQUIREMENT_MATCHER.find_matching_requirements(
            app._payment_requirements or [], parsed
        )
        if requirement is None or not _authorization_valid(parsed, requirement):
            logger.warning(
                "Payment capture rejected for session {}: "
                "payload is not a valid payment for this agent",
                redact_session_id(session_id),
            )
            return _html_response(
                _get_error_html, INVALID_PAYMENT_MESSAGE, status_code=400
            )

        # Re-serialising can grow a payload (number formatting), so bound
        # what is stored as well as what was received.
        if len(token) > MAX_PAYMENT_PAYLOAD_BYTES:
            return _html_response(
                _get_error_html, "Payment payload too large.", status_code=413
            )

        # Checking the signature takes time: the payment must still have time
        # left when it is stored, by the same rule a later lookup applies.
        lapses_at = _authorization_expires_at(parsed)
        if not _before_lapse(lapses_at):
            return _html_response(
                _get_error_html, INVALID_PAYMENT_MESSAGE, status_code=400
            )

        # Store the payment (NOT consumed yet!) as its JSON form only.
        try:
            stored = app._payment_session_manager.complete_session(
                session_id, token, lapses_at
            )
        except TokenStorageFull:
            logger.warning("Payment token storage full; capture refused")
            return _html_response(
                _get_error_html,
                "Payment could not be stored right now. Please retry shortly.",
                status_code=503,
            )
        if not stored:
            # The session expired while this request was being handled.
            return _html_response(
                _get_error_html, EXPIRED_LINK_MESSAGE, status_code=404
            )

        logger.info("Payment captured for session: {}", redact_session_id(session_id))
        return _html_response(_get_success_html, session_id, status_code=200)

    if session.is_completed():
        return _html_response(_get_success_html, session_id, status_code=200)

    # No payment yet - show paywall. The page was opened: the session is no
    # longer evictable.
    if request.method == "GET":
        app._payment_session_manager.mark_opened(session_id)
    if not app._payment_requirements or not app._paywall_config:
        return _html_response(
            _get_error_html, "Payment configuration not available", status_code=503
        )

    # v2: the resource URL is no longer per-requirement; it lives on the
    # PaymentRequired wrapper's `resource` field. Build a fresh wrapper for
    # this session — the requirements themselves stay shared.
    payment_required = PaymentRequired(
        error="Complete payment to continue",
        accepts=app._payment_requirements,
        resource=ResourceInfo(url=f"{app.manifest.url}?session_id={session_id}"),
    )

    paywall_provider = create_paywall().with_network(evm_paywall).build()
    html_content = paywall_provider.generate_html(payment_required, app._paywall_config)

    return HTMLResponse(content=html_content, status_code=402, headers=_FRAME_HEADERS)


@handle_endpoint_errors("payment status")
async def payment_status_endpoint(app: BinduApplication, request: Request) -> Response:
    """Get payment status and token.

    Requires the poll token issued with the session in the
    X-Payment-Poll-Token header. A missing or wrong poll token gets the
    same 404 as an unknown session.

    The payment token is returned but NOT consumed - it can be used
    for the actual API call.
    """
    error_resp = validate_payment_manager(app)
    if error_resp:
        return error_resp

    assert app._payment_session_manager is not None  # Validated above

    session_id = request.path_params.get("session_id")
    if not session_id:
        return JSONResponse(content={"error": "Session ID required"}, status_code=400)

    manager = app._payment_session_manager
    session = manager.get_session_for_poller(
        session_id, request.headers.get(POLL_TOKEN_HEADER, "")
    )

    wait = request.query_params.get("wait", "false").lower() == "true"
    if session is not None and wait:
        # Wait for completion
        session = await manager.wait_for_completion(
            session_id, timeout_seconds=PAYMENT_WAIT_TIMEOUT_SECONDS
        )

    if session is None:
        return JSONResponse(
            content=_SESSION_NOT_FOUND, status_code=404, headers=_NO_STORE_HEADERS
        )

    # Prepare response
    response_data = {
        "session_id": session.session_id,
        "status": session.status,
    }

    # Include payment token if completed (but don't consume it!)
    if session.is_completed() and session.payment_token is not None:
        # Return the payment payload as base64-encoded JSON
        # This can be used directly as X-PAYMENT header
        response_data["payment_token"] = base64.b64encode(session.payment_token).decode(
            "ascii"
        )
        # The token has been handed out to the poll-token holder: release
        # the session shortly. A HEAD response carries no body, so it hands
        # nothing out.
        if request.method == "GET":
            manager.mark_token_retrieved(session.session_id)

    return JSONResponse(content=response_data, headers=_NO_STORE_HEADERS)


def _decode_payment(value: str) -> bytes:
    """Payment payload JSON from raw JSON or base64-encoded JSON.

    x402 clients send base64 (decoded as the x402 middleware does); raw JSON
    is accepted too.
    """
    if value.lstrip().startswith("{"):
        return value.encode("utf-8")
    return safe_base64_decode(value).encode("utf-8")


def _uint256(value: object) -> int | None:
    """Return a uint256 sent as a decimal-digit string, or None."""
    if not isinstance(value, str) or not _UINT256_STRING.fullmatch(value):
        return None
    number = int(value)
    return number if number < 2**256 else None


def _authorization_valid(
    payload: PaymentPayload, requirement: PaymentRequirements
) -> bool:
    """Check the signed EIP-3009 authorization offline.

    The ``accepted`` block only restates the price; the authorization is
    what settles. As the facilitator would, require that it pays the
    requirement's recipient exactly the required amount, that its validity
    window is open, and that its EIP-712 signature recovers to its ``from``
    address. Only plain (EOA) signatures can be checked without a chain;
    smart-contract wallet signatures are refused here.

    Never raises: anything malformed is simply not valid.
    """
    try:
        inner = payload.payload
        authorization = inner.get("authorization")
        if not isinstance(authorization, dict):
            return False
        value, valid_after, valid_before = (
            _uint256(authorization.get(key))
            for key in ("value", "validAfter", "validBefore")
        )
        payer, to = authorization.get("from"), authorization.get("to")
        signature, nonce = inner.get("signature"), authorization.get("nonce")
        if (
            value is None
            or valid_after is None
            or valid_before is None
            or not isinstance(payer, str)
            or not isinstance(to, str)
            or not isinstance(signature, str)
            or not isinstance(nonce, str)
            or not _NONCE.fullmatch(nonce)
        ):
            return False

        now = int(time.time())
        if (
            to.lower() != requirement.pay_to.lower()
            or value != int(requirement.amount)
            or valid_after > now
            or not _before_lapse(valid_before - _VALID_BEFORE_MARGIN_SECONDS)
        ):
            return False

        extra = requirement.extra or {}
        digest = hash_eip3009_authorization(
            ExactEIP3009Payload.from_dict(inner).authorization,
            get_evm_chain_id(str(requirement.network)),
            requirement.asset,
            extra["name"],
            extra["version"],
        )
        signature_data = parse_erc6492_signature(hex_to_bytes(signature))
        if not is_eoa_signature(signature_data):
            return False
        return verify_eoa_signature(digest, signature_data.inner_signature, payer)
    except Exception:  # malformed input of any kind is refused, never a 500
        return False


def _authorization_expires_at(payload: PaymentPayload) -> int:
    """Unix second from which a validated payment can no longer settle.

    The facilitator refuses an authorization with less than
    _VALID_BEFORE_MARGIN_SECONDS left, so that is when the stored payment
    becomes useless. Kept as an int: a signed uint256 can lie beyond what
    ``datetime`` represents. Only call this on a payload
    _authorization_valid accepted.
    """
    valid_before = _uint256(payload.payload["authorization"]["validBefore"])
    assert valid_before is not None  # checked by _authorization_valid
    return valid_before - _VALID_BEFORE_MARGIN_SECONDS


def _before_lapse(lapses_at: int) -> bool:
    """Return whether a payment is still usable: strictly before ``lapses_at``.

    The session manager applies the same rule on lookup.
    """
    return time.time() < lapses_at


def _describe_parse_error(e: Exception) -> str:
    """Describe a payload parse error without any submitted values.

    Gives the exception type and, for validation errors, the failing
    locations and error types. Parser messages quote the submitted values,
    so they are never used.
    """
    name = type(e).__name__
    if isinstance(e, ValidationError):
        parts = []
        for err in e.errors(
            include_url=False, include_context=False, include_input=False
        )[:5]:
            loc = ".".join(
                str(p)
                if isinstance(p, int) or _SAFE_LOC_PART.fullmatch(str(p))
                else "?"
                for p in err["loc"]
            )
            parts.append(f"{loc or '(root)'}:{err['type']}")
        # Parentheses, not brackets: the console log handler renders
        # "[...]" as markup.
        description = f"{name} ({', '.join(parts)})"
    elif isinstance(e, json.JSONDecodeError):
        description = f"{name} at char {e.pos}"
    elif isinstance(e, binascii.Error):
        description = "invalid base64"
    else:
        description = name
    return description[:MAX_LOGGED_ERROR_CHARS]


def _html_response(
    render: Callable[[str, str], str], value: str, status_code: int
) -> HTMLResponse:
    """Render one of Bindu's own payment pages with a strict CSP.

    A fresh nonce allows only the page's own inline <style>/<script>, and
    framing is refused. Not used for the x402 library's paywall page, which
    loads its own bundle and only gets the frame headers.
    """
    nonce = secrets.token_urlsafe(16)
    csp = (
        "default-src 'none'; "
        f"style-src 'nonce-{nonce}'; "
        f"script-src 'nonce-{nonce}'; "
        "base-uri 'none'; "
        "form-action 'none'; "
        "frame-ancestors 'none'"
    )
    return HTMLResponse(
        content=render(value, nonce),
        status_code=status_code,
        headers={
            "Content-Security-Policy": csp,
            "X-Frame-Options": "DENY",
            "X-Content-Type-Options": "nosniff",
            **_NO_STORE_HEADERS,
        },
    )


def _js_string(value: str) -> str:
    """Encode a value as a JS string literal that is safe inside <script>."""
    return (
        json.dumps(value)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )


def _nonce_attr(nonce: str) -> str:
    return f' nonce="{html.escape(nonce)}"' if nonce else ""


def _get_common_styles() -> str:
    """Generate common CSS styles for payment pages."""
    return """
        body {
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Oxygen, Ubuntu, Cantarell, sans-serif;
            display: flex;
            justify-content: center;
            align-items: center;
            min-height: 100vh;
            margin: 0;
        }
        .container {
            background: white;
            padding: 3rem;
            border-radius: 1rem;
            box-shadow: 0 20px 60px rgba(0,0,0,0.3);
            text-align: center;
            max-width: 500px;
            width: 100%;
        }
        .icon {
            width: 80px;
            height: 80px;
            margin: 0 auto 1.5rem;
            border-radius: 50%;
            display: flex;
            align-items: center;
            justify-content: center;
            font-size: 3rem;
        }
        h1 {
            color: #1f2937;
            margin: 0 0 1rem;
            font-size: 2rem;
        }
        p {
            color: #6b7280;
            margin: 0 0 2rem;
            font-size: 1.1rem;
        }
    """


def _get_base_html(
    title: str,
    background_gradient: str,
    body_content: str,
    additional_styles: str = "",
    nonce: str = "",
) -> str:
    """Generate base HTML structure for payment pages.

    Args:
        title: Page title
        background_gradient: CSS gradient for body background
        body_content: HTML content for the page body
        additional_styles: Additional CSS styles specific to the page
        nonce: CSP nonce for the inline <style> block (empty = no nonce)
    """
    common_styles = _get_common_styles()

    return f"""
    <!DOCTYPE html>
    <html>
    <head>
        <title>{title}</title>
        <meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <style{_nonce_attr(nonce)}>
            {common_styles}
            body {{
                background: {background_gradient};
            }}
            {additional_styles}
        </style>
    </head>
    <body>
        {body_content}
    </body>
    </html>
    """


def _get_success_html(session_id: str, nonce: str = "") -> str:
    """Generate success HTML page with copy button.

    ``session_id`` is encoded for each context it lands in: HTML-escaped
    in the markup, JSON/JS-escaped in the script.

    The x402 paywall shows this page by assigning it to
    ``document.documentElement.innerHTML``, which never runs its script. So
    the id is selectable with one click without any script, and the Copy
    button stays hidden until the script runs and wires it up.
    """
    additional_styles = """
        .icon {
            background: #10b981;
        }
        .session-id-container {
            background: #f3f4f6;
            padding: 1rem;
            border-radius: 0.5rem;
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 0.75rem;
        }
        .session-id-label {
            color: #374151;
            font-size: 0.9rem;
            white-space: nowrap;
        }
        .session-id {
            font-family: monospace;
            font-size: 0.9rem;
            word-break: break-all;
            color: #374151;
            flex: 1;
            text-align: left;
            user-select: all;
            -webkit-user-select: all;
        }
        .copy-btn[hidden] {
            display: none;
        }
        .copy-btn {
            background: #667eea;
            color: white;
            border: none;
            padding: 0.5rem 1rem;
            border-radius: 0.375rem;
            font-size: 0.875rem;
            font-weight: 500;
            cursor: pointer;
            transition: all 0.2s;
            white-space: nowrap;
            flex-shrink: 0;
        }
        .copy-btn:hover {
            background: #5568d3;
            transform: translateY(-1px);
        }
        .copy-btn:active {
            transform: translateY(0);
        }
        .copy-btn.copied {
            background: #10b981;
        }
        .note {
            margin-top: 2rem;
            padding: 1rem;
            background: #fef3c7;
            border-left: 4px solid #f59e0b;
            border-radius: 0.5rem;
            text-align: left;
            font-size: 0.9rem;
            color: #92400e;
        }
    """

    body_content = f"""
        <div class="container">
            <div class="icon">✓</div>
            <h1>Payment Successful!</h1>
            <p>Your payment has been captured and is ready to use.</p>
            <div class="session-id-container">
                <span class="session-id-label">Session ID:</span>
                <code class="session-id" id="session-id-text">{html.escape(session_id)}</code>
                <button class="copy-btn" id="copy-btn" type="button" hidden>
                    Copy
                </button>
            </div>
            <div class="note">
                <strong>Note:</strong> Your payment has been captured but not consumed yet.
                The application that sent you this link will use it for your request.
                You can close this page.
            </div>
        </div>
        <script{_nonce_attr(nonce)}>
            function copySessionId() {{
                const sessionId = {_js_string(session_id)};
                const btn = document.getElementById('copy-btn');

                navigator.clipboard.writeText(sessionId).then(() => {{
                    // Success feedback
                    btn.textContent = 'Copied!';
                    btn.classList.add('copied');

                    // Reset after 2 seconds
                    setTimeout(() => {{
                        btn.textContent = 'Copy';
                        btn.classList.remove('copied');
                    }}, 2000);
                }}).catch(err => {{
                    // Fallback for older browsers
                    console.error('Failed to copy:', err);
                    btn.textContent = 'Error';
                    setTimeout(() => {{
                        btn.textContent = 'Copy';
                    }}, 2000);
                }});
            }}
            const copyBtn = document.getElementById('copy-btn');
            copyBtn.addEventListener('click', copySessionId);
            copyBtn.hidden = false;
        </script>
    """

    return _get_base_html(
        title="Payment Successful",
        background_gradient="linear-gradient(135deg, #667eea 0%, #764ba2 100%)",
        body_content=body_content,
        additional_styles=additional_styles,
        nonce=nonce,
    )


def _get_error_html(error: str, nonce: str = "") -> str:
    """Generate error HTML page.

    ``error`` is always HTML-escaped, so no caller can inject markup.
    """
    additional_styles = """
        .icon {
            background: #ef4444;
            color: white;
        }
        p {
            margin: 0;
        }
        .error-message {
            margin-top: 1.5rem;
            padding: 1rem;
            background: #fee2e2;
            border-left: 4px solid #dc2626;
            border-radius: 0.5rem;
            text-align: left;
            font-size: 0.9rem;
            color: #991b1b;
        }
    """

    body_content = f"""
        <div class="container">
            <div class="icon">✕</div>
            <h1>Payment Error</h1>
            <p>There was a problem with your payment.</p>
            <div class="error-message">
                {html.escape(error)}
            </div>
        </div>
    """

    return _get_base_html(
        title="Payment Error",
        background_gradient="linear-gradient(135deg, #f87171 0%, #dc2626 100%)",
        body_content=body_content,
        additional_styles=additional_styles,
        nonce=nonce,
    )
