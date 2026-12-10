"""Minimal tests for push notification manager."""

from contextlib import AbstractContextManager
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4
import pytest

from bindu.common.protocol.types import PushNotificationConfig
from bindu.server.notifications.push_manager import PushNotificationManager
from bindu.utils.notifications import (
    INVALID_PUSH_CONFIG_MESSAGE,
    WEBHOOK_BUSY_MESSAGE,
    InvalidPushConfigError,
    WebhookBusyError,
)


def _push_enabled_manager(**kwargs: Any) -> PushNotificationManager:
    """A manager whose manifest turns push notifications on."""
    manifest = Mock()
    manifest.capabilities = {"push_notifications": True}
    return PushNotificationManager(manifest=manifest, **kwargs)


def _public_dns(address: str = "93.184.216.34") -> AbstractContextManager[Mock]:
    """Patch the resolver so no test performs a real DNS lookup."""
    return patch(
        "socket.getaddrinfo",
        return_value=[(2, 1, 6, "", (address, 0))],
    )


class TestPushNotificationManager:
    """Test push notification manager functionality."""

    def test_manager_initialization(self):
        """Test manager initializes with default values."""
        manager = PushNotificationManager()

        assert manager.manifest is None
        assert manager.storage is None
        assert manager.notification_service is not None
        assert len(manager._push_notification_configs) == 0
        assert len(manager._notification_sequences) == 0

    def test_manager_initialization_with_manifest(self):
        """Test manager initialization with manifest."""
        mock_manifest = Mock()
        manager = PushNotificationManager(manifest=mock_manifest)

        assert manager.manifest == mock_manifest

    @pytest.mark.asyncio
    async def test_initialize_without_storage(self):
        """Test initialize skips loading when no storage configured."""
        manager = PushNotificationManager()

        await manager.initialize()

        # Should complete without error
        assert len(manager._push_notification_configs) == 0

    @pytest.mark.asyncio
    async def test_initialize_with_storage(self):
        """Test initialize loads configs from storage."""
        mock_storage = AsyncMock()
        mock_storage.load_all_webhook_configs.return_value = {}

        manager = PushNotificationManager(storage=mock_storage)

        await manager.initialize()

        mock_storage.load_all_webhook_configs.assert_called_once()

    def test_is_push_supported_without_manifest(self):
        """Test push support check without manifest."""
        manager = PushNotificationManager()

        assert manager.is_push_supported() is False

    def test_is_push_supported_with_manifest(self):
        """Test push support check with manifest."""
        mock_manifest = Mock()
        mock_manifest.capabilities = {"push_notifications": True}

        manager = PushNotificationManager(manifest=mock_manifest)

        assert manager.is_push_supported() is True

    def test_get_global_webhook_config_without_manifest(self):
        """Test getting global webhook config without manifest."""
        manager = PushNotificationManager()

        config = manager.get_global_webhook_config()

        assert config is None

    def test_get_global_webhook_config_with_url(self):
        """Test getting global webhook config with URL."""
        mock_manifest = Mock()
        mock_manifest.global_webhook_url = "https://example.com/webhook"
        mock_manifest.global_webhook_token = None

        manager = PushNotificationManager(manifest=mock_manifest)

        config = manager.get_global_webhook_config()

        assert config is not None
        assert config["url"] == "https://example.com/webhook"

    def test_get_effective_webhook_config_task_specific(self):
        """Test getting effective config prefers task-specific."""
        mock_manifest = Mock()
        mock_manifest.global_webhook_url = "https://global.com/webhook"

        manager = PushNotificationManager(manifest=mock_manifest)
        task_id = uuid4()

        manager._push_notification_configs[task_id] = {
            "id": task_id,
            "url": "https://task.com/webhook",
        }

        config = manager.get_effective_webhook_config(task_id)

        assert config is not None
        assert config["url"] == "https://task.com/webhook"

    def test_get_effective_webhook_config_falls_back_to_global(self):
        """Test getting effective config falls back to global."""
        mock_manifest = Mock()
        mock_manifest.global_webhook_url = "https://global.com/webhook"
        mock_manifest.global_webhook_token = None

        manager = PushNotificationManager(manifest=mock_manifest)
        task_id = uuid4()

        config = manager.get_effective_webhook_config(task_id)

        assert config is not None
        assert config["url"] == "https://global.com/webhook"

    @pytest.mark.asyncio
    async def test_initialize_loads_persisted_configs(self):
        """Test initialize loads persisted configs from storage."""
        mock_storage = AsyncMock()
        task_id = uuid4()
        persisted_configs = {
            task_id: {"id": task_id, "url": "https://example.com/webhook"}
        }
        mock_storage.load_all_webhook_configs.return_value = persisted_configs

        manager = PushNotificationManager(storage=mock_storage)
        await manager.initialize()

        assert task_id in manager._push_notification_configs
        assert task_id in manager._notification_sequences

    @pytest.mark.asyncio
    async def test_initialize_handles_load_error(self):
        """Test initialize handles errors when loading configs."""
        mock_storage = AsyncMock()
        mock_storage.load_all_webhook_configs.side_effect = Exception("Load error")

        manager = PushNotificationManager(storage=mock_storage)
        await manager.initialize()

        assert len(manager._push_notification_configs) == 0

    def test_is_push_supported_with_dict_capabilities(self):
        """Test push support check with dict capabilities."""
        mock_manifest = Mock()
        mock_manifest.capabilities = {"push_notifications": True}

        manager = PushNotificationManager(manifest=mock_manifest)

        assert manager.is_push_supported() is True

    def test_is_push_supported_with_object_capabilities(self):
        """Test push support check with object capabilities."""
        mock_manifest = Mock()
        mock_capabilities = Mock()
        mock_capabilities.push_notifications = True
        mock_manifest.capabilities = mock_capabilities

        manager = PushNotificationManager(manifest=mock_manifest)

        assert manager.is_push_supported() is True

    def test_is_push_supported_no_capabilities(self):
        """Test push support check when manifest has no capabilities."""
        mock_manifest = Mock()
        mock_manifest.capabilities = None

        manager = PushNotificationManager(manifest=mock_manifest)

        assert manager.is_push_supported() is False

    def test_get_global_webhook_config_with_token(self):
        """Test getting global webhook config with token."""
        mock_manifest = Mock()
        mock_manifest.global_webhook_url = "https://example.com/webhook"
        mock_manifest.global_webhook_token = "secret-token"

        manager = PushNotificationManager(manifest=mock_manifest)
        config = manager.get_global_webhook_config()

        assert config is not None
        assert config["url"] == "https://example.com/webhook"
        assert config["token"] == "secret-token"

    def test_sanitize_push_config_basic(self):
        """Test sanitizing push config with basic fields."""
        manager = PushNotificationManager()
        task_id = uuid4()
        config = cast(
            PushNotificationConfig,
            {
                "id": task_id,
                "url": "https://example.com/webhook",
                "extra_field": "should be removed",
            },
        )

        sanitized = manager._sanitize_push_config(config)

        assert sanitized["id"] == task_id
        assert sanitized["url"] == "https://example.com/webhook"
        assert "extra_field" not in sanitized

    def test_sanitize_push_config_with_token(self):
        """Test sanitizing push config with token."""
        manager = PushNotificationManager()
        task_id = uuid4()
        config = cast(
            PushNotificationConfig,
            {
                "id": task_id,
                "url": "https://example.com/webhook",
                "token": "secret",
            },
        )

        sanitized = manager._sanitize_push_config(config)

        assert sanitized["token"] == "secret"

    def test_sanitize_push_config_with_authentication(self):
        """Test sanitizing push config with authentication."""
        manager = PushNotificationManager()
        task_id = uuid4()
        config = cast(
            PushNotificationConfig,
            {
                "id": task_id,
                "url": "https://example.com/webhook",
                "authentication": {"type": "bearer"},
            },
        )

        sanitized = manager._sanitize_push_config(config)

        assert sanitized["authentication"] == {"type": "bearer"}

    @pytest.mark.asyncio
    async def test_register_push_config_in_memory(self):
        """Test registering push config in memory only."""
        manager = _push_enabled_manager()
        task_id = uuid4()
        config = cast(
            PushNotificationConfig,
            {"id": task_id, "url": "https://example.com/webhook"},
        )

        with _public_dns():
            await manager.register_push_config(task_id, config, persist=False)

        assert task_id in manager._push_notification_configs
        assert task_id in manager._notification_sequences

    @pytest.mark.asyncio
    async def test_register_push_config_with_storage(self):
        """Test registering push config with storage persistence."""
        mock_storage = AsyncMock()
        manager = _push_enabled_manager(storage=mock_storage)
        task_id = uuid4()
        config = cast(
            PushNotificationConfig,
            {"id": task_id, "url": "https://example.com/webhook"},
        )

        with _public_dns():
            await manager.register_push_config(task_id, config, persist=True)

        assert task_id in manager._push_notification_configs
        mock_storage.save_webhook_config.assert_called_once()

    @pytest.mark.asyncio
    async def test_remove_push_config_in_memory(self):
        """Test removing push config from memory."""
        manager = _push_enabled_manager()
        task_id = uuid4()
        config = cast(
            PushNotificationConfig,
            {"id": task_id, "url": "https://example.com/webhook"},
        )

        with _public_dns():
            await manager.register_push_config(task_id, config, persist=False)
        removed = await manager.remove_push_config(task_id, delete_from_storage=False)

        assert removed is not None
        assert removed["id"] == task_id
        assert task_id not in manager._push_notification_configs

    @pytest.mark.asyncio
    async def test_remove_push_config_from_storage(self):
        """Test removing push config from storage."""
        mock_storage = AsyncMock()
        manager = _push_enabled_manager(storage=mock_storage)
        task_id = uuid4()
        config = cast(
            PushNotificationConfig,
            {"id": task_id, "url": "https://example.com/webhook"},
        )

        with _public_dns():
            await manager.register_push_config(task_id, config, persist=True)
        await manager.remove_push_config(task_id, delete_from_storage=True)

        mock_storage.delete_webhook_config.assert_called_once_with(task_id)

    @pytest.mark.asyncio
    async def test_remove_push_config_not_found(self):
        """Test removing non-existent push config."""
        manager = PushNotificationManager()
        task_id = uuid4()

        removed = await manager.remove_push_config(task_id)

        assert removed is None

    def test_get_push_config(self):
        """Test getting push config."""
        manager = PushNotificationManager()
        task_id = uuid4()

        result = manager.get_push_config(task_id)
        assert result is None

    def test_build_task_push_config(self):
        """Test building task push config response."""
        manager = PushNotificationManager()
        task_id = uuid4()
        config = cast(
            PushNotificationConfig,
            {"id": task_id, "url": "https://example.com/webhook"},
        )
        manager._push_notification_configs[task_id] = config

        result = manager.build_task_push_config(task_id)

        assert result["id"] == task_id
        assert (
            result["push_notification_config"]["url"] == "https://example.com/webhook"
        )

    def test_build_task_push_config_not_found(self):
        """Test building task push config when not found."""
        manager = PushNotificationManager()
        task_id = uuid4()

        with pytest.raises(KeyError, match="No push notification configuration"):
            manager.build_task_push_config(task_id)

    def test_next_sequence(self):
        """Test sequence number generation."""
        manager = PushNotificationManager()
        task_id = uuid4()

        seq1 = manager._next_sequence(task_id)
        seq2 = manager._next_sequence(task_id)

        assert seq1 == 1
        assert seq2 == 2

    def test_build_lifecycle_event(self):
        """Test building lifecycle event."""
        manager = PushNotificationManager()
        task_id = uuid4()
        context_id = uuid4()

        event = manager.build_lifecycle_event(task_id, context_id, "completed", True)

        assert event["kind"] == "status-update"
        assert event["task_id"] == str(task_id)
        assert event["context_id"] == str(context_id)
        assert event["status"]["state"] == "completed"
        assert event["final"] is True
        assert "event_id" in event
        assert "sequence" in event
        assert "timestamp" in event

    @pytest.mark.asyncio
    async def test_notify_lifecycle_with_config(self):
        """Test lifecycle notification with webhook config."""
        manager = PushNotificationManager()
        task_id = uuid4()
        context_id = uuid4()
        config = cast(
            PushNotificationConfig,
            {"id": task_id, "url": "https://example.com/webhook"},
        )
        manager._push_notification_configs[task_id] = config

        await manager.notify_lifecycle(task_id, context_id, "completed", True)

    @pytest.mark.asyncio
    async def test_notify_lifecycle_without_config(self):
        """Test lifecycle notification without webhook config."""
        manager = PushNotificationManager()
        task_id = uuid4()
        context_id = uuid4()

        await manager.notify_lifecycle(task_id, context_id, "completed", True)

    def test_log_notification_error_with_delivery_error(self):
        """Test logging notification delivery error."""
        from bindu.utils.notifications import NotificationDeliveryError

        manager = PushNotificationManager()
        task_id = uuid4()
        context_id = uuid4()
        error = NotificationDeliveryError(500, "Failed")

        manager._log_notification_error("lifecycle", task_id, context_id, error)

    def test_log_notification_error_with_generic_error(self):
        """Test logging generic notification error."""
        manager = PushNotificationManager()
        task_id = uuid4()
        context_id = uuid4()
        error = Exception("Generic error")

        manager._log_notification_error("artifact", task_id, context_id, error)


class TestPushConfigGuards:
    """Capability and validation checks around push config registration."""

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("false", False),
            ("False", False),
            ("0", False),
            ("", False),
            ("true", True),
            (" TRUE ", True),
            (False, False),
            (True, True),
        ],
    )
    def test_is_push_supported_parses_string_values(self, value, expected):
        """A capability of "false" (a non-empty string) means off, not on."""
        manifest = Mock()
        manifest.capabilities = {"push_notifications": value}
        manager = PushNotificationManager(manifest=manifest)

        assert manager.is_push_supported() is expected

    @pytest.mark.asyncio
    async def test_register_does_nothing_when_push_disabled(self):
        """With push off, register neither resolves nor stores the config."""
        mock_storage = AsyncMock()
        manager = PushNotificationManager(storage=mock_storage)
        task_id = uuid4()
        config = cast(
            PushNotificationConfig, {"id": task_id, "url": "http://hooks.example/h"}
        )

        with (
            patch("socket.getaddrinfo") as mock_getaddrinfo,
            patch("bindu.server.notifications.push_manager.logger") as mock_logger,
        ):
            await manager.register_push_config(task_id, config, persist=True)

        mock_getaddrinfo.assert_not_called()
        assert manager.get_push_config(task_id) is None
        mock_storage.save_webhook_config.assert_not_called()
        mock_logger.warning.assert_called_once()

    @staticmethod
    def _set_request(task_id: Any, push_config: dict[str, Any]) -> Any:
        return {
            "jsonrpc": "2.0",
            "id": "req-1",
            "method": "tasks/pushNotificationConfig/set",
            "params": {"id": task_id, "push_notification_config": push_config},
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("push_config", "resolved"),
        [
            ({"url": "http://hooks.example/h"}, "169.254.169.254"),
            ({"url": "http://hooks.example:0/h"}, "93.184.216.34"),
            ({"url": "http://hooks.example:70000/h"}, "93.184.216.34"),
            ({"url": "http://[::1/x"}, "93.184.216.34"),
            ({"url": "http://[zz]/x"}, "93.184.216.34"),
            (
                {"url": "http://hooks.example/h", "token": "a\r\nX-Injected: 1"},
                "93.184.216.34",
            ),
            (
                {"url": "http://hooks.example/h", "token": "caf\u00e9\u2603"},
                "93.184.216.34",
            ),
        ],
    )
    async def test_set_rejects_with_generic_invalid_params(self, push_config, resolved):
        """Bad configs get -32602 and a message that echoes no resolver detail."""
        manager = _push_enabled_manager()
        task_id = uuid4()
        config = {"id": uuid4(), **push_config}

        async def task_loader(_task_id):
            return {"id": task_id}

        with _public_dns(resolved):
            response = await manager.set_task_push_notification(
                self._set_request(task_id, config), task_loader
            )

        assert response["error"]["code"] == -32602
        assert response["error"]["message"] == INVALID_PUSH_CONFIG_MESSAGE
        assert resolved not in str(response)
        assert manager.get_push_config(task_id) is None

    @pytest.mark.asyncio
    async def test_set_does_not_register_for_a_task_cleared_during_lookup(self):
        """A clear while the webhook resolves leaves no config for the task."""
        manager = _push_enabled_manager()
        task_id = uuid4()
        tasks: dict[Any, dict[str, Any]] = {task_id: {"id": task_id}}

        async def task_loader(wanted: Any) -> dict[str, Any] | None:
            return tasks.get(wanted)

        async def resolve_while_cleared(*args: Any, **kwargs: Any) -> str:
            tasks.clear()  # contexts/clear lands during the lookup
            return "93.184.216.34"

        with (
            patch.object(
                manager.notification_service,
                "resolve_config",
                AsyncMock(side_effect=resolve_while_cleared),
            ),
            patch.object(manager, "register_push_config", AsyncMock()) as register,
        ):
            response = await manager.set_task_push_notification(
                self._set_request(task_id, {"id": uuid4(), "url": "http://h.example/"}),
                task_loader,
            )

        assert response["error"]["message"] == "Task not found"
        register.assert_not_called()

    @pytest.mark.asyncio
    async def test_set_with_push_disabled_errors_once(self):
        """Push off: set returns the not-supported error and never registers."""
        manager = PushNotificationManager()
        task_id = uuid4()
        with patch.object(manager, "register_push_config", AsyncMock()) as spy:
            response = await manager.set_task_push_notification(
                self._set_request(task_id, {"id": uuid4(), "url": "http://h.example/"}),
                AsyncMock(return_value={"id": task_id}),
            )

        assert response["error"]["code"] == -32005
        spy.assert_not_called()

    @pytest.mark.asyncio
    async def test_set_accepts_valid_config(self):
        """A valid config is stored and echoed back."""
        manager = _push_enabled_manager()
        task_id = uuid4()

        async def task_loader(_task_id):
            return {"id": task_id}

        with _public_dns():
            response = await manager.set_task_push_notification(
                self._set_request(
                    task_id, {"id": uuid4(), "url": "https://hooks.example/h"}
                ),
                task_loader,
            )

        assert "error" not in response
        assert manager.get_push_config(task_id) is not None

    @pytest.mark.asyncio
    async def test_checked_config_registers_without_second_lookup(self):
        """validate_push_config's result is stored without resolving again."""
        manager = _push_enabled_manager()
        task_id = uuid4()
        raw = cast(
            PushNotificationConfig, {"id": task_id, "url": "http://hooks.example/h"}
        )

        with _public_dns() as mock_getaddrinfo:
            checked = await manager.validate_push_config(raw)
            await manager.register_push_config(task_id, checked)

        assert mock_getaddrinfo.call_count == 1
        stored = manager.get_push_config(task_id)
        assert stored == {"id": task_id, "url": "http://hooks.example/h"}
        assert type(stored) is dict  # the marker type is never stored

    @pytest.mark.asyncio
    async def test_plain_config_is_always_resolved_at_registration(self):
        """A plain dict (as parsed from a request) is still checked."""
        manager = _push_enabled_manager()
        task_id = uuid4()
        raw = cast(
            PushNotificationConfig, {"id": task_id, "url": "http://hooks.example/h"}
        )

        with _public_dns("169.254.169.254"):
            with pytest.raises(InvalidPushConfigError):
                await manager.register_push_config(task_id, raw)
        assert manager.get_push_config(task_id) is None

    @pytest.mark.asyncio
    async def test_set_with_full_webhook_pool_returns_busy(self):
        """A full pool answers set with a retryable error instead of queueing."""
        manager = _push_enabled_manager()
        task_id = uuid4()
        with patch.object(
            manager.notification_service,
            "resolve_config",
            AsyncMock(
                side_effect=WebhookBusyError("All webhook lookup slots are in use.")
            ),
        ):
            response = await manager.set_task_push_notification(
                self._set_request(task_id, {"id": uuid4(), "url": "http://h.example/"}),
                AsyncMock(return_value={"id": task_id}),
            )

        assert response["error"]["code"] == -32603
        assert response["error"]["message"] == WEBHOOK_BUSY_MESSAGE
        assert manager.get_push_config(task_id) is None

    @pytest.mark.parametrize(
        "exc",
        [
            InvalidPushConfigError("hostname could not be resolved: NXDOMAIN"),
            WebhookBusyError("All webhook lookup slots are in use."),
        ],
    )
    def test_expected_send_failures_log_one_line_without_token(self, exc):
        """Send-time config and capacity failures: one warning, no traceback."""
        manager = _push_enabled_manager()
        token = "tok-should-not-appear"

        def failing_send():
            config = {"url": "http://h.example/", "token": token}  # noqa: F841
            raise exc

        with patch("bindu.server.notifications.push_manager.logger") as mock_logger:
            try:
                failing_send()
            except type(exc) as caught:
                manager._log_notification_error("push", uuid4(), uuid4(), caught)

        mock_logger.warning.assert_called_once()
        mock_logger.opt.assert_not_called()
        mock_logger.error.assert_not_called()
        assert token not in repr(mock_logger.mock_calls)
