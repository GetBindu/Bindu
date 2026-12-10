"""Pytest configuration and fixtures for Bindu tests.

OpenTelemetry and x402 are both runtime deps now; the conftest_stubs
that shadowed them with in-memory fakes are gone. Tests run against
the real installs.
"""

# ============================================================================
# PYTEST CONFIGURATION
# ============================================================================

import asyncio  # noqa: E402

import pytest  # noqa: E402


@pytest.fixture(scope="session")
def event_loop():
    """Create an event loop for the test session.

    This fixture ensures all async tests share the same event loop,
    preventing issues with multiple event loops in tests.
    """
    loop = asyncio.get_event_loop_policy().new_event_loop()
    yield loop
    loop.close()


# ============================================================================
# FIXTURE IMPORTS
# All fixtures are now organized in tests/fixtures/ for better maintainability
# ============================================================================

pytest_plugins = [
    "tests.fixtures.storage_fixtures",
    "tests.fixtures.auth_fixtures",
    "tests.fixtures.payment_fixtures",
    "tests.fixtures.mock_fixtures",
]


@pytest.fixture
def allow_test_webhook_networks(monkeypatch):
    """Let client-supplied webhooks reach loopback and TEST-NET-3.

    This is what an operator could allow with
    NOTIFICATIONS__ALLOWED_WEBHOOK_NETWORKS. For tests whose webhook receiver is a local stub server, or a
    203.0.113.0/24 placeholder that is never routed. By default a client's
    webhook may only reach public addresses.
    """
    from bindu.settings import app_settings

    monkeypatch.setattr(
        app_settings.notifications,
        "allowed_webhook_networks",
        ["127.0.0.0/8", "::1/128", "203.0.113.0/24"],
    )
