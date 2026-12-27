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
            surrogate = ("client_id", "a\ud800")
            return FormData([*files, surrogate, ("resource", "https://a.example"), ("scope", "nul\x00kept")])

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


@pytest.mark.parametrize("name", ["max\x00", "\x00", "ma\ud800x"])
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

    shown = name.replace("\x00", "\ufffd").replace("\ud800", "\ufffd")
    assert refused.status_code == unknown.status_code == 401
    page, expected = (re.sub('nonce="[^"]*"', "", r.body.decode()) for r in (refused, unknown))
    assert page == expected.replace("nobody", shown)
    assert not [v for v in asked if isinstance(v, str) and ("\x00" in v or "\ud800" in v)]

    first, second = [r for r in capture.records if r.getMessage() == "panel_login_failed"]
    assert first.reason == second.reason == "unknown_user"
    assert first.levelno == second.levelno == logging.WARNING
    assert first.username_submitted == shown
    assert json.loads(StructuredFormatter("json").format(first))["username_submitted"] == shown
    assert "\x00" not in StructuredFormatter("text").format(first)


def _multipart(**fields):
    parts = (f'--b\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n' for k, v in fields.items())
    return "".join(parts) + "--b--\r\n"


# `+2AA-` is U+D800 in UTF-7. The last two codecs raise inside Starlette's parser.
@pytest.mark.parametrize("charset", ["utf-7", "punycode", "undefined"])
@pytest.mark.parametrize(
    "path,fields",
    [
        ("/admin/auth/logout", {"csrf_token": "+2AA-"}),
        ("/admin/auth/login", {"csrf_token": "+2AA-", "username": "u", "password": "p"}),
        ("/admin/auth/login", {"csrf_token": "t", "username": "u", "password": "p", "next": "/+2AA-"}),
        ("/authorize", {**CONSENT, "client_state": "+2AA-"}),
        ("/token", {"grant_type": "refresh_token", "refresh_token": "+2AA-"}),
        ("/revoke", {"token": "+2AA-"}),
    ],
)
def test_a_multipart_form_in_another_charset_is_a_400(raw, path, fields, charset):
    raw.get("/admin/auth/login")
    got = raw.post(
        path,
        content=_multipart(**fields),
        headers={"content-type": f"multipart/form-data; boundary=b; charset={charset}"},
    )
    assert (got.status_code, got.json()) == (400, {"detail": "Multipart forms must be UTF-8"})


FORM_DATA = "multipart/form-data; boundary=b"


@pytest.mark.parametrize(
    "content_type,refused",
    [
        (FORM_DATA, False),
        (f"{FORM_DATA}; charset=utf-8", False),
        (f"{FORM_DATA}; charset=UTF8", False),
        (f'{FORM_DATA}; CharSet = "Utf-8"', False),
        (f"{FORM_DATA}; charset*=utf-8''utf-7", False),  # ignored by the parser
        (f"{FORM_DATA}; charset=utf-7; charset=utf-8", False),  # the last one counts
        (f'{FORM_DATA}; x="; charset=utf-7"', False),
        (f"{FORM_DATA}; charset=utf-8; charset=utf-7", True),
        (f'{FORM_DATA};CHARSET= "utf-7"', True),
        (f"{FORM_DATA}; charset=", True),
        (f"{FORM_DATA}; charset=no-such-codec", True),
        (f"{FORM_DATA}; charset=utf-8-sig", True),
        (f"{FORM_DATA}; charset=utf-7; charset*=utf-8", True),
    ],
)
def test_the_charset_is_read_as_starlette_reads_it(raw, monkeypatch, content_type, refused):
    """Compared with the codec Starlette's own parser settles on."""
    from starlette import formparsers

    used = []
    real = formparsers.MultiPartParser.parse

    async def parse(self):
        try:
            return await real(self)
        finally:
            used.append(self._charset)

    monkeypatch.setattr(formparsers.MultiPartParser, "parse", parse)
    body = _multipart(token="t\u00e9")
    got = raw.post("/token", content=body.encode(), headers={"content-type": content_type})
    assert got.status_code == 400
    assert (got.json() == {"detail": "Multipart forms must be UTF-8"}) is refused
    assert used == ([] if refused else ["utf-8"])


@pytest.mark.parametrize("path", ["/admin/auth/logout", "/admin/auth/login", "/authorize", "/token"])
@pytest.mark.parametrize("value", ["%ED%A0%80", "%FF", "%00", "+2AA-"])
def test_a_urlencoded_form_has_no_charset_to_choose(raw, path, value):
    """`/revoke` looks its token up, so it is covered against PostgreSQL."""
    raw.get("/admin/auth/login")
    names = [*CONSENT, "state", "client_state", "csrf_token", "next", "username", "password", "token", "grant_type"]
    got = raw.post(
        path,
        content="&".join(f"{name}={value}" for name in names),
        headers={"content-type": "application/x-www-form-urlencoded; charset=utf-7"},
        follow_redirects=False,
    )
    assert got.status_code < 500 and "Multipart" not in got.text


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
