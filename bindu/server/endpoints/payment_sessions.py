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
import html
import ipaddress
import json
import re
import secrets
from typing import Callable

from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response

from x402 import PaymentPayload, PaymentRequired
from x402.http.paywall import create_paywall, evm_paywall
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

# Shown to the browser and stored in session.error when a payment payload
# cannot be parsed. Parser error text quotes the submitted values, so only
# the error type and locations are logged.
INVALID_PAYMENT_MESSAGE = "Invalid payment payload."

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

    # Check if payment already completed
    if session.is_completed():
        return _html_response(_get_success_html, session_id, status_code=200)

    # Only GET may change session state; HEAD (auto-routed here by
    # Starlette) may not.
    payment_token = ""
    if request.method == "GET":
        # The page was opened: the session is no longer evictable.
        app._payment_session_manager.mark_opened(session_id)
        # Payment token from header or query param.
        payment_token = request.headers.get(
            "X-PAYMENT", ""
        ) or request.query_params.get("payment", "")

    if len(payment_token.encode("utf-8")) > MAX_PAYMENT_PAYLOAD_BYTES:
        return _html_response(
            _get_error_html, "Payment payload too large.", status_code=413
        )

    if payment_token:
        # Payment completed - capture token
        try:
            parsed = parse_payment_payload(payment_token.encode("utf-8"))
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
            app._payment_session_manager.fail_session(
                session_id, INVALID_PAYMENT_MESSAGE
            )
            return _html_response(
                _get_error_html, INVALID_PAYMENT_MESSAGE, status_code=400
            )

        # Only a payment for this agent's price may complete the session; a
        # mismatch leaves it pending for the real payer.
        if (
            _REQUIREMENT_MATCHER.find_matching_requirements(
                app._payment_requirements or [], parsed
            )
            is None
        ):
            logger.warning(
                "Payment capture rejected for session {}: "
                "payload does not match the payment requirements",
                redact_session_id(session_id),
            )
            return _html_response(
                _get_error_html, INVALID_PAYMENT_MESSAGE, status_code=400
            )

        # Store the payment (NOT consumed yet!) as its JSON form only.
        try:
            app._payment_session_manager.complete_session(
                session_id, parsed.model_dump_json(by_alias=True).encode("utf-8")
            )
        except TokenStorageFull:
            logger.warning("Payment token storage full; capture refused")
            return _html_response(
                _get_error_html,
                "Payment could not be stored right now. Please retry shortly.",
                status_code=503,
            )

        logger.info("Payment captured for session: {}", redact_session_id(session_id))
        return _html_response(_get_success_html, session_id, status_code=200)

    # No payment yet - show paywall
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

    if session.error:
        response_data["error"] = session.error

    # Include payment token if completed (but don't consume it!)
    if session.is_completed() and session.payment_token is not None:
        # Return the payment payload as base64-encoded JSON
        # This can be used directly as X-PAYMENT header
        response_data["payment_token"] = base64.b64encode(session.payment_token).decode(
            "ascii"
        )
        # The token has been handed out to the poll-token holder: release
        # the session shortly.
        manager.mark_token_retrieved(session.session_id)

    return JSONResponse(content=response_data, headers=_NO_STORE_HEADERS)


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
        .session-id {
            font-family: monospace;
            font-size: 0.9rem;
            word-break: break-all;
            color: #374151;
            flex: 1;
            text-align: left;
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
                <div class="session-id" id="session-id-text">
                    Session ID: {html.escape(session_id)}
                </div>
                <button class="copy-btn" id="copy-btn" type="button">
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
            document.getElementById('copy-btn').addEventListener('click', copySessionId);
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
