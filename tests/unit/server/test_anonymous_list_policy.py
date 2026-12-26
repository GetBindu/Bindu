"""Anonymous ``tasks/list`` and ``contexts/list`` off loopback.

A caller with no identity would see every caller's rows from the two list
methods, so they are refused unless the agent is bound to loopback or the
operator set ``AUTH__ALLOW_ANONYMOUS_LIST=true``. The bind is decided once at
startup from the application's URL, never from request headers. Point
operations are not affected.
"""

from __future__ import annotations

import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import uuid4

import pytest
from loguru import logger as loguru_logger
from starlette.testclient import TestClient

from bindu.common.models import AgentManifest
from bindu.server.applications import BinduApplication
from bindu.server.handlers import task_handlers as task_handlers_module
from bindu.server.handlers.context_handlers import ContextHandlers
from bindu.server.handlers.task_handlers import TaskHandlers
from bindu.settings import app_settings
from bindu.utils import task_telemetry

AUTH_REQUIRED = -32009
LIST_METHODS = ["tasks/list", "contexts/list"]


@pytest.fixture
def auth_off(monkeypatch):
    monkeypatch.setattr(app_settings.auth, "enabled", False)
    monkeypatch.setattr(app_settings.auth, "allow_anonymous_list", False)
    monkeypatch.setattr(app_settings.mtls, "enabled", False)


def _manifest() -> Mock:
    manifest = Mock(spec=AgentManifest)
    manifest.name = "test-agent"
    manifest.capabilities = {}
    manifest.did_extension = Mock(did="did:bindu:test:agent")
    return manifest


def _rpc(method: str, params: dict | None = None) -> Any:
    return {
        "jsonrpc": "2.0",
        "id": str(uuid4()),
        "method": method,
        "params": params or {},
    }


def _call(app: BinduApplication, method: str, headers: dict | None = None) -> dict:
    with TestClient(app) as client:
        response = client.post("/", json=_rpc(method), headers=headers or {})
    assert response.status_code == 200, response.text
    return response.json()


def _refused(body: dict) -> bool:
    return body.get("error", {}).get("code") == AUTH_REQUIRED


@pytest.fixture
def loguru_records(monkeypatch):
    """Capture Bindu's loguru records; start each test with a fresh refusal
    rate limit."""
    monkeypatch.setattr(task_handlers_module, "_last_refusal_warning", None)
    records: list[dict] = []
    sink_id = loguru_logger.add(
        lambda message: records.append(message.record), level="DEBUG"
    )
    yield records
    loguru_logger.remove(sink_id)


def _refusal_records(records: list[dict]) -> list[dict]:
    return [r for r in records if r["message"].startswith("Refused anonymous")]


def _creator(response_class, request_id, error_class, message, code=-32001):
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": message},
    }


class TestHandlers:
    @pytest.mark.asyncio
    async def test_anonymous_list_tasks_refused_by_default(self):
        storage = AsyncMock()
        handler = TaskHandlers(
            scheduler=Mock(), storage=storage, error_response_creator=_creator
        )

        response = await handler.list_tasks(_rpc("tasks/list"))

        assert response["error"]["code"] == AUTH_REQUIRED
        assert "AUTH__ALLOW_ANONYMOUS_LIST=true" in response["error"]["message"]
        assert "AUTH__ENABLED=true" in response["error"]["message"]
        storage.list_tasks.assert_not_called()

    @pytest.mark.asyncio
    async def test_anonymous_list_contexts_refused_by_default(self):
        storage = AsyncMock()
        handler = ContextHandlers(storage=storage, error_response_creator=_creator)

        response = await handler.list_contexts(_rpc("contexts/list"))

        assert response["error"]["code"] == AUTH_REQUIRED
        assert "contexts/list" in response["error"]["message"]
        storage.list_contexts.assert_not_called()

    @pytest.mark.asyncio
    async def test_authenticated_caller_still_scoped(self):
        """A caller with an identity lists only its own rows, whatever the
        anonymous-list decision is."""
        storage = AsyncMock()
        storage.list_tasks.return_value = []
        storage.list_contexts.return_value = []
        tasks = TaskHandlers(
            scheduler=Mock(), storage=storage, error_response_creator=_creator
        )
        contexts = ContextHandlers(storage=storage, error_response_creator=_creator)

        task_response = await tasks.list_tasks(
            _rpc("tasks/list", {"length": 5}), caller_did="did:bindu:alice"
        )
        context_response = await contexts.list_contexts(
            _rpc("contexts/list", {"length": 5}), caller_did="did:bindu:alice"
        )

        assert task_response["result"] == []
        assert context_response["result"] == []
        storage.list_tasks.assert_called_once_with(5, owner_did="did:bindu:alice")
        storage.list_contexts.assert_called_once_with(5, owner_did="did:bindu:alice")


@pytest.fixture
def telemetry(monkeypatch):
    """Replace the tracer and counters the list operations report to."""
    tracer = MagicMock()
    span = tracer.start_as_current_span.return_value.__enter__.return_value
    task_counter = Mock()
    context_counter = Mock()
    monkeypatch.setattr(task_telemetry, "tracer", tracer)
    monkeypatch.setattr(task_telemetry, "task_counter", task_counter)
    monkeypatch.setattr(task_telemetry, "task_duration", Mock())
    monkeypatch.setattr(task_telemetry, "context_counter", context_counter)
    return {
        "tracer": tracer,
        "span": span,
        "counters": {"tasks/list": task_counter, "contexts/list": context_counter},
    }


def _handlers(storage, allowed: bool) -> dict:
    return {
        "tasks/list": TaskHandlers(
            scheduler=Mock(),
            storage=storage,
            error_response_creator=_creator,
            anonymous_list_allowed=allowed,
        ).list_tasks,
        "contexts/list": ContextHandlers(
            storage=storage,
            error_response_creator=_creator,
            anonymous_list_allowed=allowed,
        ).list_contexts,
    }


class TestRefusalTelemetry:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", LIST_METHODS)
    async def test_refusal_is_not_a_traced_success(self, telemetry, method):
        """A refused call must not open a span or add to the success
        counter, so refusals do not inflate the success metrics."""
        call = _handlers(AsyncMock(), allowed=False)[method]

        response = await call(_rpc(method))

        assert response["error"]["code"] == AUTH_REQUIRED
        telemetry["tracer"].start_as_current_span.assert_not_called()
        telemetry["span"].set_status.assert_not_called()
        telemetry["counters"][method].add.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", LIST_METHODS)
    async def test_permitted_call_still_traced(self, telemetry, method):
        storage = AsyncMock()
        storage.list_tasks.return_value = []
        storage.list_contexts.return_value = []
        call = _handlers(storage, allowed=True)[method]

        response = await call(_rpc(method))

        assert response["result"] == []
        telemetry["tracer"].start_as_current_span.assert_called_once()
        telemetry["span"].set_status.assert_called_once()
        counter = telemetry["counters"][method]
        counter.add.assert_called_once()
        assert counter.add.call_args.args[1]["status"] == "success"


class TestRefusalLogging:
    @pytest.mark.asyncio
    async def test_each_refusal_logged_once_rate_limited(self, loguru_records):
        storage = AsyncMock()
        tasks = TaskHandlers(
            scheduler=Mock(), storage=storage, error_response_creator=_creator
        )
        contexts = ContextHandlers(storage=storage, error_response_creator=_creator)

        await tasks.list_tasks(_rpc("tasks/list"))
        await contexts.list_contexts(_rpc("contexts/list"))
        await tasks.list_tasks(_rpc("tasks/list"))

        refusals = _refusal_records(loguru_records)
        assert [r["level"].name for r in refusals] == ["WARNING", "DEBUG", "DEBUG"]
        assert "Refused anonymous tasks/list" in refusals[0]["message"]
        assert "Refused anonymous contexts/list" in refusals[1]["message"]
        assert "no identity" in refusals[0]["message"]
        assert "loopback" in refusals[0]["message"]

    @pytest.mark.asyncio
    async def test_warning_again_after_the_interval(self, loguru_records, monkeypatch):
        handler = TaskHandlers(
            scheduler=Mock(), storage=AsyncMock(), error_response_creator=_creator
        )

        await handler.list_tasks(_rpc("tasks/list"))
        await handler.list_tasks(_rpc("tasks/list"))
        # Pretend the last warning was logged more than one interval ago.
        monkeypatch.setattr(
            task_handlers_module,
            "_last_refusal_warning",
            time.monotonic() - task_handlers_module._REFUSAL_LOG_INTERVAL_SECONDS - 1,
        )
        await handler.list_tasks(_rpc("tasks/list"))

        levels = [r["level"].name for r in _refusal_records(loguru_records)]
        assert levels == ["WARNING", "DEBUG", "WARNING"]

    @pytest.mark.asyncio
    async def test_refusal_not_logged_as_completed(self, loguru_records):
        storage = AsyncMock()
        storage.list_tasks.return_value = []
        refused = TaskHandlers(
            scheduler=Mock(), storage=storage, error_response_creator=_creator
        )
        allowed = TaskHandlers(
            scheduler=Mock(),
            storage=storage,
            error_response_creator=_creator,
            anonymous_list_allowed=True,
        )

        await refused.list_tasks(_rpc("tasks/list"))
        assert not [
            r for r in loguru_records if "completed successfully" in r["message"]
        ]

        await allowed.list_tasks(_rpc("tasks/list"))
        completed = [
            r for r in loguru_records if "completed successfully" in r["message"]
        ]
        assert len(completed) == 1
        assert _refusal_records(loguru_records)[0]["level"].name == "WARNING"


class TestThroughTheApplication:
    @pytest.mark.parametrize("method", LIST_METHODS)
    @pytest.mark.parametrize(
        "url", ["http://0.0.0.0:3861", "https://agent.example.com", "http://[::1"]
    )
    def test_anonymous_off_loopback_refused(self, auth_off, method, url):
        app = BinduApplication(manifest=_manifest(), url=url)

        body = _call(app, method)

        assert _refused(body), body
        assert "AUTH__ALLOW_ANONYMOUS_LIST=true" in body["error"]["message"]

    @pytest.mark.parametrize("method", LIST_METHODS)
    @pytest.mark.parametrize("url", ["http://localhost:3860", "http://127.0.0.1:3860"])
    def test_anonymous_on_loopback_allowed(self, auth_off, method, url):
        app = BinduApplication(manifest=_manifest(), url=url)

        body = _call(app, method)

        assert body.get("result") == [], body

    @pytest.mark.parametrize("method", LIST_METHODS)
    def test_opt_in_allows_anonymous_off_loopback(self, auth_off, monkeypatch, method):
        monkeypatch.setattr(app_settings.auth, "allow_anonymous_list", True)
        app = BinduApplication(manifest=_manifest(), url="http://0.0.0.0:3861")

        body = _call(app, method)

        assert body.get("result") == [], body

    @pytest.mark.parametrize("method", LIST_METHODS)
    def test_mtls_without_hydra_counts_as_anonymous(
        self, auth_off, monkeypatch, method
    ):
        """mTLS gives no caller identity, so the lists stay refused."""
        monkeypatch.setattr(app_settings.mtls, "enabled", True)
        monkeypatch.setattr(app_settings.mtls, "mode", "mtls")
        monkeypatch.setattr(app_settings.mtls, "require_client_cert", False)
        app = BinduApplication(manifest=_manifest(), url="https://0.0.0.0:3861")

        body = _call(app, method)

        assert app._mtls_auth_active is True
        assert _refused(body), body

    @pytest.mark.parametrize("method", LIST_METHODS)
    def test_tunnel_url_assigned_after_init_counts(self, auth_off, method):
        """bindufy swaps app.url for the tunnel URL after construction; the
        decision is made at startup, so the public URL is the one that counts."""
        app = BinduApplication(manifest=_manifest(), url="http://localhost:3860")
        app.url = "https://abc123.tunnel.example.com"

        body = _call(app, method)

        assert _refused(body), body

    @pytest.mark.parametrize("method", LIST_METHODS)
    def test_request_headers_cannot_claim_loopback(self, auth_off, method):
        app = BinduApplication(manifest=_manifest(), url="http://0.0.0.0:3861")
        headers = {
            "Host": "localhost",
            "X-Forwarded-Host": "127.0.0.1",
            "X-Forwarded-For": "127.0.0.1",
            "X-Real-IP": "127.0.0.1",
            "Forwarded": "for=127.0.0.1;host=localhost",
        }

        body = _call(app, method, headers=headers)

        assert _refused(body), body

    def test_request_host_cannot_revoke_loopback(self, auth_off):
        app = BinduApplication(manifest=_manifest(), url="http://localhost:3860")

        body = _call(app, "tasks/list", headers={"Host": "agent.example.com"})

        assert body.get("result") == [], body

    def test_point_operations_unchanged_off_loopback(self, auth_off):
        """tasks/get is not gated: an unknown id is 'not found', not 'auth'."""
        app = BinduApplication(manifest=_manifest(), url="http://0.0.0.0:3861")

        with TestClient(app) as client:
            response = client.post(
                "/", json=_rpc("tasks/get", {"task_id": str(uuid4())})
            )

        body = response.json()
        assert body["error"]["code"] != AUTH_REQUIRED, body
