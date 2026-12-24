"""The one place the root logger is configured, and the one field allow-list.

## Why this exists at all

`src/main.py` imports `src.mcp_server.server`, whose module-level
`FastMCP(...)` calls the SDK's own `configure_logging()`, which runs
`logging.basicConfig(handlers=[RichHandler(...)], format="%(message)s")` on the
**root** logger at import time. `basicConfig` is a no-op once the root has a
handler, so the `logging.basicConfig(...)` that used to sit in `src/main.py`
never applied: every record in this server was rendered by Rich, in local time,
wrapped at console width, with `extra=` dropped on the floor. Ten
`auth_failure` records a second all looked like `WARNING auth_failure
auth.py:143` and said nothing about which credential, which reason or which
address (#190).

So the configuration has to run **after** that import and has to be forceful.

## Why not `logging.basicConfig(force=True, handlers=[...])`

`force=True` removes **and closes** every handler already on the root — which
includes `src/services/error_log.py`'s ring buffer, the only thing behind the
panel's "recent errors" health page. Today that happens to be safe because the
SDK's `configure_logging()` runs at import time and `error_log.attach()` runs in
the lifespan, so the buffer is attached *after* the reset. "Happens to" is not a
guarantee: the lifespan is re-entered in tests, and a future call ordering would
silently kill the health page with no test to notice.

`configure_logging()` therefore does the same job with the exception written
down: it walks the root's handlers and removes and closes every one **except**
the instance `error_log.installed_handler()` returns. Either call order is safe,
`error_log.attach()` stays idempotent, and "the health page keeps working" is a
property of this code rather than of an import order.

## The field policy, in three disjoint name spaces

`extra=` is attacker-influenced — one of the existing `auth_failure` sites
derives its value from a *presented bearer token* — so the formatter never
serialises `record.__dict__`. It emits an allow-list, and drops everything else:

* **`FORMATTER_OWNED`** — `ts`, `level`, `logger`, `msg`, `stack`. Produced here
  from the `LogRecord` itself. A call site that passes one of these has it
  dropped, so a caller cannot forge a timestamp, a level or a traceback.
* **`EMITTER_CONTROL`** — `permit`, `event`, `subject`, `level`, `exc_info`.
  Consumed by `src/services/security_events.py`'s `acquire`/`emit` and never
  rendered as data. `level` is deliberately in both sets: it is a control
  keyword that the formatter renders from the record, and never a field.
* **`ALLOWED_FIELDS`** — everything a call site may pass, each with a declared
  type and, for strings, a maximum length.

**A value that does not match its declared type is dropped — never converted.**
`user_id="not-an-int"` yields a record with *no* `user_id`, not one whose
`user_id` is a string: a reader who has to ask "is this integer field an integer
today?" cannot query the field at all, and a silent type change is how a Loki
dashboard starts lying. Truncating an over-long string is not a conversion and
stays.

`key_prefix` is deliberately **absent** from the allow-list: the name invites
logging a raw `omcp_` prefix of a presented token, and a dropped field is a
safer failure than a shipped credential. Nothing free-text is allow-listed
except `reason`, which is a closed vocabulary per event. There is no field a
path, a query string or a request body could ride in: `route` is the template
of the route the path matched (#456), and the two client `_submitted` fields
hold only a keyed `submitted_tag` (#456).

Messages and tracebacks are governed by a different rule (they may carry
operational context such as a vault-relative path, and must not carry credential
material) — see `docs/architecture/security-event-logging.md`.
"""
from __future__ import annotations

import datetime
import functools
import hashlib
import hmac
import json
import logging
import re
import sys
import traceback
from dataclasses import dataclass

# ── Bounds ──────────────────────────────────────────────────────────────────

#: The rendered message is bounded too. It is developer-authored, but it
#: interpolates operational context (vault-relative paths, exception text) and a
#: log line that no ingester will accept is a log line that does not exist.
MAX_MESSAGE_CHARS = 2000

#: A traceback is elided **head and tail**, never merely truncated: the first
#: frames say where the call came from and the last say what actually failed.
STACK_HEAD_BYTES = 4 * 1024
STACK_TAIL_BYTES = 3 * 1024

#: The exception's type line and the traceback's final line are guaranteed
#: present (see `_bound_stack`); each is itself bounded so that a megabyte-long
#: exception message cannot unbound the record through the guarantee.
STACK_GUARANTEED_LINE_BYTES = 1024


@dataclass(frozen=True)
class _FieldSpec:
    """One allow-listed field: its Python type and, for strings, its bound."""

    kind: type
    max_len: int | None = None


_S = _FieldSpec


#: Names the formatter produces from the `LogRecord`. A call site may not pass
#: one; if it does, the formatter's own value wins and the call site's is
#: dropped (and `security_events` raises under its strict flag).
FORMATTER_OWNED: frozenset[str] = frozenset({"ts", "level", "logger", "msg", "stack"})

#: Keywords `security_events.acquire`/`emit` consume. Never rendered as data.
#: `level` is in `FORMATTER_OWNED` too, deliberately: it is a control keyword
#: the formatter renders from the record, and is never a field.
EMITTER_CONTROL: frozenset[str] = frozenset(
    {"permit", "event", "subject", "level", "exc_info"}
)

#: Every field a call site may pass, with its declared type and string bound.
#: `error_type` is the one dual name: the formatter derives it whenever
#: `exc_info` is set, and a call site may pass it otherwise — **when both are
#: present the exception wins**, because the class of the exception being logged
#: is a fact and the passed value is a claim.
ALLOWED_FIELDS: dict[str, _FieldSpec] = {
    "reason": _S(str, 64),
    "outcome": _S(str, 16),
    # `oauth_client_jwks_refetched`'s closed `kid_miss` / `stale` (#420 D10).
    "trigger": _S(str, 16),
    # `panel_oidc_link_set`'s closed `expect` / `bind` (#416 D14).
    "mode": _S(str, 8),
    "route": _S(str, 200),
    "method": _S(str, 8),
    "status": _S(int),
    "tool": _S(str, 100),
    "user_id": _S(int),
    "actor_user_id": _S(int),
    "username": _S(str, 64),
    "username_submitted": _S(str, 64),
    "username_session": _S(str, 64),
    "user_id_session": _S(int),
    "actor_username": _S(str, 64),
    "actor_kind": _S(str, 20),
    # **No `actor_ref`.** It was here for `tool_write_refused` and
    # `tool_exception`, and for an API-key caller it holds
    # `api_keys.key_prefix` — the first twelve characters of the live key. A
    # security record goes to a shared log sink, so it names the credential by
    # row id (`key_id` / `oauth_token_id`) and never by any part of the secret.
    # `usage_logs.actor_ref` is unchanged: that is the #77 attribution design,
    # and those rows are read behind the panel's own authentication.
    "key_id": _S(int),
    "oauth_token_id": _S(int),
    "client_id": _S(str, 64),
    # The two client `_submitted` names never hold caller text (#456). They
    # used to carry the caller's client id / DCR client name verbatim up to 64
    # characters — the full length of every token this server issues. They
    # now hold only a `submitted_tag()` (`tag:<8 hex>/<class>/<len>`, keyed),
    # and both this formatter and `security_events.emit` DROP any value not
    # shaped like one, so a call site that forgets the helper loses the field
    # instead of shipping the text. `username_submitted` (above) is the one
    # caller-authored text left in the allow-list, by decision: its 64-char
    # bound is the accepted limitation written down.
    "client_id_submitted": _S(str, 32),
    "client_name_submitted": _S(str, 32),
    "grant_id": _S(str, 64),
    "scope": _S(str, 64),
    "token_tag": _S(str, 16),
    "client_ip": _S(str, 45),
    "error_type": _S(str, 100),
    "limit": _S(int),
    "limit_count": _S(int),
    "count": _S(int),
    # How many live tokens a refresh-reuse replay killed (#182). Distinct from
    # `count` so the two can be queried apart: `count` on `oauth_grant_revoked`
    # is a deliberate revocation, this one is a family destroyed by an alarm.
    "revoked_tokens": _S(int),
    "day": _S(str, 10),
    "window_seconds": _S(int),
    "duration_ms": _S(int),
    "cleared_user_id": _S(bool),
    # ── Client ID Metadata Documents and RFC 8707 (#357) ──
    # Server-derived values, a provenance class of their own: computed from a
    # parsed request value, neither read from a row nor caller text verbatim.
    # None is ever a suppression subject. A CIMD client_id URL is never logged
    # (it may carry anything); `cimd_host` and the 16-hex `cimd_ref` (SHA-256
    # prefix of the submitted value) stand in for it.
    "registration_kind": _S(str, 8),
    "cimd_host": _S(str, 253),
    "cimd_ref": _S(str, 16),
    "resource_class": _S(str, 32),
    "resource_host": _S(str, 253),
}

#: Sentinel for "this value did not survive its type check".
_DROP = object()


# ── The submitted tag (#456) ────────────────────────────────────────────────

#: Fields that may carry only a `submitted_tag()` of caller-supplied text.
TAG_ONLY_FIELDS: frozenset[str] = frozenset(
    {"client_id_submitted", "client_name_submitted"}
)
TAG_RE = re.compile(r"(?:tag:[0-9a-f]{8}/(?:hex|b64url|text)/[0-9]{1,6}|empty/0)")
_HEX_RE = re.compile(r"[0-9a-fA-F]+")
_B64URL_RE = re.compile(r"[A-Za-z0-9_-]+")
_TAG_KEY_LABEL = b"omcp-log-submitted-tag-v1"
_TAG_MAX_LEN = 999999


@functools.lru_cache(maxsize=4)
def _derive_tag_key(secret: str) -> bytes:
    return hmac.new(secret.encode("utf-8", "surrogatepass"), _TAG_KEY_LABEL, hashlib.sha256).digest()


def _tag_key() -> bytes | None:
    """The tag key, derived from `SECRET_KEY` under its own label, or None."""
    try:
        from src.config import settings

        secret = settings.secret_key
    except Exception:  # noqa: BLE001 - a logging helper may not raise
        return None
    if not isinstance(secret, str) or not secret.strip():
        return None
    return _derive_tag_key(secret)


def is_submitted_tag(value: object) -> bool:
    """True when the **whole** string is shaped like a `submitted_tag()`."""
    return isinstance(value, str) and TAG_RE.fullmatch(value) is not None


def submitted_tag(value) -> str | None:
    """A keyed, bounded stand-in for caller text that did not resolve (#456).

    `tag:` + the first 8 hex of HMAC-SHA256 under a `SECRET_KEY`-derived key
    (the same value yields the same tag, so repeats correlate; a log reader
    without the key cannot test a guess against it offline — a password
    pasted into a client id is guessable, a random token is not; one who can
    also send requests can still compare the tag of a submitted guess, #456
    L8), then the character class
    and the length, so an operator still sees "somebody sent a 64-hex value as
    a client_id". Never the text itself. `empty/0` for the empty string;
    `None` (field absent) for a non-string or when no key is available. Never
    raises.
    """
    return _tag(value, _tag_key)


def submitted_tag_for_secret(value, secret: str) -> str | None:
    """`submitted_tag` under an explicit `SECRET_KEY` (the operator helper,
    `scripts/log_tag.py`, which must not need the server's full settings)."""
    return _tag(value, lambda: _derive_tag_key(secret) if secret.strip() else None)


def _tag(value, key_source) -> str | None:
    try:
        if not isinstance(value, str):
            return None
        if value == "":
            return "empty/0"
        key = key_source()
        if key is None:
            return None
        if _HEX_RE.fullmatch(value):
            kind = "hex"
        elif _B64URL_RE.fullmatch(value):
            kind = "b64url"
        else:
            kind = "text"
        digest = hmac.new(
            key, value.encode("utf-8", "surrogatepass"), hashlib.sha256
        ).hexdigest()[:8]
        return f"tag:{digest}/{kind}/{min(len(value), _TAG_MAX_LEN)}"
    except Exception:  # noqa: BLE001 - a logging helper may not raise
        return None


# ── The route template (#456) ───────────────────────────────────────────────
#
# `route` is the request path, i.e. caller text, so it is rendered as the
# template of the route the path matched (`/admin/keys/{key_id}/revoke`,
# `/mcp/{path}`), or `{unrouted}`. The table is the running application's own
# effective route list (FastAPI's `iter_route_contexts`: included routers with
# their prefixes, and mounts), registered from `src/main.py` — never a
# hand-kept list, so a new route needs no change here.

UNROUTED = "{unrouted}"
_route_table: tuple[tuple[re.Pattern, str], ...] = ()
_route_templates: frozenset[str] = frozenset()


def register_route_templates(app) -> int:
    """Replace the route table from `app`'s effective routes. Never raises.

    Returns the number of entries skipped as unusable (logged once at INFO).
    On an unexpected error the previous table stays in place.
    """
    global _route_table, _route_templates
    try:
        from fastapi.routing import iter_route_contexts
        from starlette.routing import compile_path

        table: list[tuple[re.Pattern, str]] = []
        skipped = 0
        for context in iter_route_contexts(app.routes):
            try:
                template = context.path_format
                if not isinstance(template, str) or not template.startswith("/"):
                    skipped += 1
                    continue
                pattern = getattr(context, "path_regex", None)
                if not isinstance(pattern, re.Pattern):
                    path = context.path
                    if not isinstance(path, str):
                        skipped += 1
                        continue
                    pattern = compile_path(path)[0]
                table.append((pattern, template))
            except Exception:  # noqa: BLE001 - one bad entry is skipped
                skipped += 1
        _route_table = tuple(table)
        _route_templates = frozenset(template for _, template in table)
        if skipped:
            logging.getLogger(__name__).info(
                "route templates: %d registered, %d skipped", len(table), skipped
            )
        return skipped
    except Exception:  # noqa: BLE001 - registration may not fail a process
        return -1


def route_for_log(path) -> str | None:
    """The template `path` matched, `{unrouted}`, or None for a non-string.

    A value that already is a registered template (or `{unrouted}`) is kept,
    so converting twice — once in `emit`, once in the formatter — is
    idempotent even for a typed converter (`/x/{id:int}` → `/x/{id}`, which
    its own pattern no longer matches). Never raises.
    """
    if not isinstance(path, str):
        return None
    try:
        if path == UNROUTED or path in _route_templates:
            return path
        for pattern, template in _route_table:
            if pattern.match(path):
                return template
    except Exception:  # noqa: BLE001 - a logging helper may not raise
        pass
    return UNROUTED


def coerce_field(name: str, value: object) -> object:
    """The declared value for `name`, or `_DROP`.

    Bools are not integers here even though Python says they are: an `int` field
    holding `True` is exactly the kind of silent type change the drop rule
    exists to prevent.
    """
    spec = ALLOWED_FIELDS.get(name)
    if spec is None:
        return _DROP
    if spec.kind is bool:
        return value if isinstance(value, bool) else _DROP
    if spec.kind is int:
        if isinstance(value, bool) or not isinstance(value, int):
            return _DROP
        return value
    if spec.kind is str:
        if not isinstance(value, str):
            return _DROP
        # Checked on the whole string, before truncation (#456).
        if name in TAG_ONLY_FIELDS and not is_submitted_tag(value):
            return _DROP
        if name == "route":
            value = route_for_log(value)
        return value[: spec.max_len] if spec.max_len is not None else value
    return _DROP  # pragma: no cover - no other kind is declared


def _utc_ts(created: float) -> str:
    """ISO-8601 UTC with milliseconds and an explicit `Z`."""
    moment = datetime.datetime.fromtimestamp(created, tz=datetime.timezone.utc)
    return f"{moment.strftime('%Y-%m-%dT%H:%M:%S')}.{moment.microsecond // 1000:03d}Z"


def _bound_line(line: str) -> str:
    encoded = line.encode("utf-8", "replace")
    if len(encoded) <= STACK_GUARANTEED_LINE_BYTES:
        return line
    kept = encoded[:STACK_GUARANTEED_LINE_BYTES].decode("utf-8", "ignore")
    return f"{kept}… [{len(encoded) - STACK_GUARANTEED_LINE_BYTES} bytes elided]"


def _type_line(exc_type: type | None, text: str) -> str:
    """The line of `text` that names the exception, or a synthesised one.

    Normally this *is* the traceback's final line; with `__cause__` chaining or
    exception notes it is not, which is why it is looked up rather than assumed.
    """
    name = getattr(exc_type, "__name__", "") or ""
    if not name:
        return ""
    qualified = f"{getattr(exc_type, '__module__', '')}.{name}"
    candidates = [
        line
        for line in text.splitlines()
        if line.startswith(f"{name}:")
        or line == name
        or line.startswith(f"{qualified}:")
        or line == qualified
    ]
    return candidates[-1] if candidates else name


def _bound_stack(text: str, exc_type: type | None) -> str:
    """Head + tail with an elision marker, the identifying lines guaranteed.

    "The whole traceback, bounded" is a contradiction, so the rule is explicit:
    the first `STACK_HEAD_BYTES` and the last `STACK_TAIL_BYTES` survive with a
    marker naming the dropped byte count between them, and if the elision would
    have removed the exception's type line or the traceback's final line they
    are appended (each bounded by `STACK_GUARANTEED_LINE_BYTES`) — those are the
    two lines that identify a fault. A traceback under the budget is untouched.
    """
    encoded = text.encode("utf-8", "replace")
    if len(encoded) <= STACK_HEAD_BYTES + STACK_TAIL_BYTES:
        return text
    head = encoded[:STACK_HEAD_BYTES].decode("utf-8", "ignore")
    tail = encoded[-STACK_TAIL_BYTES:].decode("utf-8", "ignore")
    dropped = len(encoded) - STACK_HEAD_BYTES - STACK_TAIL_BYTES
    out = f"{head}\n... [{dropped} bytes elided] ...\n{tail}"
    lines = [line for line in text.splitlines() if line.strip()]
    final_line = lines[-1] if lines else ""
    for guaranteed in (_type_line(exc_type, text), final_line):
        if guaranteed and guaranteed not in out:
            out = f"{out}\n{_bound_line(guaranteed)}"
    return out


def build_payload(record: logging.LogRecord) -> dict:
    """The allow-listed object for one record. Never raises."""
    payload: dict[str, object] = {
        "ts": _utc_ts(record.created),
        "level": record.levelname,
        "logger": record.name,
    }
    try:
        message = record.getMessage()
    except Exception:  # noqa: BLE001 - a logging call may not fail on its own args
        message = str(record.msg)
    payload["msg"] = message[:MAX_MESSAGE_CHARS]

    exc_type = None
    if record.exc_info:
        exc_type = record.exc_info[0]
        try:
            formatted = "".join(traceback.format_exception(*record.exc_info))
        except Exception:  # noqa: BLE001
            formatted = ""
        if formatted:
            payload["stack"] = _bound_stack(formatted, exc_type)

    for name in ALLOWED_FIELDS:
        if name not in record.__dict__:
            continue
        value = coerce_field(name, record.__dict__[name])
        if value is _DROP:
            continue
        payload[name] = value

    # The exception wins over any passed `error_type` (see `ALLOWED_FIELDS`).
    if exc_type is not None:
        payload["error_type"] = coerce_field("error_type", exc_type.__name__)

    return payload


def _render_text(payload: dict) -> str:
    """The same object as `ts level logger msg k=v …`, on one line."""
    head = " ".join(
        str(payload.get(key, "")) for key in ("ts", "level", "logger")
    )
    parts = [head, _one_line(str(payload.get("msg", "")))]
    for key, value in payload.items():
        if key in ("ts", "level", "logger", "msg"):
            continue
        parts.append(f"{key}={_one_line(str(value))}")
    return " ".join(parts)


def _one_line(text: str) -> str:
    return text.replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r")


class StructuredFormatter(logging.Formatter):
    """Renders one record as exactly one physical line.

    `json.dumps` escapes newlines inside strings, so a traceback rides in the
    `stack` field without breaking Alloy's per-line Docker ingestion. The `text`
    rendering escapes them by hand for the same reason.

    A formatting failure degrades to the record's message. This runs inside
    every `logger.*` call in the process, including the ones in exception
    handlers, so it may not raise.
    """

    def __init__(self, fmt: str = "json") -> None:
        super().__init__()
        self.fmt_name = "text" if fmt == "text" else "json"

    def format(self, record: logging.LogRecord) -> str:  # noqa: A003
        try:
            payload = build_payload(record)
            if self.fmt_name == "text":
                return _render_text(payload)
            return json.dumps(payload, default=str)
        except Exception:  # noqa: BLE001 - a formatter may not raise
            try:
                return _one_line(str(record.msg))
            except Exception:  # noqa: BLE001
                return "<unrenderable log record>"


#: Marks the handler this module installs, so a second `configure_logging()`
#: can recognise its own predecessor as well as anybody else's.
_INSTALLED_ATTR = "_omcp_structured_handler"


def installed_stream_handler() -> logging.Handler | None:
    """The structured handler currently on the root logger, if any."""
    for handler in logging.getLogger().handlers:
        if getattr(handler, _INSTALLED_ATTR, False):
            return handler
    return None


#: uvicorn 0.52's WebSocket handshake lines on `uvicorn.error` — accepted,
#: 403 and other status — all start with this format prefix (#456).
_WS_HANDSHAKE_PREFIX = '%s - "WebSocket %s"'

#: The `websockets` library's DEBUG handshake lines. uvicorn hands both of its
#: `websockets` implementations the `uvicorn.error` logger, so they arrive
#: there: the request line (sansio `'< %s %s %s'` = method, target, protocol;
#: legacy `'< GET %s HTTP/1.1'` = target) and one line per request and
#: response header (`'< %s: %s'`, `'> %s: %s'`) — Authorization, Cookie and
#: Set-Cookie included.
_WS_REQUEST_LINE_SANSIO = "< %s %s %s"
_WS_REQUEST_LINE_LEGACY = "< GET %s HTTP/1.1"
_WS_HEADER_LINES = frozenset({"< %s: %s", "> %s: %s"})


def _strip_query(target):
    return target.split("?", 1)[0] if isinstance(target, str) and "?" in target else target


class AccessLogQueryFilter(logging.Filter):
    """No uvicorn request-target line carries a query string, for any target,
    and no WebSocket handshake header line is emitted at all.

    Replaces the OIDC-callback-only filter (#456): every other target kept its
    query, so `GET /health?access_token=<token>` logged the token. The whole
    query component goes, with no parameter-name list to keep in sync.

    Installed on two loggers, because uvicorn has two request-target shapes:
    the `uvicorn.access` 5-tuple `(client, method, target, version, status)`,
    and on `uvicorn.error` the WebSocket handshake lines (`args` =
    `(client, target[, status])`) plus the `websockets` library's DEBUG
    request line (both formats). `get_path_with_query_string` percent-quotes
    the path, so the first literal `?` always starts the query (a `%3F` in the
    path stays `%3F`). The `websockets` DEBUG header lines are **dropped**:
    one of them is the Authorization header. Any other record is left alone.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.msg
            if record.name == "uvicorn.error" and msg in _WS_HEADER_LINES:
                return False
            args = record.args
            if not isinstance(args, tuple):
                return True
            if record.name == "uvicorn.access" and len(args) == 5:
                client, method, target, version, status = args
                record.args = (client, method, _strip_query(target), version, status)
            elif not isinstance(msg, str):
                return True
            elif msg.startswith(_WS_HANDSHAKE_PREFIX) and len(args) in (2, 3):
                record.args = (args[0], _strip_query(args[1]), *args[2:])
            elif msg == _WS_REQUEST_LINE_SANSIO and len(args) == 3:
                record.args = (args[0], _strip_query(args[1]), args[2])
            elif msg == _WS_REQUEST_LINE_LEGACY and len(args) == 1:
                record.args = (_strip_query(args[0]),)
        except Exception:  # noqa: BLE001 - a filter may not raise
            pass
        return True


def _install_access_filters() -> None:
    for name in ("uvicorn.access", "uvicorn.error"):
        target = logging.getLogger(name)
        for existing in list(target.filters):
            # The pre-#456 callback-only filter, left by an earlier
            # configuration in this process.
            if type(existing).__name__ == "OIDCCallbackAccessFilter":
                target.removeFilter(existing)
        if not any(isinstance(f, AccessLogQueryFilter) for f in target.filters):
            target.addFilter(AccessLogQueryFilter())


#: The SDK's named loggers whose lines quote the caller: the dispatcher logs an
#: unknown tool name at WARNING and the whole body of a response the server
#: never asked for at ERROR; FastMCP logs an unknown prompt name, or the URI of a
#: resource that failed to read.
_SDK_CALLER_TEXT_LOGGERS = ("mcp.server.lowlevel.server", "mcp.server.fastmcp.server")

#: The dispatcher's lines that hold only an SDK class name, kept as they are.
_SDK_SAFE_LINES = frozenset({
    "Processing request of type %s",
    "Dispatching request of type %s",
    "Dispatching notification of type %s",
})


#: The dispatcher's report of a Python warning; its first argument is the class.
_SDK_WARNING_LINE = "Warning: %s: %s"


class SdkPayloadFilter(logging.Filter):
    """Withholds the text of MCP SDK log lines that quote the caller.

    `mcp/shared/session.py` logs through the ROOT logger: a malformed request
    gives `Failed to validate request: <pydantic text quoting the input>` at
    WARNING and the whole message at DEBUG, so a tool call's arguments (note
    content) reach the log. Two named loggers do the same. Installed on those
    loggers themselves, so it covers every handler, the health page's error
    buffer included. It rewrites rather
    than drops: the operator still sees the SDK's source line, the level and
    the exception's class. The class comes from `sys.exc_info()` where the
    SDK logs from an `except` block without passing `exc_info`.
    """

    WITHHELD = "mcp SDK message withheld (it may carry request content)"

    def filter(self, record: logging.LogRecord) -> bool:
        path = (record.pathname or "").replace("\\", "/")
        if "/mcp/" in path and (
            record.name == "root"
            or (record.name in _SDK_CALLER_TEXT_LOGGERS and str(record.msg) not in _SDK_SAFE_LINES)
        ):
            exc_type = (record.exc_info or sys.exc_info())[0]
            kind = exc_type.__name__ if exc_type else ""
            if record.msg == _SDK_WARNING_LINE and record.args:
                kind = record.args[0]
            where = f"{path.rsplit('/', 1)[-1]}:{record.lineno}"
            record.msg = f"{self.WITHHELD} ({where}{f', {kind}' if kind else ''})"
            record.args = ()
            record.exc_info = record.exc_text = record.stack_info = None
        return True


def configure_logging(
    level: int | str | None = None, fmt: str | None = None
) -> logging.Handler | None:
    """Take the root logger back from the SDK. Idempotent; never raises.

    Called from every process entry point — `src/main.py` immediately after the
    import block (so it runs after `FastMCP` has had its way) and
    `src/mcp_stdio.py`, where stderr matters because stdout is the MCP protocol
    channel.

    Returns the installed handler, or `None` if configuration failed — a server
    that cannot configure its logging still has to start.
    """
    try:
        from src.config import settings
        from src.services import error_log

        resolved_level = level if level is not None else settings.log_level
        resolved_fmt = fmt if fmt is not None else settings.log_format

        _install_access_filters()
        logging.getLogger("httpx2").setLevel(logging.WARNING)
        logging.getLogger("httpcore2").setLevel(logging.WARNING)
        root = logging.getLogger()
        for target in (root, *map(logging.getLogger, _SDK_CALLER_TEXT_LOGGERS)):
            if not any(isinstance(f, SdkPayloadFilter) for f in target.filters):
                target.addFilter(SdkPayloadFilter())
        exempt = error_log.installed_handler()
        for handler in list(root.handlers):
            if handler is exempt:
                # The health page's ring buffer. Never removed, never closed,
                # in either call order — that is the whole reason this is not
                # `basicConfig(force=True)`.
                continue
            root.removeHandler(handler)
            try:
                handler.close()
            except Exception:  # noqa: BLE001 - a broken handler must not stop us
                pass

        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(StructuredFormatter(resolved_fmt))
        setattr(handler, _INSTALLED_ATTR, True)
        root.addHandler(handler)
        root.setLevel(resolved_level)

        # Re-applied here rather than left where `basicConfig` used to be: these
        # two are chatty at INFO and the floors have to survive a reconfiguration.
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)
        return handler
    except Exception:  # noqa: BLE001 - logging setup may not fail a process
        return None
