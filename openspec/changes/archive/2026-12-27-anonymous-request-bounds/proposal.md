## Why

An anonymous caller could decide how much memory a request held, how long `/admin/oauth` took, and how many tracebacks the log carried. A contributor's patch bounded these and also fixed a panel scope downgrade that was dropped once the client had refreshed. That behaviour had no requirement, and a review of the patch left three gaps:

- an OAuth form field sent as a file part, or in a charset that decodes to lone surrogates, raised in `/token` and `/revoke`;
- a login name with a NUL raised in the database driver;
- the body limit read the body before the rate limiter, which `security-event-logging` forbids for a throttled `/token`, and made a 404 or a 429 wait for a slow body.

## What Changes

- **Body limits outside `/mcp` and `/transfer/`.** 413 past 1 MiB, or past 64 KiB on `/register`, `/token` and `/revoke`. A declared length over the limit is refused at once. Any other body is counted when the app first reads it, so an answer that needs no body waits for none.
- **OAuth form fields that are not text count as missing** on `/token` and `/revoke`, for every field, in the one place the form is read. `POST /authorize` already answers 422 for its declared fields. Its `resource` is read through the same filter.
- **A login name the database cannot hold is an unknown user.**
- **A multipart form in a charset other than UTF-8 is a 400,** ahead of the routes. Starlette decodes with any codec the caller names, and some raise.
- **A consent `state` outside ASCII is the ordinary `invalid_state` 400.**
- **`/admin/oauth` lists at most 20 never-approved clients.**
- **A scope change named by a rotated token id applies to the grant's live tokens,** and says so when all are revoked or expired.
- **A WebSocket upgrade on `/mcp` is closed,** not raised on.

No setting, no migration and no change to a tool.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `api-auth-hardening`: request body limits; the multipart charset; the login name.
- `oauth-authorization-integrity`: non-text form fields; the consent state; the never-approved client listing; the scope change from a rotated token id.
- `mcp-request-routing`: the refused WebSocket.

`security-event-logging` is unchanged: its rule that a throttled `/token` request MUST NOT have its body read holds again.

## Impact

- **Code:** `BodyLimitMiddleware` in `src/main.py`, `_text_form` in `src/oauth/routes.py`, `login_submit` in `src/auth/routes.py`, `consume` in `src/auth/oidc.py`, `unrevoked_family_tokens` in `src/oauth/grants.py`; from the patch, `src/control_panel/routes.py`, `src/mcp_server/auth.py`, `src/csrf.py` and `src/oauth/client_assertion.py`.
- **Docs:** `docs/architecture/rate-limits.md`, `oauth-and-grants.md` and `security-event-logging.md`.
