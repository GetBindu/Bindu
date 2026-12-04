"""Minimal tests for message handler utilities."""

import json
import copy
from typing import Any
from unittest.mock import AsyncMock, Mock, patch
import pytest
from datetime import datetime, timezone
from typing import cast
from uuid import UUID, uuid4

from bindu.common.protocol.types import Task
from bindu.server.errors import MalformedContextIdError
from bindu.settings import app_settings
from bindu.server.handlers.message_handlers import (
    STORAGE_REJECTED_MESSAGE,
    MessageHandlers,
)
from bindu.server.storage.memory_storage import InMemoryStorage
from bindu.server.notifications.push_manager import PushNotificationManager
from bindu.utils.notifications import (
    INVALID_PUSH_CONFIG_MESSAGE,
    WEBHOOK_BUSY_MESSAGE,
    WebhookBusyError,
)


class TestMessageHandlers:
    """Test message handler functionality."""

    @pytest.mark.asyncio
    async def test_handle_stream_error_loads_task(self):
        """Test stream error handler loads task."""
        mock_storage = AsyncMock()
        mock_task = {
            "id": "task123",
            "status": {
                "state": "running",
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        }
        mock_storage.load_task.return_value = mock_task

        handler = MessageHandlers(scheduler=Mock(), storage=mock_storage)

        task = cast(Task, {"id": "task123"})
        error = Exception("Test error")
        terminal_states = frozenset(["completed", "failed", "canceled"])

        result = await handler._handle_stream_error(
            task,
            "ctx1",
            error,
            terminal_states,
        )

        assert "kind" in result
        assert result["kind"] == "status-update"
        assert result["task_id"] == "task123"
        mock_storage.load_task.assert_called()

    @pytest.mark.asyncio
    async def test_handle_stream_error_updates_failed_state(self):
        """Test stream error handler updates task to failed."""
        mock_storage = AsyncMock()
        mock_task = {
            "id": "task123",
            "status": {
                "state": "running",
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        }
        updated_task = {
            "id": "task123",
            "status": {
                "state": "failed",
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        }
        mock_storage.load_task.return_value = mock_task
        mock_storage.update_task.return_value = updated_task

        handler = MessageHandlers(scheduler=Mock(), storage=mock_storage)

        task = cast(Task, {"id": "task123"})
        error = Exception("Test error")
        terminal_states = frozenset(["completed", "failed", "canceled"])

        result = await handler._handle_stream_error(
            task, "ctx1", error, terminal_states
        )

        assert result["status"]["state"] == "failed"
        assert result["final"] is True
        mock_storage.update_task.assert_called_once_with(
            "task123",
            state="failed",
            expected_states=app_settings.agent.non_terminal_states,
        )

    @pytest.mark.asyncio
    async def test_handle_stream_error_handles_load_failure(self):
        """Test stream error handler when task load fails."""
        mock_storage = AsyncMock()
        mock_storage.load_task.side_effect = Exception("Load failed")

        handler = MessageHandlers(scheduler=Mock(), storage=mock_storage)

        task = cast(Task, {"id": "task123"})
        error = Exception("Test error")
        terminal_states = frozenset(["completed", "failed", "canceled"])

        result = await handler._handle_stream_error(
            task, "ctx1", error, terminal_states
        )

        assert "kind" in result
        assert result["status"]["state"] == "failed"

    @pytest.mark.asyncio
    async def test_submit_and_schedule_task_basic(self):
        """Test basic task submission and scheduling."""
        mock_storage = AsyncMock()
        mock_scheduler = AsyncMock()
        task_id = uuid4()
        context_id = uuid4()

        mock_task = {
            "id": task_id,
            "context_id": context_id,
            "status": {
                "state": "pending",
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        }
        mock_storage.submit_task.return_value = mock_task

        handler = MessageHandlers(
            scheduler=mock_scheduler,
            storage=mock_storage,
            context_id_parser=lambda x: context_id,
        )

        request_params = {"message": {"content": "test", "context_id": str(context_id)}}

        result_task, result_ctx = await handler._submit_and_schedule_task(
            request_params
        )

        assert result_task["id"] == task_id
        assert result_ctx == context_id
        mock_storage.submit_task.assert_called_once()
        mock_scheduler.run_task.assert_called_once()

    @pytest.mark.asyncio
    async def test_submit_and_schedule_task_with_history_length(self):
        """Test task submission with history_length config."""
        mock_storage = AsyncMock()
        mock_scheduler = AsyncMock()
        task_id = uuid4()
        context_id = uuid4()

        mock_task = {
            "id": task_id,
            "context_id": context_id,
            "status": {
                "state": "pending",
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        }
        mock_storage.submit_task.return_value = mock_task

        handler = MessageHandlers(
            scheduler=mock_scheduler,
            storage=mock_storage,
            context_id_parser=lambda x: context_id,
        )

        request_params = {
            "message": {"content": "test", "context_id": str(context_id)},
            "configuration": {"history_length": 10},
        }

        await handler._submit_and_schedule_task(request_params)

        call_args = mock_scheduler.run_task.call_args[0][0]
        assert call_args["history_length"] == 10

    @pytest.mark.asyncio
    async def test_submit_and_schedule_task_with_push_config(self):
        """Test task submission with push notification config."""
        mock_storage = AsyncMock()
        mock_scheduler = AsyncMock()
        mock_push_manager = AsyncMock()
        mock_push_manager.is_push_supported = Mock(return_value=True)
        task_id = uuid4()
        context_id = uuid4()

        mock_task = {
            "id": task_id,
            "context_id": context_id,
            "status": {
                "state": "pending",
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        }
        mock_storage.submit_task.return_value = mock_task

        handler = MessageHandlers(
            scheduler=mock_scheduler,
            storage=mock_storage,
            context_id_parser=lambda x: context_id,
            push_manager=mock_push_manager,
        )

        push_config = {"url": "https://example.com/webhook"}
        request_params = {
            "message": {"content": "test", "context_id": str(context_id)},
            "configuration": {
                "push_notification_config": push_config,
                "long_running": True,
            },
        }

        await handler._submit_and_schedule_task(request_params)

        # Registration gets the config validate_push_config returned (marked
        # as checked), not the raw request dict.
        mock_push_manager.validate_push_config.assert_awaited_once_with(
            push_config, caller=None
        )
        mock_push_manager.register_push_config.assert_called_once_with(
            task_id,
            mock_push_manager.validate_push_config.return_value,
            persist=True,
        )

    @staticmethod
    def _handler_with_real_push_manager(push_enabled: bool):
        """Build a handler wired to a real PushNotificationManager."""
        mock_storage = AsyncMock()
        task_id = uuid4()
        context_id = uuid4()
        mock_storage.submit_task.return_value = {
            "id": task_id,
            "context_id": context_id,
            "status": {
                "state": "pending",
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        }
        manifest = Mock()
        manifest.capabilities = {"push_notifications": push_enabled}
        push_manager = PushNotificationManager(manifest=manifest, storage=mock_storage)
        handler = MessageHandlers(
            scheduler=AsyncMock(),
            storage=mock_storage,
            context_id_parser=lambda x: context_id,
            push_manager=push_manager,
        )
        request_params = {
            "message": {"content": "test", "context_id": str(context_id)},
            "configuration": {
                "push_notification_config": {
                    "id": uuid4(),
                    "url": "http://hooks.example/hook",
                },
                "long_running": True,
            },
        }
        return handler, push_manager, mock_storage, request_params, task_id

    @pytest.mark.asyncio
    async def test_push_config_ignored_when_push_disabled(self):
        """Push capability off: no DNS lookup, nothing stored, warning logged."""
        handler, push_manager, storage, request_params, task_id = (
            self._handler_with_real_push_manager(push_enabled=False)
        )

        with (
            patch("socket.getaddrinfo") as mock_getaddrinfo,
            patch("bindu.server.notifications.push_manager.logger") as mock_logger,
        ):
            task, _ = await handler._submit_and_schedule_task(request_params)

        assert task["id"] == task_id
        mock_getaddrinfo.assert_not_called()
        assert push_manager.get_push_config(task_id) is None
        storage.save_webhook_config.assert_not_called()
        mock_logger.warning.assert_called_once()
        assert "push notifications are disabled" in mock_logger.warning.call_args[0][0]
        # The send itself still goes through; the client just has to poll.
        handler.scheduler.run_task.assert_called_once()

    @pytest.mark.asyncio
    async def test_push_config_registered_when_push_enabled(self):
        """Push capability on: the config is validated and stored as before."""
        handler, push_manager, storage, request_params, task_id = (
            self._handler_with_real_push_manager(push_enabled=True)
        )

        with patch(
            "socket.getaddrinfo",
            return_value=[("", "", "", "", ("93.184.216.34", 0))],
        ) as mock_getaddrinfo:
            await handler._submit_and_schedule_task(request_params)

        # Checked once, before the task is stored; registration reuses it.
        assert mock_getaddrinfo.call_count == 1
        assert push_manager.get_push_config(task_id) is not None
        storage.save_webhook_config.assert_called_once()

    @pytest.mark.asyncio
    async def test_submit_and_schedule_task_with_payment_context(self):
        """Test task submission with payment context in metadata."""
        mock_storage = AsyncMock()
        mock_scheduler = AsyncMock()
        task_id = uuid4()
        context_id = uuid4()

        mock_task = {
            "id": task_id,
            "context_id": context_id,
            "status": {
                "state": "pending",
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        }
        mock_storage.submit_task.return_value = mock_task

        handler = MessageHandlers(
            scheduler=mock_scheduler,
            storage=mock_storage,
            context_id_parser=lambda x: context_id,
        )

        payment_ctx = {"session_id": "sess123"}
        request_params = {
            "message": {
                "content": "test",
                "context_id": str(context_id),
                "metadata": {"_payment_context": payment_ctx},
            }
        }

        await handler._submit_and_schedule_task(request_params)

        call_args = mock_scheduler.run_task.call_args[0][0]
        assert call_args["payment_context"] == payment_ctx

    def test_to_jsonable_uuid(self):
        """Test UUID conversion to string."""
        test_uuid = uuid4()
        result = MessageHandlers._to_jsonable(test_uuid)
        assert result == str(test_uuid)

    def test_to_jsonable_dict(self):
        """Test dict with UUID values."""
        test_uuid = uuid4()
        data = {"id": test_uuid, "name": "test"}
        result = MessageHandlers._to_jsonable(data)
        assert result["id"] == str(test_uuid)
        assert result["name"] == "test"

    def test_to_jsonable_list(self):
        """Test list with UUID values."""
        test_uuid = uuid4()
        data = [test_uuid, "test", 123]
        result = MessageHandlers._to_jsonable(data)
        assert result[0] == str(test_uuid)
        assert result[1] == "test"
        assert result[2] == 123

    def test_to_jsonable_nested(self):
        """Test nested structures with UUIDs."""
        test_uuid = uuid4()
        data = {"items": [{"id": test_uuid}]}
        result = MessageHandlers._to_jsonable(data)
        assert result["items"][0]["id"] == str(test_uuid)

    def test_sse_event_formatting(self):
        """Test SSE event formatting."""
        payload = {"kind": "status-update", "task_id": "123"}
        result = MessageHandlers._sse_event(payload)
        assert result.startswith("data: ")
        assert result.endswith("\n\n")
        assert "status-update" in result

    @pytest.mark.asyncio
    async def test_send_message(self):
        """Test send_message RPC method."""
        mock_storage = AsyncMock()
        mock_scheduler = AsyncMock()
        task_id = uuid4()
        context_id = uuid4()

        mock_task = {
            "id": task_id,
            "context_id": context_id,
            "status": {
                "state": "pending",
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        }
        mock_storage.submit_task.return_value = mock_task

        handler = MessageHandlers(
            scheduler=mock_scheduler,
            storage=mock_storage,
            context_id_parser=lambda x: context_id,
        )

        request = {
            "jsonrpc": "2.0",
            "id": "req1",
            "params": {"message": {"content": "test", "context_id": str(context_id)}},
        }

        response = await handler.send_message(request)

        assert response["jsonrpc"] == "2.0"
        assert response["id"] == "req1"
        assert response["result"]["id"] == task_id

    @pytest.mark.asyncio
    async def test_send_message_rpc(self):
        """Test send_message RPC method."""
        mock_scheduler = AsyncMock()
        mock_storage = AsyncMock()

        task_id = uuid4()
        context_id = uuid4()
        mock_task = {
            "id": task_id,
            "context_id": context_id,
            "status": {"state": "pending", "timestamp": "2024-01-01T00:00:00Z"},
        }
        mock_storage.submit_task.return_value = mock_task

        handler = MessageHandlers(
            scheduler=mock_scheduler,
            storage=mock_storage,
            context_id_parser=lambda x: context_id,
        )

        request = {
            "jsonrpc": "2.0",
            "id": "req1",
            "params": {"message": {"content": "test", "context_id": str(context_id)}},
        }

        response = await handler.send_message(request)

        assert response["jsonrpc"] == "2.0"
        assert response["id"] == "req1"
        assert "result" in response

    @pytest.mark.asyncio
    async def test_stream_message_basic(self):
        """Test stream_message basic functionality."""
        mock_scheduler = AsyncMock()
        mock_storage = AsyncMock()

        task_id = uuid4()
        context_id = uuid4()
        mock_task = {
            "id": task_id,
            "context_id": context_id,
            "status": {"state": "completed", "timestamp": "2024-01-01T00:00:00Z"},
            "artifacts": [{"type": "text", "content": "result"}],
        }
        mock_storage.submit_task.return_value = mock_task
        mock_storage.load_task.return_value = mock_task

        handler = MessageHandlers(
            scheduler=mock_scheduler,
            storage=mock_storage,
            context_id_parser=lambda x: context_id,
        )

        request = {
            "jsonrpc": "2.0",
            "id": "req1",
            "params": {"message": {"content": "test", "context_id": str(context_id)}},
        }

        response = handler.stream_message(request)

        assert response is not None

    @pytest.mark.asyncio
    async def test_send_message_returns_invalid_params_on_malformed_context_id(self):
        """Regression: malformed context_id must return JSON-RPC -32602
        instead of silently fabricating a new context (see bug
        `context-id-silent-fallback`)."""

        def parser_that_rejects(value):
            raise MalformedContextIdError(value)

        captured = {}

        def fake_error_response(response_class, request_id, error_class, message, code):
            captured["code"] = code
            captured["message"] = message
            captured["request_id"] = request_id
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": code, "message": message},
            }

        handler = MessageHandlers(
            scheduler=AsyncMock(),
            storage=AsyncMock(),
            context_id_parser=parser_that_rejects,
            error_response_creator=fake_error_response,
        )

        request = {
            "jsonrpc": "2.0",
            "id": "req-bad-ctx",
            "params": {"message": {"content": "hi", "context_id": "not-a-uuid"}},
        }

        response = await handler.send_message(request)

        assert response["error"]["code"] == -32602
        assert "not-a-uuid" in response["error"]["message"]
        assert captured["request_id"] == "req-bad-ctx"


class TestPaymentContextNotStored:
    """_payment_context goes to the scheduler only, never into storage."""

    @staticmethod
    def _copying_storage():
        """InMemoryStorage that deep-copies the message at submit, as a
        database backend effectively does when it serializes the row."""
        import copy

        from bindu.server.storage.memory_storage import InMemoryStorage

        class CopyingStorage(InMemoryStorage):
            async def submit_task(self, context_id, message, caller_did=None):
                return await super().submit_task(
                    context_id, copy.deepcopy(message), caller_did=caller_did
                )

        return CopyingStorage()

    @staticmethod
    def _params(task_id, context_id, payment_ctx):
        return {
            "message": {
                "message_id": str(uuid4()),
                "task_id": str(task_id),
                "context_id": str(context_id),
                "kind": "message",
                "role": "user",
                "parts": [{"kind": "text", "text": "hi"}],
                "metadata": {"_payment_context": payment_ctx, "keep": 1},
            }
        }

    @staticmethod
    def _assert_clean(task):
        for message in task["history"]:
            assert "_payment_context" not in message.get("metadata", {})
        assert "_payment_context" not in json.dumps(MessageHandlers._to_jsonable(task))

    @pytest.mark.asyncio
    async def test_new_task_and_continuation(self):
        storage = self._copying_storage()
        scheduler = AsyncMock()
        handler = MessageHandlers(
            scheduler=scheduler,
            storage=storage,
            context_id_parser=lambda value: UUID(value),
        )
        task_id, context_id = uuid4(), uuid4()

        first_ctx = {"session_id": "first"}
        created, _ = await handler._submit_and_schedule_task(
            self._params(task_id, context_id, first_ctx)
        )
        await storage.update_task(task_id, state="input-required")

        second_ctx = {"session_id": "second"}
        continued, _ = await handler._submit_and_schedule_task(
            self._params(task_id, context_id, second_ctx)
        )

        stored = await storage.load_task(task_id)
        assert stored is not None
        assert len(stored["history"]) == 2
        assert [m["metadata"] for m in stored["history"]] == [{"keep": 1}] * 2
        for task in (created, continued, stored):
            self._assert_clean(task)

        sent = [c.args[0] for c in scheduler.run_task.await_args_list]
        assert [p["payment_context"] for p in sent] == [first_ctx, second_ctx]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("metadata", ["not-a-dict", ["x"]])
    async def test_non_dict_metadata_replaced_before_storage(self, metadata):
        from unittest.mock import patch

        storage = self._copying_storage()
        scheduler = AsyncMock()
        handler = MessageHandlers(
            scheduler=scheduler,
            storage=storage,
            context_id_parser=lambda value: UUID(value),
        )
        task_id, context_id = uuid4(), uuid4()
        params = self._params(task_id, context_id, None)
        params["message"]["metadata"] = metadata

        with patch("bindu.server.handlers.message_handlers.logger") as log:
            task, _ = await handler._submit_and_schedule_task(params)

        log.warning.assert_called_once()
        assert task["history"][0]["metadata"] == {}
        sent = scheduler.run_task.await_args.args[0]
        assert "payment_context" not in sent


class TestReferenceLimitResponse:
    """Too many reference_task_ids is a client error, not a server error."""

    @staticmethod
    def _handler(storage, scheduler):
        def error_response(response_class, request_id, error_class, message, code=None):
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": code, "message": message},
            }

        return MessageHandlers(
            scheduler=scheduler,
            storage=storage,
            context_id_parser=lambda value: UUID(value),
            error_response_creator=error_response,
        )

    @staticmethod
    def _request(count):
        from bindu.server.storage.base import MAX_REFERENCE_TASK_IDS

        ctx = uuid4()
        refs = [str(uuid4()) for _ in range(MAX_REFERENCE_TASK_IDS + count)]
        return {
            "jsonrpc": "2.0",
            "id": "req-refs",
            "params": {
                "message": {
                    "message_id": str(uuid4()),
                    "task_id": str(uuid4()),
                    "context_id": str(ctx),
                    "kind": "message",
                    "role": "user",
                    "parts": [{"kind": "text", "text": "hi"}],
                    "reference_task_ids": refs,
                }
            },
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", ["send_message", "stream_message"])
    async def test_over_limit_returns_invalid_params(self, method):
        from bindu.server.storage.base import MAX_REFERENCE_TASK_IDS
        from bindu.server.storage.memory_storage import InMemoryStorage

        storage = InMemoryStorage()
        scheduler = AsyncMock()
        handler = self._handler(storage, scheduler)

        response = await getattr(handler, method)(self._request(1))

        assert response["id"] == "req-refs"
        assert response["error"]["code"] == -32602
        assert response["error"]["message"] == (
            "Invalid params: reference_task_ids may list at most "
            f"{MAX_REFERENCE_TASK_IDS} tasks."
        )
        scheduler.run_task.assert_not_awaited()
        assert storage.tasks == {}

    @pytest.mark.asyncio
    async def test_at_limit_is_accepted(self):
        from bindu.server.storage.memory_storage import InMemoryStorage

        storage = InMemoryStorage()
        scheduler = AsyncMock()
        handler = self._handler(storage, scheduler)

        response = await handler.send_message(self._request(0))

        assert "error" not in response
        scheduler.run_task.assert_awaited_once()


async def _collect_stream_events(load_task_sequence):
    """Run stream_message against a scripted load_task sequence; return events."""
    task_id = uuid4()
    context_id = uuid4()
    submitted = {
        "id": task_id,
        "context_id": context_id,
        "status": {"state": "submitted", "timestamp": "2024-01-01T00:00:00Z"},
    }
    mock_storage = AsyncMock()
    mock_storage.submit_task.return_value = submitted
    mock_storage.load_task.side_effect = [
        {**submitted, **snapshot} for snapshot in load_task_sequence
    ]

    handler = MessageHandlers(
        scheduler=AsyncMock(),
        storage=mock_storage,
        context_id_parser=lambda x: context_id,
    )
    request = {
        "jsonrpc": "2.0",
        "id": "req1",
        "params": {"message": {"content": "test", "context_id": str(context_id)}},
    }

    response = await handler.stream_message(request)
    events = []
    async for chunk in response.body_iterator:
        text = chunk.decode() if isinstance(chunk, bytes) else chunk
        assert text.startswith("data: ")
        events.append(json.loads(text[len("data: ") :]))
    return events


def _status(state):
    return {"state": state, "timestamp": "2024-01-01T00:00:01Z"}


_REPLY_ARTIFACT = {
    "artifact_id": str(uuid4()),
    "parts": [{"kind": "text", "text": "reply"}],
}


class TestStreamEventOrdering:
    """The `final: true` status-update must be the last event of a stream.

    A2A clients stop reading at `final: true`, so any artifact emitted after it
    is never delivered.
    """

    @staticmethod
    def _kinds(events):
        return [
            (e["kind"], e["status"]["state"])
            if e["kind"] == "status-update"
            else (e["kind"], e["artifact"]["artifact_id"])
            for e in events
        ]

    @pytest.mark.asyncio
    async def test_artifact_precedes_final_status_in_same_poll(self):
        events = await _collect_stream_events(
            [{"status": _status("completed"), "artifacts": [_REPLY_ARTIFACT]}]
        )

        assert self._kinds(events) == [
            ("status-update", "submitted"),
            ("artifact-update", _REPLY_ARTIFACT["artifact_id"]),
            ("status-update", "completed"),
        ]
        assert events[-1]["final"] is True
        assert [e.get("final") for e in events[:-1]] == [False, None]

    @pytest.mark.asyncio
    async def test_working_status_precedes_artifacts_and_final_is_last(self):
        """A non-final status goes out before its poll's artifacts, and an
        artifact seen on an earlier poll is not re-sent."""
        events = await _collect_stream_events(
            [
                {"status": _status("working"), "artifacts": [_REPLY_ARTIFACT]},
                {"status": _status("completed"), "artifacts": [_REPLY_ARTIFACT]},
            ]
        )

        assert self._kinds(events) == [
            ("status-update", "submitted"),
            ("status-update", "working"),
            ("artifact-update", _REPLY_ARTIFACT["artifact_id"]),
            ("status-update", "completed"),
        ]
        assert events[-1]["final"] is True
        assert not any(e.get("final") for e in events[:-1])

    @pytest.mark.asyncio
    async def test_paused_recheck_emits_artifacts_before_final_status(self):
        """A task seen as input-required, then terminal on the re-check, must
        still deliver its artifact before the final event."""
        events = await _collect_stream_events(
            [
                {"status": _status("input-required")},
                {"status": _status("completed"), "artifacts": [_REPLY_ARTIFACT]},
            ]
        )

        assert self._kinds(events) == [
            ("status-update", "submitted"),
            ("status-update", "input-required"),
            ("artifact-update", _REPLY_ARTIFACT["artifact_id"]),
            ("status-update", "completed"),
        ]
        assert events[-1]["final"] is True

    @pytest.mark.asyncio
    async def test_paused_recheck_emits_working_status_before_artifacts(self):
        """A task seen as input-required, then working again on the re-check,
        keeps the non-final ordering: status first, then its artifacts."""
        events = await _collect_stream_events(
            [
                {"status": _status("input-required")},
                {"status": _status("working"), "artifacts": [_REPLY_ARTIFACT]},
            ]
        )

        assert self._kinds(events) == [
            ("status-update", "submitted"),
            ("status-update", "input-required"),
            ("status-update", "working"),
            ("artifact-update", _REPLY_ARTIFACT["artifact_id"]),
        ]
        assert not any(e.get("final") for e in events)


class _SnapshotStorage:
    """Storage double that deep-copies each message the moment it is stored.

    Mimics a database: later mutation of the caller's dict can't change what
    was persisted.
    """

    def __init__(self):
        self.tasks: dict = {}
        self.stored_messages: list = []

    async def submit_task(self, context_id, message, caller_did=None):
        snapshot = copy.deepcopy(message)
        self.stored_messages.append(snapshot)
        task_id = message["task_id"]
        task: dict[str, Any] | None = self.tasks.get(task_id)
        if task is None:
            task = {
                "id": task_id,
                "context_id": context_id,
                "status": {
                    "state": "submitted",
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                },
                "history": [],
            }
            self.tasks[task_id] = task
        task["history"].append(snapshot)
        return copy.deepcopy(task)


class TestPaymentContextNeverStored:
    """The x402 payment context goes to the scheduler, never to storage."""

    @staticmethod
    def _request(task_id, context_id, payment_context):
        return {
            "message": {
                "message_id": str(uuid4()),
                "task_id": task_id,
                "context_id": str(context_id),
                "parts": [{"kind": "text", "text": "hi"}],
                "metadata": {"_payment_context": payment_context, "keep": "me"},
            },
            "configuration": {},
        }

    @pytest.mark.asyncio
    async def test_new_task_and_continuation(self):
        """Neither stored history nor the returned task holds _payment_context."""
        storage = _SnapshotStorage()
        scheduler = AsyncMock()
        task_id, context_id = uuid4(), uuid4()
        handler = MessageHandlers(
            scheduler=scheduler,
            storage=cast(Any, storage),
            context_id_parser=lambda x: context_id,
        )
        first = {"payment_payload": {"signature": "0xsigned-1"}}
        second = {"payment_payload": {"signature": "0xsigned-2"}}

        new_task, _ = await handler._submit_and_schedule_task(
            self._request(task_id, context_id, first)
        )
        continued, _ = await handler._submit_and_schedule_task(
            self._request(task_id, context_id, second)
        )

        assert len(storage.stored_messages) == 2
        for stored in storage.stored_messages:
            assert "_payment_context" not in stored["metadata"]
            assert stored["metadata"]["keep"] == "me"
        for returned in (new_task, continued):
            assert "_payment_context" not in json.dumps(returned, default=str)
        assert len(continued["history"]) == 2

        scheduled = [c.args[0] for c in scheduler.run_task.call_args_list]
        assert [p["payment_context"] for p in scheduled] == [first, second]


class TestPushConfigValidatedBeforeSubmit:
    """A rejected webhook is refused before anything is stored."""

    @staticmethod
    def _handler(storage, scheduler):
        manifest = Mock()
        manifest.capabilities = {"push_notifications": True}
        context_id = uuid4()

        def error_response_creator(
            response_class, request_id, error_class, message, code
        ):
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": code, "message": message},
            }

        handler = MessageHandlers(
            scheduler=scheduler,
            storage=storage,
            context_id_parser=lambda x: context_id,
            push_manager=PushNotificationManager(manifest=manifest, storage=storage),
            error_response_creator=error_response_creator,
        )
        request = {
            "jsonrpc": "2.0",
            "id": "req-1",
            "method": "message/send",
            "params": {
                "message": {"content": "test", "context_id": str(context_id)},
                "configuration": {
                    "push_notification_config": {
                        "id": uuid4(),
                        "url": "http://hooks.example/hook",
                    }
                },
            },
        }
        return handler, request

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", ["send_message", "stream_message"])
    async def test_rejected_push_config_leaves_no_task(self, method):
        """Invalid params with a generic message, and no task is stored."""
        storage, scheduler = AsyncMock(), AsyncMock()
        handler, request = self._handler(storage, scheduler)

        with patch(
            "socket.getaddrinfo",
            return_value=[(2, 1, 6, "", ("169.254.169.254", 0))],
        ):
            response = await getattr(handler, method)(request)

        assert response["error"]["code"] == -32602
        assert response["error"]["message"] == INVALID_PUSH_CONFIG_MESSAGE
        assert "169.254" not in json.dumps(response)
        storage.submit_task.assert_not_called()
        scheduler.run_task.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", ["send_message", "stream_message"])
    async def test_full_webhook_pool_rejects_before_submit(self, method):
        """A full webhook pool gets a clean, retryable error and stores nothing."""
        storage, scheduler = AsyncMock(), AsyncMock()
        handler, request = self._handler(storage, scheduler)
        handler.push_manager.validate_push_config = AsyncMock(
            side_effect=WebhookBusyError("All webhook lookup slots are in use.")
        )

        response = await getattr(handler, method)(request)

        assert response["error"]["code"] == -32603
        assert response["error"]["message"] == WEBHOOK_BUSY_MESSAGE
        storage.submit_task.assert_not_called()
        scheduler.run_task.assert_not_called()


def _error_response_creator(response_class, request_id, error_class, message, code):
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": message},
    }


class TestStorageValueErrorMapping:
    """A ValueError from storage.submit_task becomes a fixed invalid-params error."""

    @staticmethod
    def _request(task_id, context_id, method="message/send"):
        return {
            "jsonrpc": "2.0",
            "id": "req-1",
            "method": method,
            "params": {
                "message": {
                    "message_id": str(uuid4()),
                    "task_id": task_id,
                    "context_id": str(context_id),
                    "role": "user",
                    "parts": [{"kind": "text", "text": "hi"}],
                },
                "configuration": {},
            },
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", ["send_message", "stream_message"])
    async def test_storage_value_error_text_never_reaches_client(self, method):
        """Neither the storage message nor any of its text is echoed."""
        storage, scheduler = AsyncMock(), AsyncMock()
        storage.submit_task.side_effect = ValueError("x" * 500 + " SELECT secret")
        context_id = uuid4()
        handler = MessageHandlers(
            scheduler=scheduler,
            storage=storage,
            context_id_parser=lambda x: context_id,
            error_response_creator=_error_response_creator,
        )

        with patch("bindu.server.handlers.message_handlers.logger") as mock_logger:
            response = await getattr(handler, method)(
                self._request(uuid4(), context_id)
            )

        # A plain JSON-RPC error, returned before any SSE stream starts.
        assert isinstance(response, dict)
        assert response["error"] == {
            "code": -32602,
            "message": STORAGE_REJECTED_MESSAGE,
        }
        body = json.dumps(response)
        assert "SELECT" not in body and "secret" not in body and "xxxx" not in body
        scheduler.run_task.assert_not_called()

        mock_logger.warning.assert_called_once()
        logged = mock_logger.warning.call_args
        assert logged.kwargs == {}  # all in the text, which every sink prints
        assert logged.args[0].startswith("Message rejected by storage: ValueError: ")
        assert len(logged.args[0]) <= 260
        mock_logger.opt.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", ["send_message", "stream_message"])
    async def test_continuing_terminal_task_is_invalid_params(self, method):
        """InMemoryStorage refuses to continue a completed task: -32602, not 500."""
        storage = InMemoryStorage()
        scheduler = AsyncMock()
        context_id, task_id = uuid4(), uuid4()
        handler = MessageHandlers(
            scheduler=scheduler,
            storage=storage,
            context_id_parser=lambda x: context_id,
            error_response_creator=_error_response_creator,
        )
        first = await handler.send_message(self._request(task_id, context_id))
        assert "result" in first
        await storage.update_task(task_id, state="completed")

        response = await getattr(handler, method)(self._request(task_id, context_id))

        assert isinstance(response, dict)
        assert response["error"] == {
            "code": -32602,
            "message": STORAGE_REJECTED_MESSAGE,
        }
        assert str(task_id) not in json.dumps(response)
        assert scheduler.run_task.call_count == 1  # only the first send ran

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", ["send_message", "stream_message"])
    async def test_scheduler_value_error_keeps_its_normal_handling(self, method):
        """Only storage refusals map to invalid params; a scheduler error propagates."""
        storage, scheduler = AsyncMock(), AsyncMock()
        task_id, context_id = uuid4(), uuid4()
        storage.submit_task.return_value = {
            "id": task_id,
            "context_id": context_id,
            "status": {"state": "submitted", "timestamp": "2026-01-01T00:00:00Z"},
        }
        scheduler.run_task.side_effect = ValueError("scheduler broke")
        handler = MessageHandlers(
            scheduler=scheduler,
            storage=storage,
            context_id_parser=lambda x: context_id,
            error_response_creator=_error_response_creator,
        )

        with pytest.raises(ValueError, match="scheduler broke"):
            await getattr(handler, method)(self._request(task_id, context_id))
        storage.submit_task.assert_awaited_once()


class TestUnparseablePushUrl:
    """URLs that urlparse rejects get the generic invalid-params answer."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", ["send_message", "stream_message"])
    @pytest.mark.parametrize("url", ["http://[::1/x", "http://[zz]/x"])
    async def test_unparseable_url_is_invalid_params(self, method, url):
        storage, scheduler = AsyncMock(), AsyncMock()
        handler, request = TestPushConfigValidatedBeforeSubmit._handler(
            storage, scheduler
        )
        request["params"]["configuration"]["push_notification_config"]["url"] = url

        response = await getattr(handler, method)(request)

        assert response["error"] == {
            "code": -32602,
            "message": INVALID_PUSH_CONFIG_MESSAGE,
        }
        storage.submit_task.assert_not_called()
