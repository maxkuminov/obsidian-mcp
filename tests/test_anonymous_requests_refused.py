"""An unauthenticated caller must not be able to make the server raise (each one is an unthrottled traceback)."""

import re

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


UPLOAD = ("f", b"x")


def _text(**fields):
    return {name: (None, value) for name, value in fields.items()}


@pytest.mark.parametrize(
    "path,fields,field,status,answer",
    [
        ("/token", {"grant_type": "authorization_code", "code_verifier": "v"}, "code", 400, {"error": "invalid_request"}),
        ("/token", {"grant_type": "authorization_code", "code": "c"}, "code_verifier", 400, {"error": "invalid_request"}),
        ("/token", {"grant_type": "refresh_token"}, "refresh_token", 400, {"error": "invalid_request"}),
        ("/token", {}, "grant_type", 400, {"error": "unsupported_grant_type"}),
        ("/token", {"grant_type": "x"}, "client_id", 400, {"error": "unsupported_grant_type"}),
        ("/token", {"grant_type": "x"}, "resource", 400, {"error": "unsupported_grant_type"}),
        ("/revoke", {}, "token", 200, {}),
        ("/revoke", {}, "client_id", 200, {}),
    ],
)
def test_an_oauth_field_that_is_not_text_counts_as_missing(raw, path, fields, field, status, answer):
    as_file = raw.post(path, files={**_text(**fields), field: UPLOAD})
    assert (as_file.status_code, as_file.json()) == (status, answer)


def test_every_field_of_the_oauth_form_is_filtered():
    """The one reader drops them all, so no handler has to know."""
    import asyncio

    from starlette.datastructures import FormData, UploadFile

    from src.oauth import routes as oauth

    names = ["client_id", "client_secret", "redirect_uri", "resource", "client_assertion", "client_assertion_type"]

    class Submitted:
        async def form(self):
            files = [(name, UploadFile(None, filename="f")) for name in names]
            return FormData([*files, ("resource", "https://a.example"), ("scope", "nul\x00kept")])

    form = asyncio.run(oauth._text_form(Submitted()))
    assert form.multi_items() == [("resource", "https://a.example"), ("scope", "nul\x00kept")]


CONSENT = {"action": "approve", "client_id": "c", "redirect_uri": "https://a.example/cb", "code_challenge": "x"}


@pytest.mark.parametrize("field", [*CONSENT, "code_challenge_method", "scope", "state", "client_state"])
def test_a_consent_field_sent_as_a_file_is_a_422(raw, field):
    fields = {k: v for k, v in CONSENT.items() if k != field}
    assert raw.post("/authorize", files={**_text(**fields), field: UPLOAD}).status_code == 422


def test_a_consent_resource_sent_as_a_file_is_ignored(raw):
    got = raw.post("/authorize", files={**_text(**CONSENT), "resource": UPLOAD})
    assert (got.status_code, got.json()["error"]) == (400, "invalid_state")


@pytest.mark.parametrize("name", ["max\x00", "\x00"])
def test_a_login_name_the_database_cannot_hold_is_an_unknown_user(monkeypatch, name):
    import asyncio
    import json
    import logging

    from test_issue_191_panel_auth_events import _Capture, _make_request

    from src.auth import routes as auth
    from src.logging_setup import StructuredFormatter
    from src.services import security_events

    monkeypatch.setattr(auth, "generate_csrf_token", lambda request: "csrf")
    asked = []

    class Session:
        async def execute(self, statement):
            asked.extend(statement.compile().params.values())

            class Nothing:
                def scalar_one_or_none(self):
                    return None

            return Nothing()

    async def login(username):
        limiter.reset()
        request = _make_request("/admin/auth/login")
        return await auth.login_submit(request, username, "pw", "/admin/", Session())

    capture = _Capture()
    security_events.logger.addHandler(capture)
    try:
        with security_events.suppression_disabled():
            refused, unknown = asyncio.run(login(name)), asyncio.run(login("nobody"))
    finally:
        security_events.logger.removeHandler(capture)

    shown = name.replace("\x00", "\ufffd")
    assert refused.status_code == unknown.status_code == 401
    page, expected = (re.sub('nonce="[^"]*"', "", r.body.decode()) for r in (refused, unknown))
    assert page == expected.replace("nobody", shown)
    assert not [v for v in asked if isinstance(v, str) and "\x00" in v]

    first, second = [r for r in capture.records if r.getMessage() == "panel_login_failed"]
    assert first.reason == second.reason == "unknown_user"
    assert first.levelno == second.levelno == logging.WARNING
    assert first.username_submitted == shown
    assert json.loads(StructuredFormatter("json").format(first))["username_submitted"] == shown
    assert "\x00" not in StructuredFormatter("text").format(first)


@pytest.mark.parametrize("state", ["\u00e9", "\x00", "\U0001f600"])
def test_a_consent_state_that_is_not_ascii_is_an_invalid_state(raw, state):
    from src.oauth import routes as oauth

    cookie = oauth._state_serializer().dumps("expected")
    got = raw.post("/authorize", data={**CONSENT, "state": state}, headers={"cookie": f"oauth_state={cookie}"})
    assert (got.status_code, got.json()["error"]) == (400, "invalid_state")


def test_an_oidc_state_that_is_not_ascii_is_refused_as_a_state():
    from src.auth import oidc

    with pytest.raises(oidc.LoginRefused) as refused:
        oidc.consume({oidc.STATE_KEY: "expected"}, "\u00e9")
    assert refused.value.reason == "state"
