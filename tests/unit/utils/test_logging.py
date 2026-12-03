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
