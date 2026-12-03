"""Push-config handling and task-ownership checks working together.

Runs the real TaskManager over InMemoryStorage. The webhook is an IP literal,
so validation needs no DNS lookup; a guard fails the test on any lookup or
non-loopback connect.
"""

from __future__ import annotations

import socket
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio

from bindu.server.handlers.message_handlers import STORAGE_REJECTED_MESSAGE
from bindu.server.scheduler.memory_scheduler import InMemoryScheduler
from bindu.server.storage.base import MAX_REFERENCE_TASK_IDS
from bindu.server.storage.memory_storage import InMemoryStorage
from bindu.server.task_manager import TaskManager

ALICE = "did:bindu:alice"
BOB = "did:bindu:bob"
# TEST-NET-3: never contacted here, and validation needs no lookup.
WEBHOOK_URL = "https://203.0.113.7/notify"


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def no_lookup(host, *args, **kwargs):
        raise AssertionError(f"unexpected DNS lookup for {host!r}")

    real_connect = socket.socket.connect

    def loopback_only(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6) and address[0] not in (
            "127.0.0.1",
            "::1",
        ):
            raise AssertionError(f"unexpected connect to {address!r}")
        return real_connect(self, address)

    monkeypatch.setattr(socket, "getaddrinfo", no_lookup)
    monkeypatch.setattr(socket.socket, "connect", loopback_only)


@pytest_asyncio.fixture
async def manager():
    mgr = TaskManager(
        scheduler=InMemoryScheduler(), storage=InMemoryStorage(), manifest=None
    )
    # No manifest means no worker, so tasks stay where the test puts them.
    # Turn push on so push configs are really validated and registered.
    setattr(mgr._push_manager, "is_push_supported", lambda: True)
    async with mgr:
        yield mgr


def _request(context_id, task_id, *, push=True, references=None):
    message: dict[str, Any] = {
        "message_id": str(uuid4()),
        "task_id": str(task_id),
        "context_id": str(context_id),
        "kind": "message",
        "role": "user",
        "parts": [{"kind": "text", "text": "hi"}],
    }
    if references is not None:
        message["reference_task_ids"] = [str(r) for r in references]
    configuration: dict[str, Any] = {"accepted_output_modes": ["text"]}
    if push:
        configuration["push_notification_config"] = {
            "id": str(uuid4()),
            "url": WEBHOOK_URL,
        }
        configuration["long_running"] = True
    params = {"message": message, "configuration": configuration}
    return {
        "jsonrpc": "2.0",
        "id": str(uuid4()),
        "method": "message/send",
        "params": params,
    }


async def _alice_task(mgr, state="input-required"):
    context_id, task_id = uuid4(), uuid4()
    response = await mgr.send_message(
        _request(context_id, task_id, push=False), caller_did=ALICE
    )
    assert "result" in response
    await mgr.storage.update_task(task_id, state=state)
    return context_id, task_id


async def _assert_nothing_for(mgr, task_id):
    push = mgr._push_manager
    assert push.get_push_config(task_id) is None
    assert await mgr.storage.load_webhook_config(task_id) is None
    assert task_id not in push._dispatcher._queues
    assert push._dispatcher.pending() == 0


class TestForeignTasksGetNoWebhook:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("context", ["own", "victims"])
    async def test_foreign_continuation_registers_nothing(self, manager, context):
        alice_context, alice_task = await _alice_task(manager)
        bob_context = alice_context if context == "victims" else uuid4()

        response = await manager.send_message(
            _request(bob_context, alice_task), caller_did=BOB
        )

        assert "error" in response
        await _assert_nothing_for(manager, alice_task)
        # Alice's task is untouched: still one message, still parked.
        stored = await manager.storage.load_task(alice_task)
        assert stored["status"]["state"] == "input-required"
        assert len(stored["history"]) == 1

    @pytest.mark.asyncio
    async def test_foreign_reference_registers_nothing(self, manager):
        _, alice_task = await _alice_task(manager, state="completed")
        bob_context, bob_task = uuid4(), uuid4()

        response = await manager.send_message(
            _request(bob_context, bob_task, references=[alice_task]), caller_did=BOB
        )

        assert "error" in response
        assert await manager.storage.load_task(bob_task) is None
        await _assert_nothing_for(manager, bob_task)
        await _assert_nothing_for(manager, alice_task)

    @pytest.mark.asyncio
    async def test_owner_continuation_registers_the_webhook(self, manager):
        """Positive control: the owner's resume registers and persists it."""
        alice_context, alice_task = await _alice_task(manager)

        response = await manager.send_message(
            _request(alice_context, alice_task), caller_did=ALICE
        )

        assert "result" in response
        config = manager._push_manager.get_push_config(alice_task)
        assert config is not None and config["url"] == WEBHOOK_URL
        assert await manager.storage.load_webhook_config(alice_task) is not None


class TestErrorMessagesAfterMerge:
    @pytest.mark.asyncio
    async def test_reference_limit_keeps_its_own_message(self, manager):
        context_id, task_id = uuid4(), uuid4()
        too_many = [uuid4() for _ in range(MAX_REFERENCE_TASK_IDS + 1)]

        response = await manager.send_message(
            _request(context_id, task_id, references=too_many), caller_did=ALICE
        )

        assert response["error"] == {
            "code": -32602,
            "message": (
                "Invalid params: reference_task_ids may list at most "
                f"{MAX_REFERENCE_TASK_IDS} tasks."
            ),
        }
        await _assert_nothing_for(manager, task_id)

    @pytest.mark.asyncio
    async def test_continuing_a_terminal_task_gets_the_generic_message(self, manager):
        alice_context, alice_task = await _alice_task(manager, state="completed")

        response = await manager.send_message(
            _request(alice_context, alice_task), caller_did=ALICE
        )

        assert response["error"]["code"] == -32602
        assert response["error"]["message"] == STORAGE_REJECTED_MESSAGE
        assert str(alice_task) not in str(response)
        await _assert_nothing_for(manager, alice_task)
