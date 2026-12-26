## 1. Code

- [x] 1.1 `BodyLimitMiddleware` counts inside `receive()` (D1, D2).
- [x] 1.2 `_text_form` for `/token`, `/revoke` and the `resource` of `POST /authorize` (D3).
- [x] 1.3 `login_submit`: an unstorable name is an unknown user (D4).

## 2. Tests

- [x] 2.1 `tests/test_request_body_limit.py`: a throttled `/token` and a 404 read no body; one 413 and no exception on routes that raise and routes that catch; no second response start.
- [x] 2.2 `tests/test_anonymous_requests_refused.py`: file parts and surrogates on the OAuth forms; the login name.
- [x] 2.3 `tests/integration/test_oauth_panel_pg.py`: the login name against PostgreSQL.

## 3. Docs

- [x] 3.1 `rate-limits.md`, `oauth-and-grants.md`, `security-event-logging.md`.

## 4. Gates

- [ ] 4.1 `pytest tests` and `make test-integration`.
- [ ] 4.2 `openspec-verifier` and the adversarial review, by non-authors.
- [ ] 4.3 `openspec archive anonymous-request-bounds -y`, last.
