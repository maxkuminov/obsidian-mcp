## Context

Read on `2a482ba` (main, after #454).

**The field policy today.** `src/logging_setup.py` allow-lists every structured field with a type and a string bound. Three fields are caller text by design, the `_submitted` names: `username_submitted`, `client_id_submitted` and `client_name_submitted`, each `_S(str, 64)`. The comment there, and the "Provenance" section of `docs/architecture/security-event-logging.md`, call the 64-character bound "the accepted limitation written down": a caller who pastes a live credential into one of those fields has that much of it logged. Every credential this server issues is exactly 64 characters (`secrets.token_hex(32)` for access tokens, refresh tokens and authorization codes; `omcp_` keys are separate and never reach these fields), so "that much" is all of it.

`route` is `_S(str, 200)` and every call site passes `request.url.path`, the decoded path the caller sent.

**The access log.** `OIDCCallbackAccessFilter` on `uvicorn.access` rewrites the 5-tuple `(client, method, target, version, status)` when the unquoted target path is the OIDC callback, dropping its query. uvicorn 0.52 logs `get_path_with_query_string(scope)` as `target`, so every other line keeps its query.

**The fork.** A fork of this code made the changes this proposal describes, after an adversarial review. Its implementation is the model for D1 and D2 (the tag function, the shape regex, coercion in both `emit` and `coerce_field`) and D4 (the filter). Its route mapping is a hand-written table of about 25 paths, pinned by a test to that app's route list. This server has about 70 routes across six routers plus two mounts, so D3 derives the table from the application instead.

### Emitter inventory

| Field | Emitters (all through `security_events.emit`) |
| --- | --- |
| `client_id_submitted` | `src/oauth/routes.py` `_token_refused`, `_authorize_refused`, `_revoke_noop`. All three take the value from `cimd.submitted_fields(...)`, the one helper (#357 D12). `oauth_consent_denied` declares the field, but neither of its two emitters passes it. |
| `client_name_submitted` | `src/oauth/routes.py` `register` (`oauth_client_registered`, after the DCR commit), passing the `client_name` form value. |
| `username_submitted` (out of scope) | `src/auth/routes.py`: `panel_login_failed` ×2, `panel_login_account_throttled`. |
| `route` | 49 `route=` arguments in 11 files: `src/auth/routes.py` (9: panel login, logout, password change, OIDC start, callback and refusals), `src/transfer/routes.py` (11: `transfer_refused*`), `src/control_panel/routes.py` (7) and `src/control_panel/users.py` (3) (`panel_forbidden`, admin actions, `panel_password_reset`, the OIDC link events), `src/auth/session.py` (5: `panel_session_touch_failed`, `panel_session_replay_refused`), `src/mcp_server/auth.py` (4: `auth_failure`, `auth_failure_rate_limited`, `mcp_concurrency_pressure`), `src/oauth/client_assertion.py` (4: `oauth_client_jwks_refetched`, through `prephase`), `src/oauth/routes.py` (3: `oauth_cross_user_client_refused`, `oauth_grant_revoked`, and the `prephase` call), `src/oauth/resource.py` (1: `oauth_resource_classified`), `src/csrf.py` (1: `csrf_refused`), `src/main.py` (1: `rate_limit_exceeded`). Every one passes `request.url.path`, directly or through a defensive `_route` / `_request_route` helper. |

The catalogue declares `route` on 34 events (`EVENT_FIELDS`). No suppression subject, no allowance key and no `usage_logs` column is derived from `route`. `subject_for` uses only `user_id`, then the trusted address, then `-`. `cimd_host` does not read `route`.

## Goals / Non-Goals

**Goals:** no security record and no access-log line carries a caller-authored client identifier, client name, path segment or query value; repeats can still be correlated; nothing about responses, tokens, rate limits or suppression changes.

**Non-Goals:** `username_submitted` (below); the raw path in the access log; non-security `logger.*` lines; the external proxy's own access log (the operator setting in DEPLOYMENT.md stays).

## Decisions

### D1. `submitted_tag`: shape, home, and why it is unkeyed

```
submitted_tag(value) -> str | None
  non-str      -> None          (field absent)
  ""           -> "empty/0"
  otherwise    -> f"sha:{sha256(utf8(value))[:8]}/{kind}/{min(len(value), 999999)}"
  kind = "hex" if fullmatch [0-9a-fA-F]+, "b64url" if fullmatch [A-Za-z0-9_-]+, else "text"
TAG_RE = ^(?:sha:[0-9a-f]{8}/(?:hex|b64url|text)/[0-9]{1,6}|empty/0)$
```

- **Home.** It lives in `src/logging_setup.py`, beside `TAG_RE`, which it must satisfy and which the formatter checks. `cimd.py` and `oauth/routes.py` import it. `security_events.redacted_token_tag` is unchanged and remains the only function for `token_tag`. The architecture note's "one redaction" section becomes "one redaction per field family": `token_tag` for a presented credential, `submitted_tag` for unresolved caller text in the two client fields.
- **Shape.** The prefix keeps it distinct from `token_tag`, which is `sha:<8 hex>` with no `/`. The class and the length answer the operator's real question: "somebody sent a 64-character hex value as `client_id`" is the signature of a pasted token, and it is visible without the token.
- **`empty/0`, not absent.** For `token_tag`, absence means that nothing was presented. For `client_id_submitted`, absence already means that the form had no `client_id` (`None`), and an empty string is a different fact that the record keeps today. `empty/0` is a constant, but it is not shaped like a digest, so no one will correlate on it by mistake.
- **Unkeyed SHA-256, deliberately.** An unsalted 32-bit prefix lets anyone who reads the log confirm a guess. That is acceptable here, and a keyed hash (HMAC under a `SECRET_KEY`-derived key, as the `cimd_` row ids use) was considered and declined:
  - The fields exist to stop a **credential** reaching the sink. Credentials here have 256 bits of entropy, and a 32-bit prefix of their hash neither reveals one nor narrows a search for one. A value a reader can guess from a dictionary, such as a client name like `Claude Desktop` or a DCR id, is by that fact not a secret.
  - `token_tag` and `cimd_ref` are unkeyed SHA-256 prefixes. Matching them lets an operator compute a tag by hand for a known value and grep for it (`printf %s "$id" | sha256sum`), with no access to the server's key.
  - A keyed tag changes when `SECRET_KEY` rotates and differs between deployments, which breaks correlation across exactly the restarts an investigation spans.

  Recorded as L1.
- **No information is lost on the success path.** `oauth_client_registered` also carries the row's `client_id`, and the row stores `client_name`, which the panel shows. The registered name is one lookup away behind the panel's authentication, not in the shared sink.

### D2. Enforcement in two places, strict in one

`ALLOWED_FIELDS` keeps both fields as strings, with the bound tightened to 32 (the longest tag is 26 characters). A new `TAG_ONLY_FIELDS = {"client_id_submitted", "client_name_submitted"}`:

- `coerce_field` (the formatter) returns `_DROP` for a tag-only field whose value does not match `TAG_RE`. This protects every handler, including a `logger.*(..., extra=…)` call that bypasses `emit`.
- `security_events._clean_fields` runs the same coercion before the record is built, so the raw value never rides in the `LogRecord`'s attributes, where another handler (the health page's ring buffer, a test's capture) could read it. Under strict mode a non-tag value raises `SecurityEventFieldError` (`"… passed 'client_id_submitted' without submitted_tag()"`). In production it is dropped and the record is still emitted, the existing rule for a bad field.

The AST sweep (`test_issue_190_field_allowlist.py`) gains a check: every keyword `client_id_submitted=` / `client_name_submitted=` under `src/` is either a call to `submitted_tag(...)` or an attribute of a value returned by `cimd.submitted_fields`. This catches a forgotten helper at test time on a path the suite does not drive.

### D3. `route` is the template the application matched, from the application's own table

- **Registry.** `logging_setup.register_route_templates(routes)` walks the app's route list once and stores `(path_regex, path_format)` for each `Route` / `APIRoute` / `Mount` in registration order. Starlette's `path_format` strips convertors (`/admin/users/{user_id}/edit`), and a `Mount`'s is `<prefix>/{path}` (`/mcp/{path}`, `/admin/static/{path}`). `src/main.py` calls it once at module end, after the last `include_router`/`mount`, and the lifespan calls it again (idempotent) so a route added later is still covered. No hand-kept list, so adding a route needs no change here.
- **Lookup.** `route_for_log(path)` returns the `path_format` of the first entry whose `path_regex` matches, `{unrouted}` when none does, and `None` for a non-string (field absent, as today). This follows Starlette's own order. The one difference: Starlette prefers a full match (path and method) over a partial one, and the lookup sees only the path. When two templates match one path with different methods, the record can name the sibling template. It is still a template, so no caller text gets through (L4).
- **Where it runs.** In `coerce_field` for `route` (every handler) and in `_clean_fields` (so the `LogRecord` attribute holds the template). Call sites change nothing: the `request.url.path` arguments stay, and the conversion is central. A converted value is never refused, so strict mode has nothing to raise.
- **No registry** (the stdio entry point, or a unit test that never imports `src.main`): every `route` is `{unrouted}`. The stdio server serves no HTTP route, so this is correct there. Tests that assert a route either import the app or register a small route list (task 3.3).
- **Mount paths.** Inside the `/mcp` mount, `APIKeyMiddleware` reads `request.url.path`. Task 2.4 pins with a test that this yields `/mcp/{path}` and not `{unrouted}` (the full path, root_path included, as Starlette 1.10 builds it). `MCPSlashRewriteMiddleware` and `RootMCPProxyMiddleware` rewrite `/mcp` and a bearer `/` to `/mcp/` before that middleware runs.
- **Documented values.** The event tables in the architecture note name fields, not values. CLAUDE.md names no `route` value. The values that change are the test assertions listed in the proposal and any operator query that filtered on a literal path with an id in it. Paths without parameters (`/token`, `/authorize`, `/admin/auth/login`, `/transfer/upload`) record the same string as before.

### D4. The access log drops every query

`AccessLogQueryFilter(logging.Filter)` on `uvicorn.access`: for a record whose `args` is a 5-tuple with a `str` target containing `?`, it replaces the target with the part before the first `?`. It returns `True` every time (nothing is dropped) and leaves other record shapes alone. It replaces `OIDCCallbackAccessFilter`: `configure_logging` installs the new filter once (idempotent, as today) and removes an installed `OIDCCallbackAccessFilter` if a previous configuration left one. The old callback-specific test becomes a parametrised one over the callback (all three spellings it covers today), `/health?access_token=…`, `/transfer/download?token=…` and a target with no query.

A literal `?` that came from a percent-encoded `%3F` in the path is cut too. That loses part of a path, which is harmless.

### What `username_submitted` would take (separate decision)

It is out of scope by instruction. If it were changed:

- `panel_login_failed` (both emitters) and `panel_login_account_throttled` would pass `submitted_tag(normalized)`, and the field would join `TAG_ONLY_FIELDS`.
- The spec requirement "The new event's submitted username is covered by the existing field bound" and the two `panel_login_*` table rows would change, and `test_asvs_login_account_budget.py` / `test_issue_191_panel_auth_events.py` would assert tags.
- **The cost:** an operator watching a credential-stuffing burst would no longer see which usernames were tried. The architecture note keeps the field verbatim for exactly that reason. A tag still shows repetition and shape, but not "they are trying `admin`, `root`, `max`". That trade belongs to the owner, so this change does not make it.
- The risk the field carries is the same: a password pasted into the username box is logged up to 64 characters.

## Accepted limitations

- **L1. A tag confirms a guess.** An unkeyed 32-bit SHA-256 prefix lets a log reader test a candidate value (D1). Credentials stay safe because they have 256 bits of entropy. Guessable values (client names, DCR ids) were never secrets.
- **L2. `cimd_host` can still hold caller text.** It is the IDNA-normalised host of a submitted `https://` client_id, up to 253 characters across labels of up to 63. A deliberately built host such as `https://<first 32 hex>.<last 32 hex>.example/` would carry a whole 64-hex token across two labels. The fork's reasoning that "a 64-hex token cannot appear" because a label holds 63 characters does not hold. This is accepted anyway: it takes a caller who builds a URL out of their own credential on purpose, not one who pastes a token by mistake, and the host is what an operator needs to see which document server a CIMD client names. Not re-fixed if reported again.
- **L3. Panel and transfer refusals lose the target id.** `panel_forbidden` and `csrf_refused` carried the target row id only inside `route` (`/admin/keys/4/revoke`). They now record `/admin/keys/{key_id}/revoke`. An integer path segment is still caller text: FastAPI validates `key_id: int` after routing, so `[^/]+` matches anything. A typed `target_id` field is a possible follow-up if operators miss it.
- **L4. A sibling template can be named** when two routes share a path regex with different methods (D3). It is still a template.
- **L5. The access log keeps the raw path.** Only the query is stripped. A credential pasted into a path segment still reaches the uvicorn access line. No server-generated target holds one (transfer tokens travel in the fragment and the bearer header). Stripping or templating access-log paths would make the log useless for debugging.
- **L6. The proxy's log is the operator's.** Traefik or ingress access logs still see every query. The DEPLOYMENT.md / native-oidc.md instruction to suppress the callback query at the proxy stays, and is widened to recommend dropping query strings generally.

## Open questions

- **Q1.** Should `username_submitted` follow (see above)? That is the owner's call.
- **Q2.** L3: add an integer `target_id` field to `panel_forbidden` / `csrf_refused` now, or wait until someone misses it? Proposed: wait.
