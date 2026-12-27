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


async def _drive(app, path, chunks, headers=()):
    """One POST. `chunks` are the body's parts; None is the client leaving."""
    sent, taken = [], 0

    async def receive():
        nonlocal taken
        chunk = chunks[taken]
        taken += 1
        if chunk is None:
            return {"type": "http.disconnect"}
        return {"type": "http.request", "body": chunk, "more_body": taken < len(chunks)}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"localhost"), (b"content-type", FORM[0]), *headers],
        "client": ("203.0.113.9", 1),
        "server": ("localhost", 443),
        "state": {},
    }
    await app(scope, receive, send)
    starts = [m["status"] for m in sent if m["type"] == "http.response.start"]
    return starts, taken


def test_a_throttled_token_request_is_answered_without_reading_its_body(app):
    for _ in range(10):
        assert asyncio.run(_drive(app, "/token", [b"a=1"])) == ([400], 1)
    assert asyncio.run(_drive(app, "/token", [b"a=1"])) == ([429], 0)


def test_an_unknown_path_is_answered_without_reading_its_body(app):
    assert asyncio.run(_drive(app, "/nowhere", [b"a=1"])) == ([404], 0)


@pytest.mark.parametrize("path", ["/token", "/revoke", "/register", "/authorize", "/admin/auth/login", "/admin/auth/logout"])
def test_a_body_over_the_limit_is_one_413_and_no_exception(app, path):
    """Whatever the route does with the failed read: raise it, or catch it."""
    limit = main.BodyLimitMiddleware
    size = limit.OAUTH_LIMIT if path in limit._OAUTH_PATHS else limit.LIMIT
    assert asyncio.run(_drive(app, path, [b"a" * size, b"a", b"never read"])) == ([413], 2)


@pytest.mark.parametrize("path", ["/token", "/revoke", "/register", "/admin/auth/login", "/admin/auth/logout"])
def test_a_client_that_leaves_mid_body_raises_nothing(app, path):
    asyncio.run(_drive(app, path, [b"a", None]))


def test_a_declared_length_over_the_limit_is_refused_unread(app):
    declared = [(b"content-length", b"65537")]
    assert asyncio.run(_drive(app, "/token", [b"a"], declared)) == ([413], 0)


def _wrapped(inner, chunks):
    return asyncio.run(_drive(main.BodyLimitMiddleware(inner), "/token", chunks))


BIG = b"a" * (main.BodyLimitMiddleware.OAUTH_LIMIT + 1)


def test_an_answer_already_begun_gets_no_second_start():
    seen = []

    async def inner(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        seen.append((await receive())["type"])
        seen.append((await receive())["type"])
        await send({"type": "http.response.body", "body": b"ok"})

    assert _wrapped(inner, [BIG]) == ([200], 1)
    assert seen == ["http.disconnect"] * 2


def test_only_the_disconnect_is_swallowed_after_a_413():
    async def broken(scope, receive, send):
        await receive()
        raise ValueError("a real bug")

    with pytest.raises(ValueError):
        _wrapped(broken, [BIG])


def test_the_body_is_handed_on_whole_and_once():
    seen = []

    async def inner(scope, receive, send):
        seen.append(await receive())
        seen.append((await receive())["type"])

    async def run():
        parts = iter(
            [
                {"type": "http.request", "body": b"a", "more_body": True},
                {"type": "http.request", "body": b"b", "more_body": False},
                {"type": "http.disconnect"},
            ]
        )

        async def receive():
            return next(parts)

        scope = {"type": "http", "method": "POST", "path": "/token", "headers": []}
        await main.BodyLimitMiddleware(inner)(scope, receive, None)

    asyncio.run(run())
    assert seen == [{"type": "http.request", "body": b"ab", "more_body": False}, "http.disconnect"]
