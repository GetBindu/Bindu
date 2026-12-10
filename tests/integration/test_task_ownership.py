"""Cross-tenant isolation coverage for the A2A handlers.

Wires up a real InMemoryStorage + InMemoryScheduler under the real
TaskManager and drives it through the public handler surface with two
synthetic caller DIDs. Confirms that every public handler that reads,
mutates, or destroys a task/context refuses access when the caller does
not own the resource.

This is the regression test for the IDOR fix tracked at
bugs/2026-04-18-idor-task-ownership.md. Every assertion here corresponds
to one cross-tenant attack vector that the fix closes.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import socket
from contextlib import asynccontextmanager
from typing import Any, cast
from uuid import uuid4

import anyio
import pytest
import pytest_asyncio

from bindu.server.scheduler.memory_scheduler import InMemoryScheduler
from bindu.server.storage.base import MAX_REFERENCE_TASK_IDS, ReferenceLimitError
from bindu.server.storage.memory_storage import InMemoryStorage
from bindu.server.task_manager import TaskManager
from bindu.server.workers import manifest_worker as manifest_worker_module
from bindu.server.workers.manifest_worker import ManifestWorker

from tests.integration.postgres_helpers import did_schema_storage
from tests.mocks import MockManifest

# Push configs here point at TEST-NET-3 or loopback; ownership is what is tested.
pytestmark = pytest.mark.usefixtures("allow_test_webhook_networks")

# Opt-in Postgres backend for the tests that take ``backend_manager`` or
# run a worker via ``_running_manager``. Point it at a throwaway database; each test gets its own
# DID-scoped schema, dropped on teardown. Unset -> those Postgres cases skip.
POSTGRES_TEST_URL = os.environ.get("BINDU_TEST_POSTGRES_URL")

ALICE = "did:bindu:alice"
BOB = "did:bindu:bob"


def _send_request(message_id, context_id, task_id, text="hi"):
    return {
        "jsonrpc": "2.0",
        "id": str(message_id),
        "method": "message/send",
        "params": {
            "message": {
                "message_id": message_id,
                "context_id": context_id,
                "task_id": task_id,
                "role": "user",
                "parts": [{"kind": "text", "text": text}],
            }
        },
    }


def _get_request(task_id):
    return {
        "jsonrpc": "2.0",
        "id": "1",
        "method": "tasks/get",
        "params": {"task_id": task_id},
    }


def _cancel_request(task_id):
    return {
        "jsonrpc": "2.0",
        "id": "1",
        "method": "tasks/cancel",
        "params": {"task_id": task_id},
    }


def _list_tasks_request():
    return {
        "jsonrpc": "2.0",
        "id": "1",
        "method": "tasks/list",
        "params": {},
    }


def _list_contexts_request():
    return {
        "jsonrpc": "2.0",
        "id": "1",
        "method": "contexts/list",
        "params": {},
    }


def _clear_context_request(context_id):
    return {
        "jsonrpc": "2.0",
        "id": "1",
        "method": "contexts/clear",
        "params": {"contextId": str(context_id)},
    }


def _task_feedback_request(task_id):
    return {
        "jsonrpc": "2.0",
        "id": "1",
        "method": "tasks/feedback",
        "params": {
            "task_id": task_id,
            "feedback": "good",
            "rating": 5,
            "metadata": {},
        },
    }


@pytest_asyncio.fixture
async def manager():
    storage = InMemoryStorage()
    scheduler = InMemoryScheduler()
    mgr = TaskManager(scheduler=scheduler, storage=storage, manifest=None)
    async with mgr:
        yield mgr


def _is_not_found(response, expected_code=-32001):
    """Match the error_response_creator output. JSONRPCError is a TypedDict
    so the error payload is a plain dict, not an object."""
    return "error" in response and response["error"]["code"] == expected_code


class TestTaskOwnershipIsolation:
    """Every public A2A handler must refuse cross-tenant access."""

    @pytest.mark.asyncio
    async def test_submit_task_stamps_caller_as_owner(self, manager):
        ctx = uuid4()
        tid = uuid4()
        resp = await manager.send_message(
            _send_request(uuid4(), ctx, tid), caller_did=ALICE
        )
        assert "result" in resp
        assert await manager.storage.get_task_owner(tid) == ALICE
        assert await manager.storage.get_context_owner(ctx) == ALICE

    @pytest.mark.asyncio
    async def test_get_task_blocks_cross_tenant(self, manager):
        ctx, tid = uuid4(), uuid4()
        await manager.send_message(_send_request(uuid4(), ctx, tid), caller_did=ALICE)

        alice_ok = await manager.get_task(_get_request(tid), caller_did=ALICE)
        assert "result" in alice_ok
        assert alice_ok["result"]["id"] == tid

        bob_blocked = await manager.get_task(_get_request(tid), caller_did=BOB)
        assert _is_not_found(bob_blocked)

    @pytest.mark.asyncio
    async def test_cancel_task_blocks_cross_tenant(self, manager):
        ctx, tid = uuid4(), uuid4()
        await manager.send_message(_send_request(uuid4(), ctx, tid), caller_did=ALICE)

        bob_blocked = await manager.cancel_task(_cancel_request(tid), caller_did=BOB)
        assert _is_not_found(bob_blocked)

        # Alice can still cancel her own task. May error on terminal-state
        # or cancel successfully — either way, the error code must NOT be
        # "not found" (i.e., the owner check passed).
        alice_resp = await manager.cancel_task(_cancel_request(tid), caller_did=ALICE)
        if "error" in alice_resp:
            # If her cancel errored, the reason must not be ownership.
            # Scheduler backpressure / terminal-state are acceptable.
            assert "not found" not in alice_resp["error"]["message"].lower()

    @pytest.mark.asyncio
    async def test_task_feedback_blocks_cross_tenant(self, manager):
        ctx, tid = uuid4(), uuid4()
        await manager.send_message(_send_request(uuid4(), ctx, tid), caller_did=ALICE)

        bob_blocked = await manager.task_feedback(
            _task_feedback_request(tid), caller_did=BOB
        )
        assert _is_not_found(bob_blocked)

    @pytest.mark.asyncio
    async def test_list_tasks_scopes_to_caller(self, manager):
        # Alice submits two tasks across two contexts
        ac1, at1 = uuid4(), uuid4()
        ac2, at2 = uuid4(), uuid4()
        await manager.send_message(_send_request(uuid4(), ac1, at1), caller_did=ALICE)
        await manager.send_message(_send_request(uuid4(), ac2, at2), caller_did=ALICE)
        # Bob submits one
        bc1, bt1 = uuid4(), uuid4()
        await manager.send_message(_send_request(uuid4(), bc1, bt1), caller_did=BOB)

        alice_list = await manager.list_tasks(_list_tasks_request(), caller_did=ALICE)
        bob_list = await manager.list_tasks(_list_tasks_request(), caller_did=BOB)

        alice_ids = {t["id"] for t in alice_list["result"]}
        bob_ids = {t["id"] for t in bob_list["result"]}
        assert alice_ids == {at1, at2}
        assert bob_ids == {bt1}

    @pytest.mark.asyncio
    async def test_list_contexts_scopes_to_caller(self, manager):
        ac, at = uuid4(), uuid4()
        await manager.send_message(_send_request(uuid4(), ac, at), caller_did=ALICE)
        bc, bt = uuid4(), uuid4()
        await manager.send_message(_send_request(uuid4(), bc, bt), caller_did=BOB)

        alice_ctx = await manager.list_contexts(
            _list_contexts_request(), caller_did=ALICE
        )
        bob_ctx = await manager.list_contexts(_list_contexts_request(), caller_did=BOB)

        alice_ctx_ids = {c["context_id"] for c in alice_ctx["result"]}
        bob_ctx_ids = {c["context_id"] for c in bob_ctx["result"]}
        assert alice_ctx_ids == {ac}
        assert bob_ctx_ids == {bc}

    @pytest.mark.asyncio
    async def test_clear_context_blocks_cross_tenant(self, manager):
        ac, at = uuid4(), uuid4()
        await manager.send_message(_send_request(uuid4(), ac, at), caller_did=ALICE)

        bob_blocked = await manager.clear_context(
            _clear_context_request(ac), caller_did=BOB
        )
        assert _is_not_found(bob_blocked)

        # Alice's context must still exist and hold her task.
        assert await manager.storage.get_context_owner(ac) == ALICE

    @pytest.mark.asyncio
    async def test_submit_task_on_foreign_context_blocked(self, manager):
        """An attacker guessing a context_id cannot hijack the conversation."""
        ac = uuid4()
        at1 = uuid4()
        await manager.send_message(_send_request(uuid4(), ac, at1), caller_did=ALICE)

        # Bob tries to submit to Alice's context. Storage raises
        # OwnershipError; handler translates to ContextNotFoundError.
        bob_task_id = uuid4()
        resp = await manager.send_message(
            _send_request(uuid4(), ac, bob_task_id), caller_did=BOB
        )
        assert _is_not_found(resp)

        # Verify Bob's task was NOT created and Alice's context owner is
        # unchanged.
        assert await manager.storage.get_task_owner(bob_task_id) is None
        assert await manager.storage.get_context_owner(ac) == ALICE


class TestUnauthenticatedCaller:
    """caller_did=None (auth disabled) shares a single tenancy with other
    unauthenticated callers. This preserves today's dev-mode behavior."""

    @pytest.mark.asyncio
    async def test_null_owner_is_visible_to_null_caller(self, manager):
        ctx, tid = uuid4(), uuid4()
        await manager.send_message(_send_request(uuid4(), ctx, tid), caller_did=None)

        resp = await manager.get_task(_get_request(tid), caller_did=None)
        assert "result" in resp
        assert resp["result"]["id"] == tid

    @pytest.mark.asyncio
    async def test_null_owner_hidden_from_authenticated_caller(self, manager):
        ctx, tid = uuid4(), uuid4()
        await manager.send_message(_send_request(uuid4(), ctx, tid), caller_did=None)

        resp = await manager.get_task(_get_request(tid), caller_did=ALICE)
        assert _is_not_found(resp)


# ---------------------------------------------------------------------------
# Existing task ids and reference_task_ids are owner-scoped, on every backend
# ---------------------------------------------------------------------------

OWNER_TEXT = "alice-private-history-7f3a"
# IP literal (TEST-NET-3): webhook validation never needs a DNS lookup.
WEBHOOK = {"id": "hook-1", "url": "https://203.0.113.7/notify"}
WAIT = 5.0


def _stream_request(message_id, context_id, task_id, text="hi"):
    req = _send_request(message_id, context_id, task_id, text)
    req["method"] = "message/stream"
    return req


def _with_push_config(req, config):
    req["params"]["configuration"] = {
        "push_notification_config": config,
        "long_running": True,
    }
    return req


def _with_references(req, *task_ids):
    req["params"]["message"]["reference_task_ids"] = list(task_ids)
    return req


@asynccontextmanager
async def _storage_for(backend):
    """Yield a fresh storage for ``backend``; Postgres gets its own schema."""
    if backend == "memory":
        yield InMemoryStorage()
        return
    if not POSTGRES_TEST_URL:
        pytest.skip("BINDU_TEST_POSTGRES_URL not set")
    async with did_schema_storage(POSTGRES_TEST_URL, "test") as storage:
        yield storage


@pytest_asyncio.fixture(params=["memory", "postgres"])
async def backend_manager(request):
    """TaskManager over each backend with no manifest: no worker runs, so
    tasks stay in whatever state the test puts them. Push support is switched
    on explicitly so inline push configs are honoured and the push
    assertions below are meaningful."""
    async with _storage_for(request.param) as storage:
        mgr = TaskManager(scheduler=InMemoryScheduler(), storage=storage, manifest=None)
        setattr(mgr._push_manager, "is_push_supported", lambda: True)
        async with mgr:
            yield mgr


class ScriptedManifest(MockManifest):
    """Agent that records each input history. A latest user message starting
    with ``ask:`` yields input-required; anything else completes."""

    def __init__(self):
        super().__init__()
        self.inputs: list[list] = []

    def run(self, message_history: list):
        self.inputs.append(message_history)
        last_user = next(
            (m for m in reversed(message_history) if m.get("role") == "user"), {}
        )
        text = " ".join(
            p.get("text", "") for p in last_user.get("parts", []) if isinstance(p, dict)
        )
        if text.startswith("ask:"):
            yield json.dumps({"state": "input-required", "prompt": "more?"})
        else:
            yield f"done: {text}"


@asynccontextmanager
async def _running_manager(backend):
    """TaskManager with a real ManifestWorker running ScriptedManifest.

    Entered inside the test body (not a fixture) so the worker's task group
    is opened and closed in the same task."""
    async with _storage_for(backend) as storage:
        manifest = ScriptedManifest()
        mgr = TaskManager(
            scheduler=InMemoryScheduler(), storage=storage, manifest=manifest
        )
        async with mgr:
            yield mgr, manifest


WORKER_BACKENDS = ["memory", "postgres"]


def _database_host(url: str | None) -> str | None:
    """Host named in the test database URL, if any."""
    if not url:
        return None
    from sqlalchemy.engine import make_url

    return make_url(url).host


def _install_dns_guard(monkeypatch, database_url: str | None) -> None:
    """Fail any name lookup other than localhost, an IP literal or the host
    of ``database_url``."""
    real_getaddrinfo = socket.getaddrinfo
    allowed = {None, "localhost", _database_host(database_url)}

    def guarded(host, *args, **kwargs):
        name = host.decode() if isinstance(host, bytes) else host
        if name not in allowed:
            try:
                ipaddress.ip_address(name)
            except ValueError:
                raise AssertionError(f"unexpected DNS lookup for {name!r}") from None
        return real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", guarded)


@pytest.fixture(autouse=True)
def _no_dns(monkeypatch):
    """Keep these tests off the real resolver, except for the configured
    test database host."""
    _install_dns_guard(monkeypatch, POSTGRES_TEST_URL)


def test_dns_guard_blocks_name_lookups():
    with pytest.raises(AssertionError, match="unexpected DNS lookup"):
        socket.getaddrinfo("hooks.example", 443)


@pytest.mark.parametrize(
    "url,host",
    [
        (
            "postgresql+asyncpg://u:p@db.internal:5432/x",
            "db.internal",
        ),  # pragma: allowlist secret
        ("postgresql+asyncpg://u@127.0.0.1:3841/x", "127.0.0.1"),
        (None, None),
    ],
)
def test_database_host_parsed_from_url(url, host):
    assert _database_host(url) == host


def test_dns_guard_allows_only_the_configured_database_host(monkeypatch):
    """With a hostname in the test database URL, that one name resolves and
    every other name is still refused."""
    calls = []
    with monkeypatch.context() as inner:
        inner.setattr(
            socket, "getaddrinfo", lambda host, *a, **kw: calls.append(host) or []
        )
        _install_dns_guard(inner, "postgresql+asyncpg://u@db.internal:5432/x")
        socket.getaddrinfo("db.internal", 5432)
        socket.getaddrinfo(b"db.internal", 5432)
        with pytest.raises(AssertionError, match="unexpected DNS lookup"):
            socket.getaddrinfo("hooks.example", 443)
    assert calls == ["db.internal", b"db.internal"]


async def _wait_for_state(storage, task_id, state):
    with anyio.fail_after(WAIT):
        while True:
            task = await storage.load_task(task_id)
            if task and task["status"]["state"] == state:
                return task
            await anyio.sleep(0.01)


async def _alice_task(mgr, state="input-required"):
    """Alice creates a task carrying OWNER_TEXT, parked in ``state``."""
    ctx, tid = uuid4(), uuid4()
    resp = await mgr.send_message(
        _send_request(uuid4(), ctx, tid, text=OWNER_TEXT), caller_did=ALICE
    )
    assert "result" in resp
    await mgr.storage.update_task(tid, state=state)
    return ctx, tid


async def _snapshot(storage, tid):
    task = await storage.load_task(tid)
    return task["status"]["state"], len(task["history"])


def _assert_no_task_data(resp, *values):
    """A bare not-found error: no result, no history, and none of the other
    owner's identifiers or content anywhere in the payload."""
    assert _is_not_found(resp)
    assert "result" not in resp
    blob = json.dumps(resp, default=str)
    assert "history" not in blob
    for value in values:
        assert str(value) not in blob


class TestTaskContinuationOwnership:
    """Sending to an existing task_id requires owning that task, and the
    context_id must be the task's own."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("ctx_choice", ["callers_own", "task_context", "new"])
    @pytest.mark.parametrize("method", ["send", "stream"])
    async def test_other_owners_task_not_found(
        self, backend_manager, ctx_choice, method
    ):
        mgr = backend_manager
        actx, atid = await _alice_task(mgr)
        before = await _snapshot(mgr.storage, atid)

        if ctx_choice == "callers_own":
            bctx = uuid4()
            r = await mgr.send_message(
                _send_request(uuid4(), bctx, uuid4()), caller_did=BOB
            )
            assert "result" in r
        elif ctx_choice == "task_context":
            bctx = actx
        else:
            bctx = uuid4()

        build = _send_request if method == "send" else _stream_request
        handler = mgr.send_message if method == "send" else mgr.stream_message
        resp = await handler(build(uuid4(), bctx, atid, "follow-up"), caller_did=BOB)

        _assert_no_task_data(resp, atid, actx, OWNER_TEXT)
        assert await _snapshot(mgr.storage, atid) == before
        assert await mgr.storage.get_task_owner(atid) == ALICE
        if ctx_choice == "new":
            # The refused call must not leave a context behind either.
            assert await mgr.storage.get_context_owner(bctx) is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("ctx_choice", ["callers_own", "task_context", "new"])
    async def test_push_config_not_registered_for_other_owners_task(
        self, backend_manager, monkeypatch, ctx_choice
    ):
        mgr = backend_manager
        actx, atid = await _alice_task(mgr)
        registered = []

        async def spy(task_id, config, persist=False):
            registered.append(task_id)

        monkeypatch.setattr(mgr._push_manager, "register_push_config", spy)

        if ctx_choice == "callers_own":
            bctx = uuid4()
            await mgr.send_message(
                _send_request(uuid4(), bctx, uuid4()), caller_did=BOB
            )
        else:
            bctx = actx if ctx_choice == "task_context" else uuid4()

        resp = await mgr.send_message(
            _with_push_config(_send_request(uuid4(), bctx, atid), WEBHOOK),
            caller_did=BOB,
        )
        _assert_no_task_data(resp, atid, actx, OWNER_TEXT)
        assert registered == []
        assert mgr._push_manager.get_push_config(atid) is None
        assert await mgr.storage.load_webhook_config(atid) is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("ctx_choice", ["callers_own", "task_context", "new"])
    async def test_other_owners_task_never_gets_push_config(
        self, backend_manager, ctx_choice
    ):
        """End state with the real push manager (no spy): whatever order
        validation and storage run in, nothing is registered or stored."""
        mgr = backend_manager
        actx, atid = await _alice_task(mgr)
        bctx = actx if ctx_choice == "task_context" else uuid4()
        if ctx_choice == "callers_own":
            await mgr.send_message(
                _send_request(uuid4(), bctx, uuid4()), caller_did=BOB
            )

        resp = await mgr.send_message(
            _with_push_config(_send_request(uuid4(), bctx, atid), WEBHOOK),
            caller_did=BOB,
        )
        assert "error" in resp and "result" not in resp
        assert mgr._push_manager.get_push_config(atid) is None
        assert await mgr.storage.load_webhook_config(atid) is None
        assert await _snapshot(mgr.storage, atid) == ("input-required", 1)

    @pytest.mark.asyncio
    async def test_owner_continues_input_required_task(
        self, backend_manager, monkeypatch
    ):
        """The owner's resume works, including an inline push config (also
        the positive control for the spy above)."""
        mgr = backend_manager
        actx, atid = await _alice_task(mgr)
        registered = []

        async def spy(task_id, config, persist=False):
            registered.append(task_id)

        monkeypatch.setattr(mgr._push_manager, "register_push_config", spy)

        resp = await mgr.send_message(
            _with_push_config(_send_request(uuid4(), actx, atid, "answer"), WEBHOOK),
            caller_did=ALICE,
        )
        assert "result" in resp
        assert resp["result"]["id"] == atid
        assert resp["result"]["status"]["state"] == "submitted"
        assert len(resp["result"]["history"]) == 2
        assert registered == [atid]
        assert await _snapshot(mgr.storage, atid) == ("submitted", 2)

    @pytest.mark.asyncio
    async def test_owner_continues_via_stream(self, backend_manager):
        mgr = backend_manager
        actx, atid = await _alice_task(mgr)
        resp = await mgr.stream_message(
            _stream_request(uuid4(), actx, atid, "answer"), caller_did=ALICE
        )
        assert not isinstance(resp, dict)  # StreamingResponse, not an error
        assert await _snapshot(mgr.storage, atid) == ("submitted", 2)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("ctx_choice", ["new", "own_other"])
    async def test_owner_with_different_context_refused(
        self, backend_manager, ctx_choice
    ):
        mgr = backend_manager
        actx, atid = await _alice_task(mgr)
        before = await _snapshot(mgr.storage, atid)

        other_ctx = uuid4()
        if ctx_choice == "own_other":
            r = await mgr.send_message(
                _send_request(uuid4(), other_ctx, uuid4()), caller_did=ALICE
            )
            assert "result" in r

        resp = await mgr.send_message(
            _send_request(uuid4(), other_ctx, atid), caller_did=ALICE
        )
        _assert_no_task_data(resp, atid, actx, OWNER_TEXT)
        assert await _snapshot(mgr.storage, atid) == before

    @pytest.mark.asyncio
    async def test_auth_disabled_continuation_allowed(self, backend_manager):
        """Auth off: owner None everywhere, so None == None and resume works."""
        mgr = backend_manager
        ctx, tid = uuid4(), uuid4()
        await mgr.send_message(_send_request(uuid4(), ctx, tid), caller_did=None)
        await mgr.storage.update_task(tid, state="input-required")

        resp = await mgr.send_message(
            _send_request(uuid4(), ctx, tid, "answer"), caller_did=None
        )
        assert "result" in resp
        assert len(resp["result"]["history"]) == 2
        assert await _snapshot(mgr.storage, tid) == ("submitted", 2)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("same_ctx", [True, False])
    async def test_unowned_task_refused_for_authenticated_caller(
        self, backend_manager, same_ctx
    ):
        """A task stored with owner None is not continuable by an
        authenticated caller, consistent with get_task."""
        mgr = backend_manager
        ctx, tid = uuid4(), uuid4()
        await mgr.send_message(
            _send_request(uuid4(), ctx, tid, OWNER_TEXT), caller_did=None
        )
        await mgr.storage.update_task(tid, state="input-required")
        before = await _snapshot(mgr.storage, tid)

        resp = await mgr.send_message(
            _send_request(uuid4(), ctx if same_ctx else uuid4(), tid),
            caller_did=ALICE,
        )
        _assert_no_task_data(resp, tid, ctx, OWNER_TEXT)
        assert await _snapshot(mgr.storage, tid) == before

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", ["send", "stream"])
    async def test_other_owners_terminal_task_not_found(self, backend_manager, method):
        """Same bare not-found as a live task: no state or 'terminal' hint."""
        mgr = backend_manager
        actx, atid = await _alice_task(mgr, state="completed")

        build = _send_request if method == "send" else _stream_request
        handler = mgr.send_message if method == "send" else mgr.stream_message
        resp = await handler(build(uuid4(), uuid4(), atid), caller_did=BOB)

        _assert_no_task_data(resp, atid, actx, OWNER_TEXT, "completed", "terminal")
        assert await _snapshot(mgr.storage, atid) == ("completed", 1)

    @staticmethod
    async def _continue_during_other_write(storage, monkeypatch, actx, atid, sql):
        """Continue Alice's task; right after submit_task's first read, start
        ``sql`` (a list of (statement, params)) in another transaction.

        Waits up to a second for that transaction before letting
        submit_task go on: with no row lock it finishes inside the window,
        with one it waits until submit_task commits. Returns submit_task's
        result or the exception it raised."""
        from sqlalchemy import text

        engine = storage._engine
        assert engine is not None
        real_session = storage._get_session_with_schema
        writer: asyncio.Task | None = None

        async def other_transaction():
            async with engine.begin() as conn:
                for statement, params in sql:
                    await conn.execute(text(statement), params)

        @asynccontextmanager
        async def session_with_concurrent_write():
            async with real_session() as session:
                real_execute = session.execute

                async def execute(stmt, *args, **kwargs):
                    nonlocal writer
                    result = await real_execute(stmt, *args, **kwargs)
                    if writer is None:
                        writer = asyncio.ensure_future(other_transaction())
                        await asyncio.wait({writer}, timeout=1.0)
                    return result

                session.execute = execute
                yield session

        # A nested context restores only this patch on exit; the autouse
        # DNS guard on the outer monkeypatch stays in place.
        with monkeypatch.context() as patch_session:
            patch_session.setattr(
                storage, "_get_session_with_schema", session_with_concurrent_write
            )
            try:
                outcome = await storage.submit_task(
                    actx,
                    _send_request(uuid4(), actx, atid, "late")["params"]["message"],
                    caller_did=ALICE,
                )
            except Exception as exc:
                outcome = exc
        assert storage._get_session_with_schema == real_session
        assert socket.getaddrinfo.__name__ == "guarded"
        assert writer is not None
        await asyncio.wait_for(writer, timeout=10)
        return outcome

    @pytest.mark.asyncio
    async def test_concurrent_completion_is_not_undone(
        self, backend_manager, monkeypatch
    ):
        """The worker completing the task at the same moment must end with
        the task completed, never reset to submitted by the continuation."""
        storage = backend_manager.storage
        if isinstance(storage, InMemoryStorage):
            pytest.skip("in-memory submit_task has no await between read and write")
        actx, atid = await _alice_task(backend_manager, state="working")

        outcome = await self._continue_during_other_write(
            storage,
            monkeypatch,
            actx,
            atid,
            [
                (
                    f'UPDATE "{storage.schema_name}".tasks '
                    "SET state = 'completed' WHERE id = :id",
                    {"id": atid},
                )
            ],
        )

        # The row lock orders the completion after the continuation commits.
        assert not isinstance(outcome, Exception), outcome
        assert outcome["status"]["state"] == "submitted"
        assert await _snapshot(storage, atid) == ("completed", 2)

    @pytest.mark.asyncio
    async def test_continuation_never_appends_to_a_replaced_task(
        self, backend_manager, monkeypatch
    ):
        """If the task is deleted and its id re-created by another owner
        while the continuation is in flight, the new row is left alone."""
        storage = backend_manager.storage
        if isinstance(storage, InMemoryStorage):
            pytest.skip("in-memory submit_task has no await between read and write")
        actx, atid = await _alice_task(backend_manager, state="input-required")
        schema = storage.schema_name
        bctx = uuid4()
        bob_history = json.dumps(
            [
                {
                    "kind": "message",
                    "role": "user",
                    "parts": [{"kind": "text", "text": "bob-msg"}],
                }
            ]
        )

        outcome = await self._continue_during_other_write(
            storage,
            monkeypatch,
            actx,
            atid,
            [
                (f'DELETE FROM "{schema}".tasks WHERE id = :id', {"id": atid}),
                (
                    f'INSERT INTO "{schema}".contexts (id, owner_did) '
                    "VALUES (:ctx, :owner)",
                    {"ctx": bctx, "owner": BOB},
                ),
                (
                    f'INSERT INTO "{schema}".tasks (id, context_id, owner_did, '
                    "kind, state, state_timestamp, history) VALUES (:id, :ctx, "
                    ":owner, 'task', 'input-required', now(), CAST(:h AS jsonb))",
                    {"id": atid, "ctx": bctx, "owner": BOB, "h": bob_history},
                ),
            ],
        )

        assert not isinstance(outcome, Exception), outcome
        assert await storage.get_task_owner(atid) == BOB
        replaced = await storage.load_task(atid)
        assert replaced["context_id"] == bctx
        assert replaced["status"]["state"] == "input-required"
        assert "late" not in json.dumps(replaced["history"], default=str)
        assert len(replaced["history"]) == 1


class TestLoadTaskWithOwner:
    """The combined read returns the task and owner of one row."""

    @pytest.mark.asyncio
    async def test_returns_task_and_owner(self, backend_manager):
        mgr = backend_manager
        _, atid = await _alice_task(mgr, state="completed")
        loaded = await mgr.storage.load_task_with_owner(atid)
        assert loaded is not None
        task, owner = loaded
        assert task["id"] == atid
        assert owner == ALICE
        assert await mgr.storage.load_task_with_owner(uuid4()) is None


class TestReferenceTaskOwnership:
    """reference_task_ids may only name the caller's own tasks; the worker
    only folds in history from tasks with the same owner."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("ref_state", ["input-required", "completed"])
    @pytest.mark.parametrize("method", ["send", "stream"])
    async def test_reference_to_other_owners_task_refused(
        self, backend_manager, ref_state, method
    ):
        mgr = backend_manager
        actx, atid = await _alice_task(mgr, state=ref_state)
        bctx, btid = uuid4(), uuid4()

        build = _send_request if method == "send" else _stream_request
        handler = mgr.send_message if method == "send" else mgr.stream_message
        resp = await handler(
            _with_references(build(uuid4(), bctx, btid), atid), caller_did=BOB
        )

        _assert_no_task_data(resp, atid, actx, OWNER_TEXT)
        assert await mgr.storage.load_task(btid) is None
        assert await mgr.storage.get_context_owner(bctx) is None
        assert await _snapshot(mgr.storage, atid) == (ref_state, 1)

    @pytest.mark.asyncio
    async def test_reference_check_applies_to_continuation(self, backend_manager):
        mgr = backend_manager
        actx, atid = await _alice_task(mgr)
        bctx, btid = uuid4(), uuid4()
        await mgr.send_message(_send_request(uuid4(), bctx, btid), caller_did=BOB)
        await mgr.storage.update_task(btid, state="input-required")

        resp = await mgr.send_message(
            _with_references(_send_request(uuid4(), bctx, btid), atid),
            caller_did=BOB,
        )
        _assert_no_task_data(resp, atid, actx, OWNER_TEXT)
        assert await _snapshot(mgr.storage, btid) == ("input-required", 1)

    @pytest.mark.asyncio
    async def test_reference_to_unowned_task_refused_for_authenticated_caller(
        self, backend_manager
    ):
        mgr = backend_manager
        nctx, ntid = uuid4(), uuid4()
        await mgr.send_message(
            _send_request(uuid4(), nctx, ntid, OWNER_TEXT), caller_did=None
        )
        resp = await mgr.send_message(
            _with_references(_send_request(uuid4(), uuid4(), uuid4()), ntid),
            caller_did=ALICE,
        )
        _assert_no_task_data(resp, ntid, nctx, OWNER_TEXT)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("caller", [ALICE, None])
    async def test_reference_to_own_task_accepted(self, backend_manager, caller):
        mgr = backend_manager
        ctx, ref_tid = uuid4(), uuid4()
        await mgr.send_message(_send_request(uuid4(), ctx, ref_tid), caller_did=caller)
        await mgr.storage.update_task(ref_tid, state="completed")

        new_tid = uuid4()
        resp = await mgr.send_message(
            _with_references(_send_request(uuid4(), ctx, new_tid), ref_tid),
            caller_did=caller,
        )
        assert "result" in resp
        assert resp["result"]["id"] == new_tid

    @pytest.mark.asyncio
    async def test_reference_to_unused_id_accepted(self, backend_manager):
        """An id that names no task has no history to expose; accepted as
        before. The worker re-checks ownership if such a task appears later."""
        mgr = backend_manager
        tid = uuid4()
        resp = await mgr.send_message(
            _with_references(_send_request(uuid4(), uuid4(), tid), uuid4()),
            caller_did=ALICE,
        )
        assert "result" in resp
        assert resp["result"]["id"] == tid

    @pytest.mark.asyncio
    async def test_worker_skips_reference_with_different_owner(
        self, backend_manager, monkeypatch
    ):
        """Rows stored before the submit-time check (or whose referenced id
        was claimed by someone else afterwards) must not feed another
        owner's history to the agent."""
        mgr = backend_manager
        actx, atid = await _alice_task(mgr, state="completed")
        bctx, btid = uuid4(), uuid4()
        await mgr.send_message(
            _send_request(uuid4(), bctx, btid, "bob-question"), caller_did=BOB
        )
        stored = await mgr.storage.load_task(btid)
        stored["history"][0]["reference_task_ids"] = [atid]

        warnings = []
        monkeypatch.setattr(
            manifest_worker_module.logger,
            "warning",
            lambda *args, **kwargs: warnings.append((args, kwargs)),
        )
        worker = ManifestWorker(
            scheduler=mgr.scheduler,
            storage=mgr.storage,
            manifest=cast(Any, MockManifest()),
        )
        history = await worker._build_complete_message_history(stored)

        blob = json.dumps(history, default=str)
        assert OWNER_TEXT not in blob
        assert "bob-question" in blob
        assert len(warnings) == 1
        assert OWNER_TEXT not in json.dumps(warnings, default=str)

    @pytest.mark.asyncio
    async def test_worker_loads_same_owner_reference(self, backend_manager):
        mgr = backend_manager
        actx, atid = await _alice_task(mgr, state="completed")
        tid = uuid4()
        await mgr.send_message(
            _with_references(_send_request(uuid4(), actx, tid, "next"), atid),
            caller_did=ALICE,
        )
        task = await mgr.storage.load_task(tid)
        worker = ManifestWorker(
            scheduler=mgr.scheduler,
            storage=mgr.storage,
            manifest=cast(Any, MockManifest()),
        )
        history = await worker._build_complete_message_history(task)
        blob = json.dumps(history, default=str)
        assert OWNER_TEXT in blob
        assert "next" in blob


class TestReferenceTaskLimits:
    """reference_task_ids is capped and de-duplicated before storage is
    touched; the worker loads each referenced task once."""

    @staticmethod
    def _message(context_id, task_id, refs):
        msg = _send_request(uuid4(), context_id, task_id)["params"]["message"]
        msg["reference_task_ids"] = refs
        return msg

    @pytest.mark.asyncio
    @pytest.mark.parametrize("count", [MAX_REFERENCE_TASK_IDS + 1, 40_000])
    async def test_over_limit_refused_cleanly(self, backend_manager, count):
        mgr = backend_manager
        ctx, tid = uuid4(), uuid4()
        refs = [str(uuid4()) for _ in range(count)]
        with pytest.raises(ReferenceLimitError) as exc:
            await mgr.storage.submit_task(
                ctx, self._message(ctx, tid, refs), caller_did=ALICE
            )
        text = str(exc.value)
        assert str(MAX_REFERENCE_TASK_IDS) in text
        for marker in ("SELECT", "WHERE", "sqlalchemy", "asyncpg", "relation"):
            assert marker not in text
        assert await mgr.storage.load_task(tid) is None
        assert await mgr.storage.get_context_owner(ctx) is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad", ["not-a-uuid", 12345])
    async def test_over_limit_with_malformed_entry_gets_limit_error(
        self, backend_manager, bad
    ):
        """The raw list is counted before any entry is parsed, so both
        backends give the limit error, not a parse error, for this input."""
        mgr = backend_manager
        ctx, tid = uuid4(), uuid4()
        refs = [str(uuid4()) for _ in range(MAX_REFERENCE_TASK_IDS)] + [bad]
        with pytest.raises(ReferenceLimitError):
            await mgr.storage.submit_task(
                ctx, self._message(ctx, tid, refs), caller_did=ALICE
            )
        assert await mgr.storage.load_task(tid) is None

    @pytest.mark.asyncio
    async def test_duplicates_collapsed_and_limit_counts_raw_list(
        self, backend_manager
    ):
        mgr = backend_manager
        actx, atid = await _alice_task(mgr, state="completed")
        other = uuid4()
        refs = [str(atid)] * (MAX_REFERENCE_TASK_IDS - 1) + [str(other)]

        tid = uuid4()
        task = await mgr.storage.submit_task(
            actx, self._message(actx, tid, refs), caller_did=ALICE
        )
        assert [str(r) for r in task["history"][0]["reference_task_ids"]] == [
            str(atid),
            str(other),
        ]
        stored = await mgr.storage.load_task(tid)
        assert [str(r) for r in stored["history"][0]["reference_task_ids"]] == [
            str(atid),
            str(other),
        ]

    @pytest.mark.asyncio
    async def test_worker_loads_each_reference_once(self, backend_manager, monkeypatch):
        mgr = backend_manager
        actx, atid = await _alice_task(mgr, state="completed")
        tid = uuid4()
        await mgr.send_message(
            _send_request(uuid4(), actx, tid, "next"), caller_did=ALICE
        )
        stored = await mgr.storage.load_task(tid)
        # A row stored before de-duplication existed.
        stored["history"][0]["reference_task_ids"] = [atid, str(atid), atid]
        worker = ManifestWorker(
            scheduler=mgr.scheduler,
            storage=mgr.storage,
            manifest=cast(Any, MockManifest()),
        )
        real_load = mgr.storage.load_task_with_owner
        loaded = []

        async def load_spy(task_id, *args, **kwargs):
            loaded.append(task_id)
            return await real_load(task_id, *args, **kwargs)

        monkeypatch.setattr(mgr.storage, "load_task_with_owner", load_spy)
        history = await worker._build_complete_message_history(stored)
        assert json.dumps(history, default=str).count(OWNER_TEXT) == 1
        assert [str(t) for t in loaded].count(str(atid)) == 1

    @pytest.mark.asyncio
    async def test_worker_ignores_references_when_task_is_gone(self, backend_manager):
        """With auth off every owner is None; a current task that no longer
        exists must not be treated as a None owner."""
        mgr = backend_manager
        ctx, ref_tid = uuid4(), uuid4()
        await mgr.send_message(
            _send_request(uuid4(), ctx, ref_tid, OWNER_TEXT), caller_did=None
        )
        vanished = {
            "id": uuid4(),
            "context_id": ctx,
            "kind": "task",
            "status": {"state": "submitted"},
            "history": [
                {
                    "message_id": uuid4(),
                    "role": "user",
                    "kind": "message",
                    "parts": [{"kind": "text", "text": "orphan"}],
                    "reference_task_ids": [ref_tid],
                }
            ],
        }
        worker = ManifestWorker(
            scheduler=mgr.scheduler,
            storage=mgr.storage,
            manifest=cast(Any, MockManifest()),
        )
        history = await worker._build_complete_message_history(cast(Any, vanished))
        blob = json.dumps(history, default=str)
        assert OWNER_TEXT not in blob
        assert "orphan" in blob


class TestOwnershipWithRunningWorker:
    """The same rules with a real ManifestWorker executing tasks."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("backend", WORKER_BACKENDS)
    async def test_input_required_resume_flow(self, backend):
        async with _running_manager(backend) as (mgr, manifest):
            await self._input_required_resume_flow(mgr, manifest)

    @staticmethod
    async def _input_required_resume_flow(mgr, manifest):
        ctx, tid = uuid4(), uuid4()
        resp = await mgr.send_message(
            _send_request(uuid4(), ctx, tid, f"ask: {OWNER_TEXT}"), caller_did=ALICE
        )
        assert "result" in resp
        await _wait_for_state(mgr.storage, tid, "input-required")
        assert len(manifest.inputs) == 1

        # Another caller cannot resume it, from any context.
        for bctx in (ctx, uuid4()):
            refused = await mgr.send_message(
                _send_request(uuid4(), bctx, tid, "other caller"), caller_did=BOB
            )
            _assert_no_task_data(refused, tid, ctx, OWNER_TEXT)
        await anyio.sleep(0.05)
        assert len(manifest.inputs) == 1
        assert (await mgr.storage.load_task(tid))["status"]["state"] == (
            "input-required"
        )

        # The owner resumes it and the agent runs again to completion.
        resp = await mgr.send_message(
            _send_request(uuid4(), ctx, tid, "the answer"), caller_did=ALICE
        )
        assert "result" in resp
        done = await _wait_for_state(mgr.storage, tid, "completed")
        assert len(manifest.inputs) == 2
        second_input = json.dumps(manifest.inputs[1], default=str)
        assert "the answer" in second_input
        assert "other caller" not in json.dumps(done, default=str)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("backend", WORKER_BACKENDS)
    async def test_reference_history_reaches_agent_only_for_owner(self, backend):
        async with _running_manager(backend) as (mgr, manifest):
            await self._reference_history_flow(mgr, manifest)

    @staticmethod
    async def _reference_history_flow(mgr, manifest):
        actx, atid = uuid4(), uuid4()
        await mgr.send_message(
            _send_request(uuid4(), actx, atid, OWNER_TEXT), caller_did=ALICE
        )
        await _wait_for_state(mgr.storage, atid, "completed")

        # The owner's follow-up gets the referenced history.
        tid = uuid4()
        await mgr.send_message(
            _with_references(_send_request(uuid4(), actx, tid, "follow-up"), atid),
            caller_did=ALICE,
        )
        await _wait_for_state(mgr.storage, tid, "completed")
        assert OWNER_TEXT in json.dumps(manifest.inputs[-1], default=str)
        runs = len(manifest.inputs)

        # Another caller's reference is refused before the agent runs.
        resp = await mgr.send_message(
            _with_references(_send_request(uuid4(), uuid4(), uuid4()), atid),
            caller_did=BOB,
        )
        _assert_no_task_data(resp, atid, actx, OWNER_TEXT)
        await anyio.sleep(0.05)
        assert len(manifest.inputs) == runs


class TestClearContextReturnsDeletedTasks:
    """clear_context reports the tasks it deleted, so callers clean up exactly
    those (webhooks included) rather than a listing taken earlier."""

    @pytest.mark.asyncio
    async def test_returns_every_deleted_task_id(self, backend_manager):
        mgr = backend_manager
        ctx, first, second = uuid4(), uuid4(), uuid4()
        for tid in (first, second):
            resp = await mgr.send_message(
                _send_request(uuid4(), ctx, tid), caller_did=ALICE
            )
            assert "result" in resp
            await mgr.storage.update_task(tid, state="completed")

        deleted = await mgr.storage.clear_context(ctx)

        assert sorted(deleted, key=str) == sorted([first, second], key=str)
        assert await mgr.storage.load_task(first) is None
        assert await mgr.storage.load_task(second) is None

    @pytest.mark.asyncio
    async def test_postgres_task_added_during_clear_is_returned(self):
        """A task committed into the context while the clear runs is either
        kept out of the clear or returned by it, never removed unreported.

        The second session inserts a task and holds its transaction open, so
        the clear starts while the insert is uncommitted. Without the context
        row lock, the clear's task DELETE skips that row and the context
        DELETE then cascade-removes it after the commit.
        """
        from sqlalchemy import insert, select

        from bindu.server.storage.schema import tasks_table

        async with _storage_for("postgres") as storage:
            mgr = TaskManager(
                scheduler=InMemoryScheduler(), storage=storage, manifest=None
            )
            async with mgr:
                ctx, first, late = uuid4(), uuid4(), uuid4()
                resp = await mgr.send_message(
                    _send_request(uuid4(), ctx, first), caller_did=ALICE
                )
                assert "result" in resp

                async with storage._get_session_with_schema() as session:
                    async with session.begin():
                        row = (
                            (
                                await session.execute(
                                    select(tasks_table).where(tasks_table.c.id == first)
                                )
                            )
                            .mappings()
                            .one()
                        )
                        await session.execute(
                            insert(tasks_table).values({**row, "id": late})
                        )
                        clearing = asyncio.create_task(storage.clear_context(ctx))
                        # Give the clear time to reach the database. If it
                        # hasn't by the commit, it just sees the committed row.
                        await asyncio.sleep(0.3)

                deleted = await asyncio.wait_for(clearing, timeout=10)

        assert sorted(deleted, key=str) == sorted([first, late], key=str)
