"""Tests for the x402 payment-session endpoints.

Covers the payment-capture page, the session status API and the session
manager behaviour they rely on: output encoding, response headers, logging,
resource limits and the normal capture flow.
"""

from __future__ import annotations

import base64
import json
import re
import socket
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import quote

import pytest
from loguru import logger as loguru_logger
from pydantic import BaseModel
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.routing import Route
from starlette.testclient import TestClient
from x402 import PaymentPayload, PaymentRequirements
from x402.http.types import PaywallConfig

from bindu.server.endpoints import payment_sessions
from bindu.server.endpoints.payment_sessions import (
    INVALID_PAYMENT_MESSAGE,
    MAX_LOGGED_ERROR_CHARS,
    MAX_PAYMENT_PAYLOAD_BYTES,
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


def _valid_payload() -> PaymentPayload:
    return PaymentPayload(
        x402_version=2,
        payload={
            "signature": "0x" + "00" * 65,
            "authorization": {
                "from": "0x000000000000000000000000000000000000beef",
                "to": REQUIREMENT.pay_to,
                "value": REQUIREMENT.amount,
                "validAfter": "0",
                "validBefore": "9999999999",
                "nonce": "0x" + "ab" * 32,
            },
        },
        accepted=REQUIREMENT,
    )


def _valid_json() -> str:
    return _valid_payload().model_dump_json(by_alias=True)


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


def _routes_for(app_obj) -> list[Route]:
    def bind(endpoint):
        async def handler(request: Request):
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
def client(fake_app: SimpleNamespace):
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


def _new_session(client: TestClient) -> str:
    resp = client.post("/api/start-payment-session")
    assert resp.status_code == 200
    return resp.json()["session_id"]


def _capture(client: TestClient, sid: str, payment: str, via: str = "query"):
    if via == "header":
        return client.get(
            f"/payment-capture?session_id={sid}", headers={"X-PAYMENT": payment}
        )
    return client.get(f"/payment-capture?session_id={sid}&payment={quote(payment)}")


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
    @pytest.mark.parametrize("via", ["query", "header"])
    def test_generic_message_shown(self, client, payload, via):
        sid = _new_session(client)
        resp = _capture(client, sid, payload, via)
        assert resp.status_code == 400
        assert INVALID_PAYMENT_MESSAGE in resp.text
        assert "input_value" not in resp.text
        _assert_not_echoed(resp.text)
        _assert_page_headers(resp)

    @pytest.mark.parametrize("payload", UNTRUSTED_PAYLOADS)
    @pytest.mark.parametrize("via", ["query", "header"])
    def test_base64_encoded_payload(self, client, payload, via):
        sid = _new_session(client)
        b64 = base64.b64encode(payload.encode()).decode()
        resp = _capture(client, sid, b64, via)
        assert resp.status_code == 400
        assert b64 not in resp.text
        _assert_not_echoed(resp.text)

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
            ("not json", "JSONDecodeError at char 0"),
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
            payment_token=_valid_json(),
        )
        resp = client.get(f"/payment-capture?session_id={quote(self.HOSTILE_ID)}")
        assert resp.status_code == 200
        assert "<script>alert(1)" not in resp.text
        _assert_page_headers(resp)


class TestStatusApi:
    @pytest.mark.parametrize("payload", UNTRUSTED_PAYLOADS)
    def test_failed_session_reports_generic_error(self, client, fake_app, payload):
        sid = _new_session(client)
        _capture(client, sid, payload)

        session = fake_app._payment_session_manager.get_session(sid)
        assert session.status == "failed"
        assert session.error == INVALID_PAYMENT_MESSAGE

        resp = client.get(f"/api/payment-status/{sid}")
        assert resp.status_code == 200
        assert resp.json() == {
            "session_id": sid,
            "status": "failed",
            "error": INVALID_PAYMENT_MESSAGE,
        }
        _assert_not_echoed(resp.text)

    def test_completion_after_failure_clears_error(self, client):
        sid = _new_session(client)
        _capture(client, sid, MARKUP_VERSION_PAYLOAD)
        assert _capture(client, sid, _valid_json()).status_code == 200
        status = client.get(f"/api/payment-status/{sid}").json()
        assert status["status"] == "completed"
        assert "error" not in status
        assert "payment_token" in status

    def test_start_session_response_not_cacheable(self, client):
        resp = client.post("/api/start-payment-session")
        assert resp.headers["cache-control"] == "no-store"

    def test_disabled_manager_json(self):
        resp = validate_payment_manager(SimpleNamespace(_payment_session_manager=None))
        assert resp is not None and resp.status_code == 503
        assert json.loads(bytes(resp.body)) == {"error": "Payment sessions not enabled"}

    def test_status_response_not_cacheable(self, client):
        sid = _new_session(client)
        _capture(client, sid, _valid_json())
        resp = client.get(f"/api/payment-status/{sid}")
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
    def test_per_client_cap_returns_429(self, fake_app, monkeypatch):
        monkeypatch.setattr(psm, "MAX_SESSIONS_PER_CLIENT", 3)
        app = Starlette(routes=_routes_for(fake_app))
        with TestClient(app, client=("10.0.0.1", 1000)) as greedy:
            for _ in range(3):
                _new_session(greedy)
            resp = greedy.post("/api/start-payment-session")
            assert resp.status_code == 429
            wait = int(resp.headers["retry-after"])
            unopened = int(psm.UNOPENED_SESSION_TTL.total_seconds())
            assert unopened - 5 <= wait <= unopened
        # Another client is unaffected.
        with TestClient(app, client=("10.0.0.2", 1000)) as other:
            _new_session(other)

    def test_global_cap_returns_503_with_real_wait(self, client, fake_app, monkeypatch):
        monkeypatch.setattr(psm, "MAX_LIVE_SESSIONS", 2)
        first = _new_session(client)
        _new_session(client)
        manager = fake_app._payment_session_manager
        manager._sessions[first].expires_at = datetime.now(timezone.utc) + timedelta(
            seconds=42
        )
        resp = client.post("/api/start-payment-session")
        assert resp.status_code == 503
        assert int(resp.headers["retry-after"]) in (42, 43)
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
        monkeypatch.setattr(psm, "MAX_STORED_TOKEN_BYTES", len(token) + 10)
        manager = fake_app._payment_session_manager
        first, second = _new_session(client), _new_session(client)
        assert _capture(client, first, token).status_code == 200
        resp = _capture(client, second, token)
        assert resp.status_code == 503
        _assert_page_headers(resp)
        assert manager.get_session(second).status == "pending"
        assert manager._stored_bytes == len(token)

    def test_realistic_payload_fits_limit(self, client):
        """A payload the size of an SVM payment (max Solana tx) is accepted."""
        payload = _valid_payload().model_copy(
            update={"payload": {"transaction": "A" * 1644}}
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
    def test_unopened_session_expires_early(self, client, fake_app):
        sid = _new_session(client)
        session = fake_app._payment_session_manager.get_session(sid)
        assert session.expires_at - session.created_at == psm.UNOPENED_SESSION_TTL

    def test_opening_the_page_gives_full_lifetime(self, client, fake_app):
        sid = _new_session(client)
        session = fake_app._payment_session_manager.get_session(sid)
        client.head(f"/payment-capture?session_id={sid}")
        assert session.expires_at - session.created_at == psm.UNOPENED_SESSION_TTL
        client.get(f"/payment-capture?session_id={sid}")
        assert session.expires_at - session.created_at == psm.SESSION_TTL

    def test_session_released_after_token_retrieval(self, client, fake_app):
        manager = fake_app._payment_session_manager
        sid = _new_session(client)
        _capture(client, sid, _valid_json())
        first = client.get(f"/api/payment-status/{sid}").json()
        session = manager.get_session(sid)
        limit = datetime.now(timezone.utc) + psm.TOKEN_RETRIEVAL_GRACE
        assert session.expires_at <= limit
        # A second poll within the grace period still gets the token.
        second = client.get(f"/api/payment-status/{sid}").json()
        assert second["payment_token"] == first["payment_token"]
        # After the grace period the session and its storage are released.
        session.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        assert client.get(f"/api/payment-status/{sid}").status_code == 404
        assert sid not in manager._sessions
        assert manager._stored_bytes == 0
        assert manager._by_client == {}

    def test_token_stored_as_string(self, client, fake_app):
        sid = _new_session(client)
        _capture(client, sid, _valid_json())
        session = fake_app._payment_session_manager.get_session(sid)
        assert isinstance(session.payment_token, str)
        assert session.payment_payload == _valid_payload()


class TestSessionIdLogging:
    def test_full_session_id_not_logged(self, client, log_records):
        sid = _new_session(client)
        _capture(client, sid, _valid_json())
        client.get(f"/api/payment-status/{sid}")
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
        assert session.error is None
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
        sid = _new_session(client)
        payload = _valid_payload()
        resp = _capture(client, sid, payload.model_dump_json(by_alias=True), via)
        assert resp.status_code == 200
        assert "Payment Successful" in resp.text
        assert sid in resp.text  # token_urlsafe ids are unchanged by escaping
        _assert_page_headers(resp)

        status = client.get(f"/api/payment-status/{sid}").json()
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

    def test_full_flow(self, app_client):
        c = app_client
        sid = _new_session(c)

        paywall = c.get(f"/payment-capture?session_id={sid}")
        assert paywall.status_code == 402
        _assert_frame_headers(paywall)

        head = c.head(
            f"/payment-capture?session_id={sid}&payment={quote(MARKUP_DICT_PAYLOAD)}"
        )
        assert head.status_code == 402
        assert c.get(f"/api/payment-status/{sid}").json()["status"] == "pending"

        bad = _capture(c, sid, MARKUP_FIELD_PAYLOAD, "header")
        assert bad.status_code == 400
        assert INVALID_PAYMENT_MESSAGE in bad.text
        _assert_not_echoed(bad.text)
        _assert_page_headers(bad)

        ok = _capture(c, sid, _valid_json())
        assert ok.status_code == 200
        _assert_page_headers(ok)

        status = c.get(f"/api/payment-status/{sid}")
        assert status.headers["cache-control"] == "no-store"
        data = status.json()
        assert data["status"] == "completed"
        assert "error" not in data
        assert "payment_token" in data
