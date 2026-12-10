"""Push-config handling and task-ownership checks working together.

Runs the real TaskManager over InMemoryStorage. The webhook is an IP literal,
so validation needs no DNS lookup; a guard fails the test on any lookup or
non-loopback connect.
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
import threading
from collections.abc import Iterator
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import pytest
import pytest_asyncio

from bindu.server.handlers.message_handlers import STORAGE_REJECTED_MESSAGE
from bindu.server.notifications.push_manager import PushNotificationManager
from bindu.server.scheduler.memory_scheduler import InMemoryScheduler
from bindu.server.storage.base import MAX_REFERENCE_TASK_IDS
from bindu.server.storage.memory_storage import InMemoryStorage
from bindu.server.task_manager import TaskManager

# Webhooks in these tests point at local stub servers or TEST-NET-3.
pytestmark = pytest.mark.usefixtures("allow_test_webhook_networks")

ALICE = "did:bindu:alice"
BOB = "did:bindu:bob"
# TEST-NET-3: never contacted here, and validation needs no lookup.
WEBHOOK_URL = "https://203.0.113.7/notify"


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    real_getaddrinfo = socket.getaddrinfo

    def no_lookup(host: str, *args: Any, **kwargs: Any) -> list[Any]:
        # socket.create_connection resolves even an IP literal; that's local.
        if host in ("127.0.0.1", "::1"):
            return real_getaddrinfo(host, *args, **kwargs)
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


@contextlib.contextmanager
def _stalled_listener() -> Iterator[tuple[int, threading.Event]]:
    """A loopback listener on an OS-assigned port that accepts and never answers.

    Yields the port and an event set when the first connection is accepted.
    """
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(64)
    server.settimeout(0.05)
    accepted, stop = threading.Event(), threading.Event()
    held: list[socket.socket] = []

    def accept_loop() -> None:
        while not stop.is_set():
            try:
                conn, _ = server.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            held.append(conn)
            accepted.set()

    thread = threading.Thread(target=accept_loop, daemon=True)
    thread.start()
    try:
        yield server.getsockname()[1], accepted
    finally:
        stop.set()
        thread.join(1)
        server.close()
        for conn in held:
            conn.close()


def _with_url(request, url, config_id):
    config = request["params"]["configuration"]["push_notification_config"]
    config["url"] = url
    config["id"] = config_id
    return request


class TestClearAndDeleteForgetWebhooks:
    @pytest.mark.asyncio
    async def test_context_clear_forgets_config_storage_and_queue(self, manager):
        """TaskManager.clear_context drops the cleared tasks' webhooks entirely."""
        push = manager._push_manager
        with _stalled_listener() as (port, accepted):
            url = f"http://127.0.0.1:{port}/h"
            context_id, task_id = uuid4(), uuid4()
            response = await manager.send_message(
                _with_url(_request(context_id, task_id), url, str(uuid4())),
                caller_did=ALICE,
            )
            assert "result" in response
            assert await manager.storage.load_webhook_config(task_id) is not None
            for i in range(4):
                await push.notify_lifecycle(task_id, context_id, f"s{i}", False)
            assert push._dispatcher.pending() == 4
            # The first event's POST is under way before the clear.
            assert await asyncio.to_thread(accepted.wait, 2)

            clear = {
                "jsonrpc": "2.0",
                "id": "clear-1",
                "method": "contexts/clear",
                "params": {"context_id": str(context_id)},
            }
            # Someone else's clear is refused and forgets nothing.
            assert "error" in await manager.clear_context(clear, caller_did=BOB)
            assert push.get_push_config(task_id) is not None

            with patch("bindu.utils.notifications.logger") as mock_logger:
                assert "result" in await manager.clear_context(clear, caller_did=ALICE)

            assert push.get_push_config(task_id) is None
            assert await manager.storage.load_webhook_config(task_id) is None
            assert len(push._dispatcher._queues.get(task_id, [])) <= 1
            lines = [c.args[0] for c in mock_logger.warning.call_args_list]
            assert lines == [
                f"Dropped 3 queued push notifications for destination "
                f"'127.0.0.1:{port}': the task's webhook was removed or replaced"
            ]
            await push.aclose(timeout=0.1)

    @pytest.mark.asyncio
    async def test_clear_before_any_send_leaves_nothing_to_deliver(self, manager):
        """Events still queued when their task is forgotten never reach the webhook."""
        push = manager._push_manager
        with _stalled_listener() as (port, accepted):
            task_id, context_id = uuid4(), uuid4()
            await push.register_push_config(
                task_id, {"id": uuid4(), "url": f"http://127.0.0.1:{port}/h"}
            )
            for i in range(4):
                await push.notify_lifecycle(task_id, context_id, f"s{i}", False)
            # No await has let the sender run yet.
            assert push._dispatcher.pending() == 4
            await push.forget_task(task_id)

            deadline = asyncio.get_running_loop().time() + 2
            while push._dispatcher.pending() and (
                asyncio.get_running_loop().time() < deadline
            ):
                await asyncio.sleep(0.01)
            assert push._dispatcher.pending() == 0
            assert not accepted.is_set()
            await push.aclose(timeout=0.1)

    @pytest.mark.asyncio
    async def test_deleted_long_running_config_stays_deleted_after_restart(
        self, manager
    ):
        """tasks/pushNotificationConfig/delete also removes the stored copy."""
        context_id, task_id, config_id = uuid4(), uuid4(), str(uuid4())
        response = await manager.send_message(
            _with_url(_request(context_id, task_id), WEBHOOK_URL, config_id),
            caller_did=ALICE,
        )
        assert "result" in response
        assert await manager.storage.load_webhook_config(task_id) is not None

        delete = {
            "jsonrpc": "2.0",
            "id": "del-1",
            "method": "tasks/pushNotificationConfig/delete",
            "params": {"id": task_id, "push_notification_config_id": config_id},
        }
        result = await manager.delete_task_push_notification(delete, caller_did=ALICE)
        assert "error" not in result

        assert await manager.storage.load_webhook_config(task_id) is None
        restarted = PushNotificationManager(
            manifest=manager.manifest, storage=manager.storage
        )
        await restarted.initialize()
        assert restarted.get_push_config(task_id) is None


class TestClientWebhookDestinations:
    """Without an operator allowlist, a client's webhook can't reach internal
    addresses; the request is refused before anything is stored."""

    @staticmethod
    async def _send(monkeypatch, allowed, url):
        from bindu.settings import app_settings

        monkeypatch.setattr(
            app_settings.notifications, "allowed_webhook_networks", allowed
        )
        mgr = TaskManager(
            scheduler=InMemoryScheduler(), storage=InMemoryStorage(), manifest=None
        )
        setattr(mgr._push_manager, "is_push_supported", lambda: True)
        context_id, task_id = uuid4(), uuid4()
        async with mgr:
            response = await mgr.send_message(
                _with_url(_request(context_id, task_id), url, str(uuid4())),
                caller_did=ALICE,
            )
            stored = await mgr.storage.load_task(task_id)
        return response, stored

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1:5432/",
            "http://[::1]:6379/",
            "http://10.0.0.5:8080/admin",
            "http://192.168.1.1/",
            "http://[::ffff:127.0.0.1]:9200/",
        ],
    )
    async def test_internal_destination_refused_by_default(self, monkeypatch, url):
        response, stored = await self._send(monkeypatch, [], url)

        assert response["error"]["code"] == -32602
        assert stored is None

    @pytest.mark.asyncio
    async def test_allowed_network_is_accepted(self, monkeypatch):
        response, stored = await self._send(
            monkeypatch, ["10.0.0.0/8"], "http://10.0.0.5:8080/hook"
        )

        assert "result" in response
        assert stored is not None
