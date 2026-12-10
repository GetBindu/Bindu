"""Tests for logging utilities."""

from bindu.utils.logging import get_logger, configure_logger


class TestLogging:
    """Test logging utility functions."""

    def test_get_logger_returns_logger(self):
        """Test getting a logger returns a loguru logger."""
        logger = get_logger("test_module")

        # Loguru logger has specific methods
        assert hasattr(logger, "info")
        assert hasattr(logger, "debug")
        assert hasattr(logger, "error")

    def test_get_logger_with_different_names(self):
        """Test getting loggers with different names."""
        logger1 = get_logger("module1")
        logger2 = get_logger("module2")

        # Both should be valid loggers
        assert hasattr(logger1, "info")
        assert hasattr(logger2, "info")

    def test_configure_logger_basic(self):
        """Test basic logger configuration."""
        # Should not raise error
        configure_logger()

    def test_configure_logger_docker_mode(self):
        """Test logger configuration in docker mode."""
        # Should not raise error
        configure_logger(docker_mode=True)

    def test_configure_logger_with_log_level(self):
        """Test logger configuration with custom log level."""
        # Should not raise error
        configure_logger(log_level="DEBUG")


class TestLoggingSinkSafety:
    """The file and console sinks must not leak or drop logged values."""

    @staticmethod
    def _configure_with_mock(monkeypatch, tmp_path):
        """Run configure_logger against a mock loguru logger; return add() calls."""
        from unittest.mock import MagicMock

        import bindu.utils.logging as bindu_logging
        from bindu.settings import app_settings

        mock_logger = MagicMock()
        monkeypatch.setattr(bindu_logging, "logger", mock_logger)
        monkeypatch.setattr(bindu_logging, "_is_logging_configured", False)
        monkeypatch.setattr(app_settings.logging, "log_dir", str(tmp_path))
        bindu_logging.configure_logger(log_level="INFO")
        return mock_logger.add.call_args_list

    def test_file_sink_does_not_write_local_variables(self, monkeypatch, tmp_path):
        """diagnose=False keeps local variable values out of tracebacks on disk."""
        from pathlib import Path

        calls = self._configure_with_mock(monkeypatch, tmp_path)
        file_calls = [c for c in calls if isinstance(c.args[0], Path)]

        assert len(file_calls) == 1
        assert file_calls[0].kwargs["diagnose"] is False

    def test_console_sink_keeps_records_with_markup_like_text(
        self, monkeypatch, tmp_path
    ):
        """Text like "[/red]" in a logged value is printed, not parsed as markup."""
        import io
        import logging

        from rich.console import Console
        from rich.logging import RichHandler

        calls = self._configure_with_mock(monkeypatch, tmp_path)
        handlers = [c.args[0] for c in calls if isinstance(c.args[0], RichHandler)]
        assert len(handlers) == 1
        handler = handlers[0]
        assert handler.markup is False

        buffer = io.StringIO()
        handler.console = Console(file=buffer, width=200)
        record = logging.LogRecord(
            "bindu", logging.WARNING, __file__, 1, "value=[/red] [bold]x", None, None
        )
        handler.emit(record)

        assert "value=[/red] [bold]x" in buffer.getvalue()

    def test_console_sink_does_not_write_local_variables(self, monkeypatch, tmp_path):
        """The console sink (the only sink in docker_mode) also has diagnose off."""
        from rich.logging import RichHandler

        calls = self._configure_with_mock(monkeypatch, tmp_path)
        console_calls = [c for c in calls if isinstance(c.args[0], RichHandler)]

        assert len(console_calls) == 1
        assert console_calls[0].kwargs["diagnose"] is False

    def test_console_traceback_omits_local_values(self, monkeypatch, tmp_path):
        """End to end: a logged exception doesn't print a local token value."""
        import io
        import uuid

        from loguru import logger as real_logger
        from rich.console import Console
        from rich.logging import RichHandler

        calls = self._configure_with_mock(monkeypatch, tmp_path)
        call = next(c for c in calls if isinstance(c.args[0], RichHandler))
        handler = call.args[0]
        buffer = io.StringIO()
        handler.console = Console(file=buffer, width=200)

        # Built at runtime so it can only appear as a local variable's value,
        # never as source text quoted in the traceback.
        marker = "tok-" + uuid.uuid4().hex

        def send_with_token(token=marker):
            raise ValueError("delivery failed for " + "x" * len(token))

        sink_id = real_logger.add(handler, **call.kwargs)
        try:
            try:
                send_with_token()
            except ValueError:
                real_logger.exception("push failed")
        finally:
            real_logger.remove(sink_id)

        output = buffer.getvalue()
        assert "push failed" in output
        assert marker not in output

    def test_rich_traceback_hook_hides_locals_by_default(self):
        """Uncaught exceptions don't print local values unless an operator opts in."""
        from bindu.settings import LoggingSettings

        assert LoggingSettings.model_fields["show_locals"].default is False

    def test_show_locals_is_off_when_loaded_from_the_environment(
        self, monkeypatch, tmp_path
    ):
        """The loaded setting (env + .env), not just the field default, is off.

        Checks a fresh object: ``app_settings`` was built at import time and
        rightly keeps an opt-in the developer had set then.
        """
        from bindu.settings import LoggingSettings

        monkeypatch.delenv("LOGGING__SHOW_LOCALS", raising=False)
        monkeypatch.chdir(tmp_path)  # no stray .env
        assert LoggingSettings().show_locals is False

    def test_show_locals_can_only_be_turned_on_explicitly(self, monkeypatch, tmp_path):
        """LOGGING__SHOW_LOCALS=true is the documented opt-in for local debugging."""
        from bindu.settings import LoggingSettings

        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("LOGGING__SHOW_LOCALS", "true")
        assert LoggingSettings().show_locals is True
