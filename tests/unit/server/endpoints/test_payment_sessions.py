"""Tests for the x402 payment-session endpoints.

Covers the payment-capture page, the session status API and the session
manager behaviour they rely on: output encoding, response headers, logging,
resource limits and the normal capture flow.
"""

from __future__ import annotations

import base64
import json
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import quote

import pytest
from loguru import logger as loguru_logger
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
    _get_error_html,
    _get_success_html,
    payment_capture_endpoint,
    payment_status_endpoint,
    start_payment_session_endpoint,
)
from bindu.server.endpoints.utils import handle_endpoint_errors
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
    """A rejected payload produces one sanitised warning line."""

    @pytest.mark.parametrize(
        ("payload", "exc_name"),
        [
            (MARKUP_VERSION_PAYLOAD, "ValueError"),
            (MARKUP_FIELD_PAYLOAD, "ValidationError"),
            (MARKUP_DICT_PAYLOAD, "ValidationError"),
        ],
    )
    def test_single_sanitised_warning(self, client, log_records, payload, exc_name):
        sid = _new_session(client)
        log_records.clear()
        _capture(client, sid, payload)

        rejected = _rejections(log_records)
        assert len(rejected) == 1
        record = rejected[0]
        assert record["level"].name == "WARNING"
        assert record["exception"] is None  # no traceback
        message = record["message"]
        assert message.startswith(
            f"Payment capture rejected for session {redact_session_id(sid)}: "
            f"{exc_name}: "
        )
        detail = message.split(f"{exc_name}: ", 1)[1]
        assert detail[0] in "'\""  # repr() form
        assert len(detail) <= MAX_LOGGED_ERROR_CHARS
        assert "\n" not in message
        for r in log_records:
            assert sid not in r["message"]
            assert payload not in r["message"]

    def test_line_breaks_cannot_start_new_log_lines(self, client, log_records):
        sid = _new_session(client)
        log_records.clear()
        # JSON-escaped CR/LF: decodes to a real line break in the error text.
        _capture(client, sid, '{"x402Version":"x\\r\\nINFO second line"}')
        rejected = _rejections(log_records)
        assert len(rejected) == 1
        assert "\n" not in rejected[0]["message"]
        assert "\r" not in rejected[0]["message"]
        assert "\\r\\n" in rejected[0]["message"]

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
            payment_payload=_valid_payload(),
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
    def test_session_cap(self, client, fake_app, monkeypatch):
        monkeypatch.setattr(psm, "MAX_LIVE_SESSIONS", 2)
        _new_session(client)
        _new_session(client)
        resp = client.post("/api/start-payment-session")
        assert resp.status_code == 503
        assert resp.headers["retry-after"] == "60"
        assert len(fake_app._payment_session_manager._sessions) == 2

    def test_expired_sessions_free_capacity(self, client, fake_app, monkeypatch):
        monkeypatch.setattr(psm, "MAX_LIVE_SESSIONS", 1)
        old = _new_session(client)
        session = fake_app._payment_session_manager._sessions[old]
        session.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        assert _new_session(client) != old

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
    def app_client(self):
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
