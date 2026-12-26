"""Payment identifiers never reach the uvicorn access log."""

import io
import logging
import logging.config
from unittest.mock import patch

import pytest
from uvicorn.config import LOGGING_CONFIG

from bindu.utils import server_runner
from bindu.utils.server_runner import PaymentPathRedactor, install_access_log_redaction

SECRET_ID = "sess_4f3c2a1b9e8d"
PAYMENT = '{"x402Version":1,"payload":{"signature":"0xdeadbeefcafe"}}'


@pytest.fixture
def access_log():
    """Configure logging the way uvicorn.run does and capture access lines."""
    access_logger = logging.getLogger("uvicorn.access")
    saved_filters = list(access_logger.filters)
    install_access_log_redaction()
    logging.config.dictConfig(LOGGING_CONFIG)  # what uvicorn.run does at startup
    buffer = io.StringIO()
    capture = logging.StreamHandler(buffer)
    capture.setFormatter(logging.Formatter("%(message)s"))
    access_logger.addHandler(capture)
    yield access_logger, buffer
    access_logger.removeHandler(capture)
    access_logger.filters[:] = saved_filters


def _log(access_logger, path, status=200):
    # Same call shape as uvicorn's HTTP protocol implementations.
    access_logger.info(
        '%s - "%s %s HTTP/%s" %d', "127.0.0.1:50000", "GET", path, "1.1", status
    )


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        (
            f"/payment-capture?session_id={SECRET_ID}&payment={PAYMENT}",
            "/payment-capture?[redacted]",
        ),
        (f"/payment-capture/?session_id={SECRET_ID}", "/payment-capture/?[redacted]"),
        (f"/api/payment-status/{SECRET_ID}", "/api/payment-status/[redacted]"),
        (
            f"/api/payment-status/{SECRET_ID}?wait=1",
            "/api/payment-status/[redacted]",
        ),
        # Under a Mount("/agent", ...) or --root-path /agent.
        (
            f"/agent/payment-capture?session_id={SECRET_ID}&payment={PAYMENT}",
            "/agent/payment-capture?[redacted]",
        ),
        (
            f"/agent/api/payment-status/{SECRET_ID}",
            "/agent/api/payment-status/[redacted]",
        ),
    ],
)
def test_payment_paths_are_redacted(access_log, path, expected):
    access_logger, buffer = access_log
    _log(access_logger, path)
    line = buffer.getvalue()
    assert f'"GET {expected} HTTP/1.1" 200' in line
    assert SECRET_ID not in line
    assert "signature" not in line and "deadbeef" not in line


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/payment-capture",
        "/agent/payment-capture",
        "/payment-captures?x=1",
        "/.well-known/agent.json?x=1",
        "/health",
    ],
)
def test_other_paths_are_untouched(access_log, path):
    access_logger, buffer = access_log
    _log(access_logger, path)
    assert f'"GET {path} HTTP/1.1" 200' in buffer.getvalue()


def test_filter_is_installed_once():
    access_logger = logging.getLogger("uvicorn.access")
    saved = list(access_logger.filters)
    try:
        install_access_log_redaction()
        install_access_log_redaction()
        assert (
            sum(isinstance(f, PaymentPathRedactor) for f in access_logger.filters) == 1
        )
    finally:
        access_logger.filters[:] = saved


def test_run_server_installs_the_filter_before_starting_uvicorn():
    access_logger = logging.getLogger("uvicorn.access")
    saved = list(access_logger.filters)
    access_logger.filters[:] = [
        f for f in saved if not isinstance(f, PaymentPathRedactor)
    ]
    seen = []

    def fake_run(app, **kwargs):
        seen.append(
            any(isinstance(f, PaymentPathRedactor) for f in access_logger.filters)
        )

    try:
        with (
            patch.object(server_runner, "setup_signal_handlers"),
            patch.object(server_runner.uvicorn, "run", side_effect=fake_run),
        ):
            server_runner.run_server(object(), "127.0.0.1", 3851, display_info=False)
    finally:
        access_logger.filters[:] = saved
    assert seen == [True]
