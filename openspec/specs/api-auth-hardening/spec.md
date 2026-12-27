# api-auth-hardening Specification

## Purpose
TBD - created by archiving change security-hardening. Update Purpose after archive.
## Requirements
### Requirement: REST API application-level auth
All `/api/*` endpoints SHALL require an authenticated session via the same `require_user_panel` dependency used by panel routes. Key creation (`POST /api/keys`) SHALL be available to every authenticated account and SHALL be owner-scoped: the created key is stamped with the authenticated account's id, and creation is bounded by the key-creation budget, the active-key cap and the admin-only unlimited rule of the `api-key-issuance` capability rather than by an admin gate. Key revocation (`DELETE /api/keys/{id}`) and limit edits (`PUT /api/keys/{id}/limit`) SHALL be permitted to the key's owner or an administrator and SHALL be refused with 403 for anyone else. Administrative endpoints (`GET /api/stats`) SHALL additionally require `require_admin_panel`. Unauthenticated requests MUST receive HTTP 401 with a JSON body in multi-user mode (a programmatic client must never be redirected to an HTML login page, #130) or rely on Traefik SSO in single-user mode.

#### Scenario: Unauthenticated API request in multi-user mode
- **WHEN** a request to `GET /api/keys` has no valid session cookie and multi-user mode is enabled
- **THEN** the server responds with HTTP 401 and a JSON body, not a redirect to the login page

#### Scenario: Authenticated non-admin API request
- **WHEN** a non-admin user with a valid session requests `GET /api/keys`
- **THEN** the server returns only the user's own keys (scoped by user_id)

#### Scenario: Key creation stamped with user_id
- **WHEN** a user creates a key via `POST /api/keys`
- **THEN** the created key has `user_id` set to the authenticated user's id

#### Scenario: A non-admin may create their own key
- **WHEN** an authenticated non-admin sends a valid `POST /api/keys` within the key-creation budget and under the active-key cap
- **THEN** the key is created and owned by that non-admin

#### Scenario: A non-admin cannot revoke another account's key
- **WHEN** an authenticated non-admin sends `DELETE /api/keys/{id}` for a key owned by a different account
- **THEN** the server responds with HTTP 403 and the key is unchanged

### Requirement: Timing-safe hash comparison in OAuth
All hash comparisons in the OAuth token endpoint (`client_secret_hash` verification) SHALL use `secrets.compare_digest` instead of `!=` to prevent timing side-channel attacks.

#### Scenario: Client secret verified timing-safely
- **WHEN** the token endpoint compares a client's secret hash
- **THEN** `secrets.compare_digest` is used for the comparison

#### Scenario: Invalid client secret rejected
- **WHEN** an invalid client secret is provided to the token endpoint
- **THEN** the request is rejected with HTTP 401 and the comparison took constant time regardless of which bytes differed

### Requirement: Login rate limiting
The `POST /admin/auth/login` endpoint SHALL be rate-limited to 5 attempts per minute per IP address using slowapi, and SHALL additionally enforce a per-account failed-attempt budget keyed on the account the submitted username resolves to. The two limits are additive and neither replaces the other: an address-keyed limit hands an attacker a fresh allowance for every address they can forge, and an account-keyed limit alone lets one address walk many accounts.

The account budget SHALL be keyed **exactly**, by the `users` row identifier, and MUST NOT share a counter between two accounts under any input. A budget that merged keys would let failures aimed at one name refuse a different account's correct password, which is a cross-account denial rather than the accepted single-account one. A submitted username that resolves to no account SHALL consume no account budget and SHALL be governed by the address limit alone, because there is no credential behind such a name to guess.

The budget SHALL count only failures, SHALL be consulted before the submitted password is compared, and SHALL expire on its own within a short window. It MUST NOT be an account lockout: nothing durable is written, there is no administrative unlock, an already-authenticated session is unaffected, and the counter clears itself once the window passes without further failures. The threshold SHALL sit far above a human typo rate and far below an online guessing budget.

The refusal produced by the account budget SHALL be equivalent in content to an ordinary failed login — the same HTTP status, the same rendered template and the same user-visible message for the same submitted inputs. Equivalence is defined over response content only. It explicitly **excludes** response timing, which already differs between existing cases because the password comparison runs only for an active account, and **excludes** per-response nondeterministic values such as a CSRF token or a session cookie. The remaining distinction SHALL exist only in the security log.

#### Scenario: Rate limit enforced on login
- **WHEN** a client submits more than 5 login attempts within one minute from the same IP
- **THEN** subsequent attempts SHALL receive HTTP 429

#### Scenario: Normal login not affected
- **WHEN** a client submits fewer than 5 login attempts within one minute and the target account's failure budget is unexhausted
- **THEN** login attempts SHALL proceed normally

#### Scenario: Rotating addresses cannot outrun the account budget
- **WHEN** failed login attempts for one existing account exceed the configured budget within its window, each arriving from a different client address
- **THEN** further attempts for that account SHALL be refused without the submitted password being compared

#### Scenario: A different account is unaffected
- **WHEN** one account's budget is exhausted
- **THEN** an attempt for any other account SHALL still be evaluated on its own counter, subject only to the address limit
- **AND** no input to the exhausted account's budget SHALL be able to consume another account's allowance

#### Scenario: An unknown username consumes no account budget
- **WHEN** login attempts are submitted for usernames that resolve to no account
- **THEN** no account budget SHALL be consumed or created for them
- **AND** an existing account's correct password SHALL still be accepted, however many such attempts were made, **while the address budget for the submitting client is unexhausted** — the retained 5/min address limit still applies to those attempts and answers 429 on its own terms

#### Scenario: The budget is bounded by the number of accounts
- **WHEN** attempts arrive for an unbounded number of distinct submitted usernames
- **THEN** the budget SHALL hold at most one counter per existing account that has recently failed, and SHALL NOT grow with the number of usernames seen

#### Scenario: The throttled refusal is not distinguishable by content
- **WHEN** a login attempt is refused by the account budget
- **THEN** its status, rendered template and user-visible message SHALL be identical to those of an ordinary failed login for the same inputs, and it SHALL NOT be a 429

#### Scenario: Success does not consume the budget
- **WHEN** a user signs in successfully
- **THEN** no failure SHALL be recorded against that account

#### Scenario: An authenticated session is unaffected by a flood
- **WHEN** an account's budget is exhausted and the owner of that account holds a valid panel session
- **THEN** that session SHALL continue to work and the owner SHALL NOT be signed out

#### Scenario: The budget expires without intervention
- **WHEN** the configured window passes with no further failed attempt for that account
- **THEN** attempts for it SHALL be evaluated normally again, with no administrative action required

### Requirement: Session fixation prevention
On successful login, the system SHALL clear the existing session data before populating it with the authenticated user's information. This prevents session fixation attacks where an attacker pre-sets a session cookie.

#### Scenario: Session rotated on login
- **WHEN** a user successfully authenticates via `POST /admin/auth/login`
- **THEN** the session is cleared before `user_id`, `is_admin`, and `username` are written

### Requirement: Secret key validation in all modes
The application SHALL reject `secret_key="changeme"` at startup regardless of whether multi-user mode is enabled. The error message MUST suggest using `secrets.token_hex(32)` to generate a strong key.

#### Scenario: Changeme rejected in single-user mode
- **WHEN** the application starts with `SECRET_KEY=changeme` and `MULTI_USER_MODE=false`
- **THEN** startup fails with a ValueError explaining that SECRET_KEY must be changed

#### Scenario: Strong key accepted
- **WHEN** the application starts with a random SECRET_KEY value
- **THEN** startup proceeds normally

### Requirement: OpenAI key masking
The settings page SHALL display only the last 4 characters of the OpenAI API key, prefixed with `***...`. Keys shorter than 8 characters SHALL display as `***`.

#### Scenario: Long key masked
- **WHEN** the settings page renders with an OpenAI API key of 51 characters
- **THEN** the displayed value is `***...` followed by the last 4 characters

#### Scenario: Short key fully masked
- **WHEN** the settings page renders with an OpenAI API key shorter than 8 characters
- **THEN** the displayed value is `***`

### Requirement: Request bodies outside `/mcp` and `/transfer` SHALL be bounded
The server SHALL answer HTTP 413 to a request whose body exceeds 64 KiB on `/register`, `/token` and `/revoke`, or 1 MiB on any other path outside `/mcp` and `/transfer/`, which keep their own limits. A declared `Content-Length` over the limit SHALL be refused without reading the body. Any other body SHALL be read only when the application asks for it, and SHALL be counted as it arrives. An undeclared body over the limit SHALL therefore be refused with 413 when the application reads it; a route that answers without reading SHALL NOT be affected by its size. A refusal SHALL produce exactly one response and no unhandled exception, whether the route propagates or catches the failed read. If the application has already begun its response, no 413 SHALL be sent. `GET`, `HEAD` and `OPTIONS` requests are exempt from this requirement and the next, because no route reads a body on them.

#### Scenario: A declared length over the limit
- **WHEN** a request to `/token` declares a `Content-Length` of 65,537
- **THEN** it SHALL be answered 413 and none of its body SHALL be read

#### Scenario: An undeclared body passes the limit
- **WHEN** a route such as `/token`, `/revoke`, `/register`, `/authorize`, `/admin/auth/login` or `/admin/auth/logout` reads a chunked body that passes its limit
- **THEN** the caller SHALL receive exactly one response, a 413, no further body SHALL be read, and no exception SHALL reach the server log

#### Scenario: A body at the limit
- **WHEN** a body of exactly the route's limit is sent
- **THEN** the route SHALL receive it whole

#### Scenario: An answer that needs no body does not wait for one
- **WHEN** a request is refused by the `/token` rate limiter or matches no route
- **THEN** the 429 or 404 SHALL be sent without reading the body

### Requirement: A multipart form SHALL be accepted only in UTF-8
Outside `/mcp` and `/transfer/`, the server SHALL answer HTTP 400, before any route runs and without reading the body, to a `multipart/form-data` request whose `Content-Type` carries a `charset` parameter that does not name UTF-8. An absent parameter and any alias or letter case of UTF-8 SHALL be accepted. The header SHALL be parsed by the parser the form reader itself uses, so a repeated, quoted or extended parameter cannot be read differently by the two. A urlencoded form SHALL be unaffected, because its reader ignores the parameter.

#### Scenario: A codec that yields lone surrogates or raises
- **WHEN** an anonymous multipart request to `/admin/auth/login`, `/admin/auth/logout`, `/authorize`, `/token` or `/revoke` names `utf-7`, `punycode` or `undefined` as its charset
- **THEN** it SHALL be answered 400 and no exception SHALL reach the server log

#### Scenario: A repeated parameter
- **WHEN** the header carries `charset=utf-8; charset=utf-7`
- **THEN** the request SHALL be refused, because the form reader uses the last one

### Requirement: A login name the database cannot hold SHALL be treated as an unknown user
`POST /admin/auth/login` SHALL answer a username that contains a NUL or a lone surrogate exactly as it answers an unknown username: the same status and page, and one `panel_login_failed` record with reason `unknown_user`. That value MUST NOT be sent to the database. The page and the record SHALL show U+FFFD in place of each such character.

#### Scenario: A NUL in the username
- **WHEN** a login is submitted with the username `max` followed by a NUL
- **THEN** the response SHALL be the 401 page of an unknown username, no statement SHALL carry the NUL, and the record SHALL carry reason `unknown_user` and no NUL

