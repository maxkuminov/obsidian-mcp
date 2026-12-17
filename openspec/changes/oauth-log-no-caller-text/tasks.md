Refs #456. Read `proposal.md`, `design.md` (D1–D4, L1–L6, Q1–Q2) and `specs/` before starting, and `docs/architecture/security-event-logging.md` whole before editing `src/logging_setup.py` or `src/services/security_events.py`.

**Base check:** `openspec/changes/oauth-log-no-caller-text/` exists and `src/logging_setup.py` defines `OIDCCallbackAccessFilter`. One slice. No migration. No change to any tool, tool text or `tests/fixtures/tools_list_full_v2.json`. `username_submitted` is **not** touched (design, "What `username_submitted` would take").

## 1. The tag (D1, D2)

- [ ] 1.1 `src/logging_setup.py`: `submitted_tag(value)`, `TAG_RE` and `TAG_ONLY_FIELDS = {"client_id_submitted", "client_name_submitted"}`, exactly as D1 specifies. Tighten both fields' bound to `_S(str, 32)` and rewrite the comment above them: they no longer hold caller text, and the 64-character accepted limitation now covers only `username_submitted`.
- [ ] 1.2 `coerce_field`: a tag-only field whose value does not match `TAG_RE` returns `_DROP`.
- [ ] 1.3 `src/services/security_events.py` `_clean_fields`: coerce tag-only fields before the record is built. Raise under strict mode (`"… passed '<field>' without submitted_tag()"`) and drop otherwise.
- [ ] 1.4 `src/oauth/cimd.py`: `submitted_fields` and `submitted_for_log` return `submitted_tag(value)` for a non-`https://` value. The `https://` branch (`cimd_host`, `cimd_ref`, no `client_id_submitted`) and the `resolved=True` branch stay unchanged. Update both docstrings.
- [ ] 1.5 `src/oauth/routes.py` `register`: `client_name_submitted=submitted_tag(client_name)`. Update the helper-block comment ("the caller's form field goes in `client_id_submitted`" becomes "only its `submitted_tag`").

## 2. The route template (D3)

- [ ] 2.1 `src/logging_setup.py`: `register_route_templates(routes)` (idempotent, so it replaces rather than appends) and `route_for_log(path)` (first `path_regex` match → `path_format`, else `{unrouted}`, non-`str` → `None`). Before relying on them, confirm that Starlette 1.10's `Route`, `APIRoute` and `Mount` all expose `path_regex` and `path_format`, by inspecting the installed package.
- [ ] 2.2 `coerce_field` converts `route` through `route_for_log`. `_clean_fields` converts it too, so the `LogRecord` attribute holds the template. Conversion never raises in strict mode.
- [ ] 2.3 `src/main.py`: call `register_route_templates(app.routes)` once, after the last `include_router`/`mount`, and again at the start of the lifespan.
- [ ] 2.4 Mount check: write a test that drives an unknown bearer at `/mcp/` through the real app and asserts that `auth_failure` carries `route` `/mcp/{path}`. If `request.url.path` inside the mount does not give the full path, fix it in the lookup (by matching the full path with `root_path` applied), not at the call site.
- [ ] 2.5 Leave the call sites alone (49 `route=` arguments, design inventory). Grep once and confirm that every one still passes a path string or `None`.

## 3. Tests

- [ ] 3.1 New `tests/test_issue_456_no_caller_text.py`. Cover: the `submitted_tag` vectors (hex/64, b64url, text, `""` → `empty/0`, non-str → absent, the length cap); every spec scenario of the two tag requirements, including the pasted-token canary (no 12-character substring of the token in any record or rendered line for the request); strict raise; formatter drop through a plain `logger.warning(..., extra=…)`; and the `LogRecord` attribute holding no raw text.
- [ ] 3.2 Extend `tests/test_issue_191_secret_canaries.py`: plant a 64-hex canary as `client_id` at `/token` (both grants), `/authorize` and `/revoke`, and as DCR `client_name`. Assert that the canary is absent from every captured record and rendered line.
- [ ] 3.3 Route tests: the spec scenarios (a parameter is templated, an unrouted path with a 64-hex segment gives `{unrouted}`, `/mcp/{path}`, `/token` unchanged), a route added to a throwaway router shows up with no logging change, and with no registry the value is `{unrouted}`. Add a fixture that registers the real app's routes, for tests that assert a templated route without driving the app.
- [ ] 3.4 AST guard in `tests/test_issue_190_field_allowlist.py`: every `client_id_submitted=` / `client_name_submitted=` keyword under `src/` is a `submitted_tag(...)` call or an attribute of a `cimd.submitted_fields(...)` result (D2). Replace the 500-character `route` truncation test with a template test.
- [ ] 3.5 Update the existing assertions to the new values: raw routes with an id become templates (`test_issue_192_panel_forbidden.py`, `test_issue_192_transfer_refusal_log.py`, `test_issue_191_rate_limit_event.py`, which uses the synthetic `/oauth/token` and becomes `{unrouted}` unless it registers it, and others found by `grep -rn '"route"\]\|\.route ==' tests/`). Raw `client_id_submitted` / `client_name_submitted` values become tags (`test_issue_191_oauth_events.py` ×6). Keep every `is None` / `not hasattr` assertion as it is.

## 4. Access log (D4)

- [ ] 4.1 `src/logging_setup.py`: `AccessLogQueryFilter` replaces `OIDCCallbackAccessFilter`. `configure_logging` installs exactly one, and removes a leftover `OIDCCallbackAccessFilter` if one is there.
- [ ] 4.2 `tests/test_native_oidc.py`: the callback test imports the new filter and keeps its three spellings. Add the spec scenarios (`/health?access_token=…`, a target with no query byte-identical, one filter after two configurations).

## 5. Docs (last commits of the branch)

- [ ] 5.1 `docs/architecture/security-event-logging.md`. Provenance bullet for `_submitted`: the two client fields carry a tag (shape, unkeyed, why), and `username_submitted` keeps the verbatim 64-character bound as the remaining accepted limitation. "The single redaction" becomes one redaction per field family. In the `route` sentence of the field-policy section, `route` is now the matched template or `{unrouted}`, derived from the app's route table. Event-table rows for `oauth_token_refused`, `oauth_authorize_refused`, `oauth_consent_denied`, `oauth_revoke_noop` and `oauth_client_registered`: note "(tag)" on the field. In the OIDC section, the access log now strips every query. Add L2 (`cimd_host`), L3 (target id) and L5 (raw path in the access log) to "Residuals".
- [ ] 5.2 `docs/native-oidc.md` "Logging" and `DEPLOYMENT.md` step 6: the server strips every query from its own access log. Keep the proxy instruction, and widen it to recommend dropping query strings at the proxy generally.
- [ ] 5.3 CLAUDE.md, Key decisions: one bullet. The two client `_submitted` fields carry `submitted_tag` only (drop plus strict raise), `route` is the matched template, and the access log strips every query. `username_submitted` is unchanged by decision.
- [ ] 5.4 Check that no doc or recipe reads a literal `client_id_submitted` or `client_name_submitted` value or an id-bearing `route`: `grep -rn 'client_id_submitted\|client_name_submitted\|route=' --include=*.md .`, archive excluded.

## 6. Gates

- [ ] 6.1 `pytest tests`, once more with `OMCP_SECURITY_EVENTS_STRICT=1` set for the whole run (strict mode is otherwise enabled per test through `strict_fields()`, so a forgotten helper on an untested-in-strict path only shows up this way), and `make test-integration`, because `tests/integration/test_oauth_cimd_pg.py` asserts on `client_id_submitted`.
- [ ] 6.2 `openspec validate oauth-log-no-caller-text --strict`.
- [ ] 6.3 `openspec-verifier`, then an adversarial Codex pass (auth and logging surface). The framing for Codex: a false negative here ships a credential to the shared log sink, and a false positive costs an operator one field, never a response.
- [ ] 6.4 Archive (`openspec archive oauth-log-no-caller-text -y`) and docs as the last commits. One PR, `Closes #456`.
