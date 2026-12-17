Refs #456.

## Why

Three places in this server's logs still carry text a caller wrote, verbatim:

1. **`client_id_submitted` and `client_name_submitted`.** An OAuth refusal that has not resolved a client row records the caller's `client_id` form field, and a DCR registration records the caller's `client_name`, each up to 64 characters (`src/logging_setup.py`). 64 is the full length of every access token, refresh token and authorization code this server issues (`secrets.token_hex(32)`). A caller who pastes a live credential into `client_id`, which is an easy mistake when a client's configuration screen shows several opaque strings side by side, gets the whole credential written to the shared log sink. `docs/architecture/security-event-logging.md` records the 64-character bound as an accepted limitation. This change reverses that for the two client fields.
2. **`route`.** Every security event that carries `route` stores `request.url.path`, which is caller text too. A path segment can hold anything the caller typed, such as `/admin/keys/<pasted token>/revoke` or an unrouted probe path.
3. **The uvicorn access log.** `OIDCCallbackAccessFilter` strips the query component only from `/admin/auth/oidc/callback`. Every other target keeps its query, so `GET /health?access_token=…` or a transfer link pasted with a token in the query writes that value to the container log.

A fork of this code made the same three changes after an adversarial review rated the first two MAJOR. They apply here unchanged in substance. The route mapping is adapted, because this server has far more routes than the fork and a hand-kept list would drift.

## What Changes

- **A tag replaces caller text in the two client fields.** `client_id_submitted` and `client_name_submitted` carry only `submitted_tag(value)`: `sha:<first 8 hex of SHA-256>/<hex|b64url|text>/<length>`, or `empty/0` for an empty string. The tag is enough to correlate repeats and to see what was tried ("a 64-character hex value was sent as `client_id`"), and it never contains the value. One function computes it, and the shared `cimd.submitted_fields` helper and the DCR emitter call it.
- **Two checks enforce the shape.** `security_events.emit` and the formatter both drop a value for either field that is not shaped like a tag. Under strict mode (the test suite), `emit` raises. A call site that forgets the helper therefore loses the field and never ships the text.
- **`route` becomes the matched route template.** `route` holds the template of the application route the path matches (`/admin/keys/{key_id}/revoke`, `/mcp/{path}`, `/transfer/upload`), or `{unrouted}` when nothing matches. The templates come from the application's own route table, registered once at startup, and never from a hand-kept list. The conversion runs centrally, in `emit` and in the formatter. No call site changes. They keep passing `request.url.path`.
- **The access log strips every query.** A new `AccessLogQueryFilter` replaces `OIDCCallbackAccessFilter` and removes everything from the first `?` of every uvicorn access-log target. It keeps no list of parameter names.
- **Docs:** `docs/architecture/security-event-logging.md` (the provenance section, the single-redaction section, the event-table rows for the two fields, the `route` sentence, the OIDC access-log paragraph), `docs/native-oidc.md` and `DEPLOYMENT.md` (the server now strips every query, and the proxy instruction stays), and a CLAUDE.md key-decision line.

**Out of scope:** `username_submitted` keeps today's verbatim 64-character behaviour. Whether it should become a tag is a separate decision; see design.md, "What `username_submitted` would take". Nothing changes in any response, token, rate limit, suppression subject, tool or schema. Non-security log lines (`logger.*` calls outside `security_events`) are unchanged. The access log keeps the raw path.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `security-event-logging`: the two client `_submitted` fields carry a tag, never the text, and the "existing bound is unchanged" sentence of the #357 allow-list requirement goes. New requirements cover the tag's shape and its enforcement, the route template, and the access-log query filter.

`native-oidc-login` is unchanged. Its requirement that provider codes never enter "application access logs" is now met by the general filter instead of the callback-only one.

## Impact

- **Code:** `src/logging_setup.py` (`submitted_tag`, the tag-shape check, the route-template registry and its lookup in `coerce_field`, `AccessLogQueryFilter` replacing `OIDCCallbackAccessFilter`), `src/services/security_events.py` (`_clean_fields` coerces the two tag-only fields and `route`, and raises under strict mode on a non-tag value), `src/oauth/cimd.py` (`submitted_fields` / `submitted_for_log` return the tag), `src/oauth/routes.py` (DCR passes `submitted_tag(client_name)`), and `src/main.py` (registers the route templates once all routes are mounted). No migration, no setting, no change to any tool or to `tools_list_full_v2.json`.
- **Tests:** assertions on raw `route` values (about 25, in `test_issue_192_panel_forbidden.py`, `test_issue_192_transfer_refusal_log.py`, `test_issue_191_*`, `test_oauth_*`, `test_asvs_login_account_budget.py`, `test_issue_198_session_registry.py`, `test_transfer_routes.py`) and on raw `client_id_submitted` / `client_name_submitted` values (7) move to templates and tags. `test_native_oidc.py`'s access-log test moves to the new filter. The 64-character-route bound test in `test_issue_190_field_allowlist.py` becomes a template test.
- **Operators:** a log query that filtered on a literal path containing an id, such as `route="/admin/keys/4/revoke"`, must now filter on the template. The target row id of a `panel_forbidden` or `csrf_refused` record is no longer in the log (L3). A query on a `client_id_submitted` or `client_name_submitted` value must use the tag. No shipped doc or recipe reads either value today.
