"""An unauthenticated caller must not be able to make the server raise (each one is an unthrottled traceback)."""

import pytest
from fastapi.testclient import TestClient
from src import main
from src.config import settings
from src.limiter import limiter


@pytest.fixture
def raw(monkeypatch):
    from src.auth.routes import router

    monkeypatch.setattr(settings, "multi_user_mode", True)
    before = list(main.app.router.routes)
    main.app.include_router(router)
    limiter.reset()
    yield TestClient(
        main.app, base_url="https://localhost", raise_server_exceptions=False
    )
    main.app.router.routes[:] = before
    limiter.reset()


def test_csrf_token_sent_as_a_file_is_a_403(raw):
    raw.get("/admin/auth/login")  # a session cookie, given to anyone
    got = [
        raw.post(
            "/admin/auth/logout",
            files={"csrf_token": ("a", b"x")},
            follow_redirects=False,
        ).status_code
        for _ in range(40)
    ]
    assert set(got) == {403}, got[:3]


def test_a_websocket_upgrade_to_mcp_is_closed():
    import asyncio

    sent = []

    async def send(message):
        sent.append(message)

    async def receive():
        return {"type": "websocket.connect"}

    scope = {
        "type": "websocket",
        "path": "/mcp/",
        "raw_path": b"/mcp/",
        "root_path": "",
        "query_string": b"",
        "headers": [(b"host", b"localhost")],
        "client": ("203.0.113.9", 1),
        "server": ("localhost", 443),
        "scheme": "wss",
        "subprotocols": [],
        "state": {},
    }
    asyncio.run(main.app(scope, receive, send))
    assert [m["type"] for m in sent] == ["websocket.close"]


@pytest.mark.parametrize("header", [b"Bearer \xff", b"bearer omcp_x", b"Bearer omcp_x"])
def test_a_bearer_at_the_root_goes_to_mcp(header):
    import asyncio

    seen = []

    async def inner(scope, receive, send):
        seen.append(scope["path"])

    scope = {"type": "http", "method": "GET", "path": "/", "headers": [(b"authorization", header)]}
    asyncio.run(main.RootMCPProxyMiddleware(inner)(scope, None, None))
    assert seen == ["/mcp/"]
