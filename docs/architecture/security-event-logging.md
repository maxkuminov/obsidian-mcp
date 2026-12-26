# Security event logging

What this server can tell an operator about what happened to it. Read it before
touching `src/logging_setup.py`, `src/services/security_events.py`, or any call
site that logs a refusal.

The short version: **one configuration applied after the SDK has had its way,
one allow-list of fields, one allowance check per record, one redaction
function per field family.** Everything below is why each of those is one and not several.

## In short: decisions not to undo

- **No caller text in OAuth security records or uvicorn targets** (#456).
  `client_id_submitted` / `client_name_submitted` hold only
  `logging_setup.submitted_tag()` (`tag:<8 hex HMAC-SHA256 under a
  SECRET_KEY-derived key>/<hex|b64url|text>/<len>`, `empty/0`); `emit` and the
  formatter drop anything else (strict raises), and the field-allowlist AST
  sweep checks provenance in both `emit` keywords and literal `extra=`. Keyed
  so a log reader cannot test a password guess offline (online comparison
  through a submitted guess is accepted, L8); a `SECRET_KEY` rotation breaks
  tag correlation (`python -m scripts.log_tag` computes one). `route` is the
  template of the effective route matched (`register_route_templates`, from
  FastAPI's `iter_route_contexts`, never a hand list) or `{unrouted}`.
  `AccessLogQueryFilter` cuts every uvicorn access and WebSocket-handshake
  target at its first `?`; the raw path stays (no route carries a secret in a
  path). DCR refuses a `client_name` / redirect URI that is not UTF-8 or holds
  a NUL before the database. `username_submitted` stays verbatim (64) pending a decision.
- **MCP SDK lines that quote the caller are withheld.** Its session loop quotes
  a malformed request, tool arguments included, through the root logger; its
  dispatcher logs an unknown tool name and the whole body of a response the
  server never asked for; FastMCP logs an unknown prompt name, or the URI of a
  resource that failed to read.
  `SdkPayloadFilter`, on those three loggers themselves so that it covers the
  health page's buffer too, keeps the SDK's source line, the level and the
  exception class, and drops the text.

## The SDK wins the import race, so the fix has to run late

`src/main.py` imports `src.mcp_server.server`, whose module-level
`FastMCP(...)` calls the MCP SDK's own `configure_logging()`, which runs
`logging.basicConfig(handlers=[RichHandler(...)], format="%(message)s")` on the
**root** logger — at import time. `basicConfig` is a documented no-op once the
root has a handler, so the `logging.basicConfig(...)` that used to sit below
that import block never applied.

The consequences were the whole of #190: every `extra=` this server passed was
dropped on the floor, timestamps were local with no offset, long records wrapped
at console width and tracebacks were boxed, so Alloy's per-line Docker ingestion
put fragments into Loki. An operator watching a credential-stuffing burst saw N
identical `WARNING auth_failure auth.py:143` lines with no reason, no token tag
and no user id.

`src/logging_setup.configure_logging()` therefore runs **after** the import
block in `src/main.py`, and again from `src/mcp_stdio.py` — where the handler's
stderr destination matters most, because stdout is the MCP protocol channel.

### Why not `basicConfig(force=True)`

`force=True` removes **and closes** every handler already on the root. That
includes the one `src/services/error_log.py` owns: the 100-entry ERROR ring
buffer behind the panel's health page. Today the ordering happens to save us —
the SDK configures at import time, `error_log.attach()` runs in the lifespan —
but "happens to" is not a guarantee, the lifespan is re-entered in tests, and
the failure would be silent: the health page would simply stop filling.

So the reconfiguration is an explicit loop that removes and closes every root
handler **except** the instance `error_log.installed_handler()` returns. Same
effect, with the exception written down. Either call order is safe,
`error_log.attach()` stays idempotent, and "the health page keeps working" is a
property of the code rather than of an import order. Both orders are tested.

## The field policy: three disjoint name spaces

`extra` is attacker-influenced — one of the ten `auth_failure` sites derives its
value from a *presented bearer token* — so the formatter never serialises
`record.__dict__` minus the standard keys. One careless `extra={"path": path}`
away, that design puts one tenant's vault paths into a shared sink.

* **`FORMATTER_OWNED`** = `ts`, `level`, `logger`, `msg`, `stack`. Produced by
  the formatter from the `LogRecord`. A call site that passes one has it
  dropped (and `security_events` raises under the test suite's strict flag), so
  a caller cannot forge a timestamp, a level or a traceback.
* **`EMITTER_CONTROL`** = `permit`, `event`, `subject`, `level`, `exc_info`.
  Consumed by `acquire`/`emit`, never rendered as data. `level` is deliberately
  in both sets: it is a control keyword the formatter renders from the record,
  and is never a field.
* **`ALLOWED_FIELDS`** — everything a call site may pass, each with a declared
  type and, for strings, a maximum length. The list lives in
  `src/logging_setup.py`.

**A value that fails its type check is dropped, never converted.**
`user_id="not-an-int"` yields a record with *no* `user_id`, not one whose
`user_id` is a string: a reader who has to ask "is this integer field an integer
today?" cannot query the field at all, and a silent type change is how a Loki
dashboard starts lying. Truncating an over-long string is not a conversion and
stays. Booleans are not integers here, whatever `isinstance` says.

`key_prefix` is deliberately **absent** from the allow-list: the name invites
logging a raw `omcp_` prefix of a presented token, and dropping the field is a
safer failure than shipping it. **`actor_ref` is absent for the same reason**,
and was removed after it shipped: `usage_logs.actor_ref` holds
`api_keys.key_prefix` for an API-key caller — the first twelve characters of the
live key — and `tool_write_refused` / `tool_exception` were emitting it beside a
traceback. The rule is now absolute: **no security record carries a substring of
a credential**, only `token_tag` (a SHA-256 prefix of a *presented* value) and
row ids (`key_id`, `oauth_token_id`, `grant_id`). `usage_logs` keeps its actor
columns unchanged — that is the #77 attribution design, and those rows are read
behind the panel's own authentication rather than shipped to a log sink. Nothing free-text is allow-listed except
`reason`, which is a closed vocabulary per event. There is no field a path, a
query string or a request body could ride in. **`route` is the template of the
route the path matched, never the raw path** (#456): `/admin/keys/{key_id}/revoke`,
`/mcp/{path}`, or `{unrouted}` when nothing matches. The request path is caller
text — an unrouted probe or a path parameter can hold anything the caller typed —
so it is converted centrally, in `security_events.emit` *and* in the formatter,
by `logging_setup.route_for_log`, and no call site changes (they keep passing
`request.url.path`). The table is the running app's own effective route list —
FastAPI's `iter_route_contexts` (every included router with its prefix, and the
two mounts) — registered by `register_route_templates(app)` at the end of
`src/main.py` and again in the lifespan, never a hand-kept list, so a new route
needs no change here. Registering and converting never raise: an unusable entry
is skipped and counted, a conversion error is `{unrouted}`, and a value that
already is a registered template is kept (so the emitter-then-formatter double
conversion is idempotent even for a typed converter such as `{id:int}`). A
process with no table (the stdio entry point) renders every `route` as
`{unrouted}`. The lookup sees only the path, so two routes sharing a pattern with
different templates would let a record name the sibling; none does, and
`tests/test_issue_456_no_caller_text.py` fails if one appears. A panel or CSRF
refusal therefore no longer carries the target row id (`panel_forbidden` names
actor and owner, not the key) — accepted (#456 L3).

`error_type` is the one dual name: the formatter derives it whenever `exc_info`
is set and a call site may pass it otherwise; **when both are present the
exception wins**, because the class of the exception being logged is a fact and
the passed value is a claim.

### Provenance is a property of the (event, field) pair

A *successful* login logs a username that resolved; a failed one logs a username
that did not. So the name carries the role:

* an **unsuffixed** identifier (`user_id`, `username`, `client_id`, `key_id`,
  `oauth_token_id`, `grant_id`, `scope`, `actor_kind`) may hold only a value
  read from a database row;
* a **`_submitted`** name (`username_submitted`, `client_id_submitted`,
  `client_name_submitted`) is the only place a caller-supplied identifier that
  did not resolve appears, and is **never** a suppression subject.
  * **`client_id_submitted` and `client_name_submitted` never hold the
    caller's text** (#456). Until #456 they held it verbatim up to 64
    characters, written down here as an accepted limitation — and 64 is the
    full length of every access token, refresh token and authorization code
    this server issues, so a caller who pasted a live credential into
    `client_id` had all of it logged. That limitation is **reversed**. Both
    fields hold only `logging_setup.submitted_tag(value)`:
    `tag:<first 8 hex of HMAC-SHA256>/<hex|b64url|text>/<length>`, or
    `empty/0` for an empty string (a different fact from absence, which means
    nothing was supplied). The class and length keep what an operator needs —
    "a 64-hex value was sent as `client_id`" is the signature of a pasted
    token — and the value never appears. `security_events.emit` and the
    formatter both **drop** a value that is not tag-shaped (whole string,
    before truncation; strict mode raises in `emit`), and the emitter checks
    before the `LogRecord` exists, so the raw value never becomes a record
    attribute another handler could read. A plain logger's `extra=` is copied
    onto the record before any formatter runs, so the AST sweep
    (`test_issue_190_field_allowlist.py`) also checks provenance in both
    forms: the value must be a `submitted_tag(...)` call or a field of
    `cimd.submitted_fields(...)` bound once in the call's own scope (an
    ambiguous or reassigned name fails). It recognises a logger by the log
    method plus `extra=`, whatever the receiver is called, and `emit` through
    any import alias.
  * **The tag is keyed**, under `HMAC-SHA256(SECRET_KEY,
    "omcp-log-submitted-tag-v1")`. An unkeyed digest would hand every reader
    of the shared sink an offline check — prefix, exact length and class — to
    run a dictionary against, and the misplaced value that matters after a
    token is a human password pasted into `client_id`. With the key, a reader
    without it cannot test a guess **offline**; an operator who holds it computes a
    value's tag with `printf %s 'value' | python -m scripts.log_tag` and
    searches for it. **The trade-off:** a `SECRET_KEY` rotation changes every
    tag, so a value tried before and after a rotation shows two unrelated
    tags. Rotation is already a hard boundary (it ends panel sessions and
    re-derives the `cimd_` row ids), and an investigation across it still has
    `client_ip`, time, class and length. Length and class stay visible to
    every reader; they narrow a guess but cannot confirm one offline.
    **Online comparison is not prevented** (#456 L8): the tag is
    deterministic, so a log reader who can also send requests can submit a
    guess (to `/token` or `/revoke`, unauthenticated) and compare the tag it
    produces with an existing record. That costs one request per guess,
    through the failed-request budgets and the suppressor, and needs both log
    access and request access; it never yields the key. Accepted.
  * **`username_submitted` is unchanged**: verbatim, truncated to 64
    characters, with U+FFFD for a NUL or lone surrogate, which the database
    refuses too. That is the one remaining written-down accepted limitation —
    a password or token pasted into the username box is logged up to 64
    characters — and it stays because an operator watching a
    credential-stuffing burst has to see which usernames were *tried*.
    Whether it should become a tag too is a separate, open decision (#456
    design, "What `username_submitted` would take");
* a **`_session`** name (`user_id_session`, `username_session`) is the only
  place a value copied from the session cookie without a database read appears
  — which is exactly what a logout record can honestly say, because the account
  may have been renamed or deleted since sign-in and a logout must not pay for a
  lookup to notice;
* a **server-derived** name (`cimd_host`, `cimd_ref`, `resource_class`,
  `resource_host`, #357) holds a value the server computed from a parsed
  request value. It is neither read from a row nor caller text verbatim, and
  never a suppression subject. An `https://` client_id is **never** logged in
  any field, at `/authorize`, `/token` or `/revoke`. `cimd_host` (its ASCII
  host) and `cimd_ref` (the first 16 hex of SHA-256 over the submitted value,
  for correlation) stand in for it, and `client_id_submitted` is left empty.
  `registration_kind` (`dcr` | `cimd`) rides `oauth_client_registered` and
  `oauth_consent_granted`. There is no separate registration-path event, so
  each registration and each approval stays exactly one emission;
* `key_id` names an `api_keys` row and `oauth_token_id` an `oauth_tokens` row.
  The OAuth branches of `auth_failure` used to put the latter in the former,
  which made the two indistinguishable in a query.

**`actor_user_id` is who acted; `user_id` is who the record is about.** On every
surface where one account can act on another's resource — panel user
administration, OAuth grant/client/token administration, key administration, the
cross-user refusals — `actor_user_id` is present *even when the two are equal*,
so a query for "everything this administrator did" is complete rather than
silently missing self-actions. Where the subject *is* the actor (login, logout,
consent, a token exchange, a tool call) only `user_id` is emitted.

**Every field is optional.** `EVENT_FIELDS` declares the *permitted* set per
event, not a required one: a record missing a field means the emitting path did
not have it, and absence is meaningful.

### One redaction per field family

`security_events.redacted_token_tag(value)` — `"sha:" + sha256(value)[:8]` — is
the only function that turns a presented credential into something loggable, and
`token_tag` is the only field it may occupy. Its sibling for the other family is
`logging_setup.submitted_tag(value)` (#456, above): the only value
`client_id_submitted` and `client_name_submitted` may hold. The two shapes
cannot be confused — `sha:<8 hex>` has no `/`, `tag:<8 hex>/<class>/<len>` does. `src/mcp_server/auth.py`'s
`_redacted_prefix` delegates to it so there is one definition and one test.

When no credential was presented the field is **absent**, not `sha:` of the
empty string: a constant that looks like a tag on every credential-less request
is worse than nothing, because an operator would correlate on it.

### Messages and tracebacks have their own rule

They are not structured fields:

* **`msg`** is a developer-authored constant or format string. It MAY
  interpolate operational context, including a vault-relative path, exactly as
  the existing `move_note` warnings do. It MUST NOT interpolate credential
  material — a password, secret, code, token, verifier, cookie or CSRF token.
  It is bounded (`MAX_MESSAGE_CHARS`).
* **`stack`** appears only with `exc_info`. An exception message is not under
  this change's control and is accepted as operational text under the same rule
  — which is exactly why **`src/database.py` sets `hide_parameters=True`**.
  SQLAlchemy renders a failing statement's bound parameters into
  `StatementError.__str__`, and this server binds credential material on half a
  dozen hot paths: the API-key and OAuth-token lookups bind a SHA-256 key hash,
  the transfer admission binds a token hash, DCR binds a client-secret hash, the
  authorization-code exchange binds a code hash, and the refresh rotation binds
  the hash of the pair it is minting. Without that flag a pool timeout or a
  statement timeout on any of them put the hash into the record's `stack` and
  into the health page's ERROR ring buffer. It is a security setting, not a
  debugging one: do not turn it off to inspect a query.
* **A catalogue event on a credential-bound write does not carry `exc_info` at
  all.** `oauth_token_rotation_failed` and
  `oauth_refresh_reuse_revocation_failed` are class-only for that reason —
  belt to `hide_parameters`' braces. The events that *do* carry a traceback
  (`tool_exception`, the two transfer publish failures, the panel's health
  strip) sit on paths that bind row ids and note content, never a credential.
* **Bounding is head-and-tail, not truncation.** "The whole traceback, bounded"
  is a contradiction. `stack` keeps the first 4 KiB and the last 3 KiB with a
  marker naming the dropped byte count between them, and the exception's **type
  line and the traceback's final line are guaranteed present**: if elision would
  have removed them they are appended after the tail. Each appended line is
  itself bounded (`STACK_GUARANTEED_LINE_BYTES`, 1 KiB) — otherwise a
  megabyte-long exception message would unbound the record through the very
  guarantee that exists to keep it readable. A traceback under the budget is
  emitted whole.

Compliance is verified against real request paths with high-entropy canaries,
not by inspection: **submitted** canaries planted in every caller-controlled
credential position, and **captured** secrets the server itself generated (a
generated secret cannot be planted). See `tests/test_issue_191_secret_canaries.py`.

### The allow-list cannot drift from the call sites

An AST sweep (`tests/test_issue_190_field_allowlist.py`) parses every module
under `src/` and collects field names from `logger.<level>(..., extra={...})`
and from `security_events.emit(...)` keywords — excluding the emitter's control
keywords, rejecting formatter-owned names, and failing on any name outside
`ALLOWED_FIELDS` or outside that event's `EVENT_FIELDS` where the event name is
a literal. **A dynamic field set fails too**: `extra=some_dict`,
`extra={**base}` and `emit(**fields)` are rejected outright, because a field set
the sweep cannot read is a field set the allow-list cannot police. A regex over
`extra={...}` would have missed the emitter's keywords entirely.

`src/services/security_events.py` is the one exempt module: it is the emitter,
its single `logger.log(..., extra=fields)` passes a dict it has already policed
at runtime, and the rest of that test file is the check on it.

## The event catalogue

`EVENT_FIELDS` in `src/services/security_events.py` mirrors this table, one
entry per row, and a test asserts neither side has a row the other lacks. Four
fields are on every record and are not repeated below: `ts`, `level`, `logger`,
`msg` (the event name). `stack` rides on `exc_info`, not as a field.

`client_ip` is listed per event rather than assumed. The MCP tool events omit
it: `_tracked` and `_require_write` run below `ProxyHeadersMiddleware` and
nothing binds the request address into a ContextVar (residual R8).

| Event | Level | Fields | Emitted where |
| --- | --- | --- | --- |
| `panel_login_succeeded` | INFO | `client_ip`, `route`, `user_id`, `username` | `src/auth/routes.py`, after the `last_login_at` commit |
| `panel_login_failed` | WARNING | `client_ip`, `reason`, `route`, `user_id`, `username_submitted` | `src/auth/routes.py`; `reason` is `unknown_user` / `inactive_user` / `bad_password`, and the 401 is byte-identical across all three |
| `panel_login_account_throttled` | WARNING | `client_ip`, `limit_count`, `route`, `username_submitted`, `window_seconds` | `src/auth/routes.py`, when the per-account failed-login budget refuses an attempt before the password is compared ([rate limits](rate-limits.md)). The subject is the **client address**, never `username_submitted` — a caller-supplied subject mints a fresh logging allowance per value rotated through it. No `user_id`: the record would then confirm that the submitted name resolves to an account, which the response deliberately does not. This is the only place the throttle is distinguishable — no response *content* differs from an ordinary failed login, though the timing does, because the comparison is skipped. `username_submitted` carries the same 64-character bound the other login events rely on; the event inherits it from the formatter and introduces no new one |
| `panel_logout` | INFO | `client_ip`, `user_id_session`, `username_session` | `src/auth/routes.py`, read before `request.session.clear()` |
| `panel_bootstrap_admin_created` | INFO | `client_ip`, `user_id`, `username` | `src/auth/routes.py`, after the commit |
| `panel_bootstrap_refused` | WARNING | `client_ip`, `reason` | `src/auth/routes.py`, each refusal branch |
| `panel_password_reset` | INFO | `actor_user_id`, `client_ip`, `route`, `user_id`, `username` | `src/control_panel/users.py`, after the commit |
| `password_hash_malformed` | WARNING | `user_id` | `src/auth/passwords.py` — a caller can drive it through the login form |
| `panel_session_touch_failed` | WARNING | `error_type`, `reason`, `route`, `user_id` | `src/auth/session.py` `touch_session` — the `last_seen_at` write, or the rollback after it, failed; `reason` is the stage (`touch` \| `rollback`). Bounded because a failing write records no new `last_seen_at` to throttle against, so a stale browser drives one per `GET` |
| `panel_session_replay_refused` | WARNING | `client_ip`, `reason`, `route`, `token_tag`, `user_id` | `src/auth/session.py` `get_active_session_user`, every refusal branch; `reason` is `no_session_id` / `unknown_session` / `revoked_session` / `expired_session` / `user_mismatch` / `user_missing` / `user_inactive` / `version_mismatch` — **all eight**, because every one of them clears the cookie and so signs a browser out mid-session. **Never** the cookie's session identifier and **never its stored SHA-256** — that digest is `user_sessions.id`, so a record carrying it names a specific live session. `token_tag` is the only form a session may appear in |
| `panel_sessions_revoked` | INFO | `count`, `reason`, `user_id`, `user_id_session` | after the commit that made it true; `reason` is `logout` / `password_change` / `admin_password_reset` / `user_deactivated` / `user_deleted`. Logout passes `user_id_session` (copied from the cookie, no row read); the account-event callers hold a row and pass `user_id` |
| `panel_session_revocation_failed` | ERROR | `client_ip`, `error_type`, `reason`, `route`, `user_id_session` | `src/auth/routes.py` `logout`, when the revocation write or the rollback after it failed. The cookie is still cleared and the redirect still happens. **No `exc_info` and no `str(exc)`**: a SQLAlchemy error renders the failing statement and its bound parameters, one of which is the stored session hash |
| `panel_password_changed` | INFO | `client_ip`, `route`, `user_id`, `username` | `src/control_panel/routes.py` `change_password` (#197), **after** the commit that carries the new hash, the `session_version` bump and the revocation of every session of that user |
| `panel_password_change_refused` | WARNING | `client_ip`, `reason`, `route`, `user_id` | `src/control_panel/routes.py` `change_password`, every refusal that reaches the handler; `reason` is `wrong_current_password` / `too_short` / `mismatch` / `same_as_current` / `nul_byte` / `account_inactive`. The two credential branches are distinguished here and **not** in the response, which carries one constant message. A request either rate limit rejected never reaches the handler and is recorded by `rate_limit_exceeded` instead |
| `panel_session_reissue_failed` | ERROR | `client_ip`, `error_type`, `reason`, `route`, `user_id` | `src/control_panel/routes.py` `change_password`, when the mint that follows the committed change raised. The change is not rolled back and the browser is signed out. **No `exc_info` and no `str(exc)`**, for `panel_session_revocation_failed`'s reason: the rendered statement's bound parameters include a stored session hash |
| `oauth_token_issued` | INFO | `cimd_host`, `cimd_ref`, `client_id`, `client_ip`, `grant_id`, `reason`, `scope`, `user_id`, `resource_class`, `resource_host` | `src/oauth/routes.py` `/token`, after the mint's commit |
| `oauth_token_refreshed` | INFO | `cimd_host`, `cimd_ref`, `client_id`, `client_ip`, `grant_id`, `scope`, `user_id`, `resource_class`, `resource_host` | `src/oauth/routes.py` `/token`, after the rotation's commit |
| `oauth_token_refused` | WARNING | `cimd_host`, `cimd_ref`, `client_id`, `client_id_submitted` (tag), `client_ip`, `grant_id`, `reason`, `user_id`, `resource_class`, `resource_host` | every `/token` refusal; #357 added `invalid_client.internal_id_submitted` (a live credential presented with a synthetic `cimd_…` id, decided *after* the credential lookup and the unchanged replay/reuse processing) and `invalid_grant.spent_code_internal_id_submitted`; an `https://` submitted client_id is never logged — `cimd_host` + `cimd_ref` stand in for it; `reason` is `<rfc_code>.<sub_reason>`. #325/#326 added `invalid_grant.code_reused` (a revalidated replay of a spent code that revoked nothing live, or one with no lineage), `invalid_grant.client_id_mismatch` on the code exchange (a caller-named client the code was not issued to; revokes nothing), `invalid_grant.spent_code_<check>` — `client_id_mismatch` / `unknown_client` / `authentication_failed` / `redirect_uri_mismatch` / `pkce_verifier_invalid` / `pkce_verification_failed` — for a **spent** code that failed revalidation (the response is the unknown-code 400 byte for byte, so this record is the only place the check is named; revokes nothing) and `invalid_grant.grant_lifetime_exceeded` (a live refresh token at or past its family's absolute deadline; nothing revoked). #420 added client authentication by assertion: `invalid_client.<sub>` on a live code or refresh token (the existing `invalid_client` 401 body, whatever the sub) and `invalid_grant.spent_code_<sub>` on a spent code (the unknown-code 400 byte for byte), `<sub>` one of `client_assertion.SUBS`: `assertion_missing`, `secret_presented`, `assertion_unexpected`, `assertion_type_invalid`, `assertion_malformed`, `assertion_header_invalid`, `assertion_alg_invalid`, `assertion_kid_unknown`, `assertion_key_ambiguous`, `assertion_signature_invalid`, `assertion_claims_invalid`, `assertion_audience_invalid`, `assertion_expired`, `assertion_lifetime_exceeded`, `assertion_not_yet_valid`, `assertion_replayed`, `assertion_replay_cache_full`. A DCR client's failure stays `authentication_failed`. No assertion failure revokes anything. When the caller omitted `client_id` (a `private_key_jwt` client may), `cimd_host`/`cimd_ref` come from the row's URL. Never an assertion, `kid`, `jti` or key |
| `oauth_token_rotation_failed` | ERROR | `cimd_host`, `cimd_ref`, `client_id`, `client_ip`, `error_type`, `grant_id`, `resource_class`, `resource_host` | the `except Exception` whose traceback is discarded behind a 500 |
| `oauth_refresh_reuse_detected` | WARNING | `cimd_host`, `cimd_ref`, `client_id`, `client_ip`, `grant_id`, `revoked_tokens`, `user_id`, `resource_class`, `resource_host` | `src/oauth/routes.py` `/token`, when a replayed refresh token killed its whole family (#182) |
| `oauth_refresh_reuse_revocation_failed` | ERROR | `cimd_host`, `cimd_ref`, `client_id`, `client_ip`, `error_type`, `grant_id`, `user_id`, `resource_class`, `resource_host` | the same branch when the revocation write failed. **No `exc_info`**: a SQLAlchemy error renders the failing statement and its bound parameters, one of which is the token hash |
| `oauth_code_replay_detected` | WARNING | `cimd_host`, `cimd_ref`, `client_id`, `client_ip`, `grant_id`, `revoked_tokens`, `user_id`, `resource_class`, `resource_host` | `src/oauth/routes.py` `/token`, when a spent authorization code was presented again **after full revalidation** (client, redirect URI, PKCE) and its replay revoked the live family its first exchange issued (#325, RFC 6749 §4.1.2). Only when live tokens were revoked; a replay against an already-dead family, or against a code with no recorded lineage, records `oauth_token_refused` with `invalid_grant.code_reused`. Never a code, verifier, challenge or hash |
| `oauth_code_replay_revocation_failed` | ERROR | `cimd_host`, `cimd_ref`, `client_id`, `client_ip`, `error_type`, `grant_id`, `user_id`, `resource_class`, `resource_host` | the same branch when the revocation write or a rollback failed; the response is still the constant `invalid_grant` 400. **No `exc_info`**: the failing statement's bound parameters include the code hash |
| `oauth_consent_granted` | INFO | `cimd_host`, `cimd_ref`, `client_id`, `client_ip`, `outcome`, `registration_kind`, `scope`, `user_id`, `resource_class`, `resource_host` | `/authorize`, after the code row commits. `registration_kind` is `dcr` or `cimd` on every approval (#357); a CIMD approval adds `cimd_host`, `cimd_ref` and `outcome` (`created` / `refreshed` / `unchanged`, the synthetic row's upsert). Exactly one emission per approval — there is no separate registration-path event |
| `oauth_consent_denied` | INFO | `cimd_host`, `cimd_ref`, `client_id`, `client_id_submitted` (tag), `client_ip`, `user_id`, `resource_class`, `resource_host` | `/authorize` deny |
| `oauth_authorize_refused` | WARNING | `cimd_host`, `cimd_ref`, `client_id`, `client_id_submitted` (tag), `client_ip`, `reason`, `user_id`, `resource_class`, `resource_host` | every `/authorize` refusal. #357: a CIMD refusal is `client_metadata.<sub>` (`internal_id_submitted`, `url_invalid`, `url_not_canonical`, `fetch_cooldown`, `fetch_budget_exhausted`, `fetch_busy`, `ssrf_refused`, `fetch_failed`, `fetch_timeout`, `http_status`, `too_large`, `content_encoded`, `not_json`, `client_id_mismatch`, `document_invalid`, `redirect_uris_invalid`, `auth_method_unsupported`, `secret_present`, `grant_types_invalid`, `scope_invalid`, `redirect_uri_mismatch`, `metadata_changed`) behind the constant `invalid_client` 400; `client_vanished` is the sweep-won-the-race refusal. #420 added the `private_key_jwt` document rules (`jwks_uri_invalid`, `jwks_uri_cross_origin`, `jwks_inline_refused`, `signing_alg_unsupported`), the approve-time `auth_method_downgrade` (a `private_key_jwt` row whose document now says `none`, refused under the row lock or by the guarded conflict update) and the JWKS fetch and validation (`jwks_fetch_failed`, `jwks_fetch_timeout`, `jwks_http_status`, `jwks_too_large`, `jwks_content_encoded`, `jwks_ssrf_refused`, `jwks_not_json`, `jwks_invalid`, `jwks_private_key`, `jwks_no_usable_key`; admission reuses `fetch_cooldown`, `fetch_budget_exhausted`, `fetch_busy`). The closed set is `cimd.REASONS`. Never a resolved address, SSRF error text, document or JWKS byte |
| `oauth_cross_user_client_refused` | WARNING | `actor_user_id`, `client_id`, `client_ip`, `route`, `user_id`, `resource_class`, `resource_host` | `_cross_user_client_error`, the one helper both call sites return |
| `oauth_client_registered` | INFO | `client_id`, `client_ip`, `client_name_submitted` (tag), `count`, `registration_kind`, `scope` | DCR, after the commit; `registration_kind` is always `dcr` (#357). **Never** the client secret |
| `oauth_client_registration_refused` | WARNING | `client_ip`, `reason` | DCR refusals. Since #456 a `client_name` or redirect URI that cannot be encoded as UTF-8 (a lone surrogate in the JSON) is refused here, with the field's existing reason and 400, before any statement — otherwise the database driver's error would quote the start of the value into the traceback. A NUL is refused the same way, because PostgreSQL cannot store it and the request would end as a 500. A CIMD document's name and redirect URIs get the same check (`document_invalid` / `redirect_uris_invalid`) |
| `oauth_grant_revoked` | INFO | `cimd_host`, `cimd_ref`, `actor_user_id`, `client_id`, `client_ip`, `count`, `grant_id`, `route`, `user_id` | each HTTP caller, after **its own** commit — never inside `revoke_grant_family` |
| `oauth_revoke_noop` | INFO | `cimd_host`, `cimd_ref`, `client_id_submitted` (tag), `client_ip`, `reason` | RFC 7009 §2.2 — the response says nothing, so the log must. `internal_id_submitted` (#357) is a synthetic `cimd_…` id, refused before the token lookup |
| `oauth_resource_classified` | INFO | `resource_class`, `resource_host`, `route` | `src/oauth/resource.py` (#357): the RFC 8707 classification-only record, emitted **only** on an `/authorize` or `/token` terminal path with no required outcome event — a successful consent render, the multi-user login redirect, an unhandled exception, a framework 422 (`src/main.py`'s route-aware validation handler: `GET /authorize` classified from the query only, `POST /authorize` and `/token` `unclassified_malformed` with no body read). `resource_class` is `absent` / `accepted_1`…`accepted_4` / `unexpected` / `unclassified_rate_limited` / `unclassified_malformed`; `resource_host` only for `unexpected`, a host and never a path or query |
| `oauth_revoke_refused` | WARNING | `cimd_host`, `cimd_ref`, `client_id`, `client_ip`, `reason` | `/revoke` client-auth failure, answered `invalid_client` 401; nothing revoked. `reason` is `client_auth_failed` for a secret (DCR) client or, since #420, one of `client_assertion.SUBS` for a CIMD row (`assertion_missing`, `secret_presented`, `assertion_unexpected`, `assertion_type_invalid`, `assertion_malformed`, `assertion_header_invalid`, `assertion_alg_invalid`, `assertion_kid_unknown`, `assertion_key_ambiguous`, `assertion_signature_invalid`, `assertion_claims_invalid`, `assertion_audience_invalid`, `assertion_expired`, `assertion_lifetime_exceeded`, `assertion_not_yet_valid`, `assertion_replayed`, `assertion_replay_cache_full`). A `private_key_jwt` caller that omitted `client_id` is named by its row's URL in `cimd_host`/`cimd_ref` |
| `oauth_client_jwks_refetched` | INFO (WARNING on `failed`) | `cimd_host`, `client_id`, `client_ip`, `outcome`, `reason`, `route`, `trigger` | `src/oauth/client_assertion.py` pre-phase at `/token` and `/revoke` (#420), one per actual JWKS refetch attempt; never for a cooldown skip, a joined flight, a busy cap or a cache hit. `client_id` is the credential-resolved row; `cimd_host` its URL's host. `trigger` is `kid_miss` or `stale` (`kid_miss` when both hold). `outcome` is `updated`, `kid_still_absent` (the refetched set still lacks the assertion's `kid`; the snapshot is replaced and the request is refused `assertion_kid_unknown`) or `failed`, with `reason` a `jwks_*` sub (a stale-only request then proceeds on the stored snapshot). `route` is the endpoint. Never an assertion, `kid`, `jti`, key, `jwks_uri` or `https://` client id |
| `rate_limit_exceeded` | WARNING | `client_ip`, `limit_count`, `method`, `resource_class`, `route`, `window_seconds` | `src/main.py`, a local wrapper around slowapi's handler — the one hook every 429 passes through. On `/token` it also carries `resource_class: unclassified_rate_limited` (#357): the refused request's body is never read |
| `auth_failure` | WARNING | `client_ip`, `key_id`, `oauth_token_id`, `reason`, `route`, `token_tag` | `src/mcp_server/auth.py`, every 401 site; `reason` includes `grant_lifetime_exceeded` (#326) for an OAuth access token whose grant family is at or past its absolute deadline — distinct from `key_expired`, which is the token's own `expires_at` |
| `auth_failure_rate_limited` | WARNING | `client_ip`, `limit_count`, `route`, `window_seconds` | `APIKeyMiddleware`, when an address is over its failed-authentication budget (#194). **One per slot per window**, on the first refusal: every later one in the same window is the same fact. No `token_tag` and no `reason` — nothing was looked up and no credential was read |
| `tool_write_refused` | WARNING | `actor_kind`, `key_id`, `oauth_token_id`, `tool`, `user_id` | `_require_write`, the single definition all nine call sites reach |
| `tool_body_outcome` | WARNING | `tool`, `reason`, `outcome`, `user_id`, `key_id`, `oauth_token_id` | One terminal typed body result in `_tracked` (#263). Closed marker/disposition only; no paths, hashes, prose, note content or capabilities. Existing specific authorization/publication events remain separate facts. The ordinary suppressor bounds these events, and telemetry failures cannot change the completed result. |
| `mcp_concurrency_pressure` | WARNING | `reason`, `outcome`, `limit_count`, `method`, `route`, `client_ip`, `user_id`, `key_id`, `oauth_token_id` | `APIKeyMiddleware`, once per transport admission (request envelope, auth permit) that saw pressure (#261, #188). `reason` is the closed `<stage>:<scope>` (e.g. `auth:global`, `request:fingerprint`). `outcome` is the closed set `MCP_CONCURRENCY_PRESSURE_OUTCOMES`: **`shadow`** a zero-wait would-refuse in shadow mode; **`refused`** an enforce refusal (deadline, waiter overflow) or a shutdown refusal — the caller got a transport 429; **`overrun`** queue mode admitted where enforce would have refused; **`waited`** a granted wait longer than 100 ms (`WAITED_EVENT_THRESHOLD_MS`). A shorter wait, and a waiter whose client disconnected, emit nothing: the ordinary cost of queueing is measured by the durable `concurrency_counters`, not this log, and a grant after a wait is never reported as a refusal. An unknown outcome is dropped, never emitted. No bearer fingerprint or token. Tool-stage and writer pressure is on the usage row, not here. Separate from the #263 body-outcome contract. **`reason: body:memory`** (#322) is the always-on body-memory budget, after authentication: outcome `refused` (deadline, waiter overflow; the caller got the `body_memory` transport 429) or `waited` (a grant after more than 100 ms), `limit_count` the lane's capacity in bytes, and `user_id` / `key_id` / `oauth_token_id` of the authenticated caller. It is **not** counted in `concurrency_counters`: body pressure must not move the enforce-readiness evidence. |
| `tool_exception` | ERROR | `actor_kind`, `duration_ms`, `error_type`, `key_id`, `oauth_token_id`, `tool`, `user_id` | `_tracked`'s `except Exception` around **only** `await fn(...)` |
| `tool_usage_log_failed` | WARNING | `error_type`, `tool` | the same handler, when the best-effort `usage_logs` write reports failure |
| `tool_telemetry_failed` | WARNING | `error_type`, `tool` | `_tracked`'s post-body tail — `named_params`, result sizing, the `usage_logs` await — when it raises **after** the body completed. The completed result is returned unchanged; never `tool_exception`, because the call succeeded |
| `tool_refused_no_vault` | WARNING | `tool`, `user_id` | the vault admission gate |
| `tool_refused_vault_quarantined` | WARNING | `reason`, `tool`, `user_id` | the same admission gate, for a vault-root quarantine (#199); `reason` is `overlap`, `root_unexaminable` or `snapshot_not_ready`. Distinct from `tool_refused_no_vault` because that one says the credential has no vault and this one says it has one the server will not serve. No peer username and no path in any field — the caller-facing refusal names no other tenant, and the operator surfaces are where the pair is named |
| `tool_refused_over_quota` | WARNING | `day`, `key_id`, `limit`, `tool`, `user_id` | the quota admission gate |
| `tool_refused_rate_limited` | WARNING | `key_id`, `limit`, `oauth_token_id`, `reason`, `tool`, `user_id` | either per-principal token bucket (#188, #194); `reason` is the bucket — `principal` or `principal_write` — and is the same string the caller-facing refusal carries as its `scope`, so the log and the agent name one control. The `usage_logs` half of the same refusal is coalesced separately; the two bounds are independent |
| `usage_log_credential_gone` | WARNING | `cleared_user_id`, `tool` | the FK-recovery retry in `_log_usage` |
| `usage_log_failed` | WARNING | `error_type`, `reason`, `tool` | `_log_usage` giving up; `reason` is `initial` or `after_clearing_fks`, or `concurrency_capacity` when the writer permit refused before any session opened (enforce writer refusal, or shutdown; counted as `writer_refused` in `concurrency_counters` unless shutdown). Since #310 `params` is rendered before the insert (`src/services/usage_params.py`), so an `error_type` of `DataError` here is a renderer defect, not a caller input |
| `usage_refusal_row_dropped` | WARNING | `count`, `reason`, `tool`, `user_id` | `rate_limits.write_planned_row` (#310), when a coalesced `rate_limited` / `slot_timeout` row's write was **unstorable**: the database rejected its data (SQLSTATE class 22, 54000, or a bare `UnicodeEncodeError`, by the indexer's `poison_sqlstate`). The row is dropped, not requeued, so it is not retried every tick. `reason` is the row's marker, `count` its `1 + suppressed` weight. **Best effort**: the suppressor may withhold it, its summary counts records rather than weights, and the record names neither principal nor scope, so it reports dropped refusals and does not reconcile them. No params and no exception text, because the driver's message quotes the bound parameters |
| `tool_result_measure_failed` | WARNING | `error_type`, `tool` | result telemetry |
| `move_rewrite_failed` | WARNING | `error_type`, `tool` | `move_note`'s link rewrite failing for one source, and the confirmation outage that stops the remaining ones; the move carries on or stops, but the rename stands. The path is named in the tool's reply and in the move's `params`, not in a field |
| `move_rewrite_overlap_refused` | WARNING | `error_type`, `tool` | `move_note` aborting the **whole** move because one source holds a link nested inside another link to the same note (#211). Distinct from `move_rewrite_failed`: nothing was mutated |
| `move_post_rename_failed` | WARNING | `error_type`, `reason`, `tool` | the two best-effort failures after the rename has stood; `reason` is `title_read_failed` or `db_update_failed`. Neither fails the call |
| `change_feed_root_changed` | WARNING | `tool`, `user_id` | a tool's change-feed event dropped under the feed lock because the caller's vault assignment no longer matches the root the tool ran under (#351, D4). Names no path, root or root digest; the tool's result is unchanged |
| `quota_admission_failed` | ERROR | `day`, `error_type`, `key_id` | `src/services/quotas.py` — re-raised unchanged; a quota that has stopped deciding is an incident |
| `quota_counter_prune_failed` | WARNING | `error_type` | the same module's housekeeping prune |
| `publication_refused_confirmation_unavailable` | WARNING | `error_type`, `user_id` | `src/services/vault.py` — the assignment is *unknown*, which is not "changed" |
| `publication_refused_vault_assignment_changed` | WARNING | `reason`, `user_id` | `src/services/vault.py` |
| `transfer_refused` | WARNING | `client_ip`, `error_type`, `key_id`, `method`, `oauth_token_id`, `reason`, `route`, `token_tag`, `user_id` | every `_not_found()` in `src/transfer/routes.py`; the 404 stays byte-identical. `reason` includes `owner_quarantined` and `root_unverified`, which the root check used to collapse into `root_reassigned` — a different fault with a different fix |
| `transfer_refused_rate_limited` | WARNING | `key_id`, `limit`, `method`, `oauth_token_id`, `reason`, `route`, `user_id` | `PUT /transfer/upload` refused by the **minting** principal's write bucket (#194). Not a `transfer_refused` reason: that one accompanies the uniform 404 and means the token is unusable, this one means it is usable and the minter's write rate is spent — a 429 the same link survives. `reason` is the bucket scope, the same string `tool_refused_rate_limited` carries |
| `transfer_refused_mount_boundary` | ERROR | `error_type`, `method`, `route` | `src/transfer/routes.py` |
| `transfer_refused_unsupported_fs` | ERROR | `error_type`, `method`, `route` | `src/transfer/routes.py` |
| `transfer_root_unusable` | ERROR | `error_type`, `method`, `route`, `user_id` | `src/transfer/routes.py` |
| `transfer_post_publish_failure` | ERROR | `error_type`, `route`, `user_id` | published but not recorded |
| `transfer_prepublish_failure` | ERROR | `error_type`, `route`, `user_id` | failed before publication |
| `transfer_claim_release_failed` | ERROR | `error_type`, `method`, `route`, `user_id` | returning a claimed token to `pending` failed. Best-effort by construction: the response was already decided, so it goes out unchanged and the claim stands until its TTL |
| `panel_forbidden` | WARNING | `actor_user_id`, `actor_username`, `method`, `reason`, `route`, `user_id` | the panel's 403 guards, the REST duplicate ownership check, and the actor re-checks. `reason` includes `unlimited_requires_admin` (#323): a non-admin asked for an unlimited key on create or edit (form `unlimited=1`, JSON explicit `null`) and was refused — no key written or altered, no creation budget charged. `user_id` is the key's owner (the actor on create) |
| `csrf_refused` | WARNING | `client_ip`, `method`, `route`, `user_id` | `src/csrf.py` `verify_csrf` |
| `key_creation_throttled` | WARNING | `actor_user_id`, `actor_username`, `client_ip`, `limit_count`, `method`, `reason`, `route`, `window_seconds` | the key-creation budget refusing `POST /api/keys` or `POST /admin/keys/create` (#323), via `_log_key_creation_throttled`, **exactly one emitter call per refusal**. `reason` is the refusing counter, `account_budget` or `address_budget`. The suppression subject is the budget's own exact account identity (`user:<id>`, or the fixed `account:single-user` for the sentinel) and **never** the address: the sentinel has no id, so `subject_for` would fall back to the address and a caller rotating addresses would mint log allowance. `client_ip` is a field only. A cap refusal (409) is not this event and not a security event at all |
| `panel_ondemand_index_failed` | ERROR | `error_type`, `user_id` | the panel's on-demand index action |
| `panel_ondemand_embed_failed` | ERROR | `error_type`, `user_id` | the panel's on-demand embed action |
| `panel_health_strip_failed` | ERROR | `error_type` | the dashboard health strip's read and rollback failures |
| `internal_transport_plaintext` | WARNING | `outcome`, `reason` | `src/services/transport_security.py`, from the lifespan, **at most once per hop per process start** (#184, #185). `reason` is the hop — `database` (`check_database_transport`, when `pg_stat_ssl` reports the application's own session unencrypted under `DATABASE_SSL_MODE=prefer` or `disable`) `embedding` (`log_embedding_transport`, when the active embedding URL is `http` to a non-loopback host) or `rerank` (`log_rerank_transport`, when `RERANK_URL` is `http` to a non-loopback host, #367). `outcome` is what admitted the plaintext hop: the database mode (`prefer` / `disable`) or `override` for `EMBEDDING_ALLOW_PLAINTEXT` / `RERANK_ALLOW_PLAINTEXT`. **No host, port, URL, DSN or path**, and a constant message: the startup INFO lines carry scheme/host/port for the operator; a record in a shared sink carries only the closed vocabulary |
| `events_suppressed` | *the suppressed event's own level* | `count`, `reason`, `window_seconds` | the suppressor itself; `reason` names the suppressed event |

### What stays on the bare logger, and why

A site emits through `security_events` when **a caller can trigger it
repeatedly, on demand, through a request** — otherwise a direct `logger.*` call
is an unbounded flood channel beside the bounded one. Everything driven by the
indexer, the embed pass, `vault_fs` housekeeping and startup stays on the bare
logger: those are background or once-per-pass, they are not refusals, and
suppressing them would hide the one class of error the health page exists to
show.

**One startup record is catalogued anyway: `internal_transport_plaintext`.**
The rule above keeps *flood* channels bounded, and this record cannot flood —
it is emitted at most three times per process start, one per hop (the third
is the optional reranker, #367), so the suppressor
is irrelevant to it. It is catalogued because it is a standing **security
fact** an operator queries by name ("which hops of which deployment are still
cleartext"), and a catalogued event is the only log shape with a stable name
and a policed field set. The startup transport lines themselves (`Database
transport: …`, `Embedding transport: …`) stay on the bare logger at INFO.

**A test enforces this in the four request-path modules** —
`src/mcp_server/auth.py`, `src/mcp_server/tools.py`, `src/transfer/routes.py`
and `src/control_panel/routes.py`. `tests/test_issue_190_field_allowlist.py`
parses each of them and fails on any `logger.warning`, `logger.error`,
`logger.exception` or `logger.critical` call, matched on the literal message so
the exemption list survives reformatting. `logger.info` and `logger.debug` are
out of scope: they sit below the sink's default level and they are not
refusals.

The exemptions are all **one shape**, and that shape is the rule rather than a
hole in it: the panel's **Danger zone**. The "Skipping HNSW index" notice in
`reset_embeddings`, and the two abort notices in
`_record_embedding_fingerprint`, are each reached only through
`require_admin_panel` (the re-embed route additionally through a signed
one-time confirmation token), fire at most once per action, and report exactly
the operational fact the health page exists to show — that `semantic_search`
has silently fallen back to a sequential scan, or that a destructive reset
aborted and rolled itself back. No credential can drive any of them in a loop,
so there is no flood to bound; and the abort notices keep `logger.exception`
deliberately, because the traceback saying *why* the fingerprint write failed
is the whole value of the record, and a bound that withheld it would leave an
administrator with a flash message and nothing else.

The second shape is **background and post-publication work**:
`src/services/vault_overlap.py`'s detection pass, and the flush, close and
staging-cleanup helpers in `src/services/vault_fs.py`, `src/services/vault.py`
and `src/services/transfer.py`. The detection pass is background or
admin-guarded; the flush and close helpers are reached by a foreground tool
call, and are exempted on an owner decision recorded below as **R10**.

**R10 — post-publication filesystem failures.** `flush_dir_quietly` and
`flush_publication_ancestors_quietly` fire when a directory `fsync` returns
`EIO`/`EINVAL` after a create, edit, move or delete has *already published*;
`_close_quietly` fires up to three times per transfer publication when `close`
returns `EIO`; `_unlink_quietly` and `discard_staged_name` clean up staging
after a write has landed or aborted. Every one of them runs when the vault's
own filesystem is failing and the operation has already stood, so the tool
result is **success** and the record is a durability note, not a refusal.
They stay on the bare logger, with the decision quoted verbatim at each site:

> post-publication filesystem failure on a successful write; class-only,
> bounded by the write bucket; not routed through the suppressor to keep the
> destructive publication path unchanged

**The consequence, stated rather than glossed:** an agent writing into a vault
whose filesystem is returning `EIO` produces one warning per successful write —
three per publication on the transfer path — with nothing but
`mcp-rate-limits`' write bucket (#188/#194) to bound it. The trade is
deliberate. The alternative is threading an emission through the destructive
publication path, which is the one path in this codebase that has clobbered a
note, to bound records that tell the caller nothing it can act on. If the
volume matters before that bucket lands, the answer is a counter at the flush
helpers rather than an event inside the publish.

Each entry carries its justification in the test, and the list itself is
asserted — a new exemption is a decision somebody has to write down, not a
line somebody can add. So is the *scope*: round 2's three findings and round
3's two were all "a sibling change added a call to a module the list did not
name", so the guarded-module list is asserted too.

## The suppressor: one allowance check, on a subject a caller cannot mint

```
permit = security_events.acquire(event, subject)   # charges the allowance ONCE
security_events.emit(permit, **fields)             # consumes it; no second check
security_events.emit(event, subject=…, **fields)   # acquire + consume, the usual form
```

There is no `should_emit`. An earlier design had one, and a caller that
consulted it and then emitted was charged **twice**, so the flood bound was
either doubled or violated depending on which check won. The permit form exists
for the one call site that must do work to build its fields — the transfer
refusal diagnosis, which runs a read-only query *after* the refusal decision and
only when the record will actually be emitted.

**A caller that acquires a permit and does not spend it has spent its slot
anyway.** That is the fail-safe direction: it can only make the log quieter,
never noisier.

* **The subject** is the resolved `user_id` when the request already has one,
  otherwise the **trusted** client address (`request.client.host`, after
  `ProxyHeadersMiddleware`, never a header), otherwise `-`. It must be
  computable *before* any work the permit gates, which is why `transfer_refused`
  always keys on the address even where a row later resolves: the owner is
  knowable only after the diagnosis the permit is supposed to gate.
* **Caller-supplied values are never subjects** — not `token_tag`, not
  `username_submitted`, not `client_id_submitted`. Rotating credentials must not
  mint fresh allowances, which is exactly what a per-token subject would do.
* **Two caps.** `MAX_EVENTS_PER_WINDOW` = 10 per `(event, subject)` per 60 s,
  and `MAX_EVENTS_PER_SUBJECT_PER_WINDOW` = 50 per subject across all events, so
  a source cycling through twenty refusal events cannot multiply its allowance
  by twenty.
* **Every level is accounted, INFO included.** Bounded volume beats audit
  completeness: a summary carrying an exact count still answers "how many logins
  succeeded", while a quiet log answers nothing. Unauthenticated INFO paths — a
  replayed consent, a logout, a CSRF-failing form — are otherwise unbounded on
  routes no rate limit covers.
* **No count is lost.** A window's summary is emitted lazily when the next
  `acquire` for that key arrives after the window closed; **an entry holding a
  nonzero withheld count emits its summary before it is evicted**; and anything
  outstanding is flushed at shutdown (the lifespan for the app, `atexit` for the
  stdio entry point). No timer task.
* **A summary carries the suppressed event's own level**, so an operator
  filtering at WARNING still sees that warnings were withheld. It is never
  itself suppressed and never counted.
* **Bounded and safe.** At most 512 keys per map, evicted **least recently
  used** — every `acquire` moves its key to the end of an `OrderedDict` and
  eviction pops from the front, so what goes is the key nobody has touched for
  longest, which is not the same as the oldest *window* (a key acquired
  steadily keeps a fresh window and never reaches the front). The guarantee
  that matters is unchanged and is asserted separately: **an entry holding a
  nonzero withheld count emits its summary before it is evicted**
  under the rule above; a `threading.Lock` guards both; `acquire` catches
  everything and **fails open** — an internal error returns a permit, so the
  record is emitted — and never raises into a request path.

### What the suppressor is not

* It bounds **log records**, never a `usage_logs` row. A refused or failed tool
  call always writes its row.
* It does not bound how many events a caller can **cause**. Nothing here does;
  admission control is the sibling change `mcp-rate-limits` (#188/#194).
* It is **per process**, like the error ring buffer. Single-worker today
  (`--workers 1`); under multiple workers each keeps its own counters and the
  effective cap multiplies by the worker count.

## Why WARNING events do not reach the health page

`error_log.CAPTURE_LEVEL` stays at ERROR. The page is "recent errors", not
"recent refusals": a credential-stuffing burst would evict every real error from
a 100-entry buffer, which is the opposite of what the page is for. Auth failures
and every other refusal stay at WARNING and reach Loki only. `tool_exception`
and the quota/transfer/panel ERROR events do reach the buffer, which is the
point of logging them at that level.

## Residuals

* **`username_submitted` is verbatim up to 64 characters** (above); open
  decision (#456 Q1).
* **A submitted tag resists offline guessing only** (#456 L8). A reader of
  the log who can also send requests can submit a guess and compare its tag
  with an existing record, one request per guess (above).
* **`cimd_host` and `resource_host` can carry caller text** (#456 L2). Both
  are the IDNA host of a caller-supplied `https://` URL, so a caller can put a
  secret there on purpose — a 43-character verifier or a lowercase password in
  one label, or a 64-hex token across two. Accepted: it takes a URL host built
  out of the caller's own secret, not a paste into a form field, and the host
  is what an operator needs to see.
* **The access log keeps the raw path** (#456 L5). Only the query is
  stripped. Every route parameter is an integer row id or the public OAuth
  client id, `/transfer/*` has none (its token travels in the fragment and the
  `Authorization` header), and no server-generated URL puts a secret in a
  path; a secret reaches the access path only if a caller types one into a URL
  by hand.
* **The `websockets` library's other DEBUG lines are not filtered** (#456).
  The request line loses its query and the header lines are dropped, but its
  `! invalid handshake` lines carry `exc_info`, and an `InvalidHeader*`
  exception can quote the value of the offending handshake header (an
  `Upgrade`, `Sec-WebSocket-*` or `Origin` value, never `Authorization`).
  They exist only with `uvicorn.error` at DEBUG, which no deployment runs.
* **One channel outside the field policy** is not covered by #456: caller
  text inside an exception message rendered in a `tool_exception` `stack`
  (an `OSError` quoting an over-long path argument). A
  follow-up. The MCP SDK's caller-quoting lines are withheld (above); its other
  loggers keep their text. One of them quotes a refused `Origin` or
  `Content-Type` header at WARNING, on purpose: an operator needs the refused
  origin to correct `ALLOWED_ORIGINS`. At DEBUG, which no deployment runs,
  `sse_starlette` logs response chunks.

* **Nothing bounds event admission** — `mcp-rate-limits` (#188/#194). Log
  retention, shipping and Loki cardinality are operator concerns.
* **Per-process suppression** under multiple workers (above).
* **uvicorn's own loggers keep their format.** `uvicorn`/`uvicorn.access`/
  `uvicorn.error` carry their own handlers with `propagate: false` — which is
  exactly why `error_log` attaches to `uvicorn.error` by name — so the container
  log is mixed JSON and text. Clearing their handlers would give a uniform
  stream and would change the shape of the highest-volume lines in an existing
  Loki pipeline for no security benefit.
* **Shared source addresses share an allowance.** Two tenants behind one NAT
  share one bucket, so a noisy neighbour can suppress a co-located tenant's
  *records*. It cannot affect their responses, their `usage_logs` rows or their
  ability to redeem, and the summary states the withheld count. The alternative
  — per-token subjects — is the unbounded-allowance hole.
* **MCP tool events carry no `client_ip`** (R8, above).
* **Post-publication filesystem failures are unbounded** (R10, above). On a
  failing filesystem an agent produces one WARNING per successful write, and
  up to three per transfer publication, until `mcp-rate-limits`' write bucket
  refuses. They are durability notes on operations that succeeded, and keeping
  them off the destructive publication path is the reason.

## Native OIDC events (#414, #416)

| Event | Level | Fields | Meaning |
| --- | --- | --- | --- |
| `panel_oidc_started` | INFO | `client_ip`, `route` | Authlib produced the provider authorization redirect |
| `panel_oidc_refused` | WARNING | `reason`, `client_ip`, `route` | Closed reasons (#416): `capacity`, `state`, `provider`, `token`, `entitlement`, `unlinked`, `email_unverified`, `link_conflict`, `account`, `session_mint`; never a `user_id` or `username` |
| `panel_oidc_linked` | INFO | `user_id`, `username`, `client_ip`, `route` | A pending expectation bound at first sign-in, after the commit that also minted the session (#416) |
| `panel_oidc_link_set` | INFO | `actor_user_id`, `user_id`, `username`, `mode`, `client_ip`, `route` | An admin set an expected email (`mode` `expect`) or bound a subject (`bind`), after the commit (#416) |
| `panel_oidc_link_removed` | INFO | `actor_user_id`, `user_id`, `username`, `count`, `client_ip`, `route` | An admin unlinked an account, after the commit; `count` is the sessions revoked (#416) |

OIDC successes reuse `panel_login_succeeded` after the existing session mint commits. Refusals use the normal bounded suppressor. No provider subject, group, code, token, state, nonce, verifier or upstream exception text enters these events. Since #456 the server strips the query from **every** uvicorn request target, not only the callback's: `AccessLogQueryFilter` (installed by `configure_logging` on `uvicorn.access`, and on `uvicorn.error` for the WebSocket handshake lines `"WebSocket <target>" [accepted]|403|<status>`, which `uvicorn[standard]` logs even though the app has no WebSocket route, plus the `websockets` library's DEBUG request line `< GET <target> HTTP/1.1`, which uvicorn routes to the same logger) cuts each target at its first `?`, with no parameter-name list. That library's DEBUG header lines (`< name: value`, `> name: value`, Authorization and cookies among them) are dropped outright. uvicorn percent-quotes the path first, so a `%3F` in a path is not cut. The raw path stays: no route carries a secret in a path segment (#456 design, "Path segments"). Proxy logs need the corresponding deployment setting before activation. Other Uvicorn logs keep their existing formatting.

**The refusal reasons are a closed set** (`security_events.OIDC_REFUSAL_REASONS`;
`tests/test_oidc_callback_linking.py` checks that the reasons the code can emit,
that set and the table row above are the same three things). The first five
come from `src/auth/oidc.py` before any database access: `capacity` (the
in-memory login store is full or the process-wide start rate is spent),
`state` (missing, replayed, expired or foreign-browser state; duplicated query
parameters), `provider` (discovery, token or JWKS failure, a provider `error`,
a wrong or missing RFC 9207 `iss`, an endpoint off the issuer's host, an
unoffered auth method, a compressed or oversized body), `token` (signature,
algorithm, claims) and `entitlement` (the configured group is absent). The
rest come from the callback's database phase: `unlinked` (the reason for an
identity with no linked user: no binding and no live matching expectation),
`email_unverified` (an expectation
matched but `email_verified` was not the boolean `true`), `link_conflict`
(another row took the identity first), `account` (the resolved row is gone or
inactive) and `session_mint` (`start_session` refused). `_oidc_refused` maps
any value outside the set to `provider` rather than letting it reach the log.

**No `user_id` or `username` on any refusal, `account` included.** The record
would confirm that a provider identity resolves to a local user, the one fact
the uniform refusal page exists to withhold. The refusal is keyed by address,
like `panel_login_account_throttled`'s subject.

**The three linking events name the account by its row only.**
`panel_oidc_linked` (a first-login bind) is emitted after the commit that
minted the session, so it never records a bind that was rolled back with a
refused mint; it is followed by the ordinary `panel_login_succeeded`.
`panel_oidc_link_set` (`mode` is the closed `OIDC_LINK_SET_MODES`, `expect` or
`bind`) and `panel_oidc_link_removed` (`count` = sessions revoked by the
unlink) are emitted after the admin action's commit, with `actor_user_id` the
acting admin; a refused admin action (conflict, `bound_already`, the
last-reachable-admin rule, self-unlink) emits nothing of its own, and an
actor-revoked refusal records the existing `panel_forbidden` with reason
`actor_revoked`. **None of
the OIDC events carries a subject, an issuer (expected or claimed), an email,
a group, or anything else the provider sent**; nothing logs the issuer at all.
The `VerifiedIdentity` dataclass has a redacted `repr` so a stray log line
cannot carry one either.
