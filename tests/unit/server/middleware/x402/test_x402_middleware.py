"""End-to-end tests for the x402 v2 middleware.

These tests exercise the full ``dispatch`` path with a mocked
``x402ResourceServer`` so we cover the bug-fix invariants that the
v0.2.1 middleware regressed:

* Body-parse failure → 402 (never falls through to the agent).
* Missing X-PAYMENT → 402.
* Replayed payload (same nonce twice) → 402 on the second try.
* Facilitator says ``is_valid=False`` → 402 (no fall-through).
* Happy path → request reaches the agent with payment state attached.
"""

from __future__ import annotations

import base64
from unittest.mock import AsyncMock, MagicMock

import pytest
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from x402 import PaymentPayload, PaymentRequirements
from x402.schemas.responses import VerifyResponse

from bindu.server.middleware.x402 import x402_middleware as x402_module
from bindu.server.middleware.x402.nonce_store import InMemoryNonceStore
from bindu.server.middleware.x402.x402_middleware import (
    X402Middleware,
    check_protected_methods,
)
from bindu.settings import AgentSettings, X402Settings

# The value shipped in X402Settings, unaffected by the developer's env or .env.
SHIPPED_PROTECTED_METHODS = list(X402Settings.model_fields["protected_methods"].default)
METHOD_HANDLERS = AgentSettings.model_fields["method_handlers"].default


REQUIREMENT = PaymentRequirements(
    scheme="exact",
    network="eip155:84532",
    asset="0x036cbd53842c5426634e7929541ec2318f3dcf7e",
    amount="1000",
    pay_to="0x0000000000000000000000000000000000000001",
    max_timeout_seconds=60,
    extra={"name": "USDC", "version": "2"},
)


def _payload(nonce: str = "0x" + "ab" * 32) -> PaymentPayload:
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
                "nonce": nonce,
            },
        },
        accepted=REQUIREMENT,
    )


def _payment_header(payload: PaymentPayload) -> str:
    return base64.b64encode(payload.model_dump_json(by_alias=True).encode()).decode()


def _build_app(
    *,
    verify_result: VerifyResponse,
    nonce_store: InMemoryNonceStore | None = None,
    protected_methods: list[str] | None = None,
    state_recorder: dict[str, object] | None = None,
):
    """Spin up a minimal Starlette app with the middleware in front of
    an agent that simply echoes ``OK``."""

    async def agent(request: Request) -> JSONResponse:
        if state_recorder is not None:
            state_recorder["payment_payload"] = request.state.payment_payload
            state_recorder["payment_requirements"] = request.state.payment_requirements
            state_recorder["verify_response"] = request.state.verify_response
            state_recorder["payer"] = request.state.payer
        return JSONResponse({"ok": True})

    resource_server = MagicMock()
    resource_server.find_matching_requirements = MagicMock(return_value=REQUIREMENT)
    resource_server.verify_payment = AsyncMock(return_value=verify_result)

    manifest = MagicMock()
    manifest.name = "test-agent"
    manifest.description = "test"
    manifest.did_extension = None

    x402_ext = MagicMock()

    # Patch app_settings.x402.protected_methods just for the dispatch check.
    from bindu.settings import app_settings

    # ``None`` means the shipped default, whatever the environment says.
    original = app_settings.x402.protected_methods
    app_settings.x402.protected_methods = (
        SHIPPED_PROTECTED_METHODS if protected_methods is None else protected_methods
    )

    store = nonce_store or InMemoryNonceStore()

    routes = [Route("/", agent, methods=["POST"])]
    middleware = [
        Middleware(
            X402Middleware,
            manifest=manifest,
            resource_server=resource_server,
            x402_ext=x402_ext,
            payment_requirements=[REQUIREMENT],
            nonce_store=store,
        )
    ]
    app = Starlette(routes=routes, middleware=middleware)

    def restore():
        app_settings.x402.protected_methods = original

    return app, restore, resource_server, store


@pytest.fixture
def _restore_protected_methods():
    # safety net in case a test forgets to restore
    from bindu.settings import app_settings  # noqa: WPS433

    original = list(app_settings.x402.protected_methods)
    yield
    app_settings.x402.protected_methods = original


class TestBodyParseFailure:
    """``x402-middleware-fails-open-on-body-parse`` — was a bare
    ``except Exception`` that called ``call_next`` on parse failure.
    Must now return 402."""

    def test_malformed_json_returns_402(self, _restore_protected_methods):
        app, restore, *_ = _build_app(
            verify_result=VerifyResponse(is_valid=True, payer="0xbeef")
        )
        try:
            client = TestClient(app)
            r = client.post("/", content=b"\xff\xfe not valid json")
            assert r.status_code == 402
            assert "Malformed" in r.json()["error"]
        finally:
            restore()

    def test_invalid_utf8_returns_402(self, _restore_protected_methods):
        app, restore, *_ = _build_app(
            verify_result=VerifyResponse(is_valid=True, payer="0xbeef")
        )
        try:
            client = TestClient(app)
            r = client.post("/", content=b"\xc3\x28")  # invalid UTF-8 sequence
            assert r.status_code == 402
        finally:
            restore()


class TestMissingPaymentHeader:
    def test_missing_header_on_protected_method_returns_402(
        self, _restore_protected_methods
    ):
        app, restore, *_ = _build_app(
            verify_result=VerifyResponse(is_valid=True, payer="0xbeef")
        )
        try:
            client = TestClient(app)
            r = client.post("/", json={"jsonrpc": "2.0", "method": "message/send"})
            assert r.status_code == 402
            assert "X-PAYMENT" in r.json()["error"]
        finally:
            restore()

    def test_unprotected_method_skips_payment(self, _restore_protected_methods):
        app, restore, *_ = _build_app(
            verify_result=VerifyResponse(is_valid=True, payer="0xbeef"),
            protected_methods=["message/send"],
        )
        try:
            client = TestClient(app)
            r = client.post(
                "/",
                json={"jsonrpc": "2.0", "method": "tasks/get"},  # not protected
            )
            assert r.status_code == 200
        finally:
            restore()


class TestReplayPrevention:
    """``x402-no-replay-prevention`` — same nonce must not be accepted
    twice within validBefore. The nonce store enforces this before we
    pay for the facilitator round-trip."""

    def test_same_payload_replayed_is_rejected(self, _restore_protected_methods):
        store = InMemoryNonceStore()
        app, restore, server, _ = _build_app(
            verify_result=VerifyResponse(is_valid=True, payer="0xbeef"),
            nonce_store=store,
        )
        try:
            payload = _payload()
            header = _payment_header(payload)
            client = TestClient(app)

            body = {"jsonrpc": "2.0", "method": "message/send"}
            first = client.post("/", json=body, headers={"X-PAYMENT": header})
            assert first.status_code == 200

            second = client.post("/", json=body, headers={"X-PAYMENT": header})
            assert second.status_code == 402
            assert "replay" in second.json()["error"].lower()

            # The facilitator was only called once — the replay short-circuited
            # at the nonce check, before we paid for verification.
            assert server.verify_payment.await_count == 1
        finally:
            restore()

    def test_different_nonces_both_succeed(self, _restore_protected_methods):
        store = InMemoryNonceStore()
        app, restore, *_ = _build_app(
            verify_result=VerifyResponse(is_valid=True, payer="0xbeef"),
            nonce_store=store,
        )
        try:
            client = TestClient(app)
            body = {"jsonrpc": "2.0", "method": "message/send"}

            for nonce_byte in ("aa", "bb"):
                payload = _payload(nonce="0x" + nonce_byte * 32)
                r = client.post(
                    "/",
                    json=body,
                    headers={"X-PAYMENT": _payment_header(payload)},
                )
                assert r.status_code == 200, r.text
        finally:
            restore()


class TestFacilitatorRejection:
    """``x402-balance-check-skipped-on-missing-contract-code`` /
    ``x402-no-signature-verification`` — when the facilitator returns
    ``is_valid=False`` we must NOT fall through to the agent."""

    def test_invalid_payment_returns_402(self, _restore_protected_methods):
        app, restore, *_ = _build_app(
            verify_result=VerifyResponse(
                is_valid=False,
                invalid_reason="invalid_signature",
                payer="0xbeef",
            )
        )
        try:
            client = TestClient(app)
            r = client.post(
                "/",
                json={"jsonrpc": "2.0", "method": "message/send"},
                headers={"X-PAYMENT": _payment_header(_payload())},
            )
            assert r.status_code == 402
            assert "invalid_signature" in r.json()["error"]
        finally:
            restore()


class TestHappyPath:
    def test_valid_payment_reaches_agent(self, _restore_protected_methods):
        seen_state: dict[str, object] = {}
        app, restore, server, _ = _build_app(
            verify_result=VerifyResponse(is_valid=True, payer="0xbeef"),
            state_recorder=seen_state,
        )
        try:
            client = TestClient(app)
            payload = _payload()
            r = client.post(
                "/",
                json={"jsonrpc": "2.0", "method": "message/send"},
                headers={"X-PAYMENT": _payment_header(payload)},
            )
            assert r.status_code == 200
            assert r.json() == {"ok": True}
            server.verify_payment.assert_awaited_once()
            assert seen_state["payment_payload"] == payload
            assert seen_state["payment_requirements"] == REQUIREMENT
            verify_response = seen_state["verify_response"]
            assert getattr(verify_response, "is_valid") is True
            assert getattr(verify_response, "invalid_reason") is None
            assert seen_state["payer"] == "0xbeef"
        finally:
            restore()


class TestNoncelessPayload:
    def test_payload_without_nonce_is_rejected(self, _restore_protected_methods):
        app, restore, *_ = _build_app(
            verify_result=VerifyResponse(is_valid=True, payer="0xbeef")
        )
        try:
            payload = PaymentPayload(
                x402_version=2,
                payload={"signature": "0x00", "authorization": {"from": "0xbeef"}},
                accepted=REQUIREMENT,
            )
            client = TestClient(app)
            r = client.post(
                "/",
                json={"jsonrpc": "2.0", "method": "message/send"},
                headers={"X-PAYMENT": _payment_header(payload)},
            )
            assert r.status_code == 402
            assert "nonce" in r.json()["error"].lower()
        finally:
            restore()


class TestStreamIsProtectedByDefault:
    """``message/stream`` runs the same task as ``message/send`` and returns
    its output over SSE, so the shipped defaults charge for both."""

    def test_default_protected_methods_include_stream(self, monkeypatch):
        monkeypatch.delenv("X402__PROTECTED_METHODS", raising=False)
        no_env_file: dict = {"_env_file": None}  # ignore the developer's .env
        defaults = X402Settings(**no_env_file).protected_methods

        assert "message/stream" in defaults
        assert "message/send" in defaults

    def test_every_task_creating_method_is_protected_by_default(self):
        # Every JSON-RPC method routed to a task-creating handler is charged,
        # including any alias added later.
        task_creating = {
            method
            for method, handler in METHOD_HANDLERS.items()
            if handler in {"send_message", "stream_message"}
        }
        assert task_creating == set(x402_module.TASK_CREATING_METHODS)
        assert task_creating <= set(SHIPPED_PROTECTED_METHODS)

    def test_stream_without_payment_returns_402(self, _restore_protected_methods):
        app, restore, server, _ = _build_app(
            verify_result=VerifyResponse(is_valid=True, payer="0xbeef"),
            protected_methods=None,  # shipped defaults
        )
        try:
            r = TestClient(app).post(
                "/", json={"jsonrpc": "2.0", "method": "message/stream"}
            )
            assert r.status_code == 402
            assert "X-PAYMENT" in r.json()["error"]
            server.verify_payment.assert_not_awaited()
        finally:
            restore()

    def test_stream_with_valid_payment_reaches_agent(self, _restore_protected_methods):
        app, restore, server, _ = _build_app(
            verify_result=VerifyResponse(is_valid=True, payer="0xbeef"),
            protected_methods=None,
        )
        try:
            r = TestClient(app).post(
                "/",
                json={"jsonrpc": "2.0", "method": "message/stream"},
                headers={"X-PAYMENT": _payment_header(_payload())},
            )
            assert r.status_code == 200
            server.verify_payment.assert_awaited_once()
        finally:
            restore()

    @pytest.mark.parametrize(
        ("first", "second"),
        [("message/send", "message/stream"), ("message/stream", "message/send")],
    )
    def test_payment_replayed_across_send_and_stream_is_rejected(
        self, _restore_protected_methods, first, second
    ):
        app, restore, server, _ = _build_app(
            verify_result=VerifyResponse(is_valid=True, payer="0xbeef"),
            protected_methods=None,
        )
        try:
            client = TestClient(app)
            header = {"X-PAYMENT": _payment_header(_payload())}
            r1 = client.post(
                "/", json={"jsonrpc": "2.0", "method": first}, headers=header
            )
            r2 = client.post(
                "/", json={"jsonrpc": "2.0", "method": second}, headers=header
            )
            assert r1.status_code == 200
            assert r2.status_code == 402
            assert "replay" in r2.json()["error"].lower()
            assert server.verify_payment.await_count == 1
        finally:
            restore()

    @pytest.mark.parametrize(
        "method",
        [
            "tasks/get",
            "tasks/list",
            "tasks/cancel",
            "contexts/list",
            "tasks/pushNotificationConfig/get",
        ],
    )
    def test_read_and_control_methods_are_not_charged(
        self, _restore_protected_methods, method
    ):
        app, restore, server, _ = _build_app(
            verify_result=VerifyResponse(is_valid=True, payer="0xbeef"),
            protected_methods=None,
        )
        try:
            r = TestClient(app).post("/", json={"jsonrpc": "2.0", "method": method})
            assert r.status_code == 200
            server.verify_payment.assert_not_awaited()
        finally:
            restore()


class TestProtectedMethodsEnvOverride:
    """Operators who want free streaming opt out explicitly."""

    def test_env_override_parses(self, monkeypatch):
        monkeypatch.setenv("X402__PROTECTED_METHODS", '["message/send"]')
        assert X402Settings().protected_methods == ["message/send"]

    def test_env_override_makes_stream_free(
        self, monkeypatch, _restore_protected_methods
    ):
        monkeypatch.setenv("X402__PROTECTED_METHODS", '["message/send"]')
        app, restore, server, _ = _build_app(
            verify_result=VerifyResponse(is_valid=True, payer="0xbeef"),
            protected_methods=X402Settings().protected_methods,
        )
        try:
            client = TestClient(app)
            stream = client.post(
                "/", json={"jsonrpc": "2.0", "method": "message/stream"}
            )
            send = client.post("/", json={"jsonrpc": "2.0", "method": "message/send"})
            assert stream.status_code == 200
            assert send.status_code == 402
            server.verify_payment.assert_not_awaited()
        finally:
            restore()


class _LogCapture:
    """Collect formatted loguru messages from the middleware's logger."""

    def __init__(self) -> None:
        self.messages: list[str] = []

    def __enter__(self) -> "_LogCapture":
        from loguru import logger

        self._id = logger.add(
            lambda m: self.messages.append(m.record["message"]),
            level="DEBUG",
            filter=lambda r: r["name"].startswith("bindu.server.middleware.x402"),
        )
        return self

    def __exit__(self, *exc) -> None:
        from loguru import logger

        logger.remove(self._id)


class TestProtectedMethodsValidation:
    """A ``protected_methods`` value that cannot work as written is refused
    when the middleware starts, instead of silently leaving tasks unpaid."""

    @pytest.mark.parametrize(
        "value",
        [
            ["Message/Send"],
            [" message/stream "],
            ["message/send", "message/Stream"],
            ["message/sned"],
        ],
    )
    def test_unknown_method_names_are_rejected(self, value):
        with pytest.raises(ValueError, match="unknown JSON-RPC method"):
            check_protected_methods(value, METHOD_HANDLERS)

    @pytest.mark.parametrize(
        "method", ["tasks/get", "tasks/list", "tasks/cancel", "contexts/list"]
    )
    def test_methods_that_run_no_task_are_rejected(self, method):
        with pytest.raises(ValueError, match="never be settled"):
            check_protected_methods(["message/send", method], METHOD_HANDLERS)

    def test_shipped_default_is_valid_and_quiet(self):
        with _LogCapture() as logs:
            check_protected_methods(SHIPPED_PROTECTED_METHODS, METHOD_HANDLERS)
        assert logs.messages == []

    def test_free_streaming_override_is_allowed_with_a_warning(self):
        with _LogCapture() as logs:
            check_protected_methods(["message/send"], METHOD_HANDLERS)
        assert len(logs.messages) == 1
        assert "message/stream" in logs.messages[0]
        assert "without payment" in logs.messages[0]

    def test_empty_list_is_rejected(self):
        with pytest.raises(ValueError, match="is empty"):
            check_protected_methods([], METHOD_HANDLERS)

    @staticmethod
    async def _run_lifespan(app) -> list[dict]:
        """Drive the ASGI lifespan startup the way uvicorn does."""
        sent: list[dict] = []
        messages = [{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}]

        async def receive():
            return messages.pop(0)

        async def send(message):
            sent.append(message)

        await app({"type": "lifespan", "asgi": {"version": "3.0"}}, receive, send)
        return sent

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("value", "match"),
        [
            (["Message/Send"], "unknown JSON-RPC method"),
            (["message/send", "tasks/get"], "never be settled"),
            ([], "is empty"),
        ],
    )
    async def test_bad_value_fails_lifespan_startup(
        self, _restore_protected_methods, value, match
    ):
        # A failed startup makes uvicorn exit, instead of logging the
        # lifespan as unsupported and serving anyway.
        app, restore, *_ = _build_app(
            verify_result=VerifyResponse(is_valid=True, payer="0xbeef"),
            protected_methods=value,
        )
        try:
            sent = await self._run_lifespan(app)
            assert sent[0]["type"] == "lifespan.startup.failed"
            assert match in sent[0]["message"]
        finally:
            restore()

    @pytest.mark.asyncio
    async def test_good_value_completes_lifespan_startup(
        self, _restore_protected_methods
    ):
        app, restore, *_ = _build_app(
            verify_result=VerifyResponse(is_valid=True, payer="0xbeef")
        )
        try:
            sent = await self._run_lifespan(app)
            assert sent[0]["type"] == "lifespan.startup.complete"
        finally:
            restore()

    def test_bad_value_without_lifespan_refuses_requests(
        self, _restore_protected_methods
    ):
        app, restore, server, _ = _build_app(
            verify_result=VerifyResponse(is_valid=True, payer="0xbeef"),
            protected_methods=["Message/Send"],
        )
        try:
            client = TestClient(app)  # no ``with``: lifespan never runs
            for method in ("message/send", "message/stream", "tasks/get"):
                r = client.post("/", json={"jsonrpc": "2.0", "method": method})
                assert r.status_code == 503
            server.verify_payment.assert_not_awaited()
        finally:
            restore()

    @pytest.mark.parametrize(
        ("value", "match"),
        [
            ('["Message/Send"]', "unknown JSON-RPC method"),
            ('[" message/stream "]', "unknown JSON-RPC method"),
            ('["message/send", "tasks/get"]', "never be settled"),
        ],
    )
    def test_bad_env_value_is_rejected_when_settings_load(
        self, monkeypatch, value, match
    ):
        from pydantic import ValidationError

        monkeypatch.setenv("X402__PROTECTED_METHODS", value)
        with pytest.raises(ValidationError, match=match):
            X402Settings()

    @pytest.mark.parametrize(
        "value", ['["message/send", "message/stream"]', '["message/send"]', "[]"]
    )
    def test_valid_env_values_load(self, monkeypatch, value):
        import json

        monkeypatch.setenv("X402__PROTECTED_METHODS", value)
        assert X402Settings().protected_methods == json.loads(value)


class TestMountedApp:
    """The paywall applies wherever the agent app is mounted."""

    @pytest.mark.parametrize("method", ["message/send", "message/stream"])
    def test_mounted_app_still_requires_payment(
        self, _restore_protected_methods, method
    ):
        from starlette.routing import Mount

        inner, restore, server, _ = _build_app(
            verify_result=VerifyResponse(is_valid=True, payer="0xbeef")
        )
        outer = Starlette(routes=[Mount("/agent", app=inner)])
        try:
            client = TestClient(outer)
            unpaid = client.post("/agent/", json={"jsonrpc": "2.0", "method": method})
            assert unpaid.status_code == 402
            server.verify_payment.assert_not_awaited()

            paid = client.post(
                "/agent/",
                json={"jsonrpc": "2.0", "method": method},
                headers={"X-PAYMENT": _payment_header(_payload())},
            )
            assert paid.status_code == 200
            server.verify_payment.assert_awaited_once()
        finally:
            restore()

    @pytest.mark.asyncio
    async def test_root_path_still_requires_payment(self, _restore_protected_methods):
        # As served by ``uvicorn --root-path /agent``: the scope path keeps
        # the prefix and root_path names it.
        import httpx

        app, restore, server, _ = _build_app(
            verify_result=VerifyResponse(is_valid=True, payer="0xbeef")
        )
        try:
            transport = httpx.ASGITransport(app=app, root_path="/agent")
            async with httpx.AsyncClient(
                transport=transport, base_url="http://agent"
            ) as client:
                r = await client.post(
                    "/agent/", json={"jsonrpc": "2.0", "method": "message/send"}
                )
            assert r.status_code == 402
            server.verify_payment.assert_not_awaited()
        finally:
            restore()

    def test_other_paths_are_not_checked(self, _restore_protected_methods):
        async def other(request: Request) -> JSONResponse:
            return JSONResponse({"other": True})

        from starlette.routing import Mount

        inner, restore, server, _ = _build_app(
            verify_result=VerifyResponse(is_valid=True, payer="0xbeef")
        )
        inner.router.routes.append(Route("/health", other, methods=["POST"]))
        outer = Starlette(routes=[Mount("/agent", app=inner)])
        try:
            r = TestClient(outer).post(
                "/agent/health", json={"jsonrpc": "2.0", "method": "message/send"}
            )
            assert r.status_code == 200
            server.verify_payment.assert_not_awaited()
        finally:
            restore()


class TestNonObjectBody:
    @pytest.mark.parametrize(
        "raw", [b"[]", b'[{"method": "message/send"}]', b'"x"', b"null", b"42"]
    )
    def test_json_that_is_not_an_object_returns_402(
        self, _restore_protected_methods, raw
    ):
        app, restore, server, _ = _build_app(
            verify_result=VerifyResponse(is_valid=True, payer="0xbeef")
        )
        try:
            r = TestClient(app, raise_server_exceptions=False).post(
                "/", content=raw, headers={"Content-Type": "application/json"}
            )
            assert r.status_code == 402
            assert "Malformed" in r.json()["error"]
            server.verify_payment.assert_not_awaited()
        finally:
            restore()


class TestLogFormatting:
    def test_log_arguments_are_interpolated(self, _restore_protected_methods):
        app, restore, *_ = _build_app(
            verify_result=VerifyResponse(is_valid=True, payer="0xbeef"),
        )
        try:
            client = TestClient(app)
            header = {"X-PAYMENT": _payment_header(_payload("0x" + "cd" * 32))}
            with _LogCapture() as logs:
                for _ in range(2):  # the second is a replay
                    client.post(
                        "/",
                        json={"jsonrpc": "2.0", "method": "message/send"},
                        headers=header,
                    )
                client.post("/", json={"jsonrpc": "2.0", "method": "tasks/get"})
            joined = "\n".join(logs.messages)
            assert "payer='0xbeef'" in joined
            assert repr("0x" + "cd" * 32) in joined  # replay line names the nonce
            assert "'tasks/get'" in joined
            assert "%s" not in joined and "%r" not in joined
        finally:
            restore()

    def test_caller_values_cannot_forge_log_lines(self, _restore_protected_methods):
        forged = "x\n2026-01-01 | INFO | x402: payment verified (payer=0xevil)"
        app, restore, *_ = _build_app(
            verify_result=VerifyResponse(is_valid=False, payer=forged),
        )
        try:
            client = TestClient(app)
            with _LogCapture() as logs:
                # Unprotected method name, logged at debug.
                client.post("/", json={"jsonrpc": "2.0", "method": forged})
                # Payer echoed back by the facilitator, logged at warning.
                client.post(
                    "/",
                    json={"jsonrpc": "2.0", "method": "message/send"},
                    headers={"X-PAYMENT": _payment_header(_payload())},
                )
                # Unparseable X-PAYMENT whose error text echoes the input.
                client.post(
                    "/",
                    json={"jsonrpc": "2.0", "method": "message/send"},
                    headers={"X-PAYMENT": base64.b64encode(forged.encode()).decode()},
                )
            assert len(logs.messages) >= 3
            for message in logs.messages:
                assert "\n" not in message
        finally:
            restore()

    def test_long_values_are_truncated(self, _restore_protected_methods):
        app, restore, *_ = _build_app(
            verify_result=VerifyResponse(is_valid=True, payer="0xbeef"),
        )
        try:
            with _LogCapture() as logs:
                TestClient(app).post(
                    "/", json={"jsonrpc": "2.0", "method": "tasks/" + "x" * 5000}
                )
            assert logs.messages
            assert all(len(m) < 300 for m in logs.messages)
        finally:
            restore()


class TestNonceFormat:
    """The nonce must look like what the x402 SDK signs before it is claimed."""

    @pytest.mark.parametrize(
        "nonce",
        [
            "0xabc",  # too short
            "0x" + "ab" * 33,  # too long
            "ab" * 32,  # no 0x prefix
            "0x" + "zz" * 32,  # not hex
            "0x" + "ab" * 31 + "a\n",  # control character
            "123",  # decimal is for top-level (Permit2) nonces only
        ],
    )
    def test_malformed_authorization_nonce_is_rejected(
        self, _restore_protected_methods, nonce
    ):
        app, restore, server, store = _build_app(
            verify_result=VerifyResponse(is_valid=True, payer="0xbeef")
        )
        try:
            r = TestClient(app).post(
                "/",
                json={"jsonrpc": "2.0", "method": "message/send"},
                headers={"X-PAYMENT": _payment_header(_payload(nonce))},
            )
            assert r.status_code == 402
            assert "malformed" in r.json()["error"]
            server.verify_payment.assert_not_awaited()
        finally:
            restore()

    def test_sdk_generated_nonce_is_accepted(self, _restore_protected_methods):
        from x402.mechanisms.evm.utils import create_nonce

        app, restore, server, _ = _build_app(
            verify_result=VerifyResponse(is_valid=True, payer="0xbeef")
        )
        try:
            r = TestClient(app).post(
                "/",
                json={"jsonrpc": "2.0", "method": "message/send"},
                headers={"X-PAYMENT": _payment_header(_payload(create_nonce()))},
            )
            assert r.status_code == 200
            server.verify_payment.assert_awaited_once()
        finally:
            restore()

    def test_same_nonce_in_other_case_is_a_replay(self, _restore_protected_methods):
        app, restore, server, _ = _build_app(
            verify_result=VerifyResponse(is_valid=True, payer="0xbeef")
        )
        try:
            client = TestClient(app)
            body = {"jsonrpc": "2.0", "method": "message/send"}
            lower = _payment_header(_payload("0x" + "ab" * 32))
            upper = _payment_header(_payload("0x" + "AB" * 32))
            assert (
                client.post("/", json=body, headers={"X-PAYMENT": lower}).status_code
                == 200
            )
            r = client.post("/", json=body, headers={"X-PAYMENT": upper})
            assert r.status_code == 402
            assert "replay" in r.json()["error"]
            server.verify_payment.assert_awaited_once()
        finally:
            restore()

    @pytest.mark.parametrize(
        ("nonce", "ok"),
        [
            ("115792089237316195423570985008687907853269984665640564039457", True),
            ("0x" + "12" * 32, True),
            ("-1", False),
            ("1e9", False),
        ],
    )
    def test_top_level_nonce_formats(self, _restore_protected_methods, nonce, ok):
        app, restore, *_ = _build_app(
            verify_result=VerifyResponse(is_valid=True, payer="0xbeef")
        )
        try:
            payload = PaymentPayload(
                x402_version=2,
                payload={"signature": "0x00", "nonce": nonce},
                accepted=REQUIREMENT,
            )
            r = TestClient(app).post(
                "/",
                json={"jsonrpc": "2.0", "method": "message/send"},
                headers={"X-PAYMENT": _payment_header(payload)},
            )
            assert (r.status_code == 200) is ok
        finally:
            restore()
