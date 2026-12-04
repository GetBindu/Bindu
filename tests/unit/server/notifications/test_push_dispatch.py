"""Background delivery of push notifications: queueing, fairness, retries."""

from __future__ import annotations

import asyncio
import contextlib
import http.server
import json
import socket
import socketserver
import threading
import time
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import pytest

from bindu.common.protocol.types import PushNotificationConfig
from bindu.server.notifications.push_manager import PushNotificationManager
from bindu.utils.notifications import (
    NotificationDeliveryError,
    NotificationDispatcher,
    _destination_label,
    _QueuedEvent,
    _Resolver,
)

# Webhooks in these tests point at local stub servers or TEST-NET-3.
pytestmark = pytest.mark.usefixtures("allow_test_webhook_networks")

_LOOPBACK = {"127.0.0.1", "::1"}


@pytest.fixture(autouse=True)
def _loopback_only_network(monkeypatch):
    """Map *.test names to 127.0.0.1 and fail anything else that hits the network.

    The fake resolver echoes the requested port, so ``socket.create_connection``
    keeps working for the loopback listeners. ``tarpit*`` names never answer
    until the test releases them.
    """
    real_getaddrinfo = socket.getaddrinfo
    release = threading.Event()

    def fake_getaddrinfo(host, port=None, *args, **kwargs):
        if host in _LOOPBACK:
            return real_getaddrinfo(host, port, *args, **kwargs)
        if host.startswith("tarpit"):
            release.wait(10)
            raise socket.gaierror(socket.EAI_AGAIN, "no answer")
        if host.endswith(".test"):
            p = port if isinstance(port, int) else 0
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", p))]
        raise AssertionError(f"unexpected DNS lookup for {host!r} in a unit test")

    real_connect = socket.socket.connect

    def guarded_connect(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6):
            if address[0] not in _LOOPBACK:
                raise AssertionError(f"non-loopback connect to {address!r}")
        return real_connect(self, address)

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    yield release
    release.set()


class _Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)
        self.server_name = "localhost"
        self.server_port = self.server_address[1]


class _Webhook:
    """Records what a loopback webhook received and how many ran at once."""

    def __init__(self, delay=0.0, statuses=None, hang=False):
        self.delay = delay
        self.statuses = list(statuses or [])
        self.hang = hang
        self.events: list[dict[str, Any]] = []
        self.in_flight = 0
        self.max_in_flight = 0
        self.received = 0
        # Request paths, so a test can count only its own requests even if
        # the OS hands out a port an earlier test's sender still targets.
        self.paths: list[str] = []
        self.lock = threading.Lock()


@contextlib.contextmanager
def _webhook(hook: _Webhook):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 - stdlib handler naming
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            with hook.lock:
                hook.received += 1
                hook.paths.append(self.path)
                hook.in_flight += 1
                hook.max_in_flight = max(hook.max_in_flight, hook.in_flight)
                status = hook.statuses.pop(0) if hook.statuses else 204
            try:
                if hook.hang:
                    time.sleep(30)
                    return
                time.sleep(hook.delay)
                if status < 300:
                    with hook.lock:
                        hook.events.append(json.loads(body))
                self.send_response(status)
                self.send_header("Content-Length", "0")
                self.end_headers()
            finally:
                with hook.lock:
                    hook.in_flight -= 1

        def log_message(self, format: str, *args: Any) -> None:  # quiet
            pass

    server = _Server(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


def _manager(global_url=None, **dispatcher_kwargs) -> PushNotificationManager:
    manifest = Mock()
    manifest.capabilities = {"push_notifications": True}
    manifest.global_webhook_url = global_url
    manifest.global_webhook_token = None
    manager = PushNotificationManager(manifest=manifest)
    manager.notification_service.resolver = _Resolver()
    if dispatcher_kwargs:
        manager._dispatcher = NotificationDispatcher(
            manager.notification_service,
            on_error=manager._on_delivery_error,
            **dispatcher_kwargs,
        )
    return manager


async def _register(manager, task_id, url):
    await manager.register_push_config(task_id, {"id": uuid4(), "url": url})


def _drop_lines(mock_logger: Mock) -> list[Any]:
    """Return the drop-report warnings a patched logger received."""
    return [
        c
        for c in mock_logger.warning.call_args_list
        if "push notifications for destination" in c.args[0]
    ]


async def _until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    return predicate()


class TestBackgroundDelivery:
    @pytest.mark.asyncio
    async def test_ten_concurrent_final_events_are_all_delivered(self):
        """Ten tasks finishing at once to a 300 ms webhook: all ten arrive."""
        hook = _Webhook(delay=0.3)
        with _webhook(hook) as port:
            manager = _manager()
            tasks = [uuid4() for _ in range(10)]
            for task_id in tasks:
                await _register(manager, task_id, f"http://hooks.test:{port}/h")

            await asyncio.gather(
                *(
                    manager.notify_lifecycle(t, uuid4(), "completed", True)
                    for t in tasks
                )
            )
            assert await _until(lambda: len(hook.events) == 10, timeout=6)

        assert {e["task_id"] for e in hook.events} == {str(t) for t in tasks}
        # One destination host never gets more than its two slots.
        assert hook.max_in_flight <= 2
        await manager.aclose(timeout=1)

    @pytest.mark.asyncio
    async def test_slow_webhook_does_not_delay_the_caller(self):
        """The worker's await returns at once; delivery happens afterwards."""
        hook = _Webhook(delay=1.0)
        with _webhook(hook) as port:
            manager = _manager()
            task_id = uuid4()
            await _register(manager, task_id, f"http://hooks.test:{port}/h")

            started = time.monotonic()
            await manager.notify_lifecycle(task_id, uuid4(), "working", False)
            await manager.notify_lifecycle(task_id, uuid4(), "completed", True)
            assert time.monotonic() - started < 0.05

            assert await _until(lambda: len(hook.events) == 2, timeout=5)
        await manager.aclose(timeout=1)

    @pytest.mark.asyncio
    async def test_order_is_kept_per_task(self):
        """Events for one task arrive in the order they were produced."""
        hook = _Webhook(delay=0.01)
        with _webhook(hook) as port:
            manager = _manager()
            first, second = uuid4(), uuid4()
            for task_id in (first, second):
                await _register(manager, task_id, f"http://hooks.test:{port}/h")

            for i in range(12):
                for task_id in (first, second):
                    final = i == 11
                    state = "completed" if final else f"step-{i}"
                    await manager.notify_lifecycle(task_id, uuid4(), state, final)
            assert await _until(lambda: len(hook.events) == 24, timeout=8)

        for task_id in (first, second):
            sequences = [
                e["sequence"] for e in hook.events if e["task_id"] == str(task_id)
            ]
            assert sequences == list(range(1, 13))
        await manager.aclose(timeout=1)

    @pytest.mark.asyncio
    async def test_never_answering_dns_does_not_block_another_tenant(self):
        """Four registrations whose DNS hangs: another tenant registers and is notified."""
        hook = _Webhook()
        with _webhook(hook) as port:
            manager = _manager()
            manager.notification_service.resolve_timeout = 0.3
            tarpits = [
                asyncio.create_task(
                    manager.validate_push_config(
                        {"id": uuid4(), "url": f"http://tarpit{i}.test/h"}
                    )
                )
                for i in range(4)
            ]
            await asyncio.sleep(0.05)

            victim = uuid4()
            started = time.monotonic()
            checked = await manager.validate_push_config(
                {"id": uuid4(), "url": f"http://hooks.test:{port}/h"}
            )
            await manager.register_push_config(victim, checked)
            assert time.monotonic() - started < 0.5

            results = await asyncio.gather(*tarpits, return_exceptions=True)
            assert all(isinstance(r, Exception) for r in results)

            # The tarpit threads are still stuck in the resolver; registration
            # and delivery for everyone else carry on.
            later = uuid4()
            await _register(manager, later, f"http://hooks.test:{port}/h")
            await manager.notify_lifecycle(victim, uuid4(), "completed", True)
            await manager.notify_lifecycle(later, uuid4(), "completed", True)
            assert await _until(lambda: len(hook.events) == 2, timeout=5)
        await manager.aclose(timeout=1)

    @pytest.mark.asyncio
    async def test_stalling_hosts_cannot_starve_others_or_the_global_webhook(self):
        """A host that never answers keeps to its slots; others wait, not drop."""
        stall, good, operator = _Webhook(hang=True), _Webhook(), _Webhook()
        with (
            _webhook(stall) as stall_port,
            _webhook(good) as good_port,
            _webhook(operator) as operator_port,
        ):
            manager = _manager(
                global_url=f"http://inbox.test:{operator_port}/events",
                shared_slots=3,
                per_destination_slots=2,
                reserved_slots=1,
                final_retries=0,
            )
            manager.notification_service.delivery_deadline = 1.0

            stalled = [uuid4() for _ in range(5)]
            for task_id in stalled:
                await _register(manager, task_id, f"http://stall.test:{stall_port}/h")
                await manager.notify_lifecycle(task_id, uuid4(), "completed", True)
            assert await _until(lambda: stall.in_flight == 2, timeout=2)

            other = uuid4()
            await _register(manager, other, f"http://good.test:{good_port}/h")
            await manager.notify_lifecycle(other, uuid4(), "completed", True)
            # A task without its own webhook goes to the operator's global one.
            await manager.notify_lifecycle(uuid4(), uuid4(), "completed", True)

            assert await _until(lambda: len(good.events) == 1, timeout=2)
            assert await _until(lambda: len(operator.events) == 1, timeout=2)
            assert stall.max_in_flight == 2  # never more than its two slots
            await manager.aclose(timeout=0.2)

    @pytest.mark.asyncio
    async def test_final_event_is_retried_and_intermediate_is_not(self):
        """A 503 on a final event is retried; on an intermediate event it isn't."""
        hook = _Webhook(statuses=[503, 204, 503])
        with _webhook(hook) as port:
            manager = _manager(retry_delays=(0.05,))
            final_task, chatty_task = uuid4(), uuid4()
            await _register(manager, final_task, f"http://hooks.test:{port}/h")
            await manager.notify_lifecycle(final_task, uuid4(), "completed", True)
            assert await _until(lambda: len(hook.events) == 1, timeout=3)

            await _register(manager, chatty_task, f"http://hooks.test:{port}/h")
            await manager.notify_lifecycle(chatty_task, uuid4(), "working", False)
            assert await _until(lambda: manager._dispatcher.pending() == 0, timeout=3)

        assert [e["status"]["state"] for e in hook.events] == ["completed"]
        assert hook.statuses == []  # the 503 for the intermediate event was used
        await manager.aclose(timeout=1)

    @pytest.mark.asyncio
    async def test_full_destination_queue_drops_and_reports_once(self):
        """Over the per-destination cap, events (final ones too) drop with one line."""
        stall = _Webhook(hang=True)
        with _webhook(stall) as port:
            manager = _manager(
                max_pending_per_destination=3, drop_report_delay=0.1, final_retries=0
            )
            manager.notification_service.delivery_deadline = 0.5
            task_id = uuid4()
            await _register(manager, task_id, f"http://stall.test:{port}/h")

            with patch("bindu.utils.notifications.logger") as mock_logger:
                for i in range(10):
                    await manager.notify_lifecycle(task_id, uuid4(), f"s{i}", False)
                await manager.notify_lifecycle(task_id, uuid4(), "completed", True)
                assert manager._dispatcher.pending() == 3
                assert await _until(lambda: _drop_lines(mock_logger), timeout=2)

            drop_lines = [
                c
                for c in mock_logger.warning.call_args_list
                if "push notifications for destination" in c.args[0]
            ]
            assert len(drop_lines) == 1
            assert drop_lines[0].args[0] == (
                f"Dropped 8 push notifications for destination 'stall.test:{port}'"
            )
            assert drop_lines[0].kwargs == {}  # nothing a sink would leave out
            await manager.aclose(timeout=0.1)

    @pytest.mark.asyncio
    async def test_aclose_does_not_hang_on_stuck_deliveries(self):
        """Shutdown waits briefly, then cancels; a hanging webhook can't hold it."""
        stall = _Webhook(hang=True)
        with _webhook(stall) as port:
            manager = _manager()
            for _ in range(3):
                task_id = uuid4()
                await _register(manager, task_id, f"http://stall.test:{port}/h")
                await manager.notify_lifecycle(task_id, uuid4(), "working", False)
                await manager.notify_lifecycle(task_id, uuid4(), "completed", True)
            await asyncio.sleep(0.1)

            started = time.monotonic()
            undelivered = await manager.aclose(timeout=0.3)
            assert time.monotonic() - started < 1.0
            assert undelivered == 6
            assert manager._dispatcher.pending() == 0

            # After shutdown nothing new is queued.
            await manager.notify_lifecycle(task_id, uuid4(), "completed", True)
            assert manager._dispatcher.pending() == 0

    @pytest.mark.asyncio
    async def test_loop_teardown_cancels_consumers_cleanly(self):
        """Cancelling the consumer tasks (as asyncio.run does) leaves nothing behind."""
        stall = _Webhook(hang=True)
        with _webhook(stall) as port:
            manager = _manager()
            task_id = uuid4()
            await _register(manager, task_id, f"http://stall.test:{port}/h")
            await manager.notify_lifecycle(task_id, uuid4(), "completed", True)
            await asyncio.sleep(0.1)

            consumers = list(manager._dispatcher._consumers.values())
            assert consumers
            for consumer in consumers:
                consumer.cancel()
            results = await asyncio.gather(*consumers, return_exceptions=True)
            assert all(isinstance(r, asyncio.CancelledError) for r in results)
            assert manager._dispatcher._consumers == {}


class _DoneManifest:
    """Manifest stub whose handler answers at once."""

    def __init__(self) -> None:
        self.name = "push-dispatch-stub"
        self.enable_system_message = False
        self.enable_context_based_history = False
        self.did_extension = Mock()
        self.did_extension.did = "did:bindu:push-dispatch-stub"

    def run(self, message_history: list) -> object:
        async def _gen():
            yield "done"

        return _gen()


class TestWorkerIsNotHeldByWebhooks:
    @pytest.mark.asyncio
    async def test_hanging_webhook_does_not_slow_task_execution(self):
        """Five tasks, one worker slot, every webhook hangs: all still complete."""
        from bindu.server.scheduler.memory_scheduler import InMemoryScheduler
        from bindu.server.storage.memory_storage import InMemoryStorage
        from bindu.server.workers.manifest_worker import ManifestWorker

        stall = _Webhook(hang=True)
        storage = InMemoryStorage()
        with _webhook(stall) as port:
            manager = _manager()
            task_ids = []
            for i in range(5):
                task_id, context_id = uuid4(), uuid4()
                await _register(manager, task_id, f"http://stall.test:{port}/h")
                await storage.submit_task(
                    context_id,
                    {
                        "role": "user",
                        "kind": "message",
                        "message_id": uuid4(),
                        "task_id": task_id,
                        "context_id": context_id,
                        "parts": [{"kind": "text", "text": f"t{i}"}],
                    },
                )
                task_ids.append((task_id, context_id))

            async with InMemoryScheduler() as scheduler:
                worker = ManifestWorker(
                    manifest=cast(Any, _DoneManifest()),
                    scheduler=scheduler,
                    storage=storage,
                    lifecycle_notifier=manager.notify_lifecycle,
                    max_concurrent_tasks=1,
                )
                started = time.monotonic()
                async with worker.run():
                    for task_id, context_id in task_ids:
                        await scheduler.run_task(
                            {"task_id": task_id, "context_id": context_id}
                        )

                    async def all_completed():
                        for task_id, _ in task_ids:
                            task = await storage.load_task(task_id)
                            if task is None or task["status"]["state"] != "completed":
                                return False
                        return True

                    deadline = time.monotonic() + 5
                    while not await all_completed() and time.monotonic() < deadline:
                        await asyncio.sleep(0.02)
                    assert await all_completed()
                elapsed = time.monotonic() - started

            # Inline delivery would wait on the hanging webhook for every
            # lifecycle event; queued delivery lets every task finish at once.
            assert elapsed < 3
            assert manager._dispatcher.pending() > 0
            await manager.aclose(timeout=0.1)


class TestRoundFiveLimits:
    """Per-address slots, dead destinations, byte budget, purging, shutdown."""

    @pytest.mark.asyncio
    async def test_many_names_for_one_address_share_its_two_slots(self):
        """Names that resolve to one IP:port can't take more than 2 slots together."""
        stall, fast = _Webhook(hang=True), _Webhook()
        with _webhook(stall) as stall_port, _webhook(fast) as fast_port:
            manager = _manager(final_retries=0)
            for i in range(20):
                task_id = uuid4()
                await _register(
                    manager, task_id, f"http://alias{i}.test:{stall_port}/h"
                )
                await manager.notify_lifecycle(task_id, uuid4(), "completed", True)
            assert await _until(lambda: stall.in_flight == 2, timeout=2)

            victim = uuid4()
            await _register(manager, victim, f"http://victim.test:{fast_port}/h")
            started = time.monotonic()
            await manager.notify_lifecycle(victim, uuid4(), "completed", True)
            assert await _until(lambda: len(fast.events) == 1, timeout=2)
            assert time.monotonic() - started < 1.0
            assert stall.max_in_flight == 2
            await manager.aclose(timeout=0.1)

    @pytest.mark.asyncio
    async def test_dead_webhook_is_cooled_down_for_its_own_registration(self):
        """After 3 attempts with no response, that task's later events drop at once."""
        stall = _Webhook(hang=True)
        with _webhook(stall) as port:
            manager = _manager(final_retries=0, cooldown_after=3, drop_report_delay=0.1)
            manager.notification_service.delivery_deadline = 0.3
            task_id = uuid4()
            path = f"/h-{task_id}"
            await _register(manager, task_id, f"http://n.test:{port}{path}")
            with patch("bindu.utils.notifications.logger") as mock_logger:
                for i in range(12):
                    await manager.notify_lifecycle(task_id, uuid4(), f"s{i}", False)
                started = time.monotonic()
                assert await _until(lambda: manager._dispatcher.pending() == 0, 4)
                elapsed = time.monotonic() - started
                await asyncio.sleep(0.2)

            cooled = [
                c.args[0]
                for c in mock_logger.warning.call_args_list
                if "not responding" in c.args[0]
            ]
            assert cooled == [
                f"Webhook destination 'n.test:{port}' is not responding for this "
                "task's webhook; dropping that webhook's events for 60s"
            ]
            # 3 timed-out attempts of 0.3 s, then the other 9 drop at once.
            assert stall.paths.count(path) == 3
            assert elapsed < 1.5
            await manager.aclose(timeout=0.1)

    @pytest.mark.asyncio
    async def test_one_failing_registration_does_not_cool_down_another(self):
        """Wrong-scheme registrations for an IP:port don't stop other webhooks there.

        The attacker's URL uses https against a plain-HTTP receiver, so its
        attempts fail without an HTTP status. Another task's webhook and the
        operator's global webhook on the same IP:port keep receiving every
        event.
        """
        hook = _Webhook()
        with _webhook(hook) as port:
            manager = _manager(
                global_url=f"http://inbox.test:{port}/g",
                final_retries=0,
                cooldown_after=3,
            )
            for _ in range(3):
                attacker = uuid4()
                await _register(manager, attacker, f"https://evil.test:{port}/x")
                for i in range(2):
                    await manager.notify_lifecycle(attacker, uuid4(), f"s{i}", False)
                await manager.notify_lifecycle(attacker, uuid4(), "completed", True)
            assert await _until(lambda: manager._dispatcher.pending() == 0, 3)

            victim = uuid4()
            await _register(manager, victim, f"http://victim.test:{port}/v")
            global_tasks = [uuid4() for _ in range(5)]
            started = time.monotonic()
            for i in range(10):
                await manager.notify_lifecycle(victim, uuid4(), f"v{i}", i == 9)
            for task_id in global_tasks:
                await manager.notify_lifecycle(task_id, uuid4(), "completed", True)
            assert await _until(lambda: len(hook.events) == 15, timeout=3)
            assert time.monotonic() - started < 1.0

        victim_events = [e for e in hook.events if e["task_id"] == str(victim)]
        assert [e["sequence"] for e in victim_events] == list(range(1, 11))
        assert {e["task_id"] for e in hook.events} - {str(victim)} == {
            str(t) for t in global_tasks
        }
        await manager.aclose(timeout=0.1)

    @pytest.mark.asyncio
    async def test_final_event_evicts_an_intermediate_at_a_full_queue(self):
        """300 working events then completed, at a cap of 3: completed is queued."""
        stall = _Webhook(hang=True)
        with _webhook(stall) as port:
            manager = _manager(
                max_pending_per_destination=3, drop_report_delay=0.1, final_retries=0
            )
            task_id = uuid4()
            await _register(manager, task_id, f"http://stall.test:{port}/h")
            with patch("bindu.utils.notifications.logger") as mock_logger:
                for i in range(300):
                    await manager.notify_lifecycle(task_id, uuid4(), f"w{i}", False)
                await manager.notify_lifecycle(task_id, uuid4(), "completed", True)
                queued = list(manager._dispatcher._queues[task_id])
                assert await _until(lambda: _drop_lines(mock_logger), timeout=2)

            assert len(queued) == 3
            assert (
                queued[-1].final and queued[-1].event["status"]["state"] == "completed"
            )
            assert not queued[0].final  # the one being sent is never evicted
            drops = [
                c.args[0]
                for c in mock_logger.warning.call_args_list
                if "push notifications for destination" in c.args[0]
            ]
            assert drops == [
                f"Dropped 298 push notifications for destination 'stall.test:{port}'"
            ]
            await manager.aclose(timeout=0.1)

    @pytest.mark.asyncio
    async def test_global_webhook_has_its_own_queue_capacity(self):
        """A full destination or global queue doesn't stop the operator's events."""
        stall, operator = _Webhook(hang=True), _Webhook()
        with _webhook(stall) as stall_port, _webhook(operator) as operator_port:
            manager = _manager(
                global_url=f"http://inbox.test:{operator_port}/g",
                max_pending_total=5,
                final_retries=0,
            )
            for i in range(8):
                task_id = uuid4()
                await _register(manager, task_id, f"http://s{i}.test:{stall_port}/h")
                await manager.notify_lifecycle(task_id, uuid4(), "completed", True)
            # Tenant queue is full: a further tenant final is refused...
            victim = uuid4()
            await _register(manager, victim, f"http://late.test:{stall_port}/h")
            await manager.notify_lifecycle(victim, uuid4(), "completed", True)
            assert victim not in manager._dispatcher._queues
            # ...but a global-webhook final is still queued and delivered.
            await manager.notify_lifecycle(uuid4(), uuid4(), "completed", True)
            assert await _until(lambda: len(operator.events) == 1, timeout=2)
            await manager.aclose(timeout=0.1)

    @pytest.mark.asyncio
    async def test_byte_budget_refuses_large_events(self):
        """Queued bodies are capped in bytes, not only in count."""
        stall = _Webhook(hang=True)
        with _webhook(stall) as port:
            manager = _manager(max_pending_bytes=4000, final_retries=0)
            task_id = uuid4()
            await _register(manager, task_id, f"http://stall.test:{port}/h")
            artifact = {"artifact_id": str(uuid4()), "name": "big", "parts": []}
            await manager.notify_artifact(
                task_id, uuid4(), {**artifact, "x": "a" * 3000}
            )
            await manager.notify_artifact(
                task_id, uuid4(), {**artifact, "x": "b" * 3000}
            )
            await manager.notify_lifecycle(task_id, uuid4(), "completed", True)
            assert manager._dispatcher.pending() == 2  # big + small; second big refused
            assert manager._dispatcher._pending_bytes <= 4000
            await manager.aclose(timeout=0.1)

    @pytest.mark.asyncio
    async def test_final_event_over_the_whole_budget_evicts_nothing(self):
        """A final event that could never fit is dropped without evicting others."""
        stall = _Webhook(hang=True)
        with _webhook(stall) as port:
            manager = _manager(max_pending_bytes=2000, final_retries=0)
            dispatcher = manager._dispatcher
            config = cast(
                PushNotificationConfig,
                {"id": uuid4(), "url": f"http://stall.test:{port}/h"},
            )
            key = uuid4()
            for i in range(3):
                assert dispatcher.enqueue(key, config, {"n": i}, final=False)
            assert not dispatcher.enqueue(key, config, {"x": "a" * 2500}, final=True)
            assert dispatcher.pending() == 3
            await manager.aclose(timeout=0.1)

    @pytest.mark.asyncio
    async def test_purge_resets_cooldown_even_with_an_empty_queue(self):
        """A replaced webhook starts healthy, even after its queue drained."""
        manager = _manager()
        dispatcher = manager._dispatcher
        key = uuid4()
        registration = f"task:{key}|http://n.test:9/h"
        dispatcher._cooling_until[registration] = time.monotonic() + 60
        dispatcher._failures[registration] = 2

        assert dispatcher.purge(key) == 0
        assert registration not in dispatcher._cooling_until
        assert registration not in dispatcher._failures
        await manager.aclose(timeout=0.1)

    @pytest.mark.asyncio
    async def test_failure_of_a_removed_event_does_not_count(self):
        """An old POST failing after its webhook was replaced at the same URL
        doesn't push the replacement toward a cool-down."""
        service = Mock()
        dispatcher = NotificationDispatcher(service, on_error=Mock())
        config = cast(
            PushNotificationConfig, {"id": uuid4(), "url": "http://n.test:9/h"}
        )
        item = _QueuedEvent(
            config, {}, b"{}", False, False, _destination_label(config), {}, "reg"
        )

        async def replaced_mid_flight(*args: Any, **kwargs: Any) -> None:
            item.removed = True  # purge() ran while this POST was under way
            raise NotificationDeliveryError(None, "Connection error")

        service.send_event = AsyncMock(side_effect=replaced_mid_flight)
        with pytest.raises(NotificationDeliveryError):
            await dispatcher._send(item, "127.0.0.1", "127.0.0.1:9")
        assert "reg" not in dispatcher._failures

        item.removed = False
        service.send_event = AsyncMock(
            side_effect=NotificationDeliveryError(None, "Connection error")
        )
        with pytest.raises(NotificationDeliveryError):
            await dispatcher._send(item, "127.0.0.1", "127.0.0.1:9")
        assert dispatcher._failures["reg"] == 1  # live events still count

    @pytest.mark.asyncio
    async def test_ipv6_spellings_share_one_destination_key(self):
        """Different spellings of one IPv6 address share its slot limit."""
        manager = _manager()
        dests = set()
        for host in ("[::1]", "[0:0:0:0:0:0:0:1]", "[0::0:1]"):
            config = cast(
                PushNotificationConfig, {"id": uuid4(), "url": f"http://{host}:8080/h"}
            )
            item = _QueuedEvent(
                config, {}, b"{}", False, False, _destination_label(config), {}, "r"
            )
            ip, dest = await manager._dispatcher._resolve_destination(item)
            assert ip == host[1:-1]  # the connection keeps the address as given
            dests.add(dest)
        assert dests == {"[::1]:8080"}
        await manager.aclose(timeout=0.1)

    @pytest.mark.asyncio
    async def test_removed_or_replaced_config_purges_queued_events(self):
        """Deleting or replacing a webhook stops queued events going to the old URL."""
        stall, other = _Webhook(hang=True), _Webhook()
        with _webhook(stall) as stall_port, _webhook(other) as other_port:
            manager = _manager(final_retries=0)
            # An attempt already under way runs to this deadline, and the
            # replaced task's new event waits behind it. Long enough that no
            # attempt ends while the test counts, short enough to wait out.
            manager.notification_service.delivery_deadline = 1.0
            deleted, replaced, cleared = uuid4(), uuid4(), uuid4()
            for task_id in (deleted, replaced, cleared):
                await _register(manager, task_id, f"http://old.test:{stall_port}/h")
                for i in range(4):
                    await manager.notify_lifecycle(task_id, uuid4(), f"s{i}", False)
            # Two POSTs are under way (the address's two slots), the third
            # task's first event waits for a slot.
            assert await _until(lambda: stall.in_flight == 2, timeout=2)
            assert manager._dispatcher.pending() == 12

            await manager.remove_push_config(deleted)
            await _register(manager, replaced, f"http://new.test:{other_port}/h")
            await manager.forget_task(cleared)

            # At most the one event per task already being sent remains.
            assert manager._dispatcher.pending() <= 3
            assert manager.get_push_config(cleared) is None
            await manager.notify_lifecycle(replaced, uuid4(), "completed", True)
            assert await _until(lambda: len(other.events) == 1, timeout=3)
            assert other.events[0]["status"]["state"] == "completed"
            await manager.aclose(timeout=0.1)

    @pytest.mark.asyncio
    async def test_shutdown_sends_final_events_first(self):
        """10 tasks x (2 intermediate + final) to a 300 ms webhook, then close:
        every task's final event is sent within the bound, and one line counts."""
        hook = _Webhook(delay=0.3)
        with _webhook(hook) as port:
            manager = _manager()
            tasks = [uuid4() for _ in range(10)]
            for task_id in tasks:
                await _register(manager, task_id, f"http://hooks.test:{port}/h")
            for task_id in tasks:
                await manager.notify_lifecycle(task_id, uuid4(), "working", False)
                await manager.notify_lifecycle(task_id, uuid4(), "working-2", False)
                await manager.notify_lifecycle(task_id, uuid4(), "completed", True)

            with patch("bindu.utils.notifications.logger") as mock_logger:
                started = time.monotonic()
                dropped = await manager.aclose(timeout=3)
                elapsed = time.monotonic() - started
            await asyncio.sleep(0.4)  # let abandoned in-flight posts land

        completed = {
            e["task_id"] for e in hook.events if e["status"]["state"] == "completed"
        }
        assert completed == {str(t) for t in tasks}
        assert elapsed < 3.5
        lines = [
            c.args[0]
            for c in mock_logger.warning.call_args_list
            if "at shutdown" in c.args[0]
        ]
        assert lines == [
            f"Push notifications at shutdown: 10 final events sent, {dropped} dropped"
        ]

    @pytest.mark.asyncio
    async def test_shutdown_is_bounded_when_the_webhook_never_answers(self):
        """With a dead webhook, close still returns within its bound."""
        stall = _Webhook(hang=True)
        with _webhook(stall) as port:
            manager = _manager()
            for _ in range(5):
                task_id = uuid4()
                await _register(manager, task_id, f"http://stall.test:{port}/h")
                await manager.notify_lifecycle(task_id, uuid4(), "working", False)
                await manager.notify_lifecycle(task_id, uuid4(), "completed", True)
            await asyncio.sleep(0.1)
            started = time.monotonic()
            assert await manager.aclose(timeout=0.5) == 10
            assert time.monotonic() - started < 1.0

    @pytest.mark.asyncio
    async def test_task_manager_exit_closes_push_delivery(self):
        """TaskManager.__aexit__ runs the push manager's bounded flush."""
        from unittest.mock import AsyncMock

        from bindu.server.scheduler.memory_scheduler import InMemoryScheduler
        from bindu.server.storage.memory_storage import InMemoryStorage
        from bindu.server.task_manager import TaskManager

        task_manager = TaskManager(
            scheduler=InMemoryScheduler(), storage=InMemoryStorage(), manifest=None
        )
        with patch.object(
            task_manager._push_manager, "aclose", AsyncMock(return_value=0)
        ) as aclose:
            async with task_manager:
                pass
        aclose.assert_awaited_once_with()

    @pytest.mark.asyncio
    async def test_restart_after_close_delivers_again(self):
        """initialize() after aclose() gives a working dispatcher."""
        fast = _Webhook()
        with _webhook(fast) as port:
            manager = _manager()
            await manager.aclose(timeout=0.1)
            await manager.initialize()
            task_id = uuid4()
            await _register(manager, task_id, f"http://hooks.test:{port}/h")
            await manager.notify_lifecycle(task_id, uuid4(), "completed", True)
            assert await _until(lambda: len(fast.events) == 1, timeout=2)
            await manager.aclose(timeout=0.1)


class TestNoAttemptAfterRemoval:
    """Once a task's webhook is removed, no new HTTP attempt starts for it."""

    @pytest.mark.asyncio
    async def test_no_retry_after_purge(self):
        """A final event waiting for its retry is not sent after purge."""
        hook = _Webhook(statuses=[503])
        with _webhook(hook) as port:
            manager = _manager(final_retries=2, retry_delays=(0.5,))
            task_id = uuid4()
            path = f"/r-{task_id}"
            await _register(manager, task_id, f"http://hooks.test:{port}{path}")
            await manager.notify_lifecycle(task_id, uuid4(), "completed", True)
            # First attempt answered 503; the retry waits 0.5 s.
            assert await _until(lambda: hook.paths.count(path) == 1, timeout=2)

            manager._dispatcher.purge(task_id)

            assert await _until(lambda: manager._dispatcher.pending() == 0, 2)
            await asyncio.sleep(0.8)
            assert hook.paths.count(path) == 1
            await manager.aclose(timeout=0.1)

    @pytest.mark.asyncio
    async def test_no_attempt_for_event_waiting_on_a_slot(self):
        """An event queued behind another task's send to the same address
        is not sent once its own webhook is removed."""
        hook = _Webhook(delay=0.5)
        with _webhook(hook) as port:
            manager = _manager(per_destination_slots=1, final_retries=0)
            busy, removed = uuid4(), uuid4()
            busy_path, removed_path = f"/b-{busy}", f"/x-{removed}"
            await _register(manager, busy, f"http://hooks.test:{port}{busy_path}")
            await _register(manager, removed, f"http://hooks.test:{port}{removed_path}")
            await manager.notify_lifecycle(busy, uuid4(), "completed", True)
            assert await _until(lambda: hook.paths.count(busy_path) == 1, timeout=2)
            # The address's only slot is taken, so this one waits for it.
            await manager.notify_lifecycle(removed, uuid4(), "completed", True)
            await asyncio.sleep(0.05)

            manager._dispatcher.purge(removed)

            assert await _until(lambda: manager._dispatcher.pending() == 0, 3)
            await asyncio.sleep(0.2)
            assert hook.paths.count(removed_path) == 0
            assert hook.paths.count(busy_path) == 1
            await manager.aclose(timeout=0.1)

    @pytest.mark.asyncio
    async def test_attempt_under_way_finishes(self):
        """A POST already being sent when the webhook is removed completes."""
        hook = _Webhook(delay=0.4)
        with _webhook(hook) as port:
            manager = _manager(final_retries=0)
            task_id = uuid4()
            await _register(manager, task_id, f"http://hooks.test:{port}/u")
            await manager.notify_lifecycle(task_id, uuid4(), "completed", True)
            assert await _until(lambda: hook.in_flight == 1, timeout=2)

            manager._dispatcher.purge(task_id)

            assert await _until(lambda: len(hook.events) == 1, timeout=2)
            await manager.aclose(timeout=0.1)
