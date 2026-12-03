"""``_attach_payment_context`` forwards a verified payment for every
task-creating method, and only a payment X402Middleware verified.

The worker settles the payment context it finds on the message, so a
verified payment must reach it for both ``message/send`` and
``message/stream``, and a payment context written by the caller must never
reach it.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from x402 import PaymentPayload, PaymentRequirements

from bindu.common.models import VerifyResponse
from bindu.server.endpoints.a2a_protocol import (
    _TASK_CREATING_METHODS,
    _attach_payment_context,
)
from bindu.settings import AgentSettings

REQUIREMENT = PaymentRequirements(
    scheme="exact",
    network="eip155:84532",
    asset="0x036cbd53842c5426634e7929541ec2318f3dcf7e",
    amount="1000",
    pay_to="0x0000000000000000000000000000000000000001",
    max_timeout_seconds=60,
    extra={"name": "USDC", "version": "2"},
)
PAYLOAD = PaymentPayload(
    x402_version=2,
    payload={"signature": "0x00", "authorization": {"nonce": "0xabc"}},
    accepted=REQUIREMENT,
)


def _paid_request() -> Any:
    return SimpleNamespace(
        state=SimpleNamespace(
            payment_payload=PAYLOAD,
            payment_requirements=REQUIREMENT,
            verify_response=VerifyResponse(is_valid=True, invalid_reason=None),
        )
    )


def _rpc(method: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": method,
        "params": {"message": {"parts": [{"kind": "text", "text": "hi"}]}},
    }


@pytest.mark.parametrize("method", ["message/send", "message/stream"])
def test_verified_payment_is_attached_for_task_creating_methods(method: str):
    body = _rpc(method)
    _attach_payment_context(_paid_request(), body, method)

    ctx = body["params"]["message"]["metadata"]["_payment_context"]
    assert ctx["payment_payload"]["payload"]["authorization"]["nonce"] == "0xabc"
    assert ctx["payment_requirements"]["amount"] == "1000"
    assert ctx["verify_response"]["is_valid"] is True


@pytest.mark.parametrize("method", ["tasks/get", "tasks/list", "tasks/cancel"])
def test_other_methods_get_no_payment_context(method: str):
    body = _rpc(method)
    _attach_payment_context(_paid_request(), body, method)
    assert "metadata" not in body["params"]["message"]


def test_unpaid_stream_gets_no_payment_context():
    body = _rpc("message/stream")
    unpaid: Any = SimpleNamespace(state=SimpleNamespace())
    _attach_payment_context(unpaid, body, "message/stream")
    assert "metadata" not in body["params"]["message"]


def test_task_creating_methods_match_the_handler_table():
    # If someone routes a new alias to send_message/stream_message, its
    # payment must be forwarded too, or it will be verified and never settled.
    routed = {
        method
        for method, handler in AgentSettings().method_handlers.items()
        if handler in {"send_message", "stream_message"}
    }
    assert routed == set(_TASK_CREATING_METHODS)


FORGED = {"payment_payload": {"payload": {"authorization": {"nonce": "0xf00"}}}}


def _rpc_with_client_context(method: str) -> dict[str, Any]:
    body = _rpc(method)
    body["params"]["message"]["metadata"] = {
        "_payment_context": FORGED,
        "keep": "me",
    }
    return body


@pytest.mark.parametrize(
    "method", ["message/send", "message/stream", "tasks/get", "tasks/cancel"]
)
def test_client_context_is_dropped_without_verified_payment(method: str):
    # Covers a method the operator left unprotected and an agent without x402:
    # in both cases the middleware sets no payment state on the request.
    body = _rpc_with_client_context(method)
    unpaid: Any = SimpleNamespace(state=SimpleNamespace())
    _attach_payment_context(unpaid, body, method)

    metadata = body["params"]["message"]["metadata"]
    assert "_payment_context" not in metadata
    assert metadata["keep"] == "me"


def test_client_context_is_replaced_by_the_verified_one():
    body = _rpc_with_client_context("message/stream")
    _attach_payment_context(_paid_request(), body, "message/stream")

    ctx = body["params"]["message"]["metadata"]["_payment_context"]
    assert ctx["payment_payload"]["payload"]["authorization"]["nonce"] == "0xabc"


def test_client_context_is_dropped_on_non_task_method_even_when_paid():
    body = _rpc_with_client_context("tasks/get")
    _attach_payment_context(_paid_request(), body, "tasks/get")
    assert "_payment_context" not in body["params"]["message"]["metadata"]


@pytest.mark.parametrize(
    "body",
    [
        {"jsonrpc": "2.0", "id": 1, "method": "tasks/list"},
        {"jsonrpc": "2.0", "id": 1, "method": "tasks/list", "params": {}},
        {"jsonrpc": "2.0", "id": 1, "method": "x", "params": {"message": "text"}},
        {"jsonrpc": "2.0", "id": 1, "method": "x", "params": {"message": {}}},
    ],
)
def test_bodies_without_message_metadata_are_left_alone(body: dict[str, Any]):
    before = repr(body)
    unpaid: Any = SimpleNamespace(state=SimpleNamespace())
    _attach_payment_context(unpaid, body, body["method"])
    assert repr(body) == before
