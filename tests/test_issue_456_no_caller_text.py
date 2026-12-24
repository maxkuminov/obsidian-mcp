"""#456 — no caller-authored text in OAuth security records or uvicorn targets.

Four things are pinned here, each against what an operator's log sink would
receive:

* `client_id_submitted` / `client_name_submitted` carry only a keyed
  `submitted_tag()` — the emitter and the formatter both drop anything else
  (strict mode raises), and the raw value never becomes a `LogRecord`
  attribute;
* `route` is the template of the effective route the path matched, or
  `{unrouted}`;
* uvicorn's access line and its WebSocket handshake lines lose their query;
* DCR refuses a non-UTF-8 `client_name` / redirect URI before any statement,
  so a driver error cannot quote it.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re

import pytest
from fastapi import APIRouter, FastAPI
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Mount, Route
from starlette.testclient import TestClient

from src import logging_setup
from src.logging_setup import (
    AccessLogQueryFilter,
    StructuredFormatter,
    build_payload,
    register_route_templates,
    route_for_log,
    submitted_tag,
    submitted_tag_for_secret,
)
from src.oauth import routes as oauth
from src.services import security_events

CANARY = hashlib.sha256(b"#456 canary").hexdigest()  # 64 hex, like an issued token
TAG = re.compile(r"tag:[0-9a-f]{8}/(hex|b64url|text)/[0-9]+")


def _windows(text: str, size: int = 12) -> list[str]:
    return [text[i : i + size] for i in range(len(text) - size + 1)]


def _leaks(haystack: str, secret: str = CANARY) -> bool:
    return any(window in haystack for window in _windows(secret))


# ── capture ─────────────────────────────────────────────────────────────────


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record):
        self.records.append(record)

    def named(self, event):
        return [r for r in self.records if r.getMessage() == event]

    def everything(self) -> str:
        """Every attribute of every record, plus every rendered line."""
        parts = []
        for record in self.records:
            parts.extend(str(v) for v in record.__dict__.values())
            parts.append(StructuredFormatter("json").format(record))
            parts.append(StructuredFormatter("text").format(record))
        return "\n".join(parts)


@pytest.fixture
def captured():
    """Every record that reaches the root logger, security events included."""
    handler = _Capture()
    root = logging.getLogger()
    root.addHandler(handler)
    level = root.level
    root.setLevel(logging.DEBUG)
    events_level = security_events.logger.level
    security_events.logger.setLevel(logging.DEBUG)
    security_events.reset_state()
    try:
        with security_events.suppression_disabled():
            yield handler
    finally:
        root.removeHandler(handler)
        root.setLevel(level)
        security_events.logger.setLevel(events_level)
        security_events.reset_state()


def _request(path: str, method: str = "POST") -> Request:
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": method,
            "scheme": "https",
            "path": path,
            "raw_path": path.encode(),
            "root_path": "",
            "query_string": b"",
            "headers": [(b"host", b"testserver")],
            "client": ("198.51.100.9", 1234),
            "server": ("testserver", 443),
        }
    )


# ── 1. submitted_tag ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "value, kind",
    [
        (CANARY, "hex"),
        ("abcDEF0123", "hex"),
        ("A-z_09", "b64url"),
        ("Some Connector", "text"),
        ("päss", "text"),
    ],
)
def test_the_tag_has_the_documented_shape(value, kind):
    tag = submitted_tag(value)
    assert TAG.fullmatch(tag)
    assert tag.split("/")[1:] == [kind, str(len(value))]


def test_empty_non_string_and_cap():
    assert submitted_tag("") == "empty/0"
    assert submitted_tag(None) is None
    assert submitted_tag(42) is None
    assert submitted_tag("x" * 1_000_123).endswith("/b64url/999999")


def test_the_tag_is_stable_keyed_and_not_a_plain_hash():
    assert submitted_tag(CANARY) == submitted_tag(CANARY)
    under_a = submitted_tag_for_secret(CANARY, "key-a")
    under_b = submitted_tag_for_secret(CANARY, "key-b")
    digest = lambda tag: tag.split("/")[0][len("tag:"):]  # noqa: E731
    assert digest(under_a) != digest(under_b)
    plain = hashlib.sha256(CANARY.encode()).hexdigest()[:8]
    assert plain not in (digest(under_a), digest(under_b), digest(submitted_tag(CANARY)))


def test_no_key_means_no_tag(monkeypatch):
    monkeypatch.setattr(logging_setup, "_tag_key", lambda: None)
    assert submitted_tag("abc") is None
    assert submitted_tag("") == "empty/0"
    assert submitted_tag_for_secret("abc", "   ") is None


def test_a_lone_surrogate_does_not_raise():
    assert TAG.fullmatch(submitted_tag("x\ud800"))


# ── 2. the drop rule, in the emitter and the formatter ─────────────────────


def test_raw_text_is_dropped_by_the_emitter_and_never_rides_the_record(captured):
    with security_events.strict_fields(False):
        security_events.emit(
            "oauth_revoke_noop", subject="-", reason="unknown_token",
            client_id_submitted=CANARY,
        )
    (record,) = captured.named("oauth_revoke_noop")
    assert not hasattr(record, "client_id_submitted")
    assert record.reason == "unknown_token"
    assert not _leaks(captured.everything())


def test_raw_text_raises_under_strict(captured):
    with security_events.strict_fields(True):
        with pytest.raises(security_events.SecurityEventFieldError, match="client_id_submitted"):
            security_events.emit(
                "oauth_revoke_noop", subject="-", client_id_submitted="raw"
            )


def test_an_absent_value_is_not_a_violation_under_strict(captured):
    with security_events.strict_fields(True):
        security_events.emit(
            "oauth_revoke_noop", subject="-", reason="x", client_id_submitted=None
        )
    assert not hasattr(captured.named("oauth_revoke_noop")[0], "client_id_submitted")


def test_a_tag_passes_both_layers(captured):
    tag = submitted_tag(CANARY)
    with security_events.strict_fields(True):
        security_events.emit("oauth_revoke_noop", subject="-", client_id_submitted=tag)
    record = captured.named("oauth_revoke_noop")[0]
    assert record.client_id_submitted == tag
    assert build_payload(record)["client_id_submitted"] == tag


def test_the_formatter_drops_raw_text_from_a_plain_logger_extra():
    record = logging.LogRecord("probe", logging.WARNING, __file__, 1, "e", None, None)
    record.client_name_submitted = "Some Connector"
    record.client_id_submitted = "tag:0123abcd/hex/64" + "x"  # tag prefix, wrong whole
    payload = build_payload(record)
    assert "client_name_submitted" not in payload
    assert "client_id_submitted" not in payload


# ── 3. the OAuth emitters ──────────────────────────────────────────────────


def _token_refusal(form, captured):
    request = _request("/token")
    response = asyncio.run(oauth._handle_auth_code(form, request))
    assert response.status_code == 400
    return captured.named("oauth_token_refused")


def test_a_pasted_access_token_is_not_logged(captured):
    with security_events.strict_fields(True):
        records = _token_refusal({"client_id": CANARY}, captured)
    (record,) = records
    assert record.client_id_submitted == submitted_tag(CANARY)
    assert record.client_id_submitted.endswith("/hex/64")
    assert not _leaks(captured.everything())


def test_identical_submitted_values_correlate(captured):
    _token_refusal({"client_id": "not-a-client"}, captured)
    _token_refusal({"client_id": "not-a-client"}, captured)
    first, second = captured.named("oauth_token_refused")
    assert first.client_id_submitted == second.client_id_submitted


def test_the_cimd_branch_is_unchanged(captured):
    (record,) = _token_refusal({"client_id": "https://a.example/x"}, captured)
    assert not hasattr(record, "client_id_submitted")
    assert record.cimd_host == "a.example"
    assert re.fullmatch(r"[0-9a-f]{16}", record.cimd_ref)
    assert "https://a.example/x" not in captured.everything()


def test_an_absent_client_id_records_none(captured):
    (record,) = _token_refusal({}, captured)
    assert not hasattr(record, "client_id_submitted")


def test_an_empty_client_id_is_recorded_as_empty(captured):
    oauth._revoke_noop(_request("/revoke"), "unknown_token", "")
    (record,) = captured.named("oauth_revoke_noop")
    assert record.client_id_submitted == "empty/0"


class _RegisterRequest:
    def __init__(self, payload):
        self._payload = payload
        self.client = type("_C", (), {"host": "198.51.100.4"})()
        self.url = type("_U", (), {"path": "/register"})()

    async def json(self):
        return self._payload


class _NoStatementSession:
    """Fails the test if registration touches the database."""

    statements = 0

    async def __aenter__(self):
        _NoStatementSession.statements += 1
        return self

    async def __aexit__(self, *exc):
        return False

    def add(self, row):
        self.row = row

    async def commit(self):
        pass


def _register(monkeypatch, payload):
    _NoStatementSession.statements = 0
    monkeypatch.setattr(oauth, "async_session", _NoStatementSession)
    return asyncio.run(oauth.register_client.__wrapped__(_RegisterRequest(payload)))


def test_a_registered_client_name_is_tagged(monkeypatch, captured):
    response = _register(
        monkeypatch,
        {"client_name": "Some Connector", "redirect_uris": ["https://c.example/cb"]},
    )
    assert response.status_code == 201
    (record,) = captured.named("oauth_client_registered")
    assert re.fullmatch(r"tag:[0-9a-f]{8}/text/14", record.client_name_submitted)
    assert "Some Connector" not in captured.everything()


@pytest.mark.parametrize(
    "payload, error, reason",
    [
        (
            {"client_name": CANARY + "\ud800", "redirect_uris": ["https://c.example/cb"]},
            "invalid_client_metadata",
            "invalid_client_metadata",
        ),
        (
            {"client_name": "ok", "redirect_uris": [f"https://c.example/{CANARY}\ud800"]},
            "invalid_redirect_uri",
            "invalid_redirect_uri",
        ),
        (
            {"client_name": CANARY + "\x00", "redirect_uris": ["https://c.example/cb"]},
            "invalid_client_metadata",
            "invalid_client_metadata",
        ),
        (
            {"client_name": "ok", "redirect_uris": [f"https://c.example/{CANARY}\x00"]},
            "invalid_redirect_uri",
            "invalid_redirect_uri",
        ),
        (
            {
                "client_name": "ok",
                "redirect_uris": ["https://c.example/cb"],
                "scope": "read " + CANARY + "\ud800",
            },
            "invalid_scope",
            "invalid_scope",
        ),
    ],
)
def test_a_non_utf8_registration_is_refused_before_the_database(
    monkeypatch, captured, payload, error, reason
):
    from src.services import error_log

    # The health page's ring buffer, and `uvicorn.error` (which does not
    # propagate to the root under uvicorn's own configuration).
    error_log.reset()
    error_log.attach()
    uvicorn_error = logging.getLogger("uvicorn.error")
    uvicorn_error.addHandler(captured)
    try:
        response = _register(monkeypatch, payload)
    finally:
        uvicorn_error.removeHandler(captured)
        error_log.detach()
    assert response.status_code == 400
    assert json.loads(response.body)["error"] == error
    assert _NoStatementSession.statements == 0
    (record,) = captured.named("oauth_client_registration_refused")
    assert record.reason == reason
    assert not _leaks(captured.everything())
    assert not _leaks(json.dumps(error_log.recent_errors(), ensure_ascii=False, default=str))


@pytest.mark.parametrize("client_id", ["abc\x00", "abc\ud800"])
def test_an_unstorable_client_id_is_never_bound_to_the_lookup(client_id):
    """`/authorize` answers `unknown_client` instead of a driver error (500)."""
    query = oauth._dcr_client_query(client_id).compile()
    assert query.params == {}
    assert "oauth_clients.client_id IS NULL" in str(query)
    assert "abc" in oauth._dcr_client_query("abc").compile().params.values()


def test_a_cimd_document_with_a_lone_surrogate_is_refused():
    from src.oauth import cimd

    url = "https://a.example/client.json"
    base = {"client_id": url, "client_name": "ok", "redirect_uris": ["https://a.example/cb"]}
    for document in (
        {**base, "client_name": "x\ud800"},
        {**base, "redirect_uris": ["https://a.example/cb\ud800"]},
    ):
        with pytest.raises(cimd.CimdRefusal):
            cimd.validate_document(url, document)


# ── 4. route ────────────────────────────────────────────────────────────────


def _example_path(template: str) -> str:
    return re.sub(r"\{[^}]+\}", "1", template)


def _app_with(routers, *, mounts=True) -> FastAPI:
    app = FastAPI()
    for router in routers:
        app.include_router(router)
    if mounts:
        app.mount("/admin/static", PlainTextResponse("x"), name="static")
        app.mount("/mcp", PlainTextResponse("x"))
    return app


def _all_routers(multi_user: bool):
    from src.api.routes import router as api_router
    from src.control_panel.routes import router as panel_router
    from src.control_panel.users import router as users_router
    from src.oauth.routes import router as oauth_router
    from src.transfer.routes import router as transfer_router

    routers = [oauth_router, api_router, transfer_router, panel_router, users_router]
    if multi_user:
        from src.auth.routes import router as auth_router

        routers.append(auth_router)
    return routers


@pytest.mark.parametrize("multi_user", [True, False])
def test_the_real_routes_are_covered_in_both_modes(multi_user):
    app = _app_with(_all_routers(multi_user))
    assert register_route_templates(app) == 0
    templates = logging_setup._route_templates
    assert len(templates) > 50
    assert route_for_log("/token") == "/token"
    assert route_for_log("/transfer/upload") == "/transfer/upload"
    assert route_for_log("/admin/keys/4/revoke") == "/admin/keys/{key_id}/revoke"
    assert route_for_log("/mcp/") == "/mcp/{path}"
    for template in templates:
        assert route_for_log(_example_path(template)) == template, template
    assert ("/admin/auth/login" in templates) is multi_user


def test_the_imported_app_is_registered():
    import src.main

    assert register_route_templates(src.main.app) == 0
    assert route_for_log("/authorize") == "/authorize"
    assert route_for_log("/admin/users/7/edit") == "/admin/users/{user_id}/edit"


def test_no_two_routes_share_a_pattern_with_different_templates():
    """L4 guard: the lookup sees only the path, so two templates on one
    pattern would let a record name the sibling."""
    import src.main

    register_route_templates(src.main.app)
    seen: dict[str, str] = {}
    for pattern, template in logging_setup._route_table:
        assert seen.setdefault(pattern.pattern, template) == template


def test_an_unrouted_path_with_a_canary_is_not_logged(captured):
    import src.main

    register_route_templates(src.main.app)
    security_events.emit(
        "panel_forbidden", subject="-", reason="not_admin",
        route=f"/admin/{CANARY}/nothing-here", method="POST",
    )
    (record,) = captured.named("panel_forbidden")
    assert record.route == "{unrouted}"
    assert not _leaks(captured.everything())


def test_a_parameter_is_templated_in_the_record_and_the_line(captured):
    import src.main

    register_route_templates(src.main.app)
    with security_events.strict_fields(True):
        security_events.emit(
            "panel_forbidden", subject="-", reason="not_admin",
            route="/admin/keys/4/revoke", method="POST",
        )
    (record,) = captured.named("panel_forbidden")
    assert record.route == "/admin/keys/{key_id}/revoke"
    assert build_payload(record)["route"] == "/admin/keys/{key_id}/revoke"


def test_a_typed_converter_survives_both_conversions(captured):
    app = Starlette(routes=[Route("/things/{id:int}", PlainTextResponse("x"))])
    register_route_templates(app)
    security_events.emit("csrf_refused", subject="-", route="/things/42")
    (record,) = captured.named("csrf_refused")
    assert record.route == "/things/{id}"
    assert build_payload(record)["route"] == "/things/{id}"


def test_a_new_route_needs_no_logging_change():
    router = APIRouter(prefix="/brand-new")

    @router.get("/{thing_id}/view")
    async def view(thing_id: str):  # pragma: no cover - never called
        return {}

    app = _app_with([router], mounts=False)
    register_route_templates(app)
    assert route_for_log("/brand-new/abc/view") == "/brand-new/{thing_id}/view"


def test_no_registry_means_unrouted(monkeypatch):
    monkeypatch.setattr(logging_setup, "_route_table", ())
    monkeypatch.setattr(logging_setup, "_route_templates", frozenset())
    assert route_for_log("/token") == "{unrouted}"
    assert route_for_log(None) is None


def test_registration_never_raises_and_keeps_the_previous_table():
    import src.main

    register_route_templates(src.main.app)
    before = logging_setup._route_table
    assert register_route_templates(object()) == -1
    assert logging_setup._route_table is before


def test_the_mcp_mount_path_maps_to_its_template():
    """`APIKeyMiddleware` reads `request.url.path` inside the `/mcp` mount;
    that value — not the inner path — must map to `/mcp/{path}`."""
    import src.main

    register_route_templates(src.main.app)
    seen = []

    async def probe(scope, receive, send):
        seen.append(route_for_log(Request(scope).url.path))
        await PlainTextResponse("x")(scope, receive, send)

    app = Starlette(routes=[Mount("/mcp", app=probe)])
    with TestClient(app) as client:
        client.post("/mcp/")
        client.post("/mcp/messages")
    assert seen == ["/mcp/{path}", "/mcp/{path}"]


# ── 5. uvicorn request targets ─────────────────────────────────────────────

# The exact format strings uvicorn 0.52.3 uses (h11/httptools access line;
# the three WebSocket implementations' handshake lines on `uvicorn.error`).
# These shape tests stand in for driving a real handshake: uvicorn's protocol
# classes need a live transport and event loop to log one, and what the filter
# sees is exactly this (logger name, format string, args tuple). The format
# strings are pinned against the installed uvicorn by the test below.
ACCESS_FMT = '%s - "%s %s HTTP/%s" %d'
WS_FMTS = [
    ('%s - "WebSocket %s" [accepted]', ("1.2.3.4:5", "/x?code=SECRET")),
    ('%s - "WebSocket %s" 403', ("1.2.3.4:5", "/health?code=SECRET")),
    ('%s - "WebSocket %s" %d', ("1.2.3.4:5", "/health?code=SECRET", 500)),
]


def _render(name, fmt, args):
    record = logging.LogRecord(name, logging.INFO, __file__, 1, fmt, args, None)
    logger = logging.getLogger(name)
    for f in logger.filters:
        f.filter(record)
    return record.getMessage()


@pytest.fixture
def configured():
    logging_setup.configure_logging()
    logging_setup.configure_logging()
    yield


def test_an_access_target_loses_its_query(configured):
    line = _render("uvicorn.access", ACCESS_FMT,
                   ("1.2.3.4:5", "GET", "/health?access_token=SECRET", "1.1", 200))
    assert "/health" in line and "SECRET" not in line and "?" not in line


def test_a_target_without_a_query_is_untouched(configured):
    args = ("1.2.3.4:5", "POST", "/token", "1.1", 400)
    assert _render("uvicorn.access", ACCESS_FMT, args) == ACCESS_FMT % args


def test_an_encoded_question_mark_is_not_a_query(configured):
    line = _render("uvicorn.access", ACCESS_FMT,
                   ("1.2.3.4:5", "GET", "/admin/a%3Fb/c", "1.1", 404))
    assert "/admin/a%3Fb/c" in line


@pytest.mark.parametrize("fmt, args", WS_FMTS)
def test_a_websocket_handshake_loses_its_query(configured, fmt, args):
    line = _render("uvicorn.error", fmt, args)
    assert "SECRET" not in line and "WebSocket" in line


def test_other_error_records_are_untouched(configured):
    args = ("a?b", "c?d")
    assert _render("uvicorn.error", "%s %s", args) == "a?b c?d"


def test_reconfiguration_installs_one_filter_per_logger(configured):
    for name in ("uvicorn.access", "uvicorn.error"):
        filters = logging.getLogger(name).filters
        assert sum(isinstance(f, AccessLogQueryFilter) for f in filters) == 1
        assert not any(type(f).__name__ == "OIDCCallbackAccessFilter" for f in filters)


def test_a_leftover_callback_filter_is_removed():
    class OIDCCallbackAccessFilter(logging.Filter):
        pass

    access = logging.getLogger("uvicorn.access")
    access.addFilter(OIDCCallbackAccessFilter())
    logging_setup.configure_logging()
    assert not any(type(f).__name__ == "OIDCCallbackAccessFilter" for f in access.filters)


def test_the_pinned_format_strings_match_the_installed_uvicorn():
    """Read as source, not imported: `wsproto` is an optional dependency."""
    import pathlib

    import uvicorn

    base = pathlib.Path(uvicorn.__file__).parent / "protocols"
    for name in ("http/h11_impl.py", "http/httptools_impl.py"):
        assert ACCESS_FMT in (base / name).read_text()
    for name in ("websockets_impl.py", "websockets_sansio_impl.py", "wsproto_impl.py"):
        source = (base / "websockets" / name).read_text()
        for fmt, _args in WS_FMTS:
            assert fmt in source, (name, fmt)
        assert 'logging.getLogger("uvicorn.error")' in source, name


# --- a real HTTP→WebSocket upgrade, every record at DEBUG ------------------
#
# The format-string tests above missed the `websockets` library's own DEBUG
# lines, which uvicorn routes to `uvicorn.error`. This drives uvicorn's h11
# protocol over an in-memory transport through the upgrade into each
# installed WebSocket implementation and captures every record.


class _MemoryTransport:
    def __init__(self):
        self.written = bytearray()
        self.closed = False
        self.protocol = None

    def get_extra_info(self, name, default=None):
        return {"peername": ("127.0.0.1", 9999), "sockname": ("127.0.0.1", 8000)}.get(
            name, default
        )

    def write(self, data):
        self.written.extend(data)

    def writelines(self, chunks):
        for chunk in chunks:
            self.write(chunk)

    def close(self):
        self.closed = True

    def is_closing(self):
        return self.closed

    def set_protocol(self, protocol):
        self.protocol = protocol

    def get_protocol(self):
        return self.protocol

    def pause_reading(self):
        pass

    def resume_reading(self):
        pass

    def abort(self):
        self.closed = True

    def can_write_eof(self):
        return False

    def set_write_buffer_limits(self, high=None, low=None):
        pass

    def get_write_buffer_size(self):
        return 0


async def _refusing_ws_app(scope, receive, send):
    if scope["type"] == "websocket":
        await receive()
        await send({"type": "websocket.close", "code": 1008})


def _installed_ws_impls():
    import importlib.util

    impls = ["websockets", "websockets-sansio"]
    if importlib.util.find_spec("wsproto") is not None:
        impls.append("wsproto")
    return impls


@pytest.mark.parametrize("ws_impl", _installed_ws_impls())
@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_a_real_websocket_upgrade_logs_no_query_and_no_header_at_debug(ws_impl):
    import uvicorn
    from uvicorn.protocols.http.h11_impl import H11Protocol
    from uvicorn.server import ServerState

    query_canary = "WSQ" + hashlib.sha256(b"q").hexdigest()[:24]
    bearer_canary = "WSB" + hashlib.sha256(b"b").hexdigest()[:24]
    logging_setup._install_access_filters()
    error_logger = logging.getLogger("uvicorn.error")
    records: list[logging.LogRecord] = []

    class _Grab(logging.Handler):
        def emit(self, record):
            records.append(record)

    grab = _Grab(level=1)
    level, propagate = error_logger.level, error_logger.propagate
    error_logger.addHandler(grab)
    error_logger.setLevel(1)
    error_logger.propagate = False
    request = (
        f"GET /health?code={query_canary} HTTP/1.1\r\n"
        "Host: example.test\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
        "Sec-WebSocket-Version: 13\r\n"
        f"Authorization: Bearer {bearer_canary}\r\n"
        "\r\n"
    ).encode()

    async def drive():
        config = uvicorn.Config(
            _refusing_ws_app, ws=ws_impl, lifespan="off", log_config=None,
            proxy_headers=False,
        )
        protocol = H11Protocol(config=config, server_state=ServerState(), app_state={})
        transport = _MemoryTransport()
        protocol.connection_made(transport)
        protocol.data_received(request)
        for _ in range(50):
            await asyncio.sleep(0.01)
            if transport.written:
                break
        upgraded = transport.protocol
        if upgraded is not None and hasattr(upgraded, "connection_lost"):
            upgraded.connection_lost(None)
        await asyncio.sleep(0.05)
        return transport

    try:
        transport = asyncio.run(drive())
    finally:
        error_logger.removeHandler(grab)
        error_logger.setLevel(level)
        error_logger.propagate = propagate

    assert transport.written, "the upgrade produced no response"
    rendered = "\n".join(
        part
        for record in records
        for part in (record.getMessage(), StructuredFormatter().format(record))
    )
    # Not vacuous: the handshake line (and, for the `websockets`
    # implementations, the DEBUG request line) did reach the logger.
    assert "/health" in rendered
    if ws_impl.startswith("websockets"):
        assert any(
            r.msg in ("< %s %s %s", "< GET %s HTTP/1.1") for r in records
        ), [r.msg for r in records]
    assert query_canary not in rendered
    assert bearer_canary not in rendered
    assert not any(r.msg in ("< %s: %s", "> %s: %s") for r in records)


@pytest.mark.parametrize("value", [b"abc", b"abc\n", b"a\r\nb", b""])
def test_the_log_tag_script_tags_stdin_byte_for_byte(value):
    import os
    import pathlib
    import subprocess
    import sys

    root = pathlib.Path(__file__).resolve().parents[1]
    env = {k: v for k, v in os.environ.items() if k != "SECRET_KEY"}
    env["SECRET_KEY"] = "a-test-key-for-the-script"
    out = subprocess.run(
        [sys.executable, "-m", "scripts.log_tag"],
        input=value, capture_output=True, cwd=root, env=env, timeout=60,
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.decode().strip() == logging_setup.submitted_tag_for_secret(
        value.decode(), "a-test-key-for-the-script"
    )
    assert b"a-test-key" not in out.stdout + out.stderr


# --- the real application wiring (#456 implementation review) -------------
#
# The in-process tests above run after `tests/conftest.py` has registered a
# table of its own, so they cannot show that `src/main.py` registers one. These
# import `src.main` in a fresh process per mode and read the table it built.

_REGISTRATION_PROBE = r"""
import json, sys
from src import logging_setup
import src.main  # noqa: F401 - the import is the registration under test
table = [(p.pattern, t) for p, t in logging_setup._route_table]
print("PROBE " + json.dumps({
    "table": table,
    "templates": sorted(logging_setup._route_templates),
    "token": logging_setup.route_for_log("/token"),
    "mcp": logging_setup.route_for_log("/mcp/"),
    "multi": bool(src.main.settings.multi_user_mode),
}))
"""


@pytest.mark.parametrize("multi_user", ["true", "false"])
def test_importing_the_app_registers_its_own_table_in_both_modes(tmp_path, multi_user):
    import os
    import pathlib
    import subprocess
    import sys

    root = pathlib.Path(__file__).resolve().parents[1]
    vault = tmp_path / "vault"
    vault.mkdir()
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "PYTHONPATH": str(root),
        "VAULT_PATH": str(vault),
        "DATABASE_URL": "postgresql+asyncpg://test:test@localhost/test",
        "SECRET_KEY": "test",
        "EMBEDDING_ALLOW_PLAINTEXT": "true",
        "MCP_HOSTNAME": "",
        "MULTI_USER_MODE": multi_user,
        "OMCP_TEST_TRUST_ENV": "1",
    }
    # cwd is the tmp dir, not the repo: `Settings` reads a relative `.env`.
    result = subprocess.run(
        [sys.executable, "-c", _REGISTRATION_PROBE],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=180,
    )
    line = next(
        (l for l in result.stdout.splitlines() if l.startswith("PROBE ")), None
    )
    assert result.returncode == 0 and line, result.stderr[-3000:]
    probe = json.loads(line[len("PROBE "):])
    assert probe["multi"] is (multi_user == "true")
    assert len(probe["table"]) > 50
    assert probe["token"] == "/token"
    assert probe["mcp"] == "/mcp/{path}"
    assert ("/admin/auth/login" in probe["templates"]) is (multi_user == "true")
    # L4 on the table the app itself built.
    seen: dict[str, str] = {}
    for pattern, template in probe["table"]:
        assert seen.setdefault(pattern, template) == template, pattern


class _NoKeyResult:
    def first(self):
        return None


class _NoKeySession:
    """`APIKeyMiddleware._authenticate`'s lookup, answering "no such key"."""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, *a, **k):
        return _NoKeyResult()


@pytest.mark.parametrize("path", ["/mcp/", "/mcp", "/"], ids=["mcp-slash", "mcp-bare", "bearer-root"])
def test_an_unknown_bearer_through_the_real_app_logs_the_mount_template(
    monkeypatch, captured, path
):
    import src.main
    from src.mcp_server import auth as mcp_auth
    from src.services import rate_limits

    monkeypatch.setattr(mcp_auth, "async_session", lambda: _NoKeySession())
    rate_limits.reset_state_for_tests()
    bearer = "omcp_" + CANARY
    # No `with`: the lifespan (database, indexer) is not what is under test.
    client = TestClient(src.main.app, base_url="https://localhost")
    response = client.post(
        path,
        headers={"Authorization": f"Bearer {bearer}"},
        json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        follow_redirects=False,
    )
    assert response.status_code == 401, (response.status_code, response.text[:300])
    (record,) = captured.named("auth_failure")
    assert record.route == "/mcp/{path}"
    assert build_payload(record)["route"] == "/mcp/{path}"
