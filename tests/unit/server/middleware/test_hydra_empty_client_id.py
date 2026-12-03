"""HydraMiddleware fails closed on a token without a client_id (F4).

An active token whose introspection carries no ``client_id`` used to pass
through with ``client_id=""``. ``a2a_protocol`` maps that to
``caller_did=None``, the anonymous principal, which sees every row in
``tasks/list`` and ``contexts/list``. The middleware now answers 401.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, Mock

import pytest

from bindu.server.middleware.auth.hydra import HydraMiddleware


def _middleware(monkeypatch) -> tuple[HydraMiddleware, AsyncMock]:
    """Return the middleware and the wrapped app mock it forwards to."""
    monkeypatch.setattr(HydraMiddleware, "_initialize_provider", lambda self: None)
    config = Mock()
    config.public_endpoints = []
    config.allowed_dids = None
    app = AsyncMock()
    mw = HydraMiddleware(app=app, auth_config=config)
    mw.hydra_client = AsyncMock()
    return mw, app


async def _run(mw: HydraMiddleware, monkeypatch, payload: dict) -> list[dict]:
    async def fake_validate_token(token):
        return payload

    monkeypatch.setattr(mw, "_validate_token", fake_validate_token)

    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    async def receive():
        return {"type": "http.request", "body": b"{}", "more_body": False}

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/",
        "raw_path": b"/",
        "query_string": b"",
        "headers": [(b"authorization", b"Bearer faketoken")],
        "scheme": "http",
        "server": ("testserver", 80),
        "client": ("127.0.0.1", 12345),
        "root_path": "",
    }
    await mw(scope, receive, send)
    return sent


def _status(sent: list[dict]) -> int | None:
    starts = [m for m in sent if m.get("type") == "http.response.start"]
    return starts[0]["status"] if starts else None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"sub": "x", "active": True},  # client_id missing
        {"sub": "x", "active": True, "client_id": ""},
        {"sub": "x", "active": True, "client_id": "   "},
        {"sub": "x", "active": True, "client_id": None},
    ],
    ids=["missing", "empty", "whitespace", "none"],
)
async def test_token_without_client_id_is_rejected(monkeypatch, payload):
    """F-S5: auth on, valid token, empty client_id -> 401, app not called."""
    mw, app = _middleware(monkeypatch)

    sent = await _run(mw, monkeypatch, payload)

    assert _status(sent) == 401
    app.assert_not_awaited()


@pytest.mark.asyncio
async def test_token_with_client_id_is_forwarded(monkeypatch):
    """A normal (non-DID) client_id still reaches the app with user context."""
    mw, app = _middleware(monkeypatch)

    await _run(
        mw, monkeypatch, {"sub": "x", "active": True, "client_id": "legacy-client"}
    )

    app.assert_awaited_once()
    assert app.await_args is not None
    forwarded_scope = app.await_args.args[0]
    assert forwarded_scope["state"]["user"]["client_id"] == "legacy-client"
