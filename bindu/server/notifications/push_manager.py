# |---------------------------------------------------------|
# |                                                         |
# |                 Give Feedback / Get Help                |
# | https://github.com/getbindu/Bindu/issues/new/choose    |
# |                                                         |
# |---------------------------------------------------------|
#
#  Thank you users! We ❤️ you! - 🌻

"""Push Notification Manager for Bindu Task System.

This module handles all push notification functionality for task lifecycle events.
It manages notification configurations, delivery, sequencing, and error handling.

Supports:
- Task-specific webhook configurations
- Global webhook fallback (from AgentManifest)
- Persistent webhook storage for long-running tasks
- Artifact update notifications
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, cast
from uuid import UUID

from bindu.common.protocol.types import (
    Artifact,
    DeleteTaskPushNotificationConfigRequest,
    DeleteTaskPushNotificationConfigResponse,
    GetTaskPushNotificationRequest,
    GetTaskPushNotificationResponse,
    ListTaskPushNotificationConfigRequest,
    ListTaskPushNotificationConfigResponse,
    PushNotificationConfig,
    SetTaskPushNotificationRequest,
    SetTaskPushNotificationResponse,
    TaskNotFoundError,
    TaskPushNotificationConfig,
)

from ...utils.logging import get_logger
from ...utils.notifications import (
    INVALID_PUSH_CONFIG_MESSAGE,
    WEBHOOK_BUSY_MESSAGE,
    InvalidPushConfigError,
    NotificationDeliveryError,
    NotificationDispatcher,
    NotificationService,
    WebhookBusyError,
    describe_destination,
    is_checked_push_config,
    shown_for_log,
)

if TYPE_CHECKING:
    from bindu.server.storage.base import Storage

logger = get_logger("pebbling.server.notifications.push_manager")

# Constants
JSONRPC_VERSION = "2.0"
JSONRPC_INTERNAL_ERROR_CODE = -32001
JSONRPC_PUSH_NOT_SUPPORTED_CODE = -32005
JSONRPC_INVALID_PARAMS_CODE = -32602
JSONRPC_SERVER_BUSY_CODE = -32603

PUSH_NOT_SUPPORTED_MESSAGE = (
    "Push notifications are not supported by this server configuration. Please use polling to check task status. "
    "See: GET /tasks/{id}"
)
PUSH_CONFIG_NOT_FOUND_MESSAGE = "Push notification configuration not found for task."
PUSH_CONFIG_ID_MISMATCH_MESSAGE = "Push notification configuration identifier mismatch."


@dataclass
class PushNotificationManager:
    """Manages push notifications for task lifecycle events.

    Supports:
    - Task-specific webhook configurations (in-memory and persistent)
    - Global webhook fallback from AgentManifest
    - Artifact update notifications
    - Lifecycle event notifications
    """

    manifest: Any | None = None
    storage: Storage | None = None
    notification_service: NotificationService = field(
        default_factory=NotificationService
    )
    _push_notification_configs: dict[uuid.UUID, PushNotificationConfig] = field(
        default_factory=dict, init=False
    )
    _notification_sequences: dict[uuid.UUID, int] = field(
        default_factory=dict, init=False
    )
    _dispatcher: NotificationDispatcher = field(init=False, repr=False)

    def __post_init__(self) -> None:
        """Create the background dispatcher that delivers queued events."""
        self._dispatcher = NotificationDispatcher(
            self.notification_service, on_error=self._on_delivery_error
        )

    async def aclose(self, timeout: float = 3.0) -> int:
        """Stop delivery: drop queued intermediate events, flush final ones.

        Final events get up to *timeout* seconds; the rest are cancelled. One
        log line reports how many events were dropped.

        Returns:
            The number of events that were not delivered.
        """
        return await self._dispatcher.aclose(timeout)

    def _on_delivery_error(self, context: dict[str, Any], exc: BaseException) -> None:
        self._log_notification_error(
            context.get("kind", "push"),
            context["task_id"],
            context["context_id"],
            cast(Exception, exc),
            destination=context.get("destination"),
            **context.get("extra", {}),
        )

    def _enqueue(
        self,
        task_id: uuid.UUID,
        context_id: uuid.UUID,
        event: dict[str, Any],
        *,
        final: bool,
        kind: str,
        extra: dict[str, Any],
    ) -> None:
        """Queue *event* for background delivery; never waits on the network."""
        task_config = self._push_notification_configs.get(task_id)
        config = task_config or self.get_global_webhook_config()
        if config is None:
            return
        try:
            self._dispatcher.enqueue(
                task_id,
                config,
                event,
                final=final,
                # The operator's global webhook has its own reserved capacity.
                reserved=task_config is None,
                context={
                    "kind": kind,
                    "task_id": task_id,
                    "context_id": context_id,
                    "extra": extra,
                },
            )
        except InvalidPushConfigError as exc:
            # A stored config that no longer passes the checks.
            self._log_notification_error(
                kind,
                task_id,
                context_id,
                exc,
                destination=describe_destination(config),
                **extra,
            )

    async def initialize(self) -> None:
        """Initialize the push notification manager.

        Loads persisted webhook configurations from storage to restore
        state after server restarts. Should be called during startup.
        """
        if self._dispatcher.closed:
            # Started again after aclose(): deliver with a fresh dispatcher.
            self._dispatcher = NotificationDispatcher(
                self.notification_service, on_error=self._on_delivery_error
            )
        if self.storage is None:
            logger.debug(
                "No storage configured, skipping webhook config initialization"
            )
            return

        try:
            persisted_configs = await self.storage.load_all_webhook_configs()
            for task_id, config in persisted_configs.items():
                self._push_notification_configs[task_id] = config
                self._notification_sequences.setdefault(task_id, 0)

            if persisted_configs:
                logger.info(
                    f"Loaded {len(persisted_configs)} persisted webhook configurations"
                )
        except Exception as exc:
            logger.error(f"Failed to load persisted webhook configs: {exc}")

    def is_push_supported(self) -> bool:
        """Check if push notifications are supported by the manifest."""
        if not self.manifest:
            return False
        capabilities = getattr(self.manifest, "capabilities", None)
        if not capabilities:
            return False
        if isinstance(capabilities, dict):
            value = capabilities.get("push_notifications")
        else:
            value = getattr(capabilities, "push_notifications", False)
        # Config loaded from env or files can carry "false" as a string.
        if isinstance(value, str):
            return value.strip().lower() in {"true", "1", "yes", "on"}
        return bool(value)

    def get_global_webhook_config(self) -> PushNotificationConfig | None:
        """Get the global webhook configuration from the manifest.

        Returns:
            Global webhook config if configured, None otherwise
        """
        if not self.manifest:
            return None

        global_url = getattr(self.manifest, "global_webhook_url", None)
        if not global_url:
            return None

        global_token = getattr(self.manifest, "global_webhook_token", None)

        config: dict[str, Any] = {
            "id": uuid.uuid4(),  # Generate ID for global config
            "url": global_url,
        }
        if global_token:
            config["token"] = global_token

        return cast(PushNotificationConfig, config)

    def get_effective_webhook_config(
        self, task_id: uuid.UUID
    ) -> PushNotificationConfig | None:
        """Get the effective webhook config for a task.

        Priority order:
        1. Task-specific webhook configuration
        2. Global webhook configuration from manifest

        Args:
            task_id: The task to get webhook config for

        Returns:
            The effective webhook config, or None if no config available
        """
        # First check task-specific config
        task_config = self._push_notification_configs.get(task_id)
        if task_config:
            return task_config

        # Fall back to global config
        return self.get_global_webhook_config()

    def _sanitize_push_config(
        self, config: PushNotificationConfig
    ) -> PushNotificationConfig:
        """Sanitize push notification config to only include allowed fields."""
        sanitized: dict[str, Any] = {"id": config["id"], "url": config["url"]}
        token = config.get("token")
        if token is not None:
            sanitized["token"] = token
        authentication = config.get("authentication")
        if authentication is not None:
            sanitized["authentication"] = authentication
        return cast(PushNotificationConfig, sanitized)

    async def validate_push_config(
        self, config: PushNotificationConfig, caller: str | None = None
    ) -> PushNotificationConfig:
        """Check that *config* is an accepted webhook, without storing it.

        Resolves the hostname with a timeout; the lookup counts against the
        destination domain's share and, when given, *caller*'s share. Pass the
        returned config to ``register_push_config`` to skip a second lookup;
        each send still resolves and checks again.

        Raises:
            InvalidPushConfigError: If the config is not an accepted webhook.
            WebhookBusyError: If no lookup slot became free in time.
        """
        return await self.notification_service.check_push_config(
            self._sanitize_push_config(config), caller
        )

    async def register_push_config(
        self, task_id: uuid.UUID, config: PushNotificationConfig, persist: bool = False
    ) -> None:
        """Register a push notification configuration for a task.

        Does nothing (beyond a warning) when the agent has push notifications
        turned off: the config is neither resolved nor stored.

        Args:
            task_id: The task to register the config for
            config: The push notification configuration
            persist: If True, save to storage for long-running tasks

        Raises:
            InvalidPushConfigError: If the config is not an accepted webhook.
            WebhookBusyError: If the webhook pool has no free lookup slot.
        """
        if not self.is_push_supported():
            logger.warning(
                f"Ignoring push notification config for task {task_id} to "
                f"{describe_destination(config)}: push notifications are disabled "
                "for this agent"
            )
            return
        already_checked = is_checked_push_config(config)
        config_copy = self._sanitize_push_config(config)
        if not already_checked:
            await self.notification_service.resolve_config(config_copy)
        if task_id in self._push_notification_configs:
            # Replacing the webhook: don't send queued events to the old URL.
            self._dispatcher.purge(task_id)
        self._push_notification_configs[task_id] = config_copy
        self._notification_sequences.setdefault(task_id, 0)

        if persist and self.storage is not None:
            await self.storage.save_webhook_config(task_id, config_copy)
            logger.debug(f"Persisted webhook config for task {task_id}")

    async def remove_push_config(
        self, task_id: uuid.UUID, delete_from_storage: bool = False
    ) -> PushNotificationConfig | None:
        """Remove push notification configuration for a task.

        Args:
            task_id: The task to remove the config for
            delete_from_storage: If True, also remove from persistent storage

        Returns:
            The removed config, or None if not found
        """
        self._notification_sequences.pop(task_id, None)
        config = self._push_notification_configs.pop(task_id, None)
        # Queued events would otherwise still go to the removed URL.
        self._dispatcher.purge(task_id)

        if delete_from_storage and self.storage is not None:
            await self.storage.delete_webhook_config(task_id)
            logger.debug(f"Deleted webhook config from storage for task {task_id}")

        return config

    async def forget_task(self, task_id: uuid.UUID) -> None:
        """Forget a cleared task: drop its config (also from storage) and its queue.

        Call this for every task removed by a task or context clear.
        """
        await self.remove_push_config(task_id, delete_from_storage=True)

    def get_push_config(self, task_id: uuid.UUID) -> PushNotificationConfig | None:
        """Get push notification configuration for a task."""
        return self._push_notification_configs.get(task_id)

    def build_task_push_config(self, task_id: uuid.UUID) -> TaskPushNotificationConfig:
        """Build a TaskPushNotificationConfig response."""
        config = self._push_notification_configs.get(task_id)
        if config is None:
            raise KeyError("No push notification configuration for task")
        return TaskPushNotificationConfig(
            id=task_id,
            push_notification_config=self._sanitize_push_config(config),
        )

    def _next_sequence(self, task_id: uuid.UUID) -> int:
        """Get the next sequence number for a task's notifications."""
        current = self._notification_sequences.get(task_id, 0) + 1
        self._notification_sequences[task_id] = current
        return current

    def _log_notification_error(
        self,
        error_type: str,
        task_id: UUID,
        context_id: UUID,
        exc: Exception,
        destination: str | None = None,
        **extra_context,
    ) -> None:
        """Log notification delivery errors with appropriate level.

        Everything goes into the message text (no structured arguments), so
        every log sink prints the destination, status and reason.

        Args:
            error_type: Type of notification (e.g., "lifecycle", "artifact")
            task_id: Task ID
            context_id: Context ID
            exc: The exception that occurred
            destination: ``'host:port'`` of the webhook, already quoted
            **extra_context: Additional context to log
        """
        where = destination or "an unknown destination"
        details = "".join(f", {k}={v!r}" for k, v in extra_context.items())
        subject = (
            f"{error_type.capitalize()} notification for task {task_id} "
            f"(context {context_id}{details}) to {where}"
        )
        if isinstance(exc, (InvalidPushConfigError, WebhookBusyError)):
            # Expected at send time (DNS failure, a config stored before the
            # current checks, a full webhook pool): one line, no traceback,
            # so local values such as the token never reach the log.
            logger.warning(f"{subject} not sent: {shown_for_log(str(exc))}")
        elif isinstance(exc, NotificationDeliveryError):
            # The peer answered with an error status, or didn't answer.
            # WARNING is fine; a traceback would only point into our code.
            status = exc.status if exc.status is not None else "no response"
            logger.warning(f"{subject} failed ({status}): {shown_for_log(str(exc))}")
        else:
            # Anything else — serialization bugs, SSRF rejects,
            # connection failures — is in our code, not the peer's.
            # Attach the traceback via logger.opt(exception=...) so the
            # next failure surfaces the call site instead of a one-line
            # str(). The UUID-in-artifact bug hid here for weeks because
            # this branch silently produced a single opaque line.
            logger.opt(exception=exc).error(
                f"Unexpected error: {subject}: {type(exc).__name__}: "
                f"{shown_for_log(str(exc))}"
            )

    def build_lifecycle_event(
        self,
        task_id: uuid.UUID,
        context_id: uuid.UUID,
        state: str,
        final: bool,
        status_message: str | None = None,
    ) -> dict[str, Any]:
        """Build a lifecycle event payload for push notification.

        When `status_message` is provided, embed it as an A2A-shaped
        Message inside `status.message`. This is how operator-facing
        clients (the bindu-comms inbox) learn what the agent is asking
        in input-required / payment-required / auth-required states —
        without it, those rows show only "state changed" and the
        operator has no way to see the prompt.
        """
        timestamp = datetime.now(timezone.utc).isoformat()
        status: dict[str, Any] = {"state": state, "timestamp": timestamp}
        if status_message:
            status["message"] = {
                "role": "agent",
                "kind": "message",
                "parts": [{"kind": "text", "text": status_message}],
            }
        return {
            "event_id": str(uuid.uuid4()),
            "sequence": self._next_sequence(task_id),
            "timestamp": timestamp,
            "kind": "status-update",
            "task_id": str(task_id),
            "context_id": str(context_id),
            "status": status,
            "final": final,
        }

    async def notify_lifecycle(
        self,
        task_id: uuid.UUID,
        context_id: uuid.UUID,
        state: str,
        final: bool,
        status_message: str | None = None,
    ) -> None:
        """Queue a lifecycle notification for a task and return at once.

        Delivery happens in the background, in order per task (see
        ``NotificationDispatcher``). Uses the task's webhook, or the global
        webhook from the manifest as a fallback.
        """
        if not self.is_push_supported():
            return
        if self.get_effective_webhook_config(task_id) is None:
            return
        event = self.build_lifecycle_event(
            task_id, context_id, state, final, status_message
        )
        self._enqueue(
            task_id,
            context_id,
            event,
            final=final,
            kind="push",
            extra={"state": state},
        )

    def build_artifact_event(
        self,
        task_id: uuid.UUID,
        context_id: uuid.UUID,
        artifact: Artifact | dict[str, Any],
    ) -> dict[str, Any]:
        """Build an artifact update event payload for push notification."""
        timestamp = datetime.now(timezone.utc).isoformat()
        return {
            "event_id": str(uuid.uuid4()),
            "sequence": self._next_sequence(task_id),
            "timestamp": timestamp,
            "kind": "artifact-update",
            "task_id": str(task_id),
            "context_id": str(context_id),
            "artifact": artifact,
        }

    async def notify_artifact(
        self,
        task_id: uuid.UUID,
        context_id: uuid.UUID,
        artifact: Artifact | dict[str, Any],
    ) -> None:
        """Queue an artifact update notification for a task and return at once.

        A complete artifact counts as a final event (retried on temporary
        failure). A streamed chunk (``append`` without ``last_chunk``) is an
        intermediate event.

        Args:
            task_id: The task that produced the artifact
            context_id: The context of the task
            artifact: The artifact data to notify about
        """
        if not self.is_push_supported():
            return
        if self.get_effective_webhook_config(task_id) is None:
            return
        event = self.build_artifact_event(task_id, context_id, artifact)
        is_dict = isinstance(artifact, dict)
        is_chunk = (
            is_dict and bool(artifact.get("append")) and not artifact.get("last_chunk")
        )
        self._enqueue(
            task_id,
            context_id,
            event,
            final=not is_chunk,
            kind="artifact",
            extra={"artifact_name": artifact.get("name") if is_dict else None},
        )

    def schedule_notification(
        self, task_id: uuid.UUID, context_id: uuid.UUID, state: str, final: bool
    ) -> None:
        """Schedule a notification to be sent asynchronously.

        Uses get_effective_webhook_config to support global webhook fallback.
        """
        if not self.is_push_supported():
            return
        if self.get_effective_webhook_config(task_id) is None:
            return
        asyncio.create_task(self.notify_lifecycle(task_id, context_id, state, final))

    def _jsonrpc_error(
        self,
        response_class: type,
        request_id: Any,
        message: str,
        code: int = JSONRPC_INTERNAL_ERROR_CODE,
    ):
        """Create a JSON-RPC error response."""
        return response_class(
            jsonrpc=JSONRPC_VERSION,
            id=request_id,
            error={"code": code, "message": message},
        )

    def _push_not_supported_response(self, response_class: type, request_id: Any):
        """Create a 'push not supported' error response."""
        return response_class(
            jsonrpc=JSONRPC_VERSION,
            id=request_id,
            error={
                "code": JSONRPC_PUSH_NOT_SUPPORTED_CODE,
                "message": PUSH_NOT_SUPPORTED_MESSAGE,
            },
        )

    def _create_error_response(
        self,
        response_class: type,
        request_id: UUID | str,
        error_class: type,
        message: str,
    ) -> Any:
        """Create a standardized error response."""
        return response_class(
            jsonrpc=JSONRPC_VERSION,
            id=request_id,
            error=error_class(code=JSONRPC_INTERNAL_ERROR_CODE, message=message),
        )

    async def set_task_push_notification(
        self,
        request: SetTaskPushNotificationRequest,
        task_loader,
        persist: bool = False,
        caller_did: str | None = None,
    ) -> SetTaskPushNotificationResponse:
        """Set push notification settings for a task.

        Args:
            request: The JSON-RPC request
            task_loader: Async function to load a task by ID
            persist: Deprecated parameter, now reads from request params
            caller_did: Authenticated caller identity. The caller must own
                the referenced task; otherwise TaskNotFoundError is returned
                (same as a truly missing task — no existence leak).
        """
        if not self.is_push_supported():
            return self._push_not_supported_response(
                SetTaskPushNotificationResponse, request["id"]
            )

        params = request["params"]
        task_id = params["id"]
        push_config = cast(
            PushNotificationConfig, dict(params["push_notification_config"])
        )

        async def task_visible() -> bool:
            if await task_loader(task_id) is None:
                return False
            if self.storage is not None:
                return await self.storage.get_task_owner(task_id) == caller_did
            return True

        not_found = self._create_error_response(
            SetTaskPushNotificationResponse,
            request["id"],
            TaskNotFoundError,
            "Task not found",
        )
        if not await task_visible():
            return not_found

        # A2A Protocol: Read long_running flag from request params
        # If True, persist webhook config to survive server restarts
        is_long_running = params.get("long_running", False)

        try:
            checked = await self.validate_push_config(push_config, caller=caller_did)
            # The lookup can take seconds: the task may have been cleared
            # meanwhile, and a config stored now would outlive it.
            if not await task_visible():
                return not_found
            await self.register_push_config(task_id, checked, persist=is_long_running)
        except WebhookBusyError:
            return self._jsonrpc_error(
                SetTaskPushNotificationResponse,
                request["id"],
                WEBHOOK_BUSY_MESSAGE,
                code=JSONRPC_SERVER_BUSY_CODE,
            )
        except InvalidPushConfigError as exc:
            logger.warning(
                f"Rejected push notification config for task {task_id} to "
                f"{describe_destination(push_config)}: {shown_for_log(str(exc))}"
            )
            return self._jsonrpc_error(
                SetTaskPushNotificationResponse,
                request["id"],
                INVALID_PUSH_CONFIG_MESSAGE,
                code=JSONRPC_INVALID_PARAMS_CODE,
            )

        logger.debug(
            "Registered push notification subscriber",
            task_id=str(task_id),
            subscriber=str(push_config.get("id")),
        )
        return SetTaskPushNotificationResponse(
            jsonrpc=JSONRPC_VERSION,
            id=request["id"],
            result=self.build_task_push_config(task_id),
        )

    async def get_task_push_notification(
        self,
        request: GetTaskPushNotificationRequest,
        caller_did: str | None = None,
    ) -> GetTaskPushNotificationResponse:
        """Get push notification settings for a task. Only the task owner may read."""
        if not self.is_push_supported():
            return self._push_not_supported_response(
                GetTaskPushNotificationResponse, request["id"]
            )

        task_id = request["params"]["task_id"]
        if task_id not in self._push_notification_configs:
            return self._jsonrpc_error(
                GetTaskPushNotificationResponse,
                request["id"],
                PUSH_CONFIG_NOT_FOUND_MESSAGE,
            )

        if self.storage is not None:
            owner = await self.storage.get_task_owner(task_id)
            if owner != caller_did:
                return self._jsonrpc_error(
                    GetTaskPushNotificationResponse,
                    request["id"],
                    PUSH_CONFIG_NOT_FOUND_MESSAGE,
                )

        return GetTaskPushNotificationResponse(
            jsonrpc=JSONRPC_VERSION,
            id=request["id"],
            result=self.build_task_push_config(task_id),
        )

    async def list_task_push_notifications(
        self,
        request: ListTaskPushNotificationConfigRequest,
        caller_did: str | None = None,
    ) -> ListTaskPushNotificationConfigResponse:
        """List push notification configurations for a task. Only the task owner may read."""
        if not self.is_push_supported():
            return self._push_not_supported_response(
                ListTaskPushNotificationConfigResponse, request["id"]
            )

        task_id = request["params"]["id"]
        if task_id not in self._push_notification_configs:
            return self._jsonrpc_error(
                ListTaskPushNotificationConfigResponse,
                request["id"],
                PUSH_CONFIG_NOT_FOUND_MESSAGE,
            )

        if self.storage is not None:
            owner = await self.storage.get_task_owner(task_id)
            if owner != caller_did:
                return self._jsonrpc_error(
                    ListTaskPushNotificationConfigResponse,
                    request["id"],
                    PUSH_CONFIG_NOT_FOUND_MESSAGE,
                )

        return ListTaskPushNotificationConfigResponse(
            jsonrpc=JSONRPC_VERSION,
            id=request["id"],
            result=self.build_task_push_config(task_id),
        )

    async def delete_task_push_notification(
        self,
        request: DeleteTaskPushNotificationConfigRequest,
        delete_from_storage: bool = False,
        caller_did: str | None = None,
    ) -> DeleteTaskPushNotificationConfigResponse:
        """Delete a push notification configuration for a task.

        Args:
            request: The JSON-RPC request
            delete_from_storage: If True, also remove from persistent storage
            caller_did: Authenticated caller. Only the task owner may delete.
        """
        if not self.is_push_supported():
            return self._push_not_supported_response(
                DeleteTaskPushNotificationConfigResponse, request["id"]
            )

        params = request["params"]
        task_id = params["id"]
        config_id = params["push_notification_config_id"]

        existing = self._push_notification_configs.get(task_id)
        if existing is None:
            return self._jsonrpc_error(
                DeleteTaskPushNotificationConfigResponse,
                request["id"],
                PUSH_CONFIG_NOT_FOUND_MESSAGE,
            )

        if self.storage is not None:
            owner = await self.storage.get_task_owner(task_id)
            if owner != caller_did:
                return self._jsonrpc_error(
                    DeleteTaskPushNotificationConfigResponse,
                    request["id"],
                    PUSH_CONFIG_NOT_FOUND_MESSAGE,
                )

        if existing.get("id") != config_id:
            return self._jsonrpc_error(
                DeleteTaskPushNotificationConfigResponse,
                request["id"],
                PUSH_CONFIG_ID_MISMATCH_MESSAGE,
            )

        removed = await self.remove_push_config(
            task_id, delete_from_storage=delete_from_storage
        )
        if removed is None:
            return self._jsonrpc_error(
                DeleteTaskPushNotificationConfigResponse,
                request["id"],
                PUSH_CONFIG_NOT_FOUND_MESSAGE,
            )

        logger.debug(
            "Removed push notification subscriber",
            task_id=str(task_id),
            subscriber=str(config_id),
        )

        return DeleteTaskPushNotificationConfigResponse(
            jsonrpc=JSONRPC_VERSION,
            id=request["id"],
            result={
                "id": task_id,
                "push_notification_config": self._sanitize_push_config(removed),
            },
        )
