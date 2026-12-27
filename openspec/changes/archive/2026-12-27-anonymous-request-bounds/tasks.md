## 1. Code

- [x] 1.1 `BodyLimitMiddleware` counts inside `receive()` (D1, D2).
- [x] 1.2 `_text_form` for `/token`, `/revoke` and the `resource` of `POST /authorize` (D3).
- [x] 1.3 `login_submit`: an unstorable name is an unknown user (D4).
- [x] 1.4 `BodyLimitMiddleware` refuses a multipart charset other than UTF-8 (D5).
- [x] 1.5 `state` is compared as bytes in `_authorize_post` and in `oidc.consume`.
- [x] 1.6 The scope change says when a grant has expired.

## 2. Tests

- [x] 2.1 `tests/test_request_body_limit.py`: a throttled `/token` and a 404 read no body; one 413 and no exception on routes that raise and routes that catch; no second response start.
- [x] 2.2 `tests/test_anonymous_requests_refused.py`: file parts and surrogates on the OAuth forms; the login name.
- [x] 2.3 `tests/integration/test_oauth_panel_pg.py`: the login name and an expired grant against PostgreSQL; the withdrawn-key test ages the row to just past 24 hours.

## 3. Docs

- [x] 3.1 `rate-limits.md`, `oauth-and-grants.md`, `security-event-logging.md`.

## 4. Gates

- [x] 4.1 The OAuth, auth, csrf, transfer, body-budget and security-event test files, with PostgreSQL.
- [ ] 4.2 The full suite with PostgreSQL on the final commit: the required CI checks of the pull request.
- [x] 4.3 Independent reviews by non-authors: a fresh Opus agent and Codex, two rounds each, the last on the code with 1.4 to 1.6. Both approve.
- [x] 4.4 `openspec archive anonymous-request-bounds -y`.
