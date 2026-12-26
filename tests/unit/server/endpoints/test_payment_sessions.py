"""Tests for the x402 payment-session endpoints.

Covers the payment-capture page, the session status API and the session
manager behaviour they rely on: output encoding, response headers, logging,
poll-token access, requirement matching, resource limits and the normal
capture flow.
"""

from __future__ import annotations

import base64
import json
import re
import socket
import threading
import time
from collections.abc import Awaitable, Callable, Iterator
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import quote

import httpx
import pytest
from eth_account import Account
from eth_account.signers.local import LocalAccount
from eth_typing import Hash32
from loguru import logger as loguru_logger
from pydantic import BaseModel
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route
from starlette.testclient import TestClient
from x402 import PaymentPayload, PaymentRequirements
from x402.http.types import PaywallConfig
from x402.mechanisms.evm.eip712 import hash_eip3009_authorization
from x402.mechanisms.evm.types import ExactEIP3009Payload
from x402.mechanisms.evm.utils import get_evm_chain_id

from bindu.server.endpoints import payment_sessions
from bindu.server.endpoints.payment_sessions import (
    ALREADY_USED_MESSAGE,
    EXPIRED_LINK_MESSAGE,
    INVALID_PAYMENT_MESSAGE,
    MAX_LOGGED_ERROR_CHARS,
    MAX_PAYMENT_PAYLOAD_BYTES,
    POLL_TOKEN_HEADER,
    _client_key,
    _describe_parse_error,
    _get_error_html,
    _get_success_html,
    payment_capture_endpoint,
    payment_status_endpoint,
    start_payment_session_endpoint,
)
from bindu.server.endpoints.utils import (
    handle_endpoint_errors,
    validate_payment_manager,
)
from bindu.server.middleware.x402 import payment_session_manager as psm
from bindu.server.middleware.x402.payment_session_manager import (
    PaymentSession,
    PaymentSessionManager,
    redact_session_id,
)

# Untrusted payload data. None of this text may appear in a response.
MARKUP_VERSION_PAYLOAD = '{"x402Version":"<svg/onload=alert(1)>"}'
MARKUP_FIELD_PAYLOAD = (
    '{"x402Version":2,"payload":{},"accepted":"<img src=x onerror=alert(1)>"}'
)
MARKUP_DICT_PAYLOAD = '{"x402Version":2,"payload":"<img src=x onerror=alert(1)>"}'
UNTRUSTED_PAYLOADS = [MARKUP_VERSION_PAYLOAD, MARKUP_FIELD_PAYLOAD, MARKUP_DICT_PAYLOAD]
UNTRUSTED_MARKERS = ("<svg", "<img", "onload=", "onerror=", "alert(1)")

REQUIREMENT = PaymentRequirements(
    scheme="exact",
    network="eip155:84532",
    asset="0x036cbd53842c5426634e7929541ec2318f3dcf7e",
    amount="1000",
    pay_to="0x0000000000000000000000000000000000000001",
    max_timeout_seconds=60,
    extra={"name": "USDC", "version": "2"},
)


# Throwaway payer key, created per test run; it never holds funds.
PAYER = Account.create()


def _sign(
    payload: PaymentPayload,
    requirement: PaymentRequirements = REQUIREMENT,
    account: LocalAccount = PAYER,
) -> PaymentPayload:
    """Sign the payload's EIP-3009 authorization as the x402 client does."""
    extra = requirement.extra or {}
    digest = hash_eip3009_authorization(
        ExactEIP3009Payload.from_dict(payload.payload).authorization,
        get_evm_chain_id(str(requirement.network)),
        requirement.asset,
        extra["name"],
        extra["version"],
    )
    signature = (
        account.unsafe_sign_hash(Hash32(digest)).signature.hex().removeprefix("0x")
    )
    return payload.model_copy(
        update={"payload": {**payload.payload, "signature": "0x" + signature}}
    )


def _valid_payload(requirement: PaymentRequirements = REQUIREMENT) -> PaymentPayload:
    unsigned = PaymentPayload(
        x402_version=2,
        payload={
            "authorization": {
                "from": PAYER.address,
                "to": requirement.pay_to,
                "value": requirement.amount,
                "validAfter": "0",
                "validBefore": "9999999999",
                "nonce": "0x" + "ab" * 32,
            },
        },
        accepted=requirement,
    )
    return _sign(unsigned, requirement)


def _valid_json(requirement: PaymentRequirements = REQUIREMENT) -> str:
    return _valid_payload(requirement).model_dump_json(by_alias=True)


_LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", "testserver", "testclient", None}


@pytest.fixture(autouse=True)
def no_outbound_network(monkeypatch):
    """Fail any test in this module that tries to reach a remote host."""
    real_getaddrinfo = socket.getaddrinfo
    real_connect = socket.socket.connect

    def guarded_getaddrinfo(host, *args, **kwargs):
        if host not in _LOCAL_HOSTS:
            raise AssertionError(f"unit test tried to resolve {host!r}")
        return real_getaddrinfo(host, *args, **kwargs)

    def guarded_connect(sock, address):
        host = address[0] if isinstance(address, tuple) else None
        if isinstance(address, tuple) and host not in _LOCAL_HOSTS:
            raise AssertionError(f"unit test tried to connect to {address!r}")
        return real_connect(sock, address)

    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", guarded_connect)


@pytest.fixture
def fake_app() -> SimpleNamespace:
    return SimpleNamespace(
        _payment_session_manager=PaymentSessionManager(),
        manifest=SimpleNamespace(url="http://agent.test"),
        _payment_requirements=[REQUIREMENT],
        _paywall_config=PaywallConfig(app_name="Test - x402 Payment"),
    )


_Endpoint = Callable[[SimpleNamespace, Request], Awaitable[Response]]


def _routes_for(app_obj: SimpleNamespace) -> list[Route]:
    def bind(endpoint: _Endpoint) -> Callable[[Request], Awaitable[Response]]:
        async def handler(request: Request) -> Response:
            return await endpoint(app_obj, request)

        return handler

    return [
        Route(
            "/api/start-payment-session",
            bind(start_payment_session_endpoint),
            methods=["POST"],
        ),
        Route("/payment-capture", bind(payment_capture_endpoint), methods=["GET"]),
        Route(
            "/api/payment-status/{session_id}",
            bind(payment_status_endpoint),
            methods=["GET"],
        ),
    ]


@pytest.fixture
def client(fake_app: SimpleNamespace) -> Iterator[TestClient]:
    with TestClient(Starlette(routes=_routes_for(fake_app))) as c:
        yield c


@pytest.fixture
def log_records():
    records: list[dict] = []
    sink_id = loguru_logger.add(lambda m: records.append(m.record), level="DEBUG")
    try:
        yield records
    finally:
        loguru_logger.remove(sink_id)


def _start(client: TestClient) -> tuple[str, str]:
    """Start a session; returns its id and poll token."""
    resp = client.post("/api/start-payment-session")
    assert resp.status_code == 200
    body = resp.json()
    return body["session_id"], body["poll_token"]


def _new_session(client: TestClient) -> str:
    return _start(client)[0]


def _status(
    client: TestClient, sid: str, poll_token: str | None, query: str = ""
) -> httpx.Response:
    headers = {} if poll_token is None else {POLL_TOKEN_HEADER: poll_token}
    return client.get(f"/api/payment-status/{sid}{query}", headers=headers)


_CAPTURE_HEADERS = {"header": "X-PAYMENT", "signature": "PAYMENT-SIGNATURE"}


def _capture(
    client: TestClient, sid: str, payment: str, via: str = "query"
) -> httpx.Response:
    if via in _CAPTURE_HEADERS:
        return client.get(
            f"/payment-capture?session_id={sid}",
            headers={_CAPTURE_HEADERS[via]: payment},
        )
    return client.get(f"/payment-capture?session_id={sid}&payment={quote(payment)}")


def _b64(payload: PaymentPayload) -> str:
    """Encode a payload the way x402 clients send it in a header."""
    return base64.b64encode(payload.model_dump_json(by_alias=True).encode()).decode()


def _rejections(records: list[dict]) -> list[dict]:
    return [r for r in records if "Payment capture rejected" in r["message"]]


def _assert_not_echoed(body: str) -> None:
    for marker in UNTRUSTED_MARKERS:
        assert marker not in body, f"payload text {marker!r} echoed"


def _assert_page_headers(resp) -> None:
    """Headers on Bindu's own error and success pages."""
    csp = resp.headers["content-security-policy"]
    assert "frame-ancestors 'none'" in csp
    assert "default-src 'none'" in csp
    assert "'unsafe-inline'" not in csp
    assert resp.headers["x-frame-options"] == "DENY"
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["cache-control"] == "no-store"


def _assert_frame_headers(resp) -> None:
    """Headers on the x402 library's paywall page: framing only."""
    assert resp.headers["content-security-policy"] == "frame-ancestors 'none'"
    assert resp.headers["x-frame-options"] == "DENY"


class TestParseErrorPage:
    """Parser error text never reaches the capture page."""

    @pytest.mark.parametrize("payload", UNTRUSTED_PAYLOADS)
    @pytest.mark.parametrize("via", ["query", "header", "signature"])
    def test_generic_message_shown(self, client, payload, via):
        sid = _new_session(client)
        resp = _capture(client, sid, payload, via)
        assert resp.status_code == 400
        assert INVALID_PAYMENT_MESSAGE in resp.text
        assert "input_value" not in resp.text
        _assert_not_echoed(resp.text)
        _assert_page_headers(resp)

    @pytest.mark.parametrize("payload", UNTRUSTED_PAYLOADS)
    @pytest.mark.parametrize("via", ["query", "header", "signature"])
    def test_base64_encoded_payload(self, client, payload, via):
        sid = _new_session(client)
        b64 = base64.b64encode(payload.encode()).decode()
        resp = _capture(client, sid, b64, via)
        assert resp.status_code == 400
        assert INVALID_PAYMENT_MESSAGE in resp.text
        assert b64 not in resp.text
        _assert_not_echoed(resp.text)
        _assert_page_headers(resp)

    def test_error_html_escapes_its_input(self):
        body = _get_error_html('Invalid x402Version: <svg/onload=alert(1)>"')
        assert "&lt;svg/onload=alert(1)&gt;&quot;" in body
        assert "<svg" not in body


class TestParseErrorLogging:
    """A rejected payload produces exactly one log line, without its values."""

    @pytest.mark.parametrize(
        ("payload", "description"),
        [
            (MARKUP_VERSION_PAYLOAD, "ValueError"),
            (MARKUP_FIELD_PAYLOAD, "ValidationError (accepted:model_type)"),
            (
                MARKUP_DICT_PAYLOAD,
                "ValidationError (payload:dict_type, accepted:missing)",
            ),
            ("{not json", "JSONDecodeError at char 1"),
            ("%%%garbage", "invalid base64"),
            ("bm90IGpzb24=", "JSONDecodeError at char 0"),
        ],
    )
    def test_single_log_line_without_values(
        self, client, log_records, payload, description
    ):
        sid = _new_session(client)
        log_records.clear()
        _capture(client, sid, payload)

        assert len(log_records) == 1
        record = log_records[0]
        assert record["level"].name == "WARNING"
        assert record["exception"] is None  # no traceback
        assert record["message"] == (
            f"Payment capture rejected for session {redact_session_id(sid)}: "
            f"{description}"
        )
        assert "input_value" not in record["message"]
        _assert_not_echoed(record["message"])

    def test_line_breaks_cannot_start_new_log_lines(self, client, log_records):
        sid = _new_session(client)
        log_records.clear()
        # JSON-escaped CR/LF: decodes to a real line break in the error text.
        _capture(client, sid, '{"x402Version":"x\\r\\nINFO second line"}')
        assert len(log_records) == 1
        message = log_records[0]["message"]
        assert "\n" not in message and "\r" not in message
        assert "second line" not in message

    def test_payload_keys_in_locations_are_masked(self):
        class Model(BaseModel):
            values: dict[str, int]

        with pytest.raises(Exception) as caught:
            Model.model_validate({"values": {"<svg/onload=alert(1)>": "x"}})
        description = _describe_parse_error(caught.value)
        assert description == "ValidationError (values.?:int_parsing)"

    def test_description_is_bounded(self):
        class Model(BaseModel):
            a: int
            b: int
            c: int
            d: int
            e: int
            f: int

        with pytest.raises(Exception) as caught:
            Model.model_validate({})
        description = _describe_parse_error(caught.value)
        assert len(description) <= MAX_LOGGED_ERROR_CHARS
        assert description.count(":missing") == 5  # first five errors only

    def test_braces_in_payload_do_not_break_logging(self, client, log_records):
        sid = _new_session(client)
        resp = _capture(client, sid, '{"x402Version":"{0} {missing} {"}')
        assert resp.status_code == 400
        assert len(_rejections(log_records)) == 1


class TestSuccessPageEncoding:
    """session_id is encoded for the HTML and the inline-script contexts."""

    HOSTILE_ID = "x</script><script>alert(1)</script>';alert(2);//\"<b>& "

    def test_success_html_encodes_session_id(self):
        body = _get_success_html(self.HOSTILE_ID, nonce="n0nce")
        assert "<script>alert(1)" not in body
        assert "</script><script>" not in body
        assert "x&lt;/script&gt;&lt;script&gt;alert(1)&lt;/script&gt;&#x27;" in body
        match = re.search(r"const sessionId = (.*?);\n", body)
        assert match is not None
        literal = match.group(1)
        assert literal.startswith('"') and literal.endswith('"')
        assert "<" not in literal and ">" not in literal and "&" not in literal
        assert " " not in literal
        assert json.loads(literal) == self.HOSTILE_ID
        assert "onclick" not in body
        assert '<script nonce="n0nce">' in body
        assert '<style nonce="n0nce">' in body

    def test_completed_session_page_encodes_session_id(self, client, fake_app):
        manager: PaymentSessionManager = fake_app._payment_session_manager
        manager._sessions[self.HOSTILE_ID] = PaymentSession(
            session_id=self.HOSTILE_ID,
            status="completed",
            payment_token=_valid_json().encode(),
        )
        resp = client.get(f"/payment-capture?session_id={quote(self.HOSTILE_ID)}")
        assert resp.status_code == 200
        assert "<script>alert(1)" not in resp.text
        _assert_page_headers(resp)


class TestStatusApi:
    @pytest.mark.parametrize("payload", UNTRUSTED_PAYLOADS)
    def test_unreadable_payment_leaves_session_pending(self, client, fake_app, payload):
        sid, poll = _start(client)
        _capture(client, sid, payload)

        session = fake_app._payment_session_manager.get_session(sid)
        assert session.status == "pending"

        resp = _status(client, sid, poll)
        assert resp.status_code == 200
        assert resp.json() == {"session_id": sid, "status": "pending"}
        _assert_not_echoed(resp.text)

    def test_waiting_creator_is_not_woken_by_unreadable_payment(
        self, client, fake_app, monkeypatch
    ):
        manager = fake_app._payment_session_manager
        sid, poll = _start(client)

        # Synchronisation point: the long-poll has started waiting.
        waiting = threading.Event()
        real_wait = manager.wait_for_completion

        async def wait_for_completion(*args, **kwargs):
            waiting.set()
            return await real_wait(*args, **kwargs)

        monkeypatch.setattr(manager, "wait_for_completion", wait_for_completion)

        result = {}
        waiter = threading.Thread(
            target=lambda: result.update(
                response=_status(client, sid, poll, "?wait=true")
            )
        )
        waiter.start()
        try:
            assert waiting.wait(timeout=5)

            assert _capture(client, sid, MARKUP_VERSION_PAYLOAD).status_code == 400
            # Longer than the 1 s poll interval: the waiter saw the session
            # after the invalid capture and kept waiting.
            time.sleep(1.5)
            assert waiter.is_alive()
            assert "response" not in result

            assert _capture(client, sid, _valid_json()).status_code == 200
            waiter.join(timeout=5)
            assert not waiter.is_alive()
        finally:
            if waiter.is_alive():
                # A failed assertion left the session pending: remove it so
                # the long-poll ends on its next lookup instead of in 300 s.
                manager.delete_session(sid)
            waiter.join(timeout=10)

        status = result["response"].json()
        assert status["status"] == "completed"
        assert "error" not in status
        token = base64.b64decode(status["payment_token"])
        assert PaymentPayload.model_validate_json(token) == _valid_payload()

    def test_start_session_response_not_cacheable(self, client):
        resp = client.post("/api/start-payment-session")
        assert resp.headers["cache-control"] == "no-store"

    def test_disabled_manager_json(self):
        resp = validate_payment_manager(SimpleNamespace(_payment_session_manager=None))
        assert resp is not None and resp.status_code == 503
        assert json.loads(bytes(resp.body)) == {"error": "Payment sessions not enabled"}

    def test_status_response_not_cacheable(self, client):
        sid, poll = _start(client)
        _capture(client, sid, _valid_json())
        resp = _status(client, sid, poll)
        assert "payment_token" in resp.json()
        assert resp.headers["cache-control"] == "no-store"


class TestResponseHeaders:
    @pytest.mark.parametrize(
        "url", ["/payment-capture", "/payment-capture?session_id=nope"]
    )
    def test_static_error_pages(self, client, url):
        resp = client.get(url)
        assert resp.status_code in (400, 404)
        _assert_page_headers(resp)

    def test_sessions_disabled_page(self, fake_app):
        fake_app._payment_session_manager = None
        with TestClient(Starlette(routes=_routes_for(fake_app))) as c:
            resp = c.get("/payment-capture?session_id=abc")
        assert resp.status_code == 503
        assert "Payment sessions not enabled" in resp.text
        _assert_page_headers(resp)

    def test_paywall_has_frame_headers(self, client):
        sid = _new_session(client)
        resp = client.get(f"/payment-capture?session_id={sid}")
        assert resp.status_code == 402
        assert "text/html" in resp.headers["content-type"]
        # Only framing is restricted; the wallet bundle loads as before.
        _assert_frame_headers(resp)

    def test_nonce_matches_and_is_fresh(self, client):
        sid = _new_session(client)
        nonces = []
        for _ in range(2):
            resp = _capture(client, sid, _valid_json())
            assert resp.status_code == 200
            csp = resp.headers["content-security-policy"]
            found = re.search(r"script-src 'nonce-([^']+)'", csp)
            assert found is not None
            nonce = found.group(1)
            assert f"style-src 'nonce-{nonce}'" in csp
            assert f'<script nonce="{nonce}">' in resp.text
            assert f'<style nonce="{nonce}">' in resp.text
            nonces.append(nonce)
        assert nonces[0] != nonces[1]


class TestResourceLimits:
    def test_per_client_cap_returns_429_when_nothing_evictable(
        self, fake_app, monkeypatch
    ):
        monkeypatch.setattr(psm, "MAX_SESSIONS_PER_CLIENT", 3)
        app = Starlette(routes=_routes_for(fake_app))
        with TestClient(app, client=("10.0.0.1", 1000)) as greedy:
            for _ in range(3):
                sid = _new_session(greedy)
                assert (
                    greedy.get(f"/payment-capture?session_id={sid}").status_code == 402
                )
            resp = greedy.post("/api/start-payment-session")
            assert resp.status_code == 429
            wait = int(resp.headers["retry-after"])
            lifetime = psm.SESSION_TTL_MINUTES * 60
            assert lifetime - 5 <= wait <= lifetime
        # Another client is unaffected.
        with TestClient(app, client=("10.0.0.2", 1000)) as other:
            _new_session(other)

    def test_global_cap_returns_503_with_real_wait(self, client, fake_app, monkeypatch):
        monkeypatch.setattr(psm, "MAX_LIVE_SESSIONS", 2)
        frozen = datetime.now(timezone.utc)
        monkeypatch.setattr(psm, "_now", lambda: frozen)
        first = _new_session(client)
        _new_session(client)
        manager = fake_app._payment_session_manager
        manager._sessions[first].expires_at = frozen + timedelta(seconds=42)
        resp = client.post("/api/start-payment-session")
        assert resp.status_code == 503
        assert int(resp.headers["retry-after"]) == 42
        assert len(manager._sessions) == 2

    def test_expired_sessions_free_capacity(self, client, fake_app, monkeypatch):
        monkeypatch.setattr(psm, "MAX_LIVE_SESSIONS", 1)
        monkeypatch.setattr(psm, "MAX_SESSIONS_PER_CLIENT", 1)
        manager = fake_app._payment_session_manager
        old = _new_session(client)
        manager._sessions[old].expires_at = datetime.now(timezone.utc) - timedelta(
            seconds=1
        )
        assert _new_session(client) != old
        assert old not in manager._sessions

    def test_token_bytes_are_bounded(self, client, fake_app, monkeypatch):
        token = _valid_json()
        monkeypatch.setattr(psm, "MAX_STORED_TOKEN_BYTES", len(token.encode()) + 10)
        manager = fake_app._payment_session_manager
        first, second = _new_session(client), _new_session(client)
        assert _capture(client, first, token).status_code == 200
        resp = _capture(client, second, token)
        assert resp.status_code == 503
        _assert_page_headers(resp)
        assert manager.get_session(second).status == "pending"
        assert manager._stored_bytes == len(token.encode())

    def test_token_budget_counts_bytes_not_characters(
        self, client, fake_app, monkeypatch
    ):
        payload = _valid_payload().model_copy(
            update={"payload": {**_valid_payload().payload, "memo": "\U0001f600" * 200}}
        )
        token = payload.model_dump_json(by_alias=True)
        encoded = token.encode("utf-8")
        assert len(encoded) > len(token) + 500  # 4 bytes per emoji
        manager = fake_app._payment_session_manager

        # A budget that fits the characters but not the bytes refuses it.
        monkeypatch.setattr(psm, "MAX_STORED_TOKEN_BYTES", len(encoded) - 1)
        sid = _new_session(client)
        assert _capture(client, sid, token).status_code == 503
        assert manager._stored_bytes == 0

        monkeypatch.setattr(psm, "MAX_STORED_TOKEN_BYTES", len(encoded))
        assert _capture(client, sid, token).status_code == 200
        session = manager.get_session(sid)
        assert isinstance(session.payment_token, bytes)
        assert manager._stored_bytes == len(session.payment_token) == len(encoded)

    def test_realistic_payload_fits_limit(self, client):
        """A payload the size of an SVM payment (max Solana tx) is accepted."""
        payload = _valid_payload().model_copy(
            update={"payload": {**_valid_payload().payload, "pad": "A" * 1644}}
        )
        raw = payload.model_dump_json(by_alias=True)
        assert len(raw) < MAX_PAYMENT_PAYLOAD_BYTES
        sid = _new_session(client)
        assert _capture(client, sid, raw, "header").status_code == 200

    @pytest.mark.parametrize("via", ["query", "header"])
    def test_oversized_payload_rejected_before_parsing(
        self, client, fake_app, monkeypatch, via
    ):
        def must_not_parse(_):
            raise AssertionError("parser called for oversized payload")

        monkeypatch.setattr(payment_sessions, "parse_payment_payload", must_not_parse)
        sid = _new_session(client)
        big = '{"x402Version":2,"pad":"' + "a" * MAX_PAYMENT_PAYLOAD_BYTES + '"}'
        resp = _capture(client, sid, big, via)
        assert resp.status_code == 413
        _assert_page_headers(resp)
        assert fake_app._payment_session_manager.get_session(sid).status == "pending"


class TestSessionLifetime:
    LIFETIME = timedelta(minutes=psm.SESSION_TTL_MINUTES)

    def test_session_lifetime(self, client, fake_app):
        sid = _new_session(client)
        session = fake_app._payment_session_manager.get_session(sid)
        assert session.expires_at - session.created_at == self.LIFETIME

    @pytest.mark.parametrize("method", ["get", "head"])
    def test_opening_the_page_does_not_extend_lifetime(self, client, fake_app, method):
        sid = _new_session(client)
        session = fake_app._payment_session_manager.get_session(sid)
        getattr(client, method)(f"/payment-capture?session_id={sid}")
        assert session.opened is (method == "get")
        _capture(client, sid, _valid_json())
        assert session.expires_at - session.created_at == self.LIFETIME

    def test_session_released_after_token_retrieval(self, client, fake_app):
        manager = fake_app._payment_session_manager
        sid, poll = _start(client)
        _capture(client, sid, _valid_json())
        first = _status(client, sid, poll).json()
        session = manager.get_session(sid)
        limit = datetime.now(timezone.utc) + psm.TOKEN_RETRIEVAL_GRACE
        assert session.expires_at <= limit
        # A second poll within the grace period still gets the token.
        second = _status(client, sid, poll).json()
        assert second["payment_token"] == first["payment_token"]
        # After the grace period the session and its storage are released.
        session.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        assert _status(client, sid, poll).status_code == 404
        assert sid not in manager._sessions
        assert manager._stored_bytes == 0
        assert manager._by_client == {}

    def test_retrieval_near_expiry_still_gets_grace(self, client, fake_app):
        sid, poll = _start(client)
        _capture(client, sid, _valid_json())
        session = fake_app._payment_session_manager.get_session(sid)
        session.expires_at = datetime.now(timezone.utc) + timedelta(seconds=2)
        assert "payment_token" in _status(client, sid, poll).json()
        remaining = session.expires_at - datetime.now(timezone.utc)
        assert remaining > psm.TOKEN_RETRIEVAL_GRACE - timedelta(seconds=5)

    def test_token_stored_as_bytes(self, client, fake_app):
        sid = _new_session(client)
        _capture(client, sid, _valid_json())
        session = fake_app._payment_session_manager.get_session(sid)
        assert isinstance(session.payment_token, bytes)
        assert session.payment_payload == _valid_payload()

    def test_expired_link_page(self, client, fake_app):
        sid = _new_session(client)
        session = fake_app._payment_session_manager.get_session(sid)
        session.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        resp = client.get(f"/payment-capture?session_id={sid}")
        assert resp.status_code == 404
        assert EXPIRED_LINK_MESSAGE in resp.text
        _assert_page_headers(resp)


class TestSessionIdLogging:
    def test_full_session_id_not_logged(self, client, log_records):
        sid, poll = _start(client)
        _capture(client, sid, _valid_json())
        _status(client, sid, poll)
        messages = [r["message"] for r in log_records]
        assert any(
            m == f"Created payment session: {redact_session_id(sid)}" for m in messages
        )
        assert all(sid not in m for m in messages)

    def test_redaction_keeps_token_alphabet_only(self):
        assert redact_session_id("abcdEFGH1234") == "abcdEFGH..."
        assert redact_session_id("a\nb\r{c}") == "a?b??c?..."


class TestMethodHandling:
    def test_head_does_not_change_state(self, client, fake_app):
        sid = _new_session(client)
        resp = client.head(
            f"/payment-capture?session_id={sid}&payment={quote(MARKUP_VERSION_PAYLOAD)}"
        )
        assert resp.status_code == 402
        resp = client.head(
            f"/payment-capture?session_id={sid}", headers={"X-PAYMENT": _valid_json()}
        )
        assert resp.status_code == 402
        session = fake_app._payment_session_manager.get_session(sid)
        assert session.status == "pending"
        assert session.payment_payload is None


class TestEndpointErrorWrapper:
    @staticmethod
    async def _call(exc: Exception):
        @handle_endpoint_errors("demo")
        async def endpoint(request: Request):
            raise exc

        scope = {"type": "http", "method": "GET", "path": "/", "headers": []}
        return await endpoint(Request(scope))

    @pytest.mark.asyncio
    async def test_generic_body_and_safe_logging(self, log_records):
        resp = await self._call(ValueError("detail {0} {missing} secret-value"))
        assert resp.status_code == 500
        body = json.loads(resp.body)
        assert "data" not in body["error"]
        assert "secret-value" not in resp.body.decode()
        logged = [r for r in log_records if "Error serving demo" in r["message"]]
        assert len(logged) == 1
        assert "ValueError" in logged[0]["message"]
        assert "secret-value" in logged[0]["message"]


class TestLegitimateFlow:
    @pytest.mark.parametrize("via", ["query", "header"])
    def test_capture_then_status_returns_token(self, client, via):
        sid, poll = _start(client)
        payload = _valid_payload()
        resp = _capture(client, sid, payload.model_dump_json(by_alias=True), via)
        assert resp.status_code == 200
        assert "Payment Successful" in resp.text
        assert sid in resp.text  # token_urlsafe ids are unchanged by escaping
        _assert_page_headers(resp)

        status = _status(client, sid, poll).json()
        assert status["status"] == "completed"
        assert "error" not in status
        token = json.loads(base64.b64decode(status["payment_token"]))
        assert PaymentPayload.model_validate(token) == payload

        again = client.get(f"/payment-capture?session_id={sid}")
        assert again.status_code == 200
        assert "Payment Successful" in again.text


class TestThroughBinduApplication:
    """The same endpoints via real route registration, middleware and lifespan."""

    @pytest.fixture
    def app_client(self, monkeypatch):
        from x402.server import x402ResourceServer

        from bindu.common.models import AgentManifest
        from bindu.extensions.x402 import X402AgentExtension
        from bindu.server.applications import BinduApplication

        manifest = Mock(spec=AgentManifest)
        manifest.name = "payment-test-agent"
        manifest.url = "http://agent.test"
        manifest.capabilities = {
            "extensions": [
                X402AgentExtension(
                    amount="$0.0001",
                    pay_to_address="0x0000000000000000000000000000000000000001",
                )
            ]
        }
        manifest.did_extension = Mock(did="did:bindu:payment-test")
        # initialize() asks the remote facilitator what it supports; these
        # endpoints never talk to the facilitator, so skip it.
        monkeypatch.setattr(x402ResourceServer, "initialize", lambda self: None)
        app = BinduApplication(manifest=manifest)
        with TestClient(app) as c:
            yield c

    def test_metrics_do_not_expose_session_ids(self, app_client):
        c = app_client
        sid, poll = _start(c)
        assert _status(c, sid, poll).status_code == 200
        assert _status(c, sid, None).status_code == 404
        c.get(f"/payment-capture?session_id={sid}")

        metrics = c.get("/metrics")
        assert metrics.status_code == 200
        assert 'endpoint="/api/payment-status/{id}"' in metrics.text
        assert sid not in metrics.text
        assert poll not in metrics.text

    def test_full_flow(self, app_client):
        c = app_client
        (requirement,) = c.app._payment_requirements
        sid, poll = _start(c)

        paywall = c.get(f"/payment-capture?session_id={sid}")
        assert paywall.status_code == 402
        _assert_frame_headers(paywall)

        head = c.head(
            f"/payment-capture?session_id={sid}&payment={quote(MARKUP_DICT_PAYLOAD)}"
        )
        assert head.status_code == 402
        assert _status(c, sid, poll).json()["status"] == "pending"
        assert _status(c, sid, None).status_code == 404

        bad = _capture(c, sid, MARKUP_FIELD_PAYLOAD, "header")
        assert bad.status_code == 400
        assert INVALID_PAYMENT_MESSAGE in bad.text
        _assert_not_echoed(bad.text)
        _assert_page_headers(bad)

        # A payment for another price does not complete the session.
        assert _capture(c, sid, _valid_json()).status_code == 400

        ok = _capture(c, sid, _b64(_valid_payload(requirement)), "signature")
        assert ok.status_code == 200
        _assert_page_headers(ok)

        status = _status(c, sid, poll)
        assert status.headers["cache-control"] == "no-store"
        data = status.json()
        assert data["status"] == "completed"
        assert "error" not in data
        assert "payment_token" in data


class TestPollToken:
    """Reading a session's status needs the poll token, not only its id."""

    def test_start_returns_poll_token_outside_browser_url(self, client, log_records):
        resp = client.post("/api/start-payment-session")
        body = resp.json()
        poll = body["poll_token"]
        assert len(poll) >= 43  # token_urlsafe(32)
        assert poll != body["session_id"]
        assert poll not in body["browser_url"]
        assert all(poll not in r["message"] for r in log_records)

    def test_only_a_hash_is_stored(self, client, fake_app):
        sid, poll = _start(client)
        session = fake_app._payment_session_manager.get_session(sid)
        assert poll not in repr(session)
        assert poll.encode() not in session.poll_token_hash
        assert len(session.poll_token_hash) == 32

    def test_each_session_gets_its_own_poll_token(self, client):
        (sid_a, poll_a), (sid_b, poll_b) = _start(client), _start(client)
        assert poll_a != poll_b
        assert _status(client, sid_a, poll_b).status_code == 404
        assert _status(client, sid_b, poll_b).status_code == 200

    @pytest.mark.parametrize("poll", [None, "", "wrong-token"])
    def test_missing_or_wrong_token_looks_like_unknown_session(self, client, poll):
        sid, _ = _start(client)
        _capture(client, sid, _valid_json())
        denied = _status(client, sid, poll)
        unknown = _status(client, "no-such-session", poll)
        assert denied.status_code == unknown.status_code == 404
        assert denied.content == unknown.content
        assert dict(denied.headers) == dict(unknown.headers)
        assert "payment_token" not in denied.text

    def test_right_token_returns_status(self, client):
        sid, poll = _start(client)
        resp = _status(client, sid, poll)
        assert resp.status_code == 200
        assert resp.json() == {"session_id": sid, "status": "pending"}

    def test_token_in_query_is_not_accepted(self, client):
        sid, poll = _start(client)
        resp = client.get(f"/api/payment-status/{sid}?poll_token={poll}")
        assert resp.status_code == 404

    def test_wait_without_token_returns_immediately(self, client):
        sid, _ = _start(client)
        started = time.monotonic()
        resp = _status(client, sid, "wrong-token", "?wait=true")
        assert resp.status_code == 404
        assert time.monotonic() - started < 2

    def test_wait_with_token_returns_completed_session(self, client, fake_app):
        sid, poll = _start(client)
        _capture(client, sid, _valid_json())
        resp = _status(client, sid, poll, "?wait=true")
        assert resp.json()["status"] == "completed"
        assert "payment_token" in resp.json()

    def test_unauthenticated_poll_does_not_start_release_clock(self, client, fake_app):
        sid, poll = _start(client)
        _capture(client, sid, _valid_json())
        session = fake_app._payment_session_manager.get_session(sid)
        expires_at = session.expires_at

        for attempt in (None, "wrong-token"):
            assert _status(client, sid, attempt).status_code == 404
        assert session.token_retrieved_at is None
        assert session.expires_at == expires_at

        # The creator still gets the token afterwards.
        resp = _status(client, sid, poll)
        assert "payment_token" in resp.json()
        assert session.token_retrieved_at is not None

    def test_capture_page_needs_only_session_id(self, client):
        sid, poll = _start(client)
        assert client.get(f"/payment-capture?session_id={sid}").status_code == 402
        assert _capture(client, sid, _valid_json()).status_code == 200
        assert _status(client, sid, poll).json()["status"] == "completed"


def _mismatched_requirements() -> list[PaymentRequirements]:
    changes = [
        {"amount": "1"},
        {"pay_to": "0x00000000000000000000000000000000000000ff"},
        {"network": "eip155:1"},
        {"asset": "0x0000000000000000000000000000000000000abc"},
        {"scheme": "upto"},
    ]
    return [REQUIREMENT.model_copy(update=change) for change in changes]


class TestRequirementMatching:
    """Only a payment for this agent's requirements completes a session."""

    @pytest.mark.parametrize(
        "other", _mismatched_requirements(), ids=lambda r: f"{r.scheme}-{r.amount}"
    )
    def test_mismatched_payment_leaves_session_pending(
        self, client, fake_app, log_records, other
    ):
        sid, poll = _start(client)
        log_records.clear()
        resp = _capture(client, sid, _valid_json(other), "header")
        assert resp.status_code == 400
        assert INVALID_PAYMENT_MESSAGE in resp.text
        _assert_page_headers(resp)

        session = fake_app._payment_session_manager.get_session(sid)
        assert session.status == "pending"
        assert session.payment_token is None
        assert fake_app._payment_session_manager._stored_bytes == 0
        assert [r["message"] for r in log_records] == [
            f"Payment capture rejected for session {redact_session_id(sid)}: "
            "payload is not a valid payment for this agent"
        ]
        assert _status(client, sid, poll).json() == {
            "session_id": sid,
            "status": "pending",
        }

    def test_real_payer_completes_after_mismatch(self, client):
        sid, poll = _start(client)
        junk = _valid_json(_mismatched_requirements()[0])
        assert _capture(client, sid, junk).status_code == 400
        assert _capture(client, sid, _valid_json()).status_code == 200
        status = _status(client, sid, poll).json()
        token = json.loads(base64.b64decode(status["payment_token"]))
        assert PaymentPayload.model_validate(token) == _valid_payload()

    def test_any_published_requirement_matches(self, client, fake_app):
        second = REQUIREMENT.model_copy(update={"network": "eip155:8453"})
        fake_app._payment_requirements = [REQUIREMENT, second]
        sid = _new_session(client)
        assert _capture(client, sid, _valid_json(second)).status_code == 200


def _age(manager: PaymentSessionManager, seconds: int = 120) -> None:
    """Move every session's creation time into the past."""
    for session in manager._sessions.values():
        session.created_at -= timedelta(seconds=seconds)


class TestPerClientEviction:
    """At its limit a client replaces its own oldest never-opened session."""

    @pytest.fixture
    def capped(self, fake_app, monkeypatch):
        monkeypatch.setattr(psm, "MAX_SESSIONS_PER_CLIENT", 3)
        return fake_app._payment_session_manager

    def test_oldest_unopened_session_is_evicted(self, client, capped):
        sids = [_new_session(client) for _ in range(3)]
        _age(capped)
        capped._sessions[sids[0]].created_at -= timedelta(seconds=1)
        newest = _new_session(client)
        assert sids[0] not in capped._sessions
        assert all(sid in capped._sessions for sid in (*sids[1:], newest))
        assert len(capped._by_client["testclient"]) == 3
        assert client.get(f"/payment-capture?session_id={sids[0]}").status_code == 404

    def test_opened_and_completed_sessions_are_kept(self, client, capped):
        opened, completed, unopened = (_new_session(client) for _ in range(3))
        client.get(f"/payment-capture?session_id={opened}")
        _capture(client, completed, _valid_json())
        _age(capped)
        _new_session(client)
        assert opened in capped._sessions
        assert completed in capped._sessions
        assert unopened not in capped._sessions

    def test_head_request_does_not_protect_a_session(self, client, capped):
        sids = [_new_session(client) for _ in range(3)]
        client.head(f"/payment-capture?session_id={sids[0]}")
        _age(capped)
        capped._sessions[sids[0]].created_at -= timedelta(seconds=1)
        _new_session(client)
        assert sids[0] not in capped._sessions

    def test_many_payers_behind_one_address_keep_working(self, client, capped):
        # Creators sharing one address keep getting sessions; each payer who
        # has opened their link keeps their session.
        payer_sid, payer_poll = _start(client)
        client.get(f"/payment-capture?session_id={payer_sid}")
        for _ in range(50):
            _age(capped)
            _new_session(client)
        assert _capture(client, payer_sid, _valid_json()).status_code == 200
        assert "payment_token" in _status(client, payer_sid, payer_poll).json()
        assert len(capped._sessions) == 3

    def test_eviction_frees_nothing_for_other_clients(self, fake_app, capped):
        app = Starlette(routes=_routes_for(fake_app))
        with TestClient(app, client=("10.0.0.9", 1000)) as other:
            kept = _new_session(other)
        with TestClient(app, client=("10.0.0.1", 1000)) as busy:
            for _ in range(5):
                _age(capped)
                _new_session(busy)
        assert kept in capped._sessions

    @pytest.mark.parametrize(
        ("first", "second", "shared"),
        [
            ("2001:db8:1:2::1", "2001:db8:1:2:ffff::9", True),
            ("2001:db8:1:2::1", "2001:db8:1:3::1", False),
        ],
    )
    def test_ipv6_clients_share_a_limit_per_64(
        self, fake_app, capped, first, second, shared
    ):
        app = Starlette(routes=_routes_for(fake_app))
        sids = []
        for host in (first, second, first):
            with TestClient(app, client=(host, 1000)) as c:
                sid = _new_session(c)
                c.get(f"/payment-capture?session_id={sid}")
                sids.append(sid)
        if shared:
            assert len(capped._by_client) == 1
            with TestClient(app, client=(second, 1000)) as c:
                assert c.post("/api/start-payment-session").status_code == 429
        else:
            assert len(capped._by_client) == 2
            with TestClient(app, client=(second, 1000)) as c:
                assert c.post("/api/start-payment-session").status_code == 200


class TestClientKey:
    @staticmethod
    def _request(host: str | None) -> Request:
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/",
            "headers": [],
            "client": None if host is None else (host, 1000),
        }
        return Request(scope)

    @pytest.mark.parametrize(
        ("host", "key"),
        [
            ("203.0.113.7", "203.0.113.7"),
            ("2001:db8:1:2:3:4:5:6", "2001:db8:1:2::/64"),
            ("::ffff:203.0.113.7", "203.0.113.7"),
            ("testclient", "testclient"),
            (None, ""),
        ],
    )
    def test_client_key(self, host, key):
        assert _client_key(self._request(host)) == key


class TestAuthorizationCheck:
    """The signed authorization, not only the accepted block, must match."""

    @staticmethod
    def _changed(**changes: object) -> PaymentPayload:
        """A payload with changed authorization fields, signature unchanged.

        For malformed values that cannot be signed at all.
        """
        payload = _valid_payload()
        authorization = {**payload.payload["authorization"], **changes}
        return payload.model_copy(
            update={"payload": {**payload.payload, "authorization": authorization}}
        )

    @classmethod
    def _with_authorization(cls, **changes: object) -> PaymentPayload:
        """A payload with changed authorization fields, re-signed.

        Re-signing means only the field check can refuse it; a signing
        error fails the test instead of leaving a stale signature.
        """
        return _sign(cls._changed(**changes))

    @pytest.mark.parametrize(
        "changes",
        [
            {"to": "0x00000000000000000000000000000000000000ff", "value": "1"},
            {"to": "0x00000000000000000000000000000000000000ff"},
            {"value": "1"},
            {"value": str(int(REQUIREMENT.amount) + 1)},
            {"validBefore": "1"},
        ],
    )
    def test_authorization_that_cannot_settle_is_refused(
        self, client, fake_app, changes
    ):
        sid, poll = _start(client)
        junk = self._with_authorization(**changes)
        self._assert_refused_and_pending(client, fake_app, sid, poll, junk)

    @pytest.mark.parametrize(
        "changes", [{"value": "not-a-number"}, {"validBefore": None}]
    )
    def test_malformed_authorization_is_refused(self, client, fake_app, changes):
        sid, poll = _start(client)
        junk = self._changed(**changes)
        self._assert_refused_and_pending(client, fake_app, sid, poll, junk)

    @staticmethod
    def _assert_refused_and_pending(
        client: TestClient,
        fake_app: SimpleNamespace,
        sid: str,
        poll: str,
        junk: PaymentPayload,
    ) -> None:
        resp = _capture(client, sid, _b64(junk), "signature")
        assert resp.status_code == 400
        assert INVALID_PAYMENT_MESSAGE in resp.text
        session = fake_app._payment_session_manager.get_session(sid)
        assert session.status == "pending"
        assert session.payment_token is None
        assert _status(client, sid, poll).json()["status"] == "pending"

    @pytest.mark.parametrize(
        "inner", [{}, {"signature": "0x"}, {"authorization": "x", "signature": "0x"}]
    )
    def test_missing_authorization_is_refused(self, client, inner):
        sid = _new_session(client)
        junk = _valid_payload().model_copy(update={"payload": inner})
        assert _capture(client, sid, _b64(junk), "header").status_code == 400

    def test_recipient_compared_case_insensitively(self, client, fake_app):
        requirement = REQUIREMENT.model_copy(
            update={"pay_to": "0x00000000000000000000000000000000000abcde"}
        )
        fake_app._payment_requirements = [requirement]
        payload = _valid_payload(requirement)
        authorization = {
            **payload.payload["authorization"],
            "to": "0x00000000000000000000000000000000000ABCDE",
        }
        payload = _sign(
            payload.model_copy(
                update={"payload": {**payload.payload, "authorization": authorization}}
            ),
            requirement,
        )
        assert payload.payload["authorization"]["to"] != requirement.pay_to
        sid = _new_session(client)
        assert _capture(client, sid, _b64(payload), "header").status_code == 200

    def test_real_payer_completes_after_junk(self, client):
        sid, poll = _start(client)
        junk = self._with_authorization(
            to="0x00000000000000000000000000000000000000ff", value="1"
        )
        assert _capture(client, sid, _b64(junk), "header").status_code == 400
        assert _capture(client, sid, _b64(_valid_payload()), "header").status_code == (
            200
        )
        token = _status(client, sid, poll).json()["payment_token"]
        assert PaymentPayload.model_validate_json(base64.b64decode(token)) == (
            _valid_payload()
        )


class TestPaymentFormats:
    """Base64 headers as x402 clients send them, and raw JSON, both work."""

    @pytest.mark.parametrize("via", ["header", "signature", "query"])
    def test_base64_as_x402_clients_send_it(self, client, via):
        sid, poll = _start(client)
        resp = _capture(client, sid, _b64(_valid_payload()), via)
        assert resp.status_code == 200
        assert "Payment Successful" in resp.text
        assert _status(client, sid, poll).json()["status"] == "completed"

    def test_header_built_by_the_x402_client(self, client):
        """A payment signed and encoded end to end by the x402 client library."""
        import asyncio

        from x402 import PaymentRequired, x402Client
        from x402.http.utils import encode_payment_signature_header
        from x402.mechanisms.evm.exact.client import ExactEvmScheme
        from x402.mechanisms.evm.signers import EthAccountSigner

        x402_client = x402Client()
        x402_client.register(
            REQUIREMENT.network, ExactEvmScheme(EthAccountSigner(Account.create()))
        )
        payload = asyncio.run(
            x402_client.create_payment_payload(PaymentRequired(accepts=[REQUIREMENT]))
        )
        sid, poll = _start(client)
        header = encode_payment_signature_header(payload)
        assert _capture(client, sid, header, "signature").status_code == 200
        token = base64.b64decode(_status(client, sid, poll).json()["payment_token"])
        assert PaymentPayload.model_validate_json(token) == payload

    @pytest.mark.parametrize("via", ["header", "signature", "query"])
    def test_raw_json_still_accepted(self, client, via):
        sid = _new_session(client)
        assert _capture(client, sid, _valid_json(), via).status_code == 200

    @pytest.mark.parametrize(
        "value", ["%%%not-base64%%%", "bm90IGpzb24=", "/w==", "e30="]
    )
    @pytest.mark.parametrize("via", ["header", "signature"])
    def test_malformed_header_leaves_session_pending(
        self, client, fake_app, log_records, value, via
    ):
        sid = _new_session(client)
        log_records.clear()
        resp = _capture(client, sid, value, via)
        assert resp.status_code == 400
        assert INVALID_PAYMENT_MESSAGE in resp.text
        _assert_page_headers(resp)
        assert len(log_records) == 1
        session = fake_app._payment_session_manager.get_session(sid)
        assert session.status == "pending"
        assert session.opened is False  # a failed capture changes nothing


class TestEvictionGrace:
    @pytest.fixture
    def capped(self, fake_app, monkeypatch):
        monkeypatch.setattr(psm, "MAX_SESSIONS_PER_CLIENT", 3)
        return fake_app._payment_session_manager

    def test_young_unopened_sessions_are_not_evicted(self, client, capped):
        sids = [_new_session(client) for _ in range(3)]
        resp = client.post("/api/start-payment-session")
        assert resp.status_code == 429
        grace = int(psm.EVICTION_GRACE.total_seconds())
        assert grace - 5 <= int(resp.headers["retry-after"]) <= grace
        assert all(sid in capped._sessions for sid in sids)

    def test_retry_after_is_when_a_session_leaves_grace(
        self, client, capped, monkeypatch
    ):
        clock = [datetime.now(timezone.utc)]
        monkeypatch.setattr(psm, "_now", lambda: clock[0])
        sids = [_new_session(client) for _ in range(3)]
        for sid in sids[:2]:
            client.get(f"/payment-capture?session_id={sid}")
        capped._sessions[sids[2]].created_at -= timedelta(seconds=50)
        resp = client.post("/api/start-payment-session")
        assert resp.status_code == 429
        wait = int(resp.headers["retry-after"])
        assert wait == int(psm.EVICTION_GRACE.total_seconds()) - 50

        clock[0] += timedelta(seconds=wait)
        assert client.post("/api/start-payment-session").status_code == 200
        assert sids[2] not in capped._sessions


class TestPerClientTokenBytes:
    def test_one_client_cannot_fill_the_store(self, fake_app, monkeypatch):
        token = _valid_json()
        monkeypatch.setattr(
            psm, "MAX_STORED_TOKEN_BYTES_PER_CLIENT", len(token.encode()) + 10
        )
        manager = fake_app._payment_session_manager
        app = Starlette(routes=_routes_for(fake_app))
        with TestClient(app, client=("10.0.0.1", 1000)) as one:
            first, second = _new_session(one), _new_session(one)
            assert _capture(one, first, token).status_code == 200
            resp = _capture(one, second, token)
            assert resp.status_code == 503
            assert manager.get_session(second).status == "pending"
        with TestClient(app, client=("10.0.0.2", 1000)) as other:
            sid = _new_session(other)
            assert _capture(other, sid, token).status_code == 200
        assert manager._stored_bytes == 2 * len(token.encode())

    def test_share_covers_a_full_client(self):
        assert (
            psm.MAX_SESSIONS_PER_CLIENT * MAX_PAYMENT_PAYLOAD_BYTES
            < psm.MAX_STORED_TOKEN_BYTES_PER_CLIENT
            < psm.MAX_STORED_TOKEN_BYTES
        )


def _with_literal(field: str, literal: str) -> str:
    """Valid payload JSON with one authorization field replaced by raw JSON text."""
    data = json.loads(_valid_json())
    data["payload"]["authorization"][field] = "__LITERAL__"
    return json.dumps(data).replace('"__LITERAL__"', literal)


_REJECTED_UINT_FORMS = [
    '"1e999"',
    '"Infinity"',
    '"NaN"',
    '"10000.9"',
    '"1000.0"',
    '"1_0_0_0"',
    '"' + "9" * 79 + '"',
    '"' + str(10**400) + '"',
    '" 1000"',
    '"+1000"',
    '"-1"',
    '"１０００"',  # full-width digits
    '"0x3e8"',
    '""',
    "1e999",
    "Infinity",
    "-Infinity",
    "NaN",
    str(10**400),
    "true",
    "null",
    "[]",
    "{}",
]


class TestAuthorizationFieldFormats:
    """Only decimal-digit strings, as the x402 client sends them, are accepted."""

    @pytest.mark.parametrize("field", ["value", "validAfter", "validBefore"])
    @pytest.mark.parametrize("literal", _REJECTED_UINT_FORMS)
    @pytest.mark.parametrize("encoding", ["raw", "base64"])
    def test_rejected_without_server_error(
        self, client, fake_app, field, literal, encoding
    ):
        raw = _with_literal(field, literal)
        sent = raw if encoding == "raw" else base64.b64encode(raw.encode()).decode()
        sid = _new_session(client)
        # Raw JSON goes in the query: some forms are not valid header text.
        resp = _capture(client, sid, sent, "query" if encoding == "raw" else "header")
        assert resp.status_code == 400
        assert INVALID_PAYMENT_MESSAGE in resp.text
        _assert_page_headers(resp)
        assert fake_app._payment_session_manager.get_session(sid).status == "pending"

    @pytest.mark.parametrize(
        ("field", "literal"), [("value", "1000"), ("validBefore", "9999999999")]
    )
    def test_plain_json_numbers_rejected_even_when_signed(self, client, field, literal):
        # The signature covers the same numbers; only the format is wrong.
        sid = _new_session(client)
        resp = _capture(client, sid, _with_literal(field, literal), "header")
        assert resp.status_code == 400

    def test_validity_window_must_be_open(self, client):
        now = int(time.time())
        for changes in (
            {"validAfter": str(now + 3600)},
            {"validBefore": str(now + 3)},
            {"validBefore": str(now - 1)},
        ):
            payload = TestAuthorizationCheck._with_authorization(**changes)
            sid = _new_session(client)
            assert _capture(client, sid, _b64(payload), "header").status_code == 400

    def test_current_window_accepted(self, client):
        now = int(time.time())
        payload = TestAuthorizationCheck._with_authorization(
            validAfter=str(now - 600), validBefore=str(now + 60)
        )
        sid = _new_session(client)
        assert _capture(client, sid, _b64(payload), "header").status_code == 200


class TestSignatureCheck:
    """The authorization must be signed by its ``from`` address."""

    @staticmethod
    def _with_signature(signature) -> PaymentPayload:
        payload = _valid_payload()
        return payload.model_copy(
            update={"payload": {**payload.payload, "signature": signature}}
        )

    @pytest.mark.parametrize(
        "signature",
        [
            "0x" + "00" * 65,
            "0x" + "11" * 65,
            "0x" + "00" * 64,
            "0x",
            "0xzz",
            "not hex",
            None,
            1234,
        ],
    )
    def test_invalid_signature_refused(self, client, fake_app, signature):
        sid, poll = _start(client)
        resp = _capture(client, sid, _b64(self._with_signature(signature)), "header")
        assert resp.status_code == 400
        _assert_page_headers(resp)
        assert _status(client, sid, poll).json() == {
            "session_id": sid,
            "status": "pending",
        }

    def test_signature_by_another_key_refused(self, client):
        payload = _sign(_valid_payload(), account=Account.create())
        sid = _new_session(client)
        assert _capture(client, sid, _b64(payload), "header").status_code == 400

    def test_signature_over_other_values_refused(self, client):
        signed_for_less = TestAuthorizationCheck._with_authorization(value="999")
        tampered = _valid_payload().model_copy(
            update={
                "payload": {
                    **_valid_payload().payload,
                    "signature": signed_for_less.payload["signature"],
                }
            }
        )
        sid = _new_session(client)
        assert _capture(client, sid, _b64(tampered), "header").status_code == 400

    def test_smart_wallet_signature_refused(self, client):
        # ERC-6492 wrapping (deployment data + magic suffix) needs a chain to
        # check, so the capture page refuses it.
        valid = _valid_payload().payload["signature"]
        wrapped = valid + "00" * 64 + "6492" * 16
        sid = _new_session(client)
        resp = _capture(client, sid, _b64(self._with_signature(wrapped)), "header")
        assert resp.status_code == 400

    @pytest.mark.parametrize("nonce", ["0x1234", "ab" * 32, "0x" + "zz" * 32, 5])
    def test_malformed_nonce_refused(self, client, nonce):
        payload = TestAuthorizationCheck._changed(nonce=nonce)
        sid = _new_session(client)
        assert _capture(client, sid, _b64(payload), "header").status_code == 400

    def test_requirement_without_domain_refuses_without_error(self, client, fake_app):
        bare = REQUIREMENT.model_copy(update={"extra": {}})
        fake_app._payment_requirements = [bare]
        payload = _valid_payload().model_copy(update={"accepted": bare})
        sid = _new_session(client)
        assert _capture(client, sid, _b64(payload), "header").status_code == 400


class TestAlreadyUsedLink:
    """Once a session holds a payment, a different one is not reported as paid."""

    def test_different_payment_gets_already_used_page(self, client, fake_app):
        sid, poll = _start(client)
        assert _capture(
            client, sid, _b64(_valid_payload()), "signature"
        ).status_code == (200)
        other = _sign(
            _valid_payload().model_copy(
                update={
                    "payload": {
                        "authorization": {
                            **_valid_payload().payload["authorization"],
                            "from": (second := Account.create()).address,
                        }
                    }
                }
            ),
            account=second,
        )
        resp = _capture(client, sid, _b64(other), "signature")
        assert resp.status_code == 409
        assert ALREADY_USED_MESSAGE in resp.text
        assert "Payment Successful" not in resp.text
        _assert_page_headers(resp)
        token = base64.b64decode(_status(client, sid, poll).json()["payment_token"])
        assert PaymentPayload.model_validate_json(token) == _valid_payload()

    @pytest.mark.parametrize("encoding", ["raw", "base64"])
    def test_same_payment_again_is_success(self, client, encoding):
        sid = _new_session(client)
        sent = _valid_json() if encoding == "raw" else _b64(_valid_payload())
        assert _capture(client, sid, sent, "header").status_code == 200
        again = _capture(client, sid, sent, "header")
        assert again.status_code == 200
        assert "Payment Successful" in again.text

    def test_unreadable_payment_after_completion_is_refused(self, client):
        sid = _new_session(client)
        _capture(client, sid, _valid_json())
        assert _capture(client, sid, MARKUP_VERSION_PAYLOAD).status_code == 400

    def test_page_without_payment_still_shows_success(self, client):
        sid = _new_session(client)
        _capture(client, sid, _valid_json())
        assert client.get(f"/payment-capture?session_id={sid}").status_code == 200


class TestStoredSizeBound:
    def test_payload_that_grows_when_reserialised_is_refused(self, client, fake_app):
        # Short float literals re-serialise much longer ("9e15" becomes
        # "9000000000000000.0"); the stored form is bounded too.
        data = json.loads(_valid_json())
        data["payload"]["pad"] = "__PAD__"
        raw = json.dumps(data, separators=(",", ":"))
        room = MAX_PAYMENT_PAYLOAD_BYTES - len(raw) - 2
        pad = "[" + ",".join(["9e15"] * (room // 5)) + "]"
        raw = raw.replace('"__PAD__"', pad)
        assert len(raw.encode()) <= MAX_PAYMENT_PAYLOAD_BYTES
        sid = _new_session(client)
        resp = _capture(client, sid, raw, "header")
        assert resp.status_code == 413
        _assert_page_headers(resp)
        manager = fake_app._payment_session_manager
        assert manager.get_session(sid).status == "pending"
        assert manager._stored_bytes == 0


_ODD_INPUTS = [
    "{",
    "[]",
    "null",
    '{"x402Version":2}',
    '{"x402Version":2,"payload":null,"accepted":null}',
    '{"x402Version":1e999}',
    '{"x402Version":NaN}',
    "\x00",
    "e30",
    "====",
    "\u00e9t\u00e9",
]


def _header_safe(value: str) -> bool:
    """Whether an HTTP header can carry the value (printable ASCII)."""
    return value.isascii() and value.isprintable()


class TestNoServerErrors:
    @pytest.mark.parametrize(
        ("sent", "via"),
        [
            (sent, via)
            for sent in _ODD_INPUTS
            for via in ("query", "header", "signature")
            if via == "query" or _header_safe(sent)
        ],
    )
    def test_odd_input_never_gives_5xx(self, client, sent, via):
        sid = _new_session(client)
        resp = _capture(client, sid, sent, via)
        assert resp.status_code < 500

    def test_values_not_header_safe_are_covered_by_query(self):
        unsafe = [v for v in _ODD_INPUTS if not _header_safe(v)]
        assert unsafe == ["\x00", "\u00e9t\u00e9"]


class TestCaptureEdgeCases:
    def test_retry_with_reordered_keys_is_success(self, client):
        sid = _new_session(client)
        assert _capture(client, sid, _valid_json(), "header").status_code == 200
        data = json.loads(_valid_json())
        data["payload"] = dict(reversed(list(data["payload"].items())))
        data["payload"]["authorization"] = dict(
            reversed(list(data["payload"]["authorization"].items()))
        )
        reordered = json.dumps(dict(reversed(list(data.items()))))
        assert reordered != _valid_json()
        again = _capture(client, sid, reordered, "header")
        assert again.status_code == 200
        assert "Payment Successful" in again.text

    def test_session_expiring_during_capture_is_not_success(
        self, client, fake_app, monkeypatch
    ):
        manager = fake_app._payment_session_manager
        sid = _new_session(client)
        real_complete = manager.complete_session

        def expire_then_complete(session_id, token, *args):
            manager._sessions[session_id].expires_at = datetime.now(
                timezone.utc
            ) - timedelta(seconds=1)
            return real_complete(session_id, token, *args)

        monkeypatch.setattr(manager, "complete_session", expire_then_complete)
        resp = _capture(client, sid, _valid_json(), "header")
        assert resp.status_code == 404
        assert EXPIRED_LINK_MESSAGE in resp.text
        assert "Payment Successful" not in resp.text
        _assert_page_headers(resp)

    def test_head_on_status_does_not_start_release_clock(self, client, fake_app):
        sid, poll = _start(client)
        _capture(client, sid, _valid_json())
        session = fake_app._payment_session_manager.get_session(sid)
        expires_at = session.expires_at

        head = client.head(
            f"/api/payment-status/{sid}", headers={POLL_TOKEN_HEADER: poll}
        )
        assert head.status_code == 200
        assert session.token_retrieved_at is None
        assert session.expires_at == expires_at

        assert "payment_token" in _status(client, sid, poll).json()
        assert session.token_retrieved_at is not None

    @pytest.mark.parametrize(
        "budget", ["MAX_STORED_TOKEN_BYTES", "MAX_STORED_TOKEN_BYTES_PER_CLIENT"]
    )
    def test_expired_sessions_release_budget_before_refusing(
        self, client, fake_app, monkeypatch, budget
    ):
        token = _valid_json()
        monkeypatch.setattr(psm, budget, len(token.encode()) + 10)
        manager = fake_app._payment_session_manager
        old, new = _new_session(client), _new_session(client)
        assert _capture(client, old, token).status_code == 200
        manager._sessions[old].expires_at = datetime.now(timezone.utc) - timedelta(
            seconds=1
        )
        assert old in manager._sessions  # not cleaned up yet

        assert _capture(client, new, token).status_code == 200
        assert old not in manager._sessions
        assert manager._stored_bytes == len(token.encode())

    def test_budget_still_enforced_for_live_sessions(
        self, client, fake_app, monkeypatch
    ):
        token = _valid_json()
        monkeypatch.setattr(psm, "MAX_STORED_TOKEN_BYTES", len(token.encode()) + 10)
        first, second = _new_session(client), _new_session(client)
        assert _capture(client, first, token).status_code == 200
        assert _capture(client, second, token).status_code == 503


def _payment_valid_until(valid_before: int, nonce_byte: str = "cd") -> PaymentPayload:
    """A signed payment whose authorization lapses at ``valid_before``."""
    payload = _valid_payload()
    authorization = {
        **payload.payload["authorization"],
        "validBefore": str(valid_before),
        "nonce": "0x" + nonce_byte * 32,
    }
    return _sign(
        payload.model_copy(update={"payload": {"authorization": authorization}})
    )


def _lapse(manager: PaymentSessionManager, sid: str) -> None:
    """Move a captured payment's authorization expiry into the past."""
    manager._sessions[sid].authorization_expires_at = int(time.time()) - 1


class TestAuthorizationLapse:
    """A captured payment is dropped once its signed authorization lapses.

    The payer signs for the requirement's max_timeout_seconds (60 s by
    default), which is shorter than the session. A lapsed token cannot
    settle, so the session goes back to pending and the payer can pay again.
    """

    def test_expiry_is_valid_before_less_margin(self, client, fake_app):
        valid_before = int(time.time()) + 60
        sid = _new_session(client)
        resp = _capture(client, sid, _b64(_payment_valid_until(valid_before)), "header")
        assert resp.status_code == 200
        session = fake_app._payment_session_manager._sessions[sid]
        assert session.authorization_expires_at == (
            valid_before - payment_sessions._VALID_BEFORE_MARGIN_SECONDS
        )

    def test_lapsed_payment_is_not_returned(self, client, fake_app):
        manager = fake_app._payment_session_manager
        sid, poll = _start(client)
        _capture(client, sid, _valid_json())
        _lapse(manager, sid)

        resp = _status(client, sid, poll)
        assert resp.status_code == 200
        assert resp.json() == {"session_id": sid, "status": "pending"}
        assert manager._stored_bytes == 0
        assert manager._sessions[sid].authorization_expires_at is None

    def test_fresh_payment_accepted_after_lapse(self, client, fake_app):
        manager = fake_app._payment_session_manager
        sid, poll = _start(client)
        assert _capture(client, sid, _valid_json()).status_code == 200
        _lapse(manager, sid)

        fresh = _payment_valid_until(9999999999, nonce_byte="ef")
        resp = _capture(client, sid, _b64(fresh), "signature")
        assert resp.status_code == 200
        assert "Payment Successful" in resp.text
        token = base64.b64decode(_status(client, sid, poll).json()["payment_token"])
        assert PaymentPayload.model_validate_json(token) == fresh
        assert manager._stored_bytes == len(token)

    def test_different_payment_before_lapse_still_conflicts(self, client):
        sid = _new_session(client)
        assert _capture(client, sid, _valid_json()).status_code == 200
        other = _payment_valid_until(9999999999, nonce_byte="ef")
        assert _capture(client, sid, _b64(other), "signature").status_code == 409

    def test_capture_page_shows_paywall_after_lapse(self, client, fake_app):
        sid = _new_session(client)
        _capture(client, sid, _valid_json())
        _lapse(fake_app._payment_session_manager, sid)
        resp = client.get(f"/payment-capture?session_id={sid}")
        assert resp.status_code == 402

    def test_lapse_after_retrieval_restores_session_lifetime(self, client, fake_app):
        manager = fake_app._payment_session_manager
        sid, poll = _start(client)
        _capture(client, sid, _valid_json())
        assert "payment_token" in _status(client, sid, poll).json()
        session = manager._sessions[sid]
        assert session.token_retrieved_at is not None
        _lapse(manager, sid)

        assert _status(client, sid, poll).json()["status"] == "pending"
        assert session.token_retrieved_at is None
        assert session.expires_at == session.created_at + timedelta(
            minutes=psm.SESSION_TTL_MINUTES
        )

    def test_long_poll_waits_past_a_lapsed_payment(self, fake_app):
        manager: PaymentSessionManager = fake_app._payment_session_manager
        session, _ = manager.create_session("c")
        manager.complete_session(
            session.session_id,
            _valid_json().encode(),
            int(time.time()) - 1,
        )
        import asyncio

        result = asyncio.run(
            manager.wait_for_completion(session.session_id, timeout_seconds=1)
        )
        assert result is None
        assert session.status == "pending"

    def test_cleanup_releases_lapsed_token_bytes(self, fake_app):
        manager: PaymentSessionManager = fake_app._payment_session_manager
        session, _ = manager.create_session("c")
        manager.complete_session(
            session.session_id,
            _valid_json().encode(),
            int(time.time()) - 1,
        )
        assert manager._stored_bytes > 0
        assert manager._purge_expired(manager._sessions) == 0
        assert manager._stored_bytes == 0
        assert session.session_id in manager._sessions


class TestLapseCutoff:
    """One cutoff rule for capture and lookup, applied in deadline order."""

    def test_no_time_left_at_capture_is_refused(self, client, fake_app):
        margin = payment_sessions._VALID_BEFORE_MARGIN_SECONDS
        sid = _new_session(client)
        payment = _payment_valid_until(int(time.time()) + margin)
        resp = _capture(client, sid, _b64(payment), "header")
        assert resp.status_code == 400
        assert fake_app._payment_session_manager._sessions[sid].status == "pending"

    def test_lapse_during_signature_check_is_refused(
        self, client, fake_app, monkeypatch
    ):
        """The deadline is checked again right before the payment is stored."""
        monkeypatch.setattr(payment_sessions, "_authorization_valid", lambda *a: True)
        margin = payment_sessions._VALID_BEFORE_MARGIN_SECONDS
        sid = _new_session(client)
        payment = _payment_valid_until(int(time.time()) + margin - 1)
        resp = _capture(client, sid, _b64(payment), "header")
        assert resp.status_code == 400
        assert "Payment Successful" not in resp.text
        assert fake_app._payment_session_manager._sessions[sid].status == "pending"

    def test_valid_before_beyond_datetime_range_is_captured(self, client, fake_app):
        sid, poll = _start(client)
        payment = _payment_valid_until(10**20)
        assert _capture(client, sid, _b64(payment), "header").status_code == 200
        assert _status(client, sid, poll).json()["status"] == "completed"

    def test_identical_retry_with_non_finite_number_is_success(self, client):
        sid = _new_session(client)
        payload = json.loads(_valid_json())
        payload["payload"]["memo"] = "__INF__"
        raw = json.dumps(payload).replace('"__INF__"', "1e999")
        assert _capture(client, sid, raw, "header").status_code == 200
        again = _capture(client, sid, raw, "header")
        assert again.status_code == 200
        assert "Payment Successful" in again.text

    def _retrieved(
        self, client: TestClient, manager: PaymentSessionManager
    ) -> tuple[str, str, psm.PaymentSession]:
        sid, poll = _start(client)
        assert _capture(client, sid, _valid_json()).status_code == 200
        assert "payment_token" in _status(client, sid, poll).json()
        return sid, poll, manager._sessions[sid]

    @pytest.mark.parametrize("path", ["lookup", "cleanup"])
    def test_lapse_before_retrieval_deadline_reopens(self, client, fake_app, path):
        """Lapse came first, but nothing looked until after the retrieval
        deadline: the session reopened at the lapse, so it is still there."""
        manager = fake_app._payment_session_manager
        sid, poll, session = self._retrieved(client, manager)
        now = datetime.now(timezone.utc)
        session.expires_at = now - timedelta(seconds=5)
        session.authorization_expires_at = int(now.timestamp()) - 10
        if path == "cleanup":
            assert manager._purge_expired(manager._sessions) == 0
        assert _status(client, sid, poll).json()["status"] == "pending"
        assert session.expires_at == session.created_at + timedelta(
            minutes=psm.SESSION_TTL_MINUTES
        )

    @pytest.mark.parametrize("path", ["lookup", "cleanup"])
    def test_retrieval_deadline_before_lapse_removes(self, client, fake_app, path):
        manager = fake_app._payment_session_manager
        sid, poll, session = self._retrieved(client, manager)
        now = datetime.now(timezone.utc)
        session.expires_at = now - timedelta(seconds=10)
        session.authorization_expires_at = int(now.timestamp()) - 2
        if path == "cleanup":
            assert manager._purge_expired(manager._sessions) == 1
        assert _status(client, sid, poll).status_code == 404
        assert sid not in manager._sessions


class TestRetrievalAfterLapse:
    def test_lapse_just_before_retrieval_keeps_original_deadline(self, fake_app):
        manager: PaymentSessionManager = fake_app._payment_session_manager
        session, _ = manager.create_session("c")
        original = session.expires_at
        manager.complete_session(
            session.session_id, _valid_json().encode(), int(time.time()) - 1
        )
        manager.mark_token_retrieved(session.session_id)
        assert session.status == "pending"
        assert session.token_retrieved_at is None
        assert session.expires_at == original


class TestCopyWithoutScript:
    """The success page works when the paywall inserts it via innerHTML.

    Scripts inserted that way never run, so nothing on the page may depend
    on its script to be usable.
    """

    def test_copy_button_hidden_until_script_runs(self):
        body = _get_success_html("abc", nonce="n0nce")
        button = re.search(r"<button[^>]*id=\"copy-btn\"[^>]*>", body)
        assert button is not None and " hidden" in button.group(0)
        assert "copyBtn.hidden = false;" in body

    def test_session_id_selectable_on_its_own(self):
        body = _get_success_html("abc", nonce="n0nce")
        assert '<code class="session-id" id="session-id-text">abc</code>' in body
        assert "user-select: all;" in body
