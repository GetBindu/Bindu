"""x402 charges for ``message/stream`` and settles what it charged.

``message/stream`` runs the same task as ``message/send`` and returns the
same output over SSE, so it is charged on the shipped defaults, and its
verified payment reaches the worker, which settles it. Only a payment the
middleware verified is ever settled.

These tests drive the real request path end to end:

    X402Middleware -> agent_run_endpoint -> TaskManager/MessageHandlers
    -> scheduler -> ManifestWorker.run_task -> facilitator.settle

Only the facilitator is mocked (verify on the middleware's resource
server, settle on the worker's HTTPFacilitatorClient). Storage is the real
InMemoryStorage. No on-chain call is made.
"""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.routing import Route

from x402 import PaymentPayload, PaymentRequirements
from x402.schemas.responses import SettleResponse, VerifyResponse

from bindu.server.endpoints.a2a_protocol import agent_run_endpoint
from bindu.server.middleware.x402.nonce_store import InMemoryNonceStore
from bindu.server.middleware.x402.x402_middleware import X402Middleware
from bindu.server.storage.memory_storage import InMemoryStorage
from bindu.server.task_manager import TaskManager
from bindu.server.workers.manifest_worker import ManifestWorker
from bindu.settings import X402Settings, app_settings

pytestmark = [pytest.mark.integration, pytest.mark.e2e, pytest.mark.x402]


REQUIREMENT = PaymentRequirements(
    scheme="exact",
    network="eip155:84532",
    asset="0x036cbd53842c5426634e7929541ec2318f3dcf7e",
    amount="10000",
    pay_to="0xa11ce0000000000000000000000000000000a11ce",
    max_timeout_seconds=60,
    extra={"name": "USDC", "version": "2"},
)
PAYER = "0xb0b0b0b0b0b0b0b0b0b0b0b0b0b0b0b0b0b0b0b0"
AGENT_OUTPUT = "PAID OUTPUT: the answer is 42"


def _payment_header(nonce: str) -> str:
    payload = PaymentPayload(
        x402_version=2,
        payload={
            "signature": "0x" + "00" * 65,
            "authorization": {
                "from": PAYER,
                "to": REQUIREMENT.pay_to,
                "value": REQUIREMENT.amount,
                "validAfter": "0",
                "validBefore": "9999999999",
                "nonce": nonce,
            },
        },
        accepted=REQUIREMENT,
    )
    return base64.b64encode(payload.model_dump_json(by_alias=True).encode()).decode()


def _rpc(method: str, text: str = "what is the answer?") -> dict[str, Any]:
    from uuid import uuid4

    return {
        "jsonrpc": "2.0",
        "id": str(uuid4()),
        "method": method,
        "params": {
            "message": {
                "message_id": str(uuid4()),
                "context_id": str(uuid4()),
                "task_id": str(uuid4()),
                "kind": "message",
                "role": "user",
                "parts": [{"kind": "text", "text": text}],
            },
            "configuration": {"accepted_output_modes": ["text"]},
        },
    }


class _Agent:
    """Stand-in manifest: records every run and returns a fixed answer."""

    name = "paid-agent"
    enable_system_message = False
    enable_context_based_history = False

    def __init__(self) -> None:
        self.calls = 0
        self.x402_extension = MagicMock()
        self.did_extension = MagicMock(did="did:example:paid-agent")
        self.did_extension.sign_text = MagicMock(return_value="sig")

    def run(self, messages: list[dict[str, Any]]) -> str:
        self.calls += 1
        return AGENT_OUTPUT


class _InlineScheduler:
    """Scheduler that hands each task straight to a real ManifestWorker.

    Records every ``run_task`` so a test can prove a task was (or was not)
    scheduled, and what ``payment_context`` the worker received.
    """

    def __init__(self) -> None:
        self.worker: ManifestWorker | None = None
        self.scheduled: list[dict[str, Any]] = []
        self.runs: list[asyncio.Task[None]] = []

    async def __aenter__(self) -> _InlineScheduler:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None

    async def run_task(self, params: dict[str, Any]) -> None:
        self.scheduled.append(dict(params))
        assert self.worker is not None
        self.runs.append(asyncio.create_task(self.worker.run_task(params)))  # type: ignore[arg-type] # ty: ignore[invalid-argument-type]

    async def drain(self) -> None:
        if self.runs:
            await asyncio.gather(*self.runs)


class _StubAuth(BaseHTTPMiddleware):
    """Accepts ``Authorization: Bearer good`` and sets ``request.state.user``."""

    async def dispatch(self, request: Request, call_next):
        if request.headers.get("Authorization") == "Bearer good":
            request.state.user = {"client_id": "did:bindu:caller", "scope": []}
        return await call_next(request)


class _Harness:
    def __init__(self, *, auth_outside_x402: bool = False, x402: bool = True) -> None:
        self.storage = InMemoryStorage()
        self.agent = _Agent()
        self.scheduler = _InlineScheduler()
        self.verify = AsyncMock(
            return_value=VerifyResponse(is_valid=True, invalid_reason=None, payer=PAYER)
        )
        self.settle = AsyncMock(
            return_value=SettleResponse(
                success=True,
                payer=PAYER,
                transaction="0x" + "7a" * 32,
                network=REQUIREMENT.network,
            )
        )
        self.task_manager = TaskManager(
            scheduler=self.scheduler,  # type: ignore[arg-type] # ty: ignore[invalid-argument-type]
            storage=self.storage,
            manifest=None,
        )
        self.scheduler.worker = ManifestWorker(
            manifest=self.agent,  # type: ignore[arg-type] # ty: ignore[invalid-argument-type]
            scheduler=MagicMock(),
            storage=self.storage,
        )

        resource_server = MagicMock()
        resource_server.find_matching_requirements = MagicMock(return_value=REQUIREMENT)
        resource_server.verify_payment = self.verify

        manifest = MagicMock()
        manifest.name = "paid-agent"
        manifest.description = "test"
        manifest.did_extension = None

        bindu_app = MagicMock()
        bindu_app.task_manager = self.task_manager

        async def endpoint(request: Request):
            return await agent_run_endpoint(bindu_app, request)

        paywall = Middleware(
            X402Middleware,  # type: ignore[arg-type]
            manifest=manifest,
            resource_server=resource_server,
            x402_ext=MagicMock(),
            payment_requirements=[REQUIREMENT],
            nonce_store=InMemoryNonceStore(),
        )
        auth = Middleware(_StubAuth)  # type: ignore[arg-type]
        # Starlette runs the first middleware in the list outermost.
        stack = [auth, paywall] if auth_outside_x402 else [paywall, auth]
        if not x402:
            stack = [auth]
        self.app = Starlette(
            routes=[Route("/", endpoint, methods=["POST"])], middleware=stack
        )

    async def __aenter__(self) -> _Harness:
        await self.task_manager.__aenter__()
        self._patch = patch(
            "bindu.server.workers.manifest_worker.HTTPFacilitatorClient",
            return_value=MagicMock(settle=self.settle),
        )
        self._patch.start()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://agent"
        )
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.client.aclose()
        self._patch.stop()
        await self.task_manager.__aexit__(*exc)

    async def post(
        self, body: dict[str, Any], headers: dict[str, str] | None = None
    ) -> httpx.Response:
        response = await self.client.post("/", json=body, headers=headers or {})
        await self.scheduler.drain()
        return response

    async def task_count(self) -> int:
        return len(await self.storage.list_tasks())


def _sse_events(response: httpx.Response) -> list[dict[str, Any]]:
    return [
        json.loads(line[len("data: ") :])
        for line in response.text.splitlines()
        if line.startswith("data: ")
    ]


# The value shipped in X402Settings, unaffected by the developer's env or .env.
SHIPPED_PROTECTED_METHODS = list(X402Settings.model_fields["protected_methods"].default)


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Run on the shipped x402 defaults with auth off, whatever ran before."""
    monkeypatch.delenv("X402__PROTECTED_METHODS", raising=False)
    monkeypatch.setattr(
        app_settings.x402, "protected_methods", list(SHIPPED_PROTECTED_METHODS)
    )
    monkeypatch.setattr(app_settings.auth, "enabled", False)
    yield


# ---------------------------------------------------------------------------
# Stream without payment -> 402, nothing created, nothing run
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stream_without_payment_is_402_and_creates_no_task():
    async with _Harness() as h:
        r = await h.post(_rpc("message/stream"))

        assert r.status_code == 402
        assert "X-PAYMENT" in r.json()["error"]
        assert AGENT_OUTPUT not in r.text
        assert await h.task_count() == 0
        assert h.scheduler.scheduled == []
        assert h.agent.calls == 0
        h.settle.assert_not_awaited()


# ---------------------------------------------------------------------------
# A paid request settles exactly once and keeps a receipt
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["message/stream", "message/send"])
async def test_paid_request_settles_once_and_persists_receipt(method: str):
    async with _Harness() as h:
        r = await h.post(
            _rpc(method), headers={"X-PAYMENT": _payment_header("0x" + "11" * 32)}
        )

        assert r.status_code == 200, r.text
        assert h.agent.calls == 1

        # The verified payment reached the worker.
        assert len(h.scheduler.scheduled) == 1
        ctx = h.scheduler.scheduled[0].get("payment_context")
        assert ctx is not None, "payment_context never reached the worker"
        assert ctx["payment_payload"]["payload"]["authorization"]["nonce"] == (
            "0x" + "11" * 32
        )

        # Whether the stored history keeps a copy of the context depends on
        # the order of operations in MessageHandlers and on the storage
        # backend (InMemoryStorage shares the dict). It is not asserted here.
        tasks = await h.storage.list_tasks()
        assert len(tasks) == 1

        h.verify.assert_awaited_once()
        h.settle.assert_awaited_once()

        meta = tasks[0].get("metadata") or {}
        assert (
            meta[app_settings.x402.meta_status_key]
            == app_settings.x402.status_completed
        )
        receipts = meta[app_settings.x402.meta_receipts_key]
        assert receipts[0]["transaction"] == "0x" + "7a" * 32
        assert tasks[0]["status"]["state"] == "completed"

        if method == "message/stream":
            # The paid output is delivered over SSE. (Event ordering is
            # covered by the stream handler's own tests.)
            artifacts = [e for e in _sse_events(r) if e["kind"] == "artifact-update"]
            assert len(artifacts) == 1
            assert artifacts[0]["artifact"]["parts"][0]["text"] == AGENT_OUTPUT


@pytest.mark.asyncio
async def test_send_without_payment_is_still_402():
    """message/send keeps its existing behaviour."""
    async with _Harness() as h:
        r = await h.post(_rpc("message/send"))
        assert r.status_code == 402
        assert await h.task_count() == 0
        h.settle.assert_not_awaited()


# ---------------------------------------------------------------------------
# A valid auth token is not a payment
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("auth_outside_x402", [False, True])
async def test_authenticated_stream_without_payment_is_still_402(
    monkeypatch: pytest.MonkeyPatch, auth_outside_x402: bool
):
    monkeypatch.setattr(app_settings.auth, "enabled", True)
    async with _Harness(auth_outside_x402=auth_outside_x402) as h:
        r = await h.post(
            _rpc("message/stream"), headers={"Authorization": "Bearer good"}
        )
        assert r.status_code == 402
        assert await h.task_count() == 0

        # Same caller, now paying: goes through and settles.
        r = await h.post(
            _rpc("message/stream"),
            headers={
                "Authorization": "Bearer good",
                "X-PAYMENT": _payment_header("0x" + "44" * 32),
            },
        )
        assert r.status_code == 200, r.text
        h.settle.assert_awaited_once()


# ---------------------------------------------------------------------------
# One payment cannot buy both a send and a stream
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first", "second"),
    [("message/send", "message/stream"), ("message/stream", "message/send")],
)
async def test_payment_replayed_across_send_and_stream_is_rejected(
    first: str, second: str
):
    async with _Harness() as h:
        header = {"X-PAYMENT": _payment_header("0x" + "55" * 32)}

        r1 = await h.post(_rpc(first), headers=header)
        r2 = await h.post(_rpc(second), headers=header)

        assert r1.status_code == 200, r1.text
        assert r2.status_code == 402
        assert "replay" in r2.json()["error"].lower()
        assert await h.task_count() == 1
        assert h.agent.calls == 1
        h.verify.assert_awaited_once()
        h.settle.assert_awaited_once()


# ---------------------------------------------------------------------------
# Operators can still make streaming free on purpose
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_env_override_makes_streaming_free_again(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("X402__PROTECTED_METHODS", '["message/send"]')
    overridden = X402Settings().protected_methods
    assert overridden == ["message/send"]
    monkeypatch.setattr(app_settings.x402, "protected_methods", overridden)

    async with _Harness() as h:
        r = await h.post(_rpc("message/stream"))
        assert r.status_code == 200, r.text
        assert AGENT_OUTPUT in r.text
        # Free means free: no payment context, no settle call.
        assert "payment_context" not in h.scheduler.scheduled[0]
        h.settle.assert_not_awaited()

        # message/send is still charged.
        r = await h.post(_rpc("message/send"))
        assert r.status_code == 402


# ---------------------------------------------------------------------------
# Read-only methods are never charged
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["tasks/get", "tasks/list", "contexts/list"])
async def test_read_only_methods_are_never_charged(method: str):
    from uuid import uuid4

    params: dict[str, Any] = {"task_id": str(uuid4())} if method == "tasks/get" else {}
    async with _Harness() as h:
        r = await h.post(
            {"jsonrpc": "2.0", "id": str(uuid4()), "method": method, "params": params}
        )
        assert r.status_code != 402, r.text
        h.verify.assert_not_awaited()
        h.settle.assert_not_awaited()


# ---------------------------------------------------------------------------
# Only a payment the middleware verified is ever settled
# ---------------------------------------------------------------------------


def _with_client_payment_context(body: dict[str, Any]) -> dict[str, Any]:
    """Put a well-formed payment context in the message, as a caller could."""
    payload = PaymentPayload.model_validate_json(
        base64.b64decode(_payment_header("0x" + "66" * 32))
    )
    body["params"]["message"]["metadata"] = {
        "_payment_context": {
            "payment_payload": payload.model_dump(),
            "payment_requirements": REQUIREMENT.model_dump(),
            "verify_response": {"is_valid": True, "invalid_reason": None},
        }
    }
    return body


@pytest.mark.asyncio
async def test_client_payment_context_on_unprotected_method_is_not_settled(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(app_settings.x402, "protected_methods", ["message/send"])
    async with _Harness() as h:
        r = await h.post(_with_client_payment_context(_rpc("message/stream")))

        assert r.status_code == 200, r.text
        assert "payment_context" not in h.scheduler.scheduled[0]
        h.verify.assert_not_awaited()
        h.settle.assert_not_awaited()
        tasks = await h.storage.list_tasks()
        assert app_settings.x402.meta_receipts_key not in (
            tasks[0].get("metadata") or {}
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["message/send", "message/stream"])
async def test_client_payment_context_without_x402_is_not_settled(method: str):
    async with _Harness(x402=False) as h:
        r = await h.post(_with_client_payment_context(_rpc(method)))

        assert r.status_code == 200, r.text
        assert "payment_context" not in h.scheduler.scheduled[0]
        h.settle.assert_not_awaited()
