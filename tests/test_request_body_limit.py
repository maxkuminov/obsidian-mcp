"""An unauthenticated POST must not make the server hold an arbitrarily large body."""

import asyncio
import pytest
from src import main
from src.auth.routes import router
from src.config import settings
from src.limiter import limiter

MB = 1024 * 1024
SEND = 64  # MiB offered; nothing stops at 64, it is only what the test sends
ACCEPTABLE = 4  # MiB: far above any login, consent, token or registration body


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(settings, "multi_user_mode", True)
    before = list(main.app.router.routes)
    main.app.include_router(router)
    limiter.reset()
    yield main.app
    main.app.router.routes[:] = before
    limiter.reset()


async def _post(app, path, ctype, chunk):
    taken = 0
    out = {}

    async def receive():
        nonlocal taken
        if taken >= SEND:
            return {"type": "http.request", "body": b"", "more_body": False}
        taken += 1
        return {"type": "http.request", "body": chunk(taken), "more_body": True}

    async def send(m):
        if m["type"] == "http.response.start":
            out["status"] = m["status"]

    await app(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "https",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": [(b"host", b"localhost"), (b"content-type", ctype)],
            "client": ("203.0.113.9", 1),
            "server": ("localhost", 443),
            "state": {},
        },
        receive,
        send,
    )
    return out.get("status"), taken


FORM = (
    b"application/x-www-form-urlencoded",
    lambda i: b"a%d=" % i + b"x" * (MB - 16) + b"&",
)
JSON = (b"application/json", lambda i: b" " * MB)


@pytest.mark.parametrize(
    "path,kind",
    [
        ("/admin/auth/login", FORM),
        ("/admin/auth/logout", FORM),
        ("/admin/keys/create", FORM),
        ("/token", FORM),
        ("/authorize", FORM),
        ("/revoke", FORM),
        ("/api/keys", JSON),
        ("/register", JSON),
    ],
)
def test_unauthenticated_body_is_bounded(app, path, kind):
    status, taken = asyncio.run(_post(app, path, *kind))
    assert taken <= ACCEPTABLE, (
        f"POST {path}: server read all {taken} MiB from an unauthenticated caller, then said {status}"
    )


@pytest.mark.parametrize(
    "path,size,status",
    [
        ("/token", 64 * 1024, 400),
        ("/token", 64 * 1024 + 1, 413),
        ("/admin/auth/logout", MB, 403),
        ("/admin/auth/logout", MB + 1, 413),
    ],
)
def test_the_limit_is_exact_and_declared_sizes_count(app, path, size, status):
    from fastapi.testclient import TestClient

    form = {"content-type": "application/x-www-form-urlencoded"}
    with_length = TestClient(app, base_url="https://localhost")
    assert (
        with_length.post(path, content=b"a" * size, headers=form).status_code == status
    )
    assert (
        with_length.post(path, content=iter([b"a" * size]), headers=form).status_code
        == status
    )


def test_mcp_and_transfers_keep_their_own_limits():
    seen = []

    async def inner(scope, receive, send):
        seen.append((scope["path"], receive))

    async def receive():
        raise AssertionError("the middleware read the body")

    for path in ("/mcp/", "/transfer/upload"):
        scope = {
            "type": "http",
            "method": "PUT",
            "path": path,
            "headers": [(b"content-length", b"99999999")],
        }
        asyncio.run(main.BodyLimitMiddleware(inner)(scope, receive, None))
    assert seen == [("/mcp/", receive), ("/transfer/upload", receive)]
