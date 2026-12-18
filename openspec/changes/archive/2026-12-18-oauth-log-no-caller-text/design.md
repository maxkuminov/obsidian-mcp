## Context

Read on `2a482ba` (main, after #454). Revised after the Codex spec review (round 1, FAIL, 15 findings); the disposition of every finding is in "Review round 1" at the end.

**The field policy today.** `src/logging_setup.py` allow-lists every structured field with a type and a string bound. Three fields are caller text by design, the `_submitted` names: `username_submitted`, `client_id_submitted` and `client_name_submitted`, each `_S(str, 64)`. The comment there, and the "Provenance" section of `docs/architecture/security-event-logging.md`, call the 64-character bound "the accepted limitation written down": a caller who pastes a live credential into one of those fields has that much of it logged. Every credential this server issues is exactly 64 characters (`secrets.token_hex(32)` for access tokens, refresh tokens and authorization codes; `omcp_` keys are separate and never reach these fields), so "that much" is all of it.

`route` is `_S(str, 200)` and every call site passes `request.url.path`, the decoded path the caller sent.

**The access log.** `OIDCCallbackAccessFilter` on `uvicorn.access` rewrites the 5-tuple `(client, method, target, version, status)` when the unquoted target path is the OIDC callback, dropping its query. uvicorn 0.52.3 logs `get_path_with_query_string(scope)` as `target`: `urllib.parse.quote(scope["path"])`, then `?` and the raw query string when there is one. So every other line keeps its query. The same function feeds a second line shape: the three WebSocket implementations (`websockets_impl`, `websockets_sansio_impl`, `wsproto_impl`) log `'%s - "WebSocket %s" [accepted]'`, `'… 403'` and `'… %d'` on **`uvicorn.error`**, with `(client, target[, status])` as args. The app has no WebSocket route, but `uvicorn[standard]` installs `websockets`, so an upgrade attempt reaches uvicorn's handshake and is logged with its query (the reviewer reproduced `"WebSocket /health?code=…" 403`).

**Route enumeration.** `requirements.txt` pins FastAPI 0.162.0. There, `app.include_router` adds an `_IncludedRouter` entry to `app.routes`, which has no `path_regex` / `path_format`; the routes it contributes are only visible through `fastapi.routing.iter_route_contexts(app.routes)`, whose `RouteContext` objects expose the effective `path_format` (prefix applied) and delegate other attributes to the effective route. The reviewer measured 73 effective entries in multi-user mode against seven top-level entries with the attributes.

**The fork.** A fork of this code made the changes this proposal describes, after an adversarial review. Its implementation is the model for the shape check, the coercion in both `emit` and `coerce_field`, and the access filter. Its route mapping is a hand-written table of about 25 paths, pinned by a test to that app's route list. This server has about 70 routes across six routers plus two mounts, so D3 derives the table from the application instead. The fork's tag is unkeyed; D1 keys it.

### Emitter inventory

| Field | Emitters (all through `security_events.emit`) |
| --- | --- |
| `client_id_submitted` | `src/oauth/routes.py` `_token_refused`, `_authorize_refused`, `_revoke_noop`. All three take the value from `cimd.submitted_fields(...)`, the one helper (#357 D12). `oauth_consent_denied` declares the field, but neither of its two emitters passes it. |
| `client_name_submitted` | `src/oauth/routes.py` `register` (`oauth_client_registered`, after the DCR commit), passing the `client_name` form value. |
| `username_submitted` (out of scope) | `src/auth/routes.py`: `panel_login_failed` ×2, `panel_login_account_throttled`. |
| `route` | 49 `route=` arguments in 11 files: `src/auth/routes.py` (9: panel login, logout, password change, OIDC start, callback and refusals), `src/transfer/routes.py` (11: `transfer_refused*`), `src/control_panel/routes.py` (7) and `src/control_panel/users.py` (3) (`panel_forbidden`, admin actions, `panel_password_reset`, the OIDC link events), `src/auth/session.py` (5: `panel_session_touch_failed`, `panel_session_replay_refused`), `src/mcp_server/auth.py` (4: `auth_failure`, `auth_failure_rate_limited`, `mcp_concurrency_pressure`), `src/oauth/client_assertion.py` (4: `oauth_client_jwks_refetched`, through `prephase`), `src/oauth/routes.py` (3: `oauth_cross_user_client_refused`, `oauth_grant_revoked`, and the `prephase` call), `src/oauth/resource.py` (1: `oauth_resource_classified`), `src/csrf.py` (1: `csrf_refused`), `src/main.py` (1: `rate_limit_exceeded`). Every one passes `request.url.path`, directly or through a defensive `_route` / `_request_route` helper. |

The catalogue declares `route` on 34 events (`EVENT_FIELDS`). No suppression subject, no allowance key and no `usage_logs` column is derived from `route`. `subject_for` uses only `user_id`, then the trusted address, then `-`. `cimd_host` does not read `route`.

## Goals / Non-Goals

**Goals:** no security record and no access-log line carries a caller-authored client identifier, client name, path parameter, unrouted path or query value; repeats can still be correlated; nothing about responses (except D5's malformed-DCR case), tokens, rate limits or suppression changes.

**Non-Goals:** `username_submitted` (below); the raw path in the access log (L5); non-security `logger.*` lines, exception text in tracebacks and the MCP SDK's own records (see "Out of scope"); the external proxy's own access log (the operator setting in DEPLOYMENT.md stays).

## Decisions

### D1. `submitted_tag`: shape, home, and a keyed digest

```
submitted_tag(value) -> str | None          # never raises
  non-str            -> None                (field absent)
  ""                 -> "empty/0"
  no usable key      -> None                (field absent; see below)
  otherwise          -> f"tag:{hmac_sha256(K, utf8(value, 'surrogatepass'))[:8]}/{kind}/{min(len(value), 999999)}"
  kind = "hex" if fullmatch [0-9a-fA-F]+, "b64url" if fullmatch [A-Za-z0-9_-]+, else "text"
  K    = HMAC-SHA256(SECRET_KEY, b"omcp-log-submitted-tag-v1")   # derived once per process
TAG_RE = ^(?:tag:[0-9a-f]{8}/(?:hex|b64url|text)/[0-9]{1,6}|empty/0)$
```

- **Home.** `src/logging_setup.py`, beside `TAG_RE`, which the formatter checks. The key is derived lazily from `settings.secret_key` the way `cimd._id_key()` derives its own (a different label, so the two keys are unrelated). `cimd.py` and `oauth/routes.py` import the function. `security_events.redacted_token_tag` is unchanged and remains the only function for `token_tag`. The architecture note's "one redaction" section becomes "one redaction per field family".
- **Shape.** The `tag:` prefix keeps it distinct from `token_tag` (`sha:<8 hex>`, no `/`) and does not claim to be a plain SHA-256. The class and the length answer the operator's real question: "somebody sent a 64-character hex value as `client_id`" is the signature of a pasted token, visible without the token.
- **`empty/0`, not absent.** For `token_tag`, absence means nothing was presented. For `client_id_submitted`, absence already means the form had no `client_id`, and an empty string is a different fact the record keeps today. `empty/0` is a constant, but it is not shaped like a digest, so no one will correlate on it by mistake.
- **Keyed, not plain SHA-256 (changed after review).** The first draft argued an unkeyed prefix was safe because a misplaced value is a 256-bit credential. That is wrong for the case that matters most after a token: a human **password** pasted into `client_id` or `client_name`. With an unkeyed tag, anyone who reads the shared sink gets an offline check (32-bit prefix plus exact length plus character class) to run a dictionary against, which is exactly the guess-confirmation a log must not offer. Under an HMAC key derived from `SECRET_KEY`, a reader without the key cannot test a guess offline, and the operator who holds the key still can. It does not stop online comparison (L8). **The trade-off with `SECRET_KEY` rotation:** tags are stable within one key, so repeats correlate across restarts and replicas, but a rotation changes every tag, and a value tried before and after a rotation shows two unrelated tags. Rotation is rare and already a hard boundary (it invalidates panel sessions and re-derives the `cimd_` row ids), an investigation across it can still correlate on `client_ip`, time and the class/length, and an operator who needs to know whether a specific value appeared can compute its tag with the key (`python -m scripts.log_tag`, a one-screen helper reading the key from the environment, never printing it). That loss is cheaper than handing every log reader a password oracle. Length and class are kept: they reveal far less than the digest and are what makes a pasted token recognisable (L1).
- **No usable key.** `Settings` refuses a placeholder `SECRET_KEY` at boot, so the HTTP server always has one. A process that reaches `submitted_tag` without one (a unit test that never configured it, a broken import) gets `None` and the field is absent, never a tag under a guessable key and never a raise.
- **No information is lost on the success path.** `oauth_client_registered` also carries the row's `client_id`, and the row stores `client_name`, which the panel shows.

### D2. Enforcement in two places, strict in one, and a source check for both forms

`ALLOWED_FIELDS` keeps both fields as strings, bound tightened to 32 (the longest tag is 26 characters). A new `TAG_ONLY_FIELDS = {"client_id_submitted", "client_name_submitted"}`:

- `coerce_field` (the formatter) returns `_DROP` for a tag-only field whose value does not **fullmatch** `TAG_RE`, tested on the whole string **before** any truncation. This protects every handler's rendered output, including a `logger.*(..., extra=…)` call that bypasses `emit`.
- `security_events._clean_fields` runs the same check before the record is built, so the raw value never becomes an attribute of the `LogRecord`, where another handler (the health page's ring buffer, a test's capture) could read it. A tag-only field whose value is `None` is absent, as every field is; that is not a violation. A present value that fails the check is dropped in production and raises `SecurityEventFieldError` under strict mode (`"… passed '<field>' without submitted_tag()"`).
- **A plain logger `extra=` is the one gap the runtime cannot close**: `logging` copies `extra` onto the `LogRecord` before any formatter runs, so a raw value would sit on the record's attributes even though the formatter drops it from the line. The source check closes it: the AST sweep in `test_issue_190_field_allowlist.py` already collects both forms (`emit(...)` keywords and literal `extra={...}` dicts, dynamic sets rejected). It gains a provenance rule applied to **both**: every value given to `client_id_submitted` / `client_name_submitted` is a `submitted_tag(...)` call, `submitted_fields(...).client_id_submitted`, or `<name>.client_id_submitted` where `<name>` is bound in the call's own scope exactly once, by `<name> = cimd.submitted_fields(...)`. A name also bound any other way in that scope (parameter, second assignment, loop, `with`, `except`, import, `:=`, `global`) is ambiguous and fails. Loggers are recognised by method plus `extra=` whatever the receiver is called (`logging.getLogger(...)` results included), and `emit` through any `import … as` alias or `name = emit` rebinding. Any other expression fails the test. Shape alone cannot prove provenance; the call site can. (Implementation review round 1 tightened all three: the first version took module-wide bindings and loggers whose name contained "log". The unused `cimd.submitted_for_log` was deleted rather than allowed.)

### D3. `route` is the template of the effective route the path matches

- **Registry.** `logging_setup.register_route_templates(app)` enumerates `fastapi.routing.iter_route_contexts(app.routes)` in registration order. For each context it takes `path_format` and a compiled pattern: the context's `path_regex` when it has one, otherwise `starlette.routing.compile_path(context.path)`. A `Mount` contributes its own entry (`/mcp/{path}`, `/admin/static/{path}`); a mount's inner routes are not walked, because the mounted apps here are an ASGI handler and `StaticFiles`. Any entry that has no string `path_format`, or whose pattern cannot be built, is **skipped and counted**, and the count is logged once at INFO; nothing in registration raises (the whole function is wrapped, and on an unexpected error it leaves the previous table in place). `src/main.py` calls it once after the last `include_router`/`mount`, and the lifespan calls it again (idempotent: it replaces the table).
- **Lookup.** `route_for_log(path)` returns: the value itself when it is already one of the registered templates or `{unrouted}` (so the emitter's conversion followed by the formatter's is idempotent, including for typed converters such as `{id:int}` whose template no longer matches its own pattern); otherwise the `path_format` of the first entry whose pattern matches; otherwise `{unrouted}`; `None` for a non-string. Wrapped so it never raises; an error yields `{unrouted}`.
- **Where it runs.** In `coerce_field` for `route` (every handler) and in `_clean_fields` (so the `LogRecord` attribute holds the template). Call sites change nothing: the `request.url.path` arguments stay. A conversion is never refused, so strict mode has nothing to raise.
- **Method ambiguity.** The lookup sees only the path; Starlette also weighs the method. Two routes sharing a path pattern with different templates would let the record name the sibling (L4). The current table has none; a test asserts that no two registered entries with distinct templates share a pattern, so a future one is caught.
- **No registry** (the stdio entry point, or a unit test that never imports `src.main`): every `route` is `{unrouted}`. The stdio server serves no HTTP route.
- **Coverage test against the real app,** in both `MULTI_USER_MODE=true` and `false`: every registered template's own example path (each `{param}` replaced by `1`) maps back to that template; `/token`, `/transfer/upload`, `/admin/keys/4/revoke` and `/mcp/` map to `/token`, `/transfer/upload`, `/admin/keys/{key_id}/revoke` and `/mcp/{path}`; and the skipped count is zero. An `auth_failure` driven through the app at `/mcp/`, `/mcp` and bearer `/` (all rewritten to `/mcp/` before `APIKeyMiddleware`) records `/mcp/{path}`.
- **Documented values.** The event tables in the architecture note name fields, not values. CLAUDE.md names no `route` value. Paths without parameters (`/token`, `/authorize`, `/admin/auth/login`, `/transfer/upload`) record the same string as before.

### Path segments: no route carries a secret

Asked explicitly in review (B4): does any path segment carry a secret, which would make the raw path in the access log a credential channel? Every parameterised route in `src/`:

| Route | Parameter | What it is |
| --- | --- | --- |
| `/admin/users/{user_id}/…` (9 routes) | `user_id` | `users.id`, an integer row id |
| `/admin/keys/{key_id}/{revoke,limit,delete}`, `/api/keys/{key_id}`, `/api/keys/{key_id}/limit` | `key_id` | `api_keys.id`, an integer row id |
| `/admin/oauth/{client_id}/delete` | `client_id` | the public OAuth client id (DCR hex id or `cimd_…`), logged deliberately in `client_id` today |
| `/admin/oauth/token/{token_id}/{revoke,scope}` | `token_id` | `oauth_tokens.id`, an integer row id |
| `/mcp/{path}` (mount) | `path` | the MCP endpoint path; the server reads credentials only from the `Authorization` header |
| `/admin/static/{path}` (mount) | `path` | a static asset name |

`/transfer/*` has **no** path parameter: the six routes are fixed paths, and the capability token is redeemed only from `Authorization: Bearer` (`src/transfer/routes.py`: "Header only — deliberately not `request.query_params` or a path segment"), while links carry it in the URL fragment, which browsers never send. The OAuth endpoints (`/authorize`, `/token`, `/revoke`, `/register`, `/.well-known/*`) and the OIDC routes (`/admin/auth/oidc/start`, `/callback`) are fixed paths; their secrets travel in the body or the query, which D4 strips. No server-generated URL puts a secret in a path. So the raw path in the access log can hold a secret only if a caller types one into a URL path by hand; L5 stays, with that justification.

### D4. Uvicorn request targets lose their query on both logger paths

`AccessLogQueryFilter(logging.Filter)` is installed on **two** loggers, idempotently. It rewrites, and drops only the header lines below:

- on `uvicorn.access`, for a record whose `args` is a 5-tuple with a `str` target: the target is cut at its first `?`;
- on `uvicorn.error`, for a record whose `msg` starts with `'%s - "WebSocket %s"'` and whose `args` is a tuple of length 2 or 3 with a `str` second element: that element is cut at its first `?`;
- on `uvicorn.error`, the `websockets` library's DEBUG handshake lines (implementation review round 1 found them: uvicorn passes both of its `websockets` implementations the `uvicorn.error` logger). The request line, sansio `'< %s %s %s'` (method, target, protocol) and legacy `'< GET %s HTTP/1.1'` (target), has its target cut the same way. The header lines `'< %s: %s'` and `'> %s: %s'`, one per request or response header including `Authorization`, `Cookie` and `Set-Cookie`, are **dropped**, because redacting a value would need a header-name list. `wsproto` logs no such lines.

Every other `uvicorn.error` record is left alone. A regression test drives a real HTTP→WebSocket upgrade through uvicorn's h11 protocol into each installed implementation at DEBUG and captures every record.

The first `?` in the target is always the query separator: `get_path_with_query_string` percent-quotes the decoded path, so a `?` that was `%3F` in the request is logged as `%3F` and is not cut (the first draft said the opposite; corrected). `configure_logging` installs exactly one instance per logger and removes an `OIDCCallbackAccessFilter` a previous configuration left. Tests exercise uvicorn's real record shapes: the access line, and the WebSocket `[accepted]`, `403` and `%d` lines, after two configurations, plus a path containing `%3F`.

### D5. DCR strings must be UTF-8 before anything touches the database

`register` already refuses a non-string or over-long `client_name` with `invalid_client_metadata`. A JSON body can still carry an unpaired surrogate (`"\ud800"`), which Python's `json` accepts and asyncpg's encoder rejects with a `DataError` whose message quotes the first 40 characters of the argument's `repr`; `hide_parameters=True` cannot remove text that is already in the driver's message, and the unhandled exception is logged with its traceback. D5 adds two checks to the existing validation block, each using the refusal its field already uses: `client_name` must encode with `str.encode("utf-8")` (strict), else the existing `invalid_client_metadata` 400 and `oauth_client_registration_refused` reason `invalid_client_metadata`; every redirect URI likewise, else the existing `invalid_redirect_uri` 400 and reason `invalid_redirect_uri`. Both run before normalisation and before any statement. `scope` gets no new check: `_validate_scope` accepts only the closed set of known scope names, so a value with an unpaired surrogate is already refused with `invalid_scope` (400) before the database, and keeping that refusal leaves its response unchanged (round 2 noted that folding it into `invalid_client_metadata` would have changed an existing 400's error code). The response changes only for a malformed `client_name` or redirect URI, from a driver failure (or, for a redirect URI, whatever normalisation did with it) to the field's documented 400; no valid request's response changes. Task 1.6 greps for other JSON-body string writes of caller text and applies the same check where one exists. It found one: `cimd.validate_document` stores a fetched document's `client_name` and redirect URIs at the approve upsert, so a lone surrogate there now gets the existing constant refusals (`document_invalid`, `redirect_uris_invalid`), next to the existing NUL check. No response to a valid document changes.

### What `username_submitted` would take (separate decision)

Out of scope by instruction. If it were changed: the three `src/auth/routes.py` emitters would pass `submitted_tag(normalized)`, the field would join `TAG_ONLY_FIELDS`, the requirement "The new event's submitted username is covered by the existing field bound" and the two `panel_login_*` table rows would change, and `test_asvs_login_account_budget.py` / `test_issue_191_panel_auth_events.py` would assert tags. **The cost:** an operator watching a credential-stuffing burst would no longer see which usernames were tried; the architecture note keeps the field verbatim for exactly that reason. The same decision would cover account names later copied into `username` / `username_session`. The risk is the same as the client fields' was: a password or token pasted into the username box is logged up to 64 characters.

## Out of scope: two separate surfaces (follow-up issues)

Both are real, confirmed by the reviewer, and outside the field policy this change is about; neither is expanded into #456.

- **Exception text in tracebacks.** `tool_exception` (`src/mcp_server/tools.py`) logs the original exception, and an `OSError` for an over-long filename component quotes the caller's path argument in the rendered `stack`. The architecture note already accepts exception messages as operational text that must not carry credentials; making that hold for caller-influenced `OSError`s is its own change.
- **The MCP SDK's own records.** The pinned SDK logs, for example, an unknown prompt name verbatim in an ERROR message and exception, which also reaches the health page's ring buffer. `configure_logging` does not police SDK messages; doing so is its own change.

## Accepted limitations

- **L1. Length and class are visible.** The keyed tag reveals a value's length and coarse character class to every log reader. This is what makes a pasted token recognisable; it narrows a guess but does not confirm one, offline, because the digest needs the key. A `SECRET_KEY` rotation breaks tag correlation across the rotation (D1).
- **L2. `cimd_host` and `resource_host` can carry caller text.** Both are the IDNA-normalised host of a caller-supplied `https://` URL, logged under the existing #357 requirements. A caller can put a whole secret there: a 43-character verifier or a lowercase password in one label, or a 64-hex token split across two (the fork's "a label holds 63 characters" argument does not hold). Accepted, because it needs a caller who deliberately builds a URL host out of their own secret, not a misplaced paste into a form field; the host is what an operator needs to see which document server or resource a client names. Not re-fixed if reported again.
- **L3. Panel refusals lose the target id.** `panel_forbidden` and `csrf_refused` carried the target row id only inside `route`; they now record `/admin/keys/{key_id}/revoke`. Actor and owner ids remain where resolved. A typed `target_id` field is a possible follow-up (Q2).
- **L4. A sibling template could be named** if two routes ever shared a path pattern with different templates and methods (D3). None does today, and a test catches a new one.
- **L5. The access log keeps the raw path.** Only the query is stripped. No route carries a secret in its path and no server-generated URL puts one there ("Path segments"), so a secret reaches the access path only if a caller types it into a URL by hand; the path is what an access log exists to show.
- **L6. The proxy's log is the operator's.** Traefik or ingress access logs still see every query. The DEPLOYMENT.md / native-oidc.md instruction to suppress the callback query at the proxy stays, widened to recommend dropping query strings generally.
- **L7. `username_submitted` stays verbatim** (64 characters), pending Q1.
- **L8. The tag resists offline guessing only** (implementation review round 1). It is deterministic under one key, so a reader who has the log *and* can send requests can submit a guess as a `client_id` (at `/token` or `/revoke`, unauthenticated) and compare the new record's tag with an old one. Each guess costs one request through the failed-request budgets and the suppressor, it needs both kinds of access, and it never yields the key. A per-record salt would remove it, and with it the correlation of repeats that the tag exists to give. Accepted.

## Open questions

- **Q1.** Should `username_submitted` follow (see above)? Owner's call.
- **Q2.** L3: add an integer `target_id` to `panel_forbidden` / `csrf_refused` now, or wait until someone misses it? Proposed: wait.

## Review round 1 (Codex gpt-6.3-astra, FAIL, 15 findings)

| Finding | Disposition |
| --- | --- |
| B1 flat `app.routes` misses included routers, can raise | Folded in: D3 (effective enumeration, never raises, real-app coverage test in both modes) |
| B2 WebSocket targets on `uvicorn.error` | Folded in: D4 (second logger, real record shapes) |
| B3 / L2 host fields carry caller text | Declined: L2, corrected reasoning (needs a deliberately built URL) |
| B4 / L5 raw access path | Checked: no route carries a secret in a path segment ("Path segments"); L5 kept with that evidence |
| B5 `username_submitted` | Declined: out of scope, Q1 / L7 |
| M unkeyed-tag rationale | Folded in: D1 now keyed (HMAC under a `SECRET_KEY`-derived key), rotation trade-off stated |
| M `tool_exception` exception text | Declined for #456: "Out of scope", follow-up issue |
| M SDK message / traceback channel | Declined for #456: "Out of scope", follow-up issue |
| M DCR `client_name` via driver encoding error | Folded in: D5 |
| M whole-suite strict run vs production-drop tests | Folded in: tasks 6.1 (no whole-suite strict run; production-drop tests pin `strict_fields(False)`) |
| M "no substring of caller text" vs tag grammar | Folded in: requirement reworded (no copied text; high-entropy canary checks) |
| M scenarios demand tags where CIMD / absence / resolution apply | Folded in: scenarios restricted to supplied, non-`https://`, unresolved values on paths that emit; absence and CIMD branches covered |
| M AST check misses literal `extra` dicts | Folded in: D2, both forms, provenance not shape |
| m typed-converter idempotence | Folded in: D3 lookup returns a registered template unchanged |
| m `%3F` description | Folded in: D4 corrected |

## Review round 2 (Codex gpt-6.3-astra, PASS, 3 minors)

| Finding | Disposition |
| --- | --- |
| m unknown-client scenario can resolve a client through a valid refresh token | Folded in: scenario restricted to a refusal made before any client identity resolves |
| m `cimd_host` cannot always be derived | Folded in: `cimd_ref` required, `cimd_host` only when a canonical host is derivable |
| m D5 would change `scope`'s existing `invalid_scope` 400 | Folded in: `scope` left on its existing pre-database refusal; each field keeps its own refusal; the proposal's response claim is limited to valid requests; task 3.3 pins the malformed-scope case |
