# |---------------------------------------------------------|
# |                                                         |
# |                 Give Feedback / Get Help                |
# | https://github.com/getbindu/Bindu/issues/new/choose    |
# |                                                         |
# |---------------------------------------------------------|
#
#  Thank you users! We ❤️ you! - 🌻

"""Task handlers for Bindu server.

This module handles task-related RPC requests including
getting, listing, canceling tasks, and submitting feedback.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, get_args

from bindu.common.protocol.types import (
    AuthenticationRequiredError,
    CancelTaskRequest,
    CancelTaskResponse,
    GetTaskRequest,
    GetTaskResponse,
    ListTasksRequest,
    ListTasksResponse,
    TaskFeedbackRequest,
    TaskFeedbackResponse,
    TaskNotCancelableError,
    TaskNotFoundError,
)
from bindu.settings import app_settings
from bindu.utils.logging import get_logger

from bindu.utils.task_telemetry import trace_task_operation, track_active_task

from bindu.server.scheduler import Scheduler
from bindu.server.storage import Storage

logger = get_logger("bindu.server.handlers.task_handlers")

_AUTH_REQUIRED_CODE: int = get_args(get_args(AuthenticationRequiredError)[0])[0]

# One refusal per interval is logged at warning; the rest go to debug, so a
# scanner repeating the call cannot flood the log.
_REFUSAL_LOG_INTERVAL_SECONDS = 60.0
_last_refusal_warning: float | None = None


def _log_anonymous_list_refusal(method: str) -> None:
    global _last_refusal_warning
    message = (
        f"Refused anonymous {method}: the caller has no identity, and this "
        "agent lists anonymously only on a loopback bind or with "
        "AUTH__ALLOW_ANONYMOUS_LIST=true."
    )
    now = time.monotonic()
    if (
        _last_refusal_warning is None
        or now - _last_refusal_warning >= _REFUSAL_LOG_INTERVAL_SECONDS
    ):
        _last_refusal_warning = now
        logger.warning(
            f"{message} Further refusals in the next "
            f"{_REFUSAL_LOG_INTERVAL_SECONDS:.0f} s are logged at debug."
        )
    else:
        logger.debug(message)


def anonymous_list_refusal(
    error_response_creator: Any, response_class: type, request_id: Any, method: str
) -> Any:
    """Build the error for an anonymous list call that is not allowed.

    Without a caller identity a list call returns every caller's rows, so it
    is refused unless the agent is bound to loopback or the operator set
    ``AUTH__ALLOW_ANONYMOUS_LIST=true``. Each refusal is logged, rate-limited.
    """
    _log_anonymous_list_refusal(method)
    return error_response_creator(
        response_class,
        request_id,
        AuthenticationRequiredError,
        f"{method} requires an authenticated caller on this agent. The "
        "operator can enable authentication (AUTH__ENABLED=true) or allow "
        "anonymous listing (AUTH__ALLOW_ANONYMOUS_LIST=true).",
        code=_AUTH_REQUIRED_CODE,
    )


@dataclass
class TaskHandlers:
    """Handles task-related RPC requests."""

    scheduler: Scheduler
    storage: Storage[Any]
    error_response_creator: Any = None
    # Whether a caller without an identity may list tasks. The application
    # decides this once at startup from its bind URL; False refuses.
    anonymous_list_allowed: bool = False

    @trace_task_operation("get_task")
    async def get_task(
        self,
        request: GetTaskRequest,
        caller_did: str | None = None,
    ) -> GetTaskResponse:
        """Get a task and return it to the client.

        Returns ``TaskNotFoundError`` for both "truly missing" and "exists but
        owned by another caller" — the error shape intentionally cannot be
        used to probe for task IDs across tenants.
        """
        task_id = request["params"]["task_id"]
        history_length = request["params"].get("history_length")
        task = await self.storage.load_task(task_id, history_length)

        if task is None:
            return self.error_response_creator(
                GetTaskResponse, request["id"], TaskNotFoundError, "Task not found"
            )

        owner = await self.storage.get_task_owner(task_id)
        if owner != caller_did:
            return self.error_response_creator(
                GetTaskResponse, request["id"], TaskNotFoundError, "Task not found"
            )

        return GetTaskResponse(jsonrpc="2.0", id=request["id"], result=task)

    @trace_task_operation("cancel_task")
    @track_active_task
    async def cancel_task(
        self,
        request: CancelTaskRequest,
        caller_did: str | None = None,
    ) -> CancelTaskResponse:
        """Cancel a running task.

        Uses ``update_task_state_if`` (CAS) to claim the state transition
        before signaling the scheduler. This closes the TOCTOU race where
        a worker could complete the task between the cancelability check
        and the scheduler call — see the resolved bug
        ``task-cancel-check-then-act-race``.
        """
        task_id = request["params"]["task_id"]
        task = await self.storage.load_task(task_id)

        if task is None:
            return self.error_response_creator(
                CancelTaskResponse, request["id"], TaskNotFoundError, "Task not found"
            )

        owner = await self.storage.get_task_owner(task_id)
        if owner != caller_did:
            # Same error as "not found" so a caller cannot discover which
            # task IDs belong to other tenants by trying to cancel them.
            return self.error_response_creator(
                CancelTaskResponse, request["id"], TaskNotFoundError, "Task not found"
            )

        current_state = task["status"]["state"]

        if current_state in app_settings.agent.terminal_states:
            return self.error_response_creator(
                CancelTaskResponse,
                request["id"],
                TaskNotCancelableError,
                f"Task cannot be canceled in '{current_state}' state. "
                f"Tasks can only be canceled while pending or running.",
            )

        # Atomically claim the cancel transition. If the swap fails, the
        # task moved underneath us (worker completed, parallel cancel
        # already landed, etc.) — report the actual current state.
        swapped = await self.storage.update_task_state_if(
            task_id, from_state=current_state, to_state="canceled"
        )
        if not swapped:
            latest = await self.storage.load_task(task_id)
            actual_state = (
                latest["status"]["state"] if latest is not None else "unknown"
            )
            return self.error_response_creator(
                CancelTaskResponse,
                request["id"],
                TaskNotCancelableError,
                f"Task cannot be canceled in '{actual_state}' state. "
                f"Tasks can only be canceled while pending or running.",
            )

        # We own the transition. Signal the scheduler so any in-flight
        # worker is interrupted; scheduler.cancel_task is best-effort and
        # safe to call against an already-canceled task.
        await self.scheduler.cancel_task(request["params"])

        task = await self.storage.load_task(task_id)
        assert task is not None
        return CancelTaskResponse(jsonrpc="2.0", id=request["id"], result=task)

    async def list_tasks(
        self,
        request: ListTasksRequest,
        caller_did: str | None = None,
    ) -> ListTasksResponse:
        """List tasks owned by the caller.

        When ``caller_did`` is non-None, the storage layer filters at the
        index so only the caller's tasks are returned. A caller with no
        identity (``caller_did`` is None) would see every caller's tasks, so
        the call is refused unless ``anonymous_list_allowed`` is set. The
        refusal is checked outside the traced operation, so it is not logged
        as a completed list.
        """
        if caller_did is None and not self.anonymous_list_allowed:
            return anonymous_list_refusal(
                self.error_response_creator,
                ListTasksResponse,
                request["id"],
                "tasks/list",
            )
        return await self._list_tasks(request, caller_did=caller_did)

    @trace_task_operation("list_tasks", include_params=False)
    async def _list_tasks(
        self,
        request: ListTasksRequest,
        caller_did: str | None = None,
    ) -> ListTasksResponse:
        tasks = await self.storage.list_tasks(
            request["params"].get("length"), owner_did=caller_did
        )

        if tasks is None:
            return self.error_response_creator(
                ListTasksResponse, request["id"], TaskNotFoundError, "No tasks found"
            )

        return ListTasksResponse(jsonrpc="2.0", id=request["id"], result=tasks)

    @trace_task_operation("task_feedback")
    async def task_feedback(
        self,
        request: TaskFeedbackRequest,
        caller_did: str | None = None,
    ) -> TaskFeedbackResponse:
        """Submit feedback for a completed task.

        Only the task owner can submit feedback.
        """
        task_id = request["params"]["task_id"]
        task = await self.storage.load_task(task_id)

        if task is None:
            return self.error_response_creator(
                TaskFeedbackResponse, request["id"], TaskNotFoundError, "Task not found"
            )

        owner = await self.storage.get_task_owner(task_id)
        if owner != caller_did:
            return self.error_response_creator(
                TaskFeedbackResponse, request["id"], TaskNotFoundError, "Task not found"
            )

        # Timestamp is always stored in UTC ISO-8601 format for consistency
        feedback_data = {
            "task_id": task_id,
            "feedback": request["params"]["feedback"],
            "rating": request["params"]["rating"],
            "metadata": request["params"]["metadata"],
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

        if hasattr(self.storage, "store_task_feedback"):
            await self.storage.store_task_feedback(task_id, feedback_data)

        return TaskFeedbackResponse(
            jsonrpc="2.0",
            id=request["id"],
            result={
                "message": "Feedback submitted successfully",
                "task_id": str(task_id),
            },
        )
