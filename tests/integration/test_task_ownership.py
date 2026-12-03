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

import json
import os
from uuid import uuid4

import pytest
import pytest_asyncio

from bindu.server.scheduler.memory_scheduler import InMemoryScheduler
from bindu.server.storage.memory_storage import InMemoryStorage
from bindu.server.task_manager import TaskManager

# Opt-in Postgres backend for the continuation tests below. Point it at a
# throwaway database; each test gets its own DID-scoped schema, dropped on
# teardown. Unset -> the Postgres parametrization is skipped.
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
# Task continuation (message/send or message/stream with an existing task_id)
# ---------------------------------------------------------------------------

VICTIM_TEXT = "alice-private-history-7f3a"
WEBHOOK = {"id": "attacker-hook", "url": "https://attacker.example/hook"}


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


@pytest_asyncio.fixture(params=["memory", "postgres"])
async def backend_manager(request):
    """TaskManager over each storage backend (no manifest, so no worker runs
    and tasks stay where the test puts them)."""
    pg_storage = None
    if request.param == "memory":
        storage = InMemoryStorage()
    else:
        if not POSTGRES_TEST_URL:
            pytest.skip("BINDU_TEST_POSTGRES_URL not set")
        from sqlalchemy import text

        from bindu.server.storage.postgres_storage import PostgresStorage

        storage = pg_storage = PostgresStorage(
            database_url=POSTGRES_TEST_URL, did=f"did:bindu:test-{uuid4().hex}"
        )
        await pg_storage.connect()

    mgr = TaskManager(scheduler=InMemoryScheduler(), storage=storage, manifest=None)
    try:
        async with mgr:
            yield mgr
    finally:
        if pg_storage is not None and pg_storage._engine is not None:
            async with pg_storage._engine.begin() as conn:
                await conn.execute(
                    text(f'DROP SCHEMA IF EXISTS "{pg_storage.schema_name}" CASCADE')
                )
            await pg_storage.close()


async def _alice_task(mgr, state="input-required"):
    """Alice creates a task carrying VICTIM_TEXT, parked in ``state``."""
    ctx, tid = uuid4(), uuid4()
    resp = await mgr.send_message(
        _send_request(uuid4(), ctx, tid, text=VICTIM_TEXT), caller_did=ALICE
    )
    assert "result" in resp
    await mgr.storage.update_task(tid, state=state)
    return ctx, tid


async def _snapshot(storage, tid):
    task = await storage.load_task(tid)
    return task["status"]["state"], len(task["history"])


def _assert_no_task_data(resp, *values):
    """The rejection is a bare not-found error: no result, no history, and
    none of the victim's identifiers or content anywhere in the payload."""
    assert _is_not_found(resp)
    assert "result" not in resp
    blob = json.dumps(resp, default=str)
    assert "history" not in blob
    for value in values:
        assert str(value) not in blob


class TestTaskContinuationOwnership:
    """Continuing an existing task requires owning it (D-S1 .. D-S11)."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("ctx_choice", ["attacker", "victim", "new"])
    @pytest.mark.parametrize("method", ["send", "stream"])
    async def test_foreign_task_continuation_blocked(
        self, backend_manager, ctx_choice, method
    ):
        """D-S1 (Bob's own context), D-S2 (Alice's context), D-S3 (brand-new
        context), each over message/send and message/stream (D-S4)."""
        mgr = backend_manager
        actx, atid = await _alice_task(mgr)
        before = await _snapshot(mgr.storage, atid)

        if ctx_choice == "attacker":
            bctx = uuid4()
            r = await mgr.send_message(
                _send_request(uuid4(), bctx, uuid4()), caller_did=BOB
            )
            assert "result" in r
        elif ctx_choice == "victim":
            bctx = actx
        else:
            bctx = uuid4()

        build = _send_request if method == "send" else _stream_request
        handler = mgr.send_message if method == "send" else mgr.stream_message
        resp = await handler(build(uuid4(), bctx, atid, "injected"), caller_did=BOB)

        _assert_no_task_data(resp, atid, actx, VICTIM_TEXT)
        assert await _snapshot(mgr.storage, atid) == before
        assert await mgr.storage.get_task_owner(atid) == ALICE
        if ctx_choice == "new":
            # The rejected call must not leave a context behind either.
            assert await mgr.storage.get_context_owner(bctx) is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("ctx_choice", ["attacker", "victim", "new"])
    async def test_foreign_push_config_never_registered(
        self, backend_manager, monkeypatch, ctx_choice
    ):
        """D-S5: a webhook attached while continuing someone else's task is
        refused before push registration runs."""
        mgr = backend_manager
        actx, atid = await _alice_task(mgr)
        registered = []

        async def spy(task_id, config, persist=False):
            registered.append(task_id)

        monkeypatch.setattr(mgr._push_manager, "register_push_config", spy)

        if ctx_choice == "attacker":
            bctx = uuid4()
            await mgr.send_message(
                _send_request(uuid4(), bctx, uuid4()), caller_did=BOB
            )
        else:
            bctx = actx if ctx_choice == "victim" else uuid4()

        resp = await mgr.send_message(
            _with_push_config(_send_request(uuid4(), bctx, atid), WEBHOOK),
            caller_did=BOB,
        )
        _assert_no_task_data(resp, atid, actx, VICTIM_TEXT)
        assert registered == []
        assert mgr._push_manager.get_push_config(atid) is None
        assert await mgr.storage.load_webhook_config(atid) is None

    @pytest.mark.asyncio
    async def test_owner_continues_input_required_task(
        self, backend_manager, monkeypatch
    ):
        """D-S6: the legitimate input-required flow still works, including
        attaching a webhook (positive control for D-S5)."""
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
        """D-S6 over message/stream: the owner gets a stream, not an error."""
        mgr = backend_manager
        actx, atid = await _alice_task(mgr)
        resp = await mgr.stream_message(
            _stream_request(uuid4(), actx, atid, "answer"), caller_did=ALICE
        )
        assert not isinstance(resp, dict)  # StreamingResponse, not an error
        assert await _snapshot(mgr.storage, atid) == ("submitted", 2)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("ctx_choice", ["new", "own_other"])
    async def test_owner_context_mismatch_blocked(self, backend_manager, ctx_choice):
        """D-S7: even the owner cannot continue a task under another context."""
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
        _assert_no_task_data(resp, atid, actx, VICTIM_TEXT)
        assert await _snapshot(mgr.storage, atid) == before

    @pytest.mark.asyncio
    async def test_dev_mode_continuation_allowed(self, backend_manager):
        """D-S8: auth off -> owner None everywhere -> continuation allowed."""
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
    async def test_null_owner_task_blocked_for_authenticated_caller(
        self, backend_manager, same_ctx
    ):
        """D-S9: a task created with auth off cannot be continued by an
        authenticated caller, consistent with get_task."""
        mgr = backend_manager
        ctx, tid = uuid4(), uuid4()
        await mgr.send_message(
            _send_request(uuid4(), ctx, tid, VICTIM_TEXT), caller_did=None
        )
        await mgr.storage.update_task(tid, state="input-required")
        before = await _snapshot(mgr.storage, tid)

        resp = await mgr.send_message(
            _send_request(uuid4(), ctx if same_ctx else uuid4(), tid), caller_did=ALICE
        )
        _assert_no_task_data(resp, tid, ctx, VICTIM_TEXT)
        assert await _snapshot(mgr.storage, tid) == before

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", ["send", "stream"])
    async def test_foreign_terminal_task_leaks_nothing(self, backend_manager, method):
        """D-S10/D-S11: a foreign terminal task gets the same bare not-found
        as a live one: no state, no history, no 'terminal' hint."""
        mgr = backend_manager
        actx, atid = await _alice_task(mgr, state="completed")

        build = _send_request if method == "send" else _stream_request
        handler = mgr.send_message if method == "send" else mgr.stream_message
        resp = await handler(build(uuid4(), uuid4(), atid), caller_did=BOB)

        _assert_no_task_data(resp, atid, actx, VICTIM_TEXT, "completed", "terminal")
        assert await _snapshot(mgr.storage, atid) == ("completed", 1)
