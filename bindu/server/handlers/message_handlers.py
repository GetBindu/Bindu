# |---------------------------------------------------------|
# |                                                         |
# |                 Give Feedback / Get Help                |
# | https://github.com/getbindu/Bindu/issues/new/choose    |
# |                                                         |
# |---------------------------------------------------------|
#
#  Thank you users! We ❤️ you! - 🌻

"""Message handlers for Bindu server.

This module handles message-related RPC requests including
sending messages and streaming responses.
"""

from __future__ import annotations

import anyio
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping
from uuid import UUID

from bindu.common.protocol.types import (
    ContextNotFoundError,
    InternalError,
    InvalidParamsError,
    SendMessageRequest,
    SendMessageResponse,
    StreamMessageRequest,
    Task,
    TaskSendParams,
)
from bindu.settings import app_settings

from bindu.utils.logging import get_logger
from bindu.utils.notifications import (
    INVALID_PUSH_CONFIG_MESSAGE,
    WEBHOOK_BUSY_MESSAGE,
    InvalidPushConfigError,
    WebhookBusyError,
    describe_destination,
    shown_for_log,
)
from bindu.utils.task_telemetry import trace_task_operation, track_active_task

from bindu.server.errors import MalformedContextIdError
from bindu.server.scheduler import Scheduler
from bindu.server.storage import Storage
from bindu.server.storage.base import OwnershipError, ReferenceLimitError

# JSON-RPC 2.0 "Invalid params" — https://www.jsonrpc.org/specification#error_object
INVALID_PARAMS_CODE = -32602
# Fixed text for a ValueError from storage.submit_task; never echo its message.
STORAGE_REJECTED_MESSAGE = "Invalid params: the task cannot accept this message"
# JSON-RPC 2.0 "Internal error", used when the webhook pool is full.
WEBHOOK_BUSY_CODE = -32603

logger = get_logger("bindu.server.handlers.message_handlers")

# Constants
PAUSED_STATES = ("input-required", "auth-required")
SSE_HEADERS = {"Cache-Control": "no-cache"}


class StorageRejectedError(Exception):
    """``storage.submit_task`` refused the message; the cause is chained."""


@dataclass
class MessageHandlers:
    """Handles message-related RPC requests."""

    scheduler: Scheduler
    storage: Storage[Any]
    manifest: Any | None = None
    workers: list[Any] | None = None
    context_id_parser: Any = None
    push_manager: Any | None = None
    error_response_creator: Any = None

    async def _handle_stream_error(
        self,
        task: Task,
        context_id: Any,
        error: Exception,
        terminal_states: set[str] | frozenset[str],
    ) -> dict:
        """Handle streaming errors and return error event.

        Args:
            task: The task being streamed
            context_id: Context ID for the task
            error: The exception that occurred
            terminal_states: Set of terminal task states

        Returns:
            Error event dict for SSE stream
        """
        timestamp = datetime.now(timezone.utc).isoformat()
        current_state = "failed"

        try:
            loaded_task = await self.storage.load_task(task["id"])
        except Exception as load_err:
            loaded_task = None
            logger.error(
                f"Failed to load task {task['id']} during stream error handling: {load_err}",
                exc_info=True,
            )

        if loaded_task:
            current_state = loaded_task["status"]["state"]
            timestamp = loaded_task["status"]["timestamp"]
            if current_state not in terminal_states:
                try:
                    # Guarded: the read above is racy; the precondition makes
                    # sure a concurrent terminal transition is not overwritten.
                    updated = await self.storage.update_task(
                        task["id"],
                        state="failed",
                        expected_states=app_settings.agent.non_terminal_states,
                    )
                    if updated is None:
                        # The guard lost to a concurrent terminal transition
                        # (e.g. cancel). Report that state — not the stale
                        # 'working' read above, which would end the stream
                        # on a non-final event.
                        updated = await self.storage.load_task(task["id"])
                    if updated and "status" in updated:
                        current_state = updated["status"]["state"]
                        timestamp = updated["status"]["timestamp"]
                except Exception as update_err:
                    logger.error(
                        f"Failed to update task {task['id']} to failed state during error handling: {update_err}",
                        exc_info=True,
                    )

        return {
            "kind": "status-update",
            "task_id": str(task["id"]),
            "context_id": str(context_id),
            "status": {
                "state": current_state,
                "timestamp": timestamp,
            },
            "final": current_state in terminal_states,
            "error": str(error),
        }

    async def _submit_and_schedule_task(
        self,
        request_params: Mapping[str, Any],
        caller_did: str | None = None,
    ) -> tuple[Task, UUID]:
        """Submit task to storage and schedule it with shared send/stream logic.

        Order matters:

        1. Message metadata is normalised and ``_payment_context`` is removed
           *before* the message is stored, so payment authorizations never
           reach task history.
        2. A push config is validated before the task is stored, so a rejected
           webhook leaves no orphaned task behind.
        3. The push config is registered only *after* ``submit_task``, which
           enforces task ownership.

        Raises:
            InvalidPushConfigError: If the push config is not an accepted
                webhook (raised before anything is stored).
        """
        message = request_params["message"]
        context_id = self.context_id_parser(message.get("context_id"))

        message_metadata = message.get("metadata")

        if message_metadata is None:
            message_metadata = {}
            message["metadata"] = message_metadata

        elif not isinstance(message_metadata, dict):
            logger.warning(
                "Invalid metadata type received in message",
                extra={"type": type(message_metadata).__name__},
            )
            message["metadata"] = {}
            message_metadata = message["metadata"]

        # ✅ SAFE payment context handling: pop before storage sees the message
        payment_context = message_metadata.pop("_payment_context", None)

        config = request_params.get("configuration", {})
        push_config = config.get("push_notification_config")
        if push_config and self.push_manager and self.push_manager.is_push_supported():
            # The returned config is marked as checked, so registration below
            # doesn't resolve the hostname a second time.
            push_config = await self.push_manager.validate_push_config(
                push_config, caller=caller_did
            )

        try:
            task: Task = await self.storage.submit_task(
                context_id, message, caller_did=caller_did
            )
        except ReferenceLimitError:
            # Its message states the limit and is safe to return as is.
            raise
        except ValueError as exc:
            # Only storage refusals map to a client error; a ValueError from
            # anything later (e.g. the scheduler) keeps its normal handling.
            raise StorageRejectedError() from exc

        scheduler_params: TaskSendParams = TaskSendParams(
            task_id=task["id"],
            context_id=context_id,
            message=message,
        )

        if history_length := config.get("history_length"):
            scheduler_params["history_length"] = history_length

        if push_config and self.push_manager:
            # register_push_config ignores the config (with a warning) when
            # push notifications are off for this agent.
            is_long_running = config.get("long_running", False)
            try:
                await self.push_manager.register_push_config(
                    task["id"], push_config, persist=is_long_running
                )
            except (InvalidPushConfigError, WebhookBusyError) as exc:
                # Normally validated above, so this only happens when push
                # support changed in between. The task is already stored:
                # run it without push.
                logger.warning(
                    f"Push notification config for task {task['id']} to "
                    f"{describe_destination(push_config)} rejected after submit: "
                    f"{shown_for_log(str(exc))}"
                )

        if payment_context is not None:
            scheduler_params["payment_context"] = payment_context
        await self.scheduler.run_task(scheduler_params)
        return task, context_id

    @staticmethod
    def _push_config_of(request: Mapping[str, Any]) -> Any:
        """Return the request's push config (or an empty URL) for log text."""
        params = request.get("params") or {}
        configuration = params.get("configuration") or {}
        return configuration.get("push_notification_config") or ""

    def _rejected_by_storage(self, request_id: Any, exc: BaseException) -> Any:
        """Log a storage ``ValueError`` briefly; return a fixed invalid-params error."""
        logger.warning(
            f"Message rejected by storage: {type(exc).__name__}: "
            f"{shown_for_log(str(exc))}"
        )
        return self.error_response_creator(
            SendMessageResponse,
            request_id,
            InvalidParamsError,
            STORAGE_REJECTED_MESSAGE,
            INVALID_PARAMS_CODE,
        )

    @staticmethod
    def _to_jsonable(value: Any) -> Any:
        """Convert UUID-rich protocol objects into JSON-serializable values."""
        if isinstance(value, UUID):
            return str(value)
        if isinstance(value, dict):
            return {k: MessageHandlers._to_jsonable(v) for k, v in value.items()}
        if isinstance(value, list):
            return [MessageHandlers._to_jsonable(v) for v in value]
        return value

    @staticmethod
    def _sse_event(payload: dict[str, Any]) -> str:
        """Serialize an SSE event payload."""
        return f"data: {json.dumps(MessageHandlers._to_jsonable(payload))}\n\n"

    @trace_task_operation("send_message")
    @track_active_task
    async def send_message(
        self,
        request: SendMessageRequest,
        caller_did: str | None = None,
    ) -> SendMessageResponse:
        """Send a message using the A2A protocol.

        Note: Payment enforcement is handled by X402Middleware before this method is called.
        If the request reaches here, payment has already been verified.
        Settlement will be handled by ManifestWorker when task completes.

        ``caller_did`` is recorded as the task/context owner on creation. If
        the referenced context exists with a different owner, storage raises
        ``OwnershipError`` and this handler returns ``ContextNotFoundError``
        — same error the client would get for a truly missing context, to
        avoid leaking existence across tenants.
        """
        try:
            task, _ = await self._submit_and_schedule_task(
                request["params"], caller_did=caller_did
            )
        except ReferenceLimitError as exc:
            return self.error_response_creator(
                SendMessageResponse,
                request["id"],
                InvalidParamsError,
                f"Invalid params: {exc}",
                INVALID_PARAMS_CODE,
            )
        except MalformedContextIdError as exc:
            return self.error_response_creator(
                SendMessageResponse,
                request["id"],
                InvalidParamsError,
                f"Invalid params: context_id must be a UUID, got {exc.args[0]!r}",
                INVALID_PARAMS_CODE,
            )
        except OwnershipError:
            return self.error_response_creator(
                SendMessageResponse,
                request["id"],
                ContextNotFoundError,
                "Context not found",
            )
        except WebhookBusyError:
            return self.error_response_creator(
                SendMessageResponse,
                request["id"],
                InternalError,
                WEBHOOK_BUSY_MESSAGE,
                WEBHOOK_BUSY_CODE,
            )
        except InvalidPushConfigError as exc:
            logger.warning(
                "Rejected push notification config to "
                f"{describe_destination(self._push_config_of(request))}: "
                f"{shown_for_log(str(exc))}"
            )
            return self.error_response_creator(
                SendMessageResponse,
                request["id"],
                InvalidParamsError,
                INVALID_PUSH_CONFIG_MESSAGE,
                INVALID_PARAMS_CODE,
            )
        except StorageRejectedError as exc:
            # Storage refusals (for example, continuing a task that already
            # reached a terminal state). Their text can carry IDs or backend
            # detail, so the client gets one fixed message.
            return self._rejected_by_storage(request["id"], exc.__cause__ or exc)
        return SendMessageResponse(jsonrpc="2.0", id=request["id"], result=task)

    @trace_task_operation("stream_message")
    @track_active_task
    async def stream_message(
        self,
        request: StreamMessageRequest,
        caller_did: str | None = None,
    ):
        """Stream messages using Server-Sent Events.

        Uses the same submit + scheduler execution path as message/send to keep
        lifecycle and error handling consistent. If the referenced context
        belongs to a different caller, returns a plain JSON-RPC error response
        (not an SSE stream) since the error occurs before any stream begins.
        """
        from starlette.responses import StreamingResponse

        try:
            task, context_id = await self._submit_and_schedule_task(
                request["params"], caller_did=caller_did
            )
        except ReferenceLimitError as exc:
            return self.error_response_creator(
                SendMessageResponse,
                request["id"],
                InvalidParamsError,
                f"Invalid params: {exc}",
                INVALID_PARAMS_CODE,
            )
        except MalformedContextIdError as exc:
            return self.error_response_creator(
                SendMessageResponse,
                request["id"],
                InvalidParamsError,
                f"Invalid params: context_id must be a UUID, got {exc.args[0]!r}",
                INVALID_PARAMS_CODE,
            )
        except OwnershipError:
            return self.error_response_creator(
                SendMessageResponse,
                request["id"],
                ContextNotFoundError,
                "Context not found",
            )
        except WebhookBusyError:
            return self.error_response_creator(
                SendMessageResponse,
                request["id"],
                InternalError,
                WEBHOOK_BUSY_MESSAGE,
                WEBHOOK_BUSY_CODE,
            )
        except InvalidPushConfigError as exc:
            logger.warning(
                "Rejected push notification config to "
                f"{describe_destination(self._push_config_of(request))}: "
                f"{shown_for_log(str(exc))}"
            )
            return self.error_response_creator(
                SendMessageResponse,
                request["id"],
                InvalidParamsError,
                INVALID_PUSH_CONFIG_MESSAGE,
                INVALID_PARAMS_CODE,
            )
        except StorageRejectedError as exc:
            # Storage refusals (for example, continuing a task that already
            # reached a terminal state). Their text can carry IDs or backend
            # detail, so the client gets one fixed message.
            return self._rejected_by_storage(request["id"], exc.__cause__ or exc)

        async def stream_generator():
            """Stream task status and artifact events from storage updates."""
            seen_status = task["status"]["state"]
            seen_artifact_ids: set[str] = set()
            cancelled_exc = anyio.get_cancelled_exc_class()
            poll_interval = max(app_settings.agent.stream_poll_interval_seconds, 0.01)
            missing_retries = max(app_settings.agent.stream_missing_task_retries, 0)
            missing_retry_delay = max(
                app_settings.agent.stream_missing_task_retry_delay_seconds,
                0.0,
            )
            terminal_states = app_settings.agent.terminal_states

            def new_artifact_events(current_task: Task) -> list[dict[str, Any]]:
                """Build artifact-update events for artifacts not yet streamed."""
                events = []
                for artifact in current_task.get("artifacts", []):
                    artifact_id = str(artifact["artifact_id"])
                    if artifact_id in seen_artifact_ids:
                        continue
                    seen_artifact_ids.add(artifact_id)
                    events.append(
                        {
                            "kind": "artifact-update",
                            "task_id": str(task["id"]),
                            "context_id": str(context_id),
                            "artifact": artifact,
                            "append": artifact.get("append", False),
                            "last_chunk": artifact.get("last_chunk", False),
                        }
                    )
                return events

            submitted_event = {
                "kind": "status-update",
                "task_id": str(task["id"]),
                "context_id": str(context_id),
                "status": task["status"],
                "final": False,
            }
            yield self._sse_event(submitted_event)

            try:
                while True:
                    loaded_task = await self.storage.load_task(task["id"])
                    if loaded_task is None:
                        for _ in range(missing_retries):
                            await anyio.sleep(missing_retry_delay)
                            loaded_task = await self.storage.load_task(task["id"])
                            if loaded_task is not None:
                                break
                    if loaded_task is None:
                        missing_event = {
                            "kind": "status-update",
                            "task_id": str(task["id"]),
                            "context_id": str(context_id),
                            "status": {
                                "state": "failed",
                                "timestamp": datetime.now(timezone.utc).isoformat(),
                            },
                            "final": True,
                            "error": f"Task {task['id']} not found while streaming",
                        }
                        yield self._sse_event(missing_event)
                        return

                    status = loaded_task["status"]["state"]
                    status_event = None
                    if status != seen_status:
                        status_event = {
                            "kind": "status-update",
                            "task_id": str(task["id"]),
                            "context_id": str(context_id),
                            "status": loaded_task["status"],
                            "final": status in terminal_states,
                        }
                        seen_status = status

                    # A status that ends the stream (terminal, or paused for
                    # input/auth) goes out after this poll's artifacts, so the
                    # `final: true` event is always the last one a client reads.
                    # A non-ending status (e.g. working) still precedes them.
                    ends_stream = status in terminal_states or status in PAUSED_STATES
                    if status_event is not None and not ends_stream:
                        yield self._sse_event(status_event)

                    for artifact_event in new_artifact_events(loaded_task):
                        yield self._sse_event(artifact_event)

                    if status_event is not None and ends_stream:
                        yield self._sse_event(status_event)

                    if status in terminal_states:
                        return

                    if status in PAUSED_STATES:
                        # Re-check once before returning to avoid missing a quick
                        # transition into a terminal state.
                        latest_task = await self.storage.load_task(task["id"])
                        if latest_task:
                            latest_status = latest_task["status"]["state"]
                            if latest_status != seen_status:
                                is_final = latest_status in terminal_states
                                latest_status_event = self._sse_event(
                                    {
                                        "kind": "status-update",
                                        "task_id": str(task["id"]),
                                        "context_id": str(context_id),
                                        "status": latest_task["status"],
                                        "final": is_final,
                                    }
                                )
                                # Same rule as the main loop: a final status
                                # follows the artifacts, any other precedes them.
                                if not is_final:
                                    yield latest_status_event
                                for artifact_event in new_artifact_events(latest_task):
                                    yield self._sse_event(artifact_event)
                                if is_final:
                                    yield latest_status_event
                                seen_status = latest_status
                                if latest_status in terminal_states:
                                    return
                        return

                    # FIX: Exponential backoff to prevent DB hammering
                    await anyio.sleep(poll_interval)
                    poll_interval = min(poll_interval * 1.5, 2.0)
            except cancelled_exc:
                logger.debug(f"Streaming client disconnected for task {task['id']}")
                return
            except Exception as e:
                logger.error(
                    f"Unhandled stream error for task {task['id']}: {e}", exc_info=True
                )
                error_event = await self._handle_stream_error(
                    task, context_id, e, terminal_states
                )
                yield self._sse_event(error_event)

        return StreamingResponse(
            stream_generator(),
            media_type="text/event-stream",
            headers=SSE_HEADERS,
        )
