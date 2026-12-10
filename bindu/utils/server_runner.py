"""Server startup and shutdown utilities.

This module provides utilities for starting uvicorn servers with proper
signal handling and graceful shutdown.
"""

import logging
import signal
import sys
import threading
from typing import Any

import uvicorn

from bindu.utils.logging import get_logger

logger = get_logger("bindu.utils.server_runner")

_PAYMENT_STATUS_PREFIX = "/api/payment-status/"
_PAYMENT_CAPTURE_SUFFIXES = ("/payment-capture", "/payment-capture/")


class PaymentPathRedactor(logging.Filter):
    """Redact payment identifiers from uvicorn access-log lines.

    uvicorn logs ``'%s - "%s %s HTTP/%s" %d'`` with the path and query string
    as the third argument. For ``/payment-capture`` the query string (session
    id and the signed payment payload) is replaced; for
    ``/api/payment-status/<id>`` the id segment is. Both match under a mount
    prefix or ``root_path`` too (``/agent/payment-capture?...``), since
    uvicorn logs the full path.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        """Rewrite the path argument of a matching record; never drop records."""
        args = record.args
        if not isinstance(args, tuple) or len(args) < 3:
            return True
        path = args[2]
        if not isinstance(path, str):
            return True
        route, _, query = path.partition("?")
        status_at = route.find(_PAYMENT_STATUS_PREFIX)
        if status_at >= 0:
            redacted = route[: status_at + len(_PAYMENT_STATUS_PREFIX)] + "[redacted]"
        elif route.endswith(_PAYMENT_CAPTURE_SUFFIXES) and query:
            redacted = route + "?[redacted]"
        else:
            return True
        record.args = (*args[:2], redacted, *args[3:])
        return True


def install_access_log_redaction() -> None:
    """Attach ``PaymentPathRedactor`` to the ``uvicorn.access`` logger once.

    A logger-level filter survives uvicorn's own ``dictConfig`` call at
    startup, which replaces handlers but keeps filters.
    """
    access_logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, PaymentPathRedactor) for f in access_logger.filters):
        access_logger.addFilter(PaymentPathRedactor())


def setup_signal_handlers() -> None:
    """Register signal handlers for graceful shutdown.

    Registers handlers for SIGINT (Ctrl+C) and SIGTERM (Docker/systemd stop).
    Skips registration if not running in the main thread (e.g., when uvicorn
    is started in a background thread by the gRPC registration flow).
    """
    if threading.current_thread() is not threading.main_thread():
        logger.debug("Skipping signal handler registration (not in main thread)")
        return

    def handle_shutdown(signum: int, frame: Any) -> None:
        """Handle shutdown signals gracefully."""
        signal_name = signal.Signals(signum).name
        logger.info(f"\n🛑 Received {signal_name}, initiating graceful shutdown...")
        logger.info("Cleaning up resources (storage, scheduler, tasks)...")
        # uvicorn will handle the actual cleanup via lifespan context
        sys.exit(0)

    # Register signal handlers
    signal.signal(signal.SIGINT, handle_shutdown)  # Ctrl+C
    signal.signal(signal.SIGTERM, handle_shutdown)  # Docker/systemd stop

    logger.debug("Signal handlers registered for graceful shutdown")


def run_server(
    app: Any,
    host: str,
    port: int,
    display_info: bool = True,
    ssl_kwargs: dict[str, Any] | None = None,
) -> None:
    """Run uvicorn server with graceful shutdown handling.

    Supports being called from both the main thread (normal bindufy flow)
    and from a background thread (gRPC registration flow via _bindufy_core
    with run_server_in_background=True).

    Args:
        app: ASGI application to serve
        host: Host address to bind to
        port: Port number to bind to
        display_info: Whether to display startup info messages
        ssl_kwargs: Optional dict produced by ``MTLSAgentExtension.get_uvicorn_ssl_kwargs``.
            When provided, uvicorn serves over TLS with mutual-auth verification
            of peer client certificates against the bundled CA.
    """
    # Setup signal handlers (skips automatically if not in main thread)
    setup_signal_handlers()
    install_access_log_redaction()

    scheme = "https" if ssl_kwargs else "http"
    if display_info:
        logger.info(f"Starting uvicorn server at {scheme}://{host}:{port}...")
        if ssl_kwargs:
            logger.info(
                "mTLS enabled — clients must present a cert chained to the CA bundle"
            )
        logger.info("Press Ctrl+C to stop the server gracefully")

    try:
        uvicorn.run(app, host=host, port=port, **(ssl_kwargs or {}))
    except KeyboardInterrupt:
        # This shouldn't be reached due to signal handler, but just in case
        logger.info("\n🛑 Server interrupted, shutting down...")
    finally:
        # Note: Cleanup happens in BinduApplication's lifespan context manager
        logger.info("✅ Server stopped cleanly")
