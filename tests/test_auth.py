"""Tests for the API-key middleware and app construction."""

import pytest

import server

pytestmark = pytest.mark.anyio

TOKEN = "t" * 40


async def run(headers, scope_type="http"):
    """Send one request through ``ApiKeyMiddleware``.

    :param headers: Raw ASGI headers.
    :param scope_type: ASGI scope type.
    :return: ``(inner_app_called, sent_messages, middleware)``.
    """
    called = []
    sent = []

    async def inner(scope, receive, send):
        called.append(scope)

    async def send(message):
        sent.append(message)

    mw = server.ApiKeyMiddleware(inner, TOKEN)
    scope = {
        "type": scope_type,
        "method": "POST",
        "path": "/mcp",
        "headers": headers,
    }
    await mw(scope, None, send)
    return bool(called), sent, mw


async def test_valid_key_passes():
    """The right key reaches the MCP app."""
    passed, sent, _ = await run([(b"x-api-key", TOKEN.encode())])
    assert passed
    assert sent == []


async def test_key_whitespace_is_ignored():
    """Surrounding whitespace in the header is tolerated."""
    passed, _, _ = await run([(b"x-api-key", f" {TOKEN} ".encode())])
    assert passed


@pytest.mark.parametrize(
    "headers",
    [
        [],
        [(b"x-api-key", b"")],
        [(b"x-api-key", b"falsch")],
        [(b"x-api-key", TOKEN[:-1].encode())],
        [(b"authorization", f"Bearer {TOKEN}".encode())],
    ],
)
async def test_missing_or_wrong_key_gives_401(headers):
    """Anything but the exact key is rejected with 401 JSON.

    :param headers: Request headers to try.
    """
    passed, sent, mw = await run(headers)
    assert not passed
    assert sent[0]["status"] == 401
    assert sent[1]["body"] == b'{"error": "unauthorized"}'
    assert mw.failures == 1


async def test_non_http_scopes_pass_through():
    """Lifespan events are not authenticated."""
    passed, _, _ = await run([], scope_type="lifespan")
    assert passed


def test_build_app_wraps_with_middleware():
    """``build_app`` always returns the authenticated app."""
    app = server.build_app()
    assert isinstance(app, server.ApiKeyMiddleware)


def test_build_app_requires_long_token(monkeypatch):
    """A token shorter than 32 characters stops the server."""
    monkeypatch.setattr(server, "MCP_TOKEN", "kurz")
    with pytest.raises(SystemExit, match="MCP_TOKEN"):
        server.build_app()


def test_build_app_requires_public_host(monkeypatch):
    """Without ``PUBLIC_HOST`` the server refuses to start."""
    monkeypatch.setattr(server, "PUBLIC_HOST", "")
    with pytest.raises(SystemExit, match="PUBLIC_HOST"):
        server.build_app()
