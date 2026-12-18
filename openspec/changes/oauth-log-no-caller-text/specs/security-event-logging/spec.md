## MODIFIED Requirements

### Requirement: Structured log fields SHALL be allow-listed, typed, bounded, optional, and declared per event

The log formatter SHALL emit only a fixed set of field names declared in one module, each with a declared type and — for strings — a maximum length, and SHALL drop any field a call site passes that is not in that set or that the emitting event does not declare. Every field SHALL be optional: a record SHALL omit a field whose value the emitting path does not have, and absence SHALL be meaningful rather than an error. A value whose type does not match its declaration SHALL be **dropped**, never converted to another type, and the emitting call SHALL NOT raise; truncating an over-long string SHALL NOT count as a conversion. No **structured field** SHALL carry a password, a client secret, an authorization code, an access or refresh token, a PKCE verifier, a session cookie, a CSRF token, a request body, a query string, or a filesystem path. A value presented by a caller as a credential SHALL reach the log in exactly one form — a stable, non-reversible `token_tag` computed as a truncated SHA-256 digest by exactly one function in the codebase — and SHALL be **absent** rather than empty when no credential was presented. Provenance SHALL be carried by the field name and SHALL be a property of the event-field pair: an unsuffixed identifier field SHALL hold only a value read from a database row, a `_submitted`-suffixed field SHALL be the only place a caller-supplied identifier that did not resolve appears, a `_session`-suffixed field SHALL be the only place a value copied from the session cookie without a database read appears, and `key_id` SHALL name an API key row while `oauth_token_id` SHALL name an OAuth token row. Where one account can act on another's resource, the record SHALL distinguish **who acted** from **whom the record is about**: `actor_user_id` SHALL name the authenticated principal that caused the record and SHALL be present on every such surface even when the two are the same, while `user_id` SHALL name the account the record concerns. The names a call site may pass SHALL be disjoint from the names the formatter produces (the timestamp, level, logger, message and traceback) and from the emitter's own control keywords; a call site that passes a formatter-owned name SHALL have it dropped, and control keywords SHALL NOT be rendered as data. The record's message and traceback are not structured fields and are governed by the next requirement.

#### Scenario: An unknown field is dropped

- **WHEN** a call site logs with a field name outside the allow-list
- **THEN** the emitted record SHALL NOT contain that field and SHALL still contain the allow-listed fields and the message

#### Scenario: A field the event does not declare is dropped

- **WHEN** a call site passes an allow-listed field that the emitted event's declared set does not include
- **THEN** the record SHALL omit that field, and under the test suite's strict mode the call SHALL fail loudly instead

#### Scenario: A mistyped value is dropped, not converted

- **WHEN** a call site passes a non-integer value for an integer field
- **THEN** the record SHALL omit that field, SHALL NOT contain it as a string or any other type, SHALL still contain the event's other fields, and the call SHALL NOT raise

#### Scenario: A presented token appears only as a tag

- **WHEN** an unknown bearer token is presented to the MCP endpoint and to a transfer route
- **THEN** each refusal record SHALL carry a `token_tag` of the form `sha:` followed by eight hexadecimal characters, the tag SHALL be identical for identical tokens, and no record SHALL contain any substring of the presented token twelve characters or longer

#### Scenario: No tag is invented when nothing was presented

- **WHEN** a request carrying no credential is refused
- **THEN** the record SHALL have no `token_tag` field at all

#### Scenario: An unresolved identifier is still recorded, in a submitted field

- **WHEN** a login names a user that does not exist and a token request is refused before any client identity resolves, naming a client that does not exist
- **THEN** each record SHALL carry the submitted identifier in the correspondingly suffixed field — the login's username verbatim within its bound, and the token request's client identifier, when it does not begin with `https://`, only as its `submitted_tag` — and the unsuffixed field SHALL be absent from that record

#### Scenario: The same field name is resolved on the success path

- **WHEN** a login succeeds and a token exchange succeeds
- **THEN** each record SHALL carry the identifier in the unsuffixed field, read from the row the server loaded, and SHALL NOT carry the suffixed one

#### Scenario: A field the emitting path lacks is simply absent

- **WHEN** a refresh-token request is refused before any grant or client row resolves
- **THEN** the record SHALL carry its reason and, when the request supplied a client identifier that does not begin with `https://`, that identifier's `submitted_tag`, SHALL omit the grant and user fields, and SHALL NOT carry placeholder or empty values for them

#### Scenario: An administrator acting on another account is distinguishable

- **WHEN** an administrator revokes another user's OAuth grant from the panel
- **THEN** the record SHALL carry the administrator as the acting principal and the grant's owner as the account the record is about, as two separate fields; and **WHEN** the same family is revoked through the client-authenticated revocation endpoint, the record SHALL carry the owner and no acting principal

#### Scenario: A formatter-owned name cannot be forged by a call site

- **WHEN** a call site passes a timestamp, level, logger, message or traceback as a field
- **THEN** the emitted record SHALL carry the formatter's own value for it, not the call site's

#### Scenario: An OAuth credential is not recorded as an API key

- **WHEN** an authentication failure concerns an OAuth token row
- **THEN** the record SHALL carry `oauth_token_id` and SHALL NOT carry that value in `key_id`

#### Scenario: The allow-list cannot drift from the call sites

- **WHEN** the source tree is parsed and every structured logging call site is collected — both `extra=` on a logger call and the keyword arguments of the event emitter
- **THEN** every field name passed by any call site SHALL be present in the allow-list, and a call site that expands a field set dynamically instead of naming its fields SHALL fail the check


### Requirement: The new fields SHALL be allow-listed with declared types and bounds
`ALLOWED_FIELDS` SHALL declare `registration_kind` as a string of at most 8 characters, `cimd_ref` of at most 16, `resource_class` of at most 32, and `cimd_host` and `resource_host` of at most 253. `cimd_host`, `cimd_ref`, `resource_class` and `resource_host` SHALL be documented as server-derived values computed from a parsed request value, distinct from both a database-read identifier and a `_submitted` value, and none SHALL ever be a suppression subject. The existing bound on `client_id` SHALL be unchanged; `client_id_submitted` and `client_name_submitted` SHALL be bounded at 32 characters and SHALL carry only a `submitted_tag` value.

#### Scenario: The allow-list sweep covers the new fields
- **WHEN** the field allow-list AST sweep runs over `src/`
- **THEN** every emission of the new fields SHALL be in an event that declares it


## ADDED Requirements

### Requirement: Unresolved client identifiers and client names SHALL be logged only as a keyed submitted tag
The `client_id_submitted` and `client_name_submitted` fields SHALL carry only the value of one function, `submitted_tag`, and MUST NOT carry the caller's text or any part of it copied from the input. For a non-empty string, `submitted_tag` SHALL return `tag:` followed by the first 8 lowercase hexadecimal characters of HMAC-SHA256 over the value's UTF-8 encoding under a key derived from `SECRET_KEY` for this purpose only, then `/`, then the class `hex` when the value consists only of hexadecimal digits, `b64url` when it consists only of `A`–`Z`, `a`–`z`, `0`–`9`, `-` and `_`, and `text` otherwise, then `/` and the value's length in characters capped at 999999. For the empty string it SHALL return `empty/0`. For a non-string, or when no key can be derived, it SHALL return nothing, so that the field is absent, and it SHALL NOT raise. Identical values SHALL produce identical tags under the same `SECRET_KEY`. The shared helper that derives the OAuth submitted-client fields and the dynamic client registration record SHALL obtain the value from this function. The existing rules SHALL be unchanged: an `https://` client identifier is logged only as `cimd_host` and `cimd_ref`, a submitted identifier is not logged once a client row has resolved, and a request that supplied no identifier records no `client_id_submitted`.

#### Scenario: A pasted access token is not logged
- **WHEN** an `authorization_code` request to `/token` omits `code` and names as `client_id` a 64-character hexadecimal canary that matches no client, and the event's allowance is available
- **THEN** the `oauth_token_refused` record SHALL carry `client_id_submitted` equal to `submitted_tag` of the canary, which ends in `/hex/64`
- **AND** no field, message or rendered line of any record emitted for the request SHALL contain any 12-character substring of the canary

#### Scenario: Identical submitted values correlate
- **WHEN** two such `/token` requests name the same non-`https://` unknown `client_id`
- **THEN** both `oauth_token_refused` records SHALL carry the identical `client_id_submitted` tag

#### Scenario: The tag depends on the key
- **WHEN** `submitted_tag` is computed for the same value under two different `SECRET_KEY` values
- **THEN** the two digests SHALL differ, and neither SHALL equal the first 8 hexadecimal characters of the plain SHA-256 of the value

#### Scenario: A registered client name is tagged
- **WHEN** a dynamic client registration succeeds with `client_name` `Some Connector`
- **THEN** the `oauth_client_registered` record SHALL carry `client_name_submitted` matching `tag:<8 hex>/text/14` and SHALL NOT contain the string `Some Connector`

#### Scenario: The CIMD, absent and resolved branches are unchanged
- **WHEN** a refused `/token` request names an `https://` client identifier, or supplies no `client_id`, or is refused after its client row resolved
- **THEN** the record SHALL carry no `client_id_submitted`, and in the first case SHALL carry `cimd_ref`, and `cimd_host` whenever a canonical host can be derived from the identifier, as before

#### Scenario: An empty client_id is recorded as empty
- **WHEN** a `/revoke` request carries `client_id=` with an empty value and reaches the no-op outcome
- **THEN** the `oauth_revoke_noop` record SHALL carry `client_id_submitted` `empty/0`

### Requirement: A value that is not a submitted tag SHALL be dropped from a tag-only field
Both the security-event emitter and the log formatter SHALL drop a present `client_id_submitted` or `client_name_submitted` value whose whole string, before any truncation, does not match `^(?:tag:[0-9a-f]{8}/(?:hex|b64url|text)/[0-9]{1,6}|empty/0)$`, and the record SHALL otherwise be emitted unchanged; an absent value SHALL NOT be a violation. The emitter SHALL apply the check before the log record is created, so that the raw value never becomes an attribute of the record. Under strict mode the emitter SHALL raise its field error instead of dropping. A source check over both structured logging forms under `src/` — the emitter's keyword arguments and literal `extra` dictionaries on logger calls — SHALL fail when either field is given a value that is neither a call to `submitted_tag` nor an attribute of the shared submitted-client helper's result.

#### Scenario: A call site that forgets the helper loses the field
- **WHEN** a security event is emitted with strict mode explicitly off and `client_id_submitted` set to raw text
- **THEN** the record SHALL be emitted without a `client_id_submitted` field and no attribute of the log record SHALL hold the raw text

#### Scenario: Strict mode raises
- **WHEN** the same emission runs under strict mode
- **THEN** the emitter SHALL raise its field error naming the field

#### Scenario: The formatter drops raw text that bypassed the emitter
- **WHEN** a plain logger call passes `client_name_submitted` with raw text as an extra field
- **THEN** the formatted line SHALL contain no `client_name_submitted` field

#### Scenario: The source check covers a literal extra dictionary
- **WHEN** a module under `src/` passes `client_name_submitted` with any expression other than an approved one inside a literal `extra` dictionary
- **THEN** the source check SHALL fail and name the module and line

### Requirement: The route field SHALL be the template of the route the path matches, never the raw path
Every security record's `route` field SHALL hold the path template of the first effective application route, in registration order and including every route contributed by an included router with its prefix, whose path pattern matches the request path, with path parameters written as `{name}` and a mounted application written as its prefix followed by `/{path}`. A value that already equals a registered template or `{unrouted}` SHALL be kept unchanged, so that converting twice yields the same template. It SHALL hold `{unrouted}` when no route matches or when no route table has been registered in the process, and SHALL be absent when the passed value is not a string. The templates SHALL be derived from the running application's effective route enumeration after every route is mounted and SHALL NOT be maintained as a separate list. Neither registering the templates nor converting a value SHALL raise; an entry that cannot be used SHALL be skipped and counted, and a conversion error SHALL yield `{unrouted}`. The emitter SHALL convert the value before the log record is created and the formatter SHALL convert any `route` value it renders, so that no call site has to change. No suppression subject or allowance key SHALL be derived from `route`.

#### Scenario: A path parameter is not logged
- **WHEN** a non-admin's request to revoke API key 4 at `/admin/keys/4/revoke` is refused
- **THEN** the `panel_forbidden` record SHALL carry `route` `/admin/keys/{key_id}/revoke`

#### Scenario: Caller text in an unrouted path is not logged
- **WHEN** a security event is emitted, with the application's route table registered, for a request path under `/admin/` that matches no route and contains a 64-character hexadecimal segment
- **THEN** the record SHALL carry `route` `{unrouted}` and SHALL NOT contain that segment

#### Scenario: The MCP mount is one template
- **WHEN** a request to `/mcp/` with an unknown bearer token is refused
- **THEN** the `auth_failure` record SHALL carry `route` `/mcp/{path}`

#### Scenario: A parameterless path is unchanged
- **WHEN** a `/token` request is refused
- **THEN** every record that carries `route` for it SHALL carry `/token`

#### Scenario: The real application is covered in both modes
- **WHEN** the application is built with multi-user mode on and with it off and its templates are registered
- **THEN** no entry SHALL be skipped, `/token`, `/transfer/upload` and `/admin/keys/4/revoke` SHALL map to `/token`, `/transfer/upload` and `/admin/keys/{key_id}/revoke`, and every registered template's example path SHALL map back to that template

#### Scenario: A typed converter survives both conversions
- **WHEN** a route `/things/{id:int}` is registered and a record is emitted with `route` `/things/42`
- **THEN** both the record attribute and the rendered line SHALL carry `/things/{id}`

#### Scenario: A new route needs no logging change
- **WHEN** a route is added to any router included in the application
- **THEN** its template SHALL appear in `route` without any change to the logging module

### Requirement: The application access log SHALL NOT carry any query component
The query filter SHALL remove everything from the first `?` of the request target of every uvicorn HTTP access-log record and of every uvicorn WebSocket handshake record on the `uvicorn.error` logger (uvicorn's own handshake lines and the `websockets` library's DEBUG request line in both of its formats), for every path and with no list of parameter names, SHALL drop the `websockets` library's DEBUG request- and response-header lines on that logger, and SHALL leave every other record unchanged. It SHALL replace the filter that stripped the query only from the OIDC callback, and configuring logging more than once SHALL leave exactly one such filter on each of the two loggers.

#### Scenario: An arbitrary target loses its query
- **WHEN** uvicorn logs `GET /health?access_token=SECRET`
- **THEN** the rendered access line SHALL contain `/health` and SHALL NOT contain `SECRET` or `?`

#### Scenario: The OIDC callback is still covered
- **WHEN** uvicorn logs the OIDC callback with `?code=SECRET&state=SECRET`, under each spelling the callback filter covered before
- **THEN** the rendered access line SHALL NOT contain `SECRET`

#### Scenario: A WebSocket handshake loses its query
- **WHEN** uvicorn logs a refused WebSocket handshake to `/health?code=SECRET` with status 403, and an accepted one to `/x?code=SECRET`
- **THEN** neither rendered line SHALL contain `SECRET`, and other `uvicorn.error` records SHALL be unchanged

#### Scenario: A real upgrade at DEBUG logs no query and no header
- **WHEN** a WebSocket upgrade to `/health?code=SECRET` carrying `Authorization: Bearer TOKEN` is driven through uvicorn's HTTP protocol into each installed WebSocket implementation, with `uvicorn.error` at DEBUG
- **THEN** no record captured on that logger SHALL contain `SECRET` or `TOKEN`, no header line SHALL be emitted, and the request line SHALL still be logged with its path

#### Scenario: An encoded question mark in the path is not a query
- **WHEN** a request path contains a percent-encoded `?` and no query
- **THEN** the logged target SHALL keep `%3F` and the rest of the path

#### Scenario: A target without a query is untouched
- **WHEN** uvicorn logs `POST /token`
- **THEN** the rendered access line SHALL be byte-identical to the line produced without the filter

#### Scenario: Reconfiguration installs one filter
- **WHEN** logging is configured twice in one process
- **THEN** the `uvicorn.access` and `uvicorn.error` loggers SHALL each carry exactly one query filter and no OIDC-callback-only filter remains

### Requirement: Dynamic client registration SHALL refuse strings that cannot be encoded as UTF-8 before any database statement
The registration endpoint SHALL refuse a `client_name` that cannot be encoded as UTF-8 with the existing `invalid_client_metadata` 400 response, and a redirect URI that cannot be encoded as UTF-8 with the existing `invalid_redirect_uri` 400 response, each with one `oauth_client_registration_refused` record carrying the matching reason, before any database statement is issued, so that no driver error can carry the submitted text into a log. A `scope` that cannot be encoded as UTF-8 SHALL keep its existing `invalid_scope` 400 refusal, issued before any database statement.

#### Scenario: An unpaired surrogate in client_name
- **WHEN** a registration body carries a `client_name` made of a 64-character hexadecimal canary followed by an unpaired surrogate
- **THEN** the response SHALL be the `invalid_client_metadata` 400, no database statement SHALL be issued, and no log record or rendered line SHALL contain any 12-character substring of the canary

#### Scenario: An unpaired surrogate in a redirect URI
- **WHEN** a registration body carries a redirect URI containing an unpaired surrogate
- **THEN** the response SHALL be the `invalid_redirect_uri` 400 and no database statement SHALL be issued

#### Scenario: An unpaired surrogate in scope keeps its existing refusal
- **WHEN** an otherwise valid registration body carries `scope` `read` followed by an unpaired surrogate
- **THEN** the response SHALL be the existing `invalid_scope` 400 and no database statement SHALL be issued
