# security-event-logging Specification

## Purpose
Security-relevant refusals and facts are logged as catalogued events with a stable name, a policed field allow-list and a constant message, through one emitter and a flood suppressor, so operators can query them by name and no record carries secrets, note content or endpoint identity outside its declared fields.
## Requirements
### Requirement: Body outcome events are bounded and response neutral
The server SHALL emit one bounded generic event per terminal typed body outcome,
using only a closed reason/disposition, tool name and authenticated row identities.

#### Scenario: A body refusal is observed
- **WHEN** a tool returns a typed refusal or partial completion
- **THEN** the generic event SHALL be subject to the existing suppressor
- **AND** it SHALL include no note content, paths, credential material, hashes or exception prose

#### Scenario: Observation fails after publication
- **WHEN** generic outcome logging or usage-row insertion fails after a tool produced its result
- **THEN** the completed result SHALL still be returned without inventing a tool exception
- **AND** cancellation SHALL retain the existing propagation behavior

### Requirement: The application's log configuration SHALL take effect regardless of import order

The application SHALL configure the root logger from a single entry point (`configure_logging()`) that runs after the MCP SDK's `FastMCP` construction has installed its own handler, and that reconfiguration SHALL remove and close every root handler it did not install, install exactly one stream handler writing to **stderr**, and set the root level from configuration. It SHALL be idempotent, it SHALL be called from every process entry point (the FastAPI application and the stdio entry point), and it SHALL NOT remove, close or detach a handler owned by the in-process error buffer, in either call order. Each emitted record SHALL occupy exactly one physical line, including records carrying a traceback, and SHALL carry a UTC timestamp in ISO-8601 form with an explicit `Z` designator.

#### Scenario: Format applies in a real process

- **WHEN** a process imports the application module and emits a record carrying structured fields
- **THEN** the root logger SHALL have exactly one handler besides any error-buffer handler, the emitted line SHALL parse as a single structured record, its timestamp SHALL parse as UTC and end in `Z`, and the structured fields SHALL be present in it

#### Scenario: A traceback is one line, bounded, and still identifies the fault

- **WHEN** a record is emitted with exception information whose formatted traceback exceeds the configured budget
- **THEN** the record SHALL occupy one physical line, its traceback field SHALL contain a bounded head and tail separated by a marker naming the number of elided bytes, and the exception type line and the traceback's final line SHALL both be present

#### Scenario: A short traceback is not elided

- **WHEN** a record is emitted whose formatted traceback fits within the budget
- **THEN** the traceback field SHALL contain it in full with no elision marker

#### Scenario: The error buffer survives reconfiguration

- **WHEN** the error buffer's handler is attached and `configure_logging()` is then called
- **THEN** the handler SHALL still be attached to the root logger and a subsequently logged ERROR SHALL still appear in the buffer

#### Scenario: Reconfiguration is idempotent

- **WHEN** `configure_logging()` is called twice
- **THEN** the root logger SHALL still have exactly one stream handler and records SHALL be emitted once, not twice

#### Scenario: The stdio entry point never writes to stdout

- **WHEN** the stdio entry point configures logging and a record is emitted
- **THEN** the record SHALL be written to stderr and stdout SHALL carry only MCP protocol traffic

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

### Requirement: Messages and tracebacks MUST NOT carry credential material

A record's message SHALL be a developer-authored constant or format string, and it MAY interpolate operational context such as a vault-relative path exactly as existing messages do, but it MUST NOT interpolate a password, a client secret, an authorization code, an access or refresh token, a PKCE verifier, a session cookie or a CSRF token. The same prohibition SHALL apply to any value a call site places in an exception it logs. Compliance SHALL be verified against real request paths with two kinds of high-entropy value, not by inspection: **submitted** canaries planted in every credential position a caller controls, and **captured** secrets that the server itself generated and therefore cannot be planted.

#### Scenario: No submitted secret anywhere in the record

- **WHEN** the panel login, the OAuth token endpoint, the OAuth revocation endpoint, an MCP tool call and a transfer redemption are each exercised with a distinct 32-character random canary in every caller-controlled credential position — password, client secret, authorization code, refresh token, PKCE verifier, session cookie, CSRF token, MCP bearer token and transfer bearer token — and the whole log output is captured
- **THEN** no emitted record SHALL contain any canary value, nor any substring of one twelve characters or longer, in any field, message or traceback

#### Scenario: No server-generated secret anywhere in the record

- **WHEN** dynamic client registration, an authorization-code grant, a refresh rotation, API key creation and a transfer mint are each performed and the secrets **the server generated** are captured from their responses — the client secret, the authorization code, the access and refresh tokens, the `omcp_` key and the transfer token
- **THEN** no emitted record SHALL contain any of those values, nor any substring of one twelve characters or longer, in any field, message or traceback

#### Scenario: Operational context is still allowed

- **WHEN** an existing warning interpolates a vault-relative path into its message
- **THEN** the record SHALL be emitted unchanged and the check SHALL NOT fail on it

#### Scenario: No structured field carries part of a credential

- **WHEN** a read-only API key created through the key-creation endpoint is used to drive a write tool to its permission refusal, and the credential is bound into the request the way the authentication middleware binds one
- **THEN** the refusal record SHALL identify the credential by its row identifier only, and SHALL NOT contain the key, its stored prefix, or any substring of the key twelve characters or longer

#### Scenario: A failing database statement does not render its bound credential

- **WHEN** a statement that binds a credential hash — the API key lookup, an OAuth token lookup, the authorization-code exchange, dynamic client registration or the transfer admission — fails, and the resulting exception is carried into a record as a traceback
- **THEN** the record SHALL NOT contain the bound hash nor any substring of it twelve characters or longer, and a catalogue event emitted on a credential-bound write SHALL record the exception's class without a traceback

### Requirement: Every authentication outcome SHALL cause exactly one emission, with a reason code

The server SHALL attempt exactly one emission — never zero, never twice for one decision — for each of: panel login success, panel login failure, panel logout, first-administrator bootstrap and its refusals, an administrator's password reset of another account, OAuth authorization-code issuance, OAuth refresh-token rotation, every token-endpoint refusal, every `/authorize` refusal, consent granted, consent denied, dynamic client registration and its refusals, token revocation together with the number of tokens revoked, each revocation no-op the RFC requires the response to conceal, and every rate-limit rejection. A failure record SHALL carry a reason code distinguishing the cause. Whether a given attempt reaches the log sink is governed by the suppression requirement below, which applies to every level and accounts for what it withholds. **A record asserting that something succeeded SHALL be emitted only after the transaction that made it true has committed**, so that a failed commit leaves no record claiming otherwise; a revocation record SHALL further be emitted by the request handler itself, never by the shared helper that performs the revocation, so that every record carries the acting identity and request context. The externally visible response SHALL be unchanged by the presence of logging — in particular the panel login failure SHALL remain a single indistinguishable response across all of its causes, and the revocation endpoint SHALL remain non-disclosing.

#### Scenario: Login failure reasons are distinguished in the log only

- **WHEN** login is attempted with an unknown username, with an inactive user's correct password, and with a known user's wrong password
- **THEN** three emissions SHALL occur carrying distinct reason codes with the submitted username, and the three HTTP responses SHALL be identical in status and body

#### Scenario: Token issuance and refusal are attributable

- **WHEN** an authorization-code exchange succeeds and a second exchange fails PKCE verification
- **THEN** the first SHALL emit an issuance record carrying the client id, the user id, the grant id and the granted scope, and the second SHALL emit a refusal record carrying the client id and a reason naming the PKCE failure, with neither record carrying the code or the verifier

#### Scenario: A revocation no-op is recorded although the response conceals it

- **WHEN** a revocation request presents an unknown token value, and another presents a valid token with a mismatched client id
- **THEN** both responses SHALL remain HTTP 200 with an empty body, and each SHALL emit a record naming its no-op reason

#### Scenario: A rolled-back revocation leaves no record

- **WHEN** a revocation's transaction fails to commit after the family was updated in memory
- **THEN** no revocation record SHALL be emitted

#### Scenario: A failed commit leaves no success record

- **WHEN** the first-administrator bootstrap inserts its user and the commit then raises, and separately when a successful login's `last_login_at` commit raises
- **THEN** no success record SHALL be emitted for either, and the failure SHALL surface as it does today

#### Scenario: Rate-limit rejections are recorded centrally

- **WHEN** any rate-limited endpoint rejects a request with HTTP 429
- **THEN** exactly one emission SHALL occur carrying the route, the method, the client identity, the limit count and the window length, from the shared handler rather than from the route

#### Scenario: The client identity is the trusted one

- **WHEN** a request arrives from an untrusted peer carrying a forged `X-Forwarded-For` header
- **THEN** the record's client identity SHALL be the peer's own address and SHALL NOT be the forged header value

### Requirement: Every authorization refusal SHALL be recorded, and write-tool refusals SHALL also be marked in the usage log

The server SHALL emit one record for each authorization refusal: a write tool refused for a read-only credential, a transfer capability-token refusal, a panel permission refusal (including the duplicate ownership check on the REST key-revocation route), a CSRF validation failure, and the OAuth cross-user client refusal. The write-tool refusal SHALL be recorded at the single shared permission check so that every calling tool inherits it, and it SHALL additionally write the marker `permission_denied` into the call's `usage_logs` row. A transfer refusal SHALL carry a reason code, the redacted token tag where a token was presented, and the trusted client identity, and the response SHALL remain byte-identical across every refusal cause; the reason SHALL be derived after the refusal decision has been taken, by a read-only diagnosis that SHALL NOT alter which tokens are accepted, SHALL NOT be performed for a request that is not refused, and SHALL be performed only once a suppression permit for that record has been acquired — the permit's subject being the trusted client address, which is known before the diagnosis, rather than an identity the diagnosis itself would have to resolve. A panel or CSRF refusal SHALL carry the route, the method and the acting user id where a session resolves one.

#### Scenario: A refused write is distinguishable from a successful one

- **WHEN** a read-only credential calls a write tool
- **THEN** a warning record SHALL be emitted naming the tool and the actor, the call's `usage_logs` row SHALL carry the `permission_denied` marker, and the tool SHALL return its existing refusal message unchanged

#### Scenario: Every write tool inherits the marker

- **WHEN** each tool that requires write permission is called with a read-only credential
- **THEN** every one of those calls SHALL produce a `usage_logs` row carrying the `permission_denied` marker, with no per-tool code required to add it

#### Scenario: The transfer refusal stays uniform while the reasons separate

- **WHEN** a transfer endpoint is exercised with no credential, an unknown token, an expired token, a completed upload token, a token whose credential was revoked, and a token whose vault root was reassigned
- **THEN** every response SHALL be identical in status, headers and body, and six records SHALL be emitted carrying six distinct reason codes, of which the first SHALL carry no token tag

#### Scenario: Diagnosis costs nothing on the accepted or suppressed path

- **WHEN** a transfer redemption succeeds, and separately when a refusal's permit is denied because the source is already at its allowance
- **THEN** no diagnosis read SHALL be issued in either case, and the refused request SHALL still return its uniform response

#### Scenario: A refusal names the condition that caused it, not the one it collapses into

- **WHEN** a transfer redemption is refused because the capability owner's vault root is quarantined, or because this process has published no vault-root snapshot yet
- **THEN** the refusal record SHALL carry a reason naming that condition rather than the reassignment reason the underlying predicate collapses to, the two conditions SHALL be distinguishable from each other, and the response SHALL remain the same uniform not-found

#### Scenario: A filesystem that changes after admission is still recorded

- **WHEN** the vault root's filesystem is found to be unsupported by the re-probe that runs after the token has been admitted and the upload is in flight, rather than by the admission probe
- **THEN** the same unsupported-filesystem record SHALL be emitted as for the admission probe, and the response SHALL be the unchanged 503

#### Scenario: A failed claim cleanup changes neither the response nor the record

- **WHEN** a transfer upload is refused after its token has been claimed, and returning that claim to its pending state then fails
- **THEN** the response SHALL be the same uniform not-found the refusal already decided, the refusal record SHALL still be emitted, and the cleanup failure SHALL be recorded separately by exception class

#### Scenario: An unresolved token invents no identity

- **WHEN** a transfer refusal occurs on a branch where no token row resolved
- **THEN** the record SHALL carry the reason and, where a token was presented, the tag, and SHALL NOT carry a user id, a key id or an OAuth token id

### Requirement: An exception in a tool body SHALL be logged, recorded, and re-raised, and only a body failure SHALL be reported as one

The tool tracking decorator SHALL guard **only the invocation of the tool body** with `except Exception` — it SHALL NOT catch `BaseException`, and it SHALL NOT place a failure of the admission gates that precede the body, or of the parameter and usage-logging work that follows a completed body, in the same handler. On a body failure it SHALL log at ERROR with exception information, the tool name, the actor and the user id; SHALL write a best-effort `usage_logs` row carrying the marker `tool_exception`, the exception's class name and the measured duration; and SHALL then re-raise the original exception unchanged. The audit write SHALL report whether a row was written, a failure of it SHALL be logged and discarded, and a cancellation arriving during it SHALL NOT replace the tool's exception. A cancellation of the body SHALL pass through untouched.

#### Scenario: A raising tool leaves a record and a row

- **WHEN** a tracked tool body raises `RuntimeError`
- **THEN** exactly one ERROR record SHALL be emitted carrying the tool name, the exception class and a traceback; exactly one `usage_logs` row SHALL be written carrying `error` = `tool_exception`, the exception class name and a non-negative duration; and the caller SHALL receive the same error result it receives today

#### Scenario: A completed body is never reported as failed

- **WHEN** a tool body returns normally and the parameter-building, result-measuring or usage-logging work that follows it then raises
- **THEN** no `tool_exception` record SHALL be emitted, no row SHALL carry the `tool_exception` marker, **the caller SHALL receive the completed body's result**, and one warning record naming the failed telemetry work and its exception class SHALL be emitted instead

#### Scenario: Cancellation after the body still unwinds

- **WHEN** the enclosing task is cancelled while the post-body telemetry work runs
- **THEN** the cancellation SHALL propagate to the caller rather than be absorbed into a returned result, and no telemetry-failure record SHALL be emitted

#### Scenario: A pre-body failure is not a tool exception

- **WHEN** the quota admission gate raises before the tool body is invoked
- **THEN** the existing admission-failure record SHALL be emitted and re-raised, and no `tool_exception` record or marker SHALL be produced

#### Scenario: A failing audit write does not mask the tool exception

- **WHEN** a tracked tool body raises and the `usage_logs` write then fails
- **THEN** the original exception SHALL propagate unchanged to the caller and a warning record SHALL name the failed audit write

#### Scenario: Cancellation during the audit write preserves the original exception

- **WHEN** a tracked tool body raises and the enclosing task is cancelled while the audit row is being written
- **THEN** the caller SHALL receive the tool body's original exception, and a warning record SHALL name the interrupted audit write

#### Scenario: Cancellation of the body is not a tool exception

- **WHEN** a tracked tool call is cancelled, so that the body raises `asyncio.CancelledError`
- **THEN** no `tool_exception` record SHALL be emitted, no `usage_logs` row SHALL be written for that call, and the cancellation SHALL propagate unchanged

#### Scenario: The body's own markers do not survive an exception

- **WHEN** a tool body records a post-body marker and then raises
- **THEN** the written row's `error` value SHALL be `tool_exception` and the exception's class name SHALL be present

### Requirement: Every event SHALL pass exactly one allowance check, on a subject a caller cannot mint

The server SHALL bound the number of records that reach the log sink at **every level, informational records included**, per event and subject within a time window and per subject across all events, SHALL count what it withholds, and SHALL emit one summary record naming the event and the suppressed count. The allowance SHALL be checked **exactly once per emission attempt**: a caller SHALL acquire a permit for an event and subject, which charges the allowance, and the emitting call SHALL consume that permit **without performing a second check**, so that a caller that must do work to build its fields cannot be charged twice or escape the bound. The subject SHALL be computable before any work the permit gates, and SHALL be the authenticated user id when the request already resolved one and otherwise the trusted client address; a caller-supplied or caller-derived value — a token tag, a submitted username, a submitted client id — SHALL NOT be used as a subject, so that rotating credentials cannot mint fresh allowances. A summary SHALL be emitted when the next attempt for that key arrives after its window closed, **before any entry carrying a nonzero withheld count is evicted**, and for any outstanding count at shutdown; a summary SHALL carry the suppressed event's own level and SHALL NOT itself be suppressed or counted. Suppression state SHALL be bounded in size, SHALL fail open, SHALL never raise into a request path, and SHALL apply to log records only: a `usage_logs` row for a refused or failed tool call SHALL always be written, with one exception that is not suppression: a coalesced refusal row the database terminally rejects as data (`unstorable`, per `mcp-rate-limits`) is dropped and is accounted for, best-effort, by one `usage_refusal_row_dropped` emission attempt. **Every security, refusal or credential-outcome record that a caller can trigger repeatedly through a request SHALL be emitted through this mechanism**, including the events that exist today and are written directly to a logger; background and once-per-pass work — indexing, embedding, filesystem housekeeping and startup — SHALL remain outside it, so that suppression can never hide the operational errors the health page exists to show.

#### Scenario: An existing refusal event is bounded too

- **WHEN** a caller drives an existing caller-triggerable refusal — a tool call with no vault assignment, an over-quota tool call, an authentication failure, or a transfer publication refusal — far more times than the per-window limit
- **THEN** those records SHALL be bounded and accounted exactly as the new events are, and SHALL NOT reach the sink unbounded by way of a direct logger call

#### Scenario: A failing session-activity write is bounded

- **WHEN** the server's periodic session-activity write fails repeatedly for one signed-in browser, so that the interval which throttles that write never advances
- **THEN** the resulting records SHALL be bounded by the same allowance as every other event, keyed on the resolved user, SHALL carry the failing stage and the exception's class without its text, and the withheld count SHALL be stated

#### Scenario: Background work is not suppressed

- **WHEN** the indexer, the embed pass or filesystem housekeeping logs a warning or an error
- **THEN** that record SHALL reach the sink and the ring buffer without passing through suppression

#### Scenario: A refusal flood is bounded and accounted

- **WHEN** one subject triggers the same refusal event far more times than the per-window limit
- **THEN** at most the configured number of records SHALL reach the sink in that window, and one summary record SHALL name the event and the number withheld

#### Scenario: Rotating credentials do not mint allowances

- **WHEN** one client address presents a different unknown bearer token on every request, far more times than the per-window limit
- **THEN** the records SHALL be suppressed on that address's allowance, and the differing token tags SHALL NOT create a new allowance per token

#### Scenario: One subject cannot multiply its allowance across events

- **WHEN** one subject triggers many different refusal events in one window
- **THEN** the total number of its records reaching the sink SHALL be bounded by the per-subject cap

#### Scenario: Suppression does not hide other subjects

- **WHEN** one subject is being suppressed and a different subject triggers the same event
- **THEN** the second subject's record SHALL be emitted

#### Scenario: Outstanding counts are not lost at shutdown

- **WHEN** a window holds a nonzero suppressed count and the process shuts down before the next event for that key
- **THEN** a summary record SHALL be emitted during shutdown

#### Scenario: Outstanding counts are not lost to eviction

- **WHEN** the suppression state is at its size bound and an entry holding a nonzero withheld count is the one chosen for eviction
- **THEN** that entry's summary SHALL be emitted before it is evicted, so the withheld count is never lost

#### Scenario: An informational flood is bounded and accounted

- **WHEN** one subject drives an informational outcome — such as a replayed consent or a logout — far more times than the per-window limit on a route no rate limit covers
- **THEN** at most the configured number of informational records SHALL reach the sink in that window and one summary SHALL name the exact number withheld

#### Scenario: The allowance is charged once, not twice

- **WHEN** a call site acquires a permit and then emits with it
- **THEN** exactly one unit of that subject's allowance SHALL be consumed for that outcome, and the emitting call SHALL NOT re-evaluate the limit

#### Scenario: An acquired permit that is never spent is still charged

- **WHEN** a call site acquires a permit and then fails to emit
- **THEN** the allowance SHALL remain charged, so the failure direction is a quieter log rather than an unbounded one

#### Scenario: The audit row is never suppressed

- **WHEN** a read-only credential is refused a write tool more times than the per-window log limit
- **THEN** every one of those calls SHALL still write its `usage_logs` row carrying the `permission_denied` marker

#### Scenario: Suppression cannot break a request

- **WHEN** the suppressor's internal state raises for any reason
- **THEN** the record SHALL still be emitted and the request SHALL complete normally

### Requirement: A throttled login is recorded, and its subject is the client address
The server SHALL emit a bounded `panel_login_account_throttled` event whenever the per-account failed-login budget refuses an attempt, carrying only `client_ip`, `route`, `username_submitted`, `limit_count` and `window_seconds`. Its suppression subject SHALL be the trusted client address and never the submitted username, because a caller-supplied subject lets an attacker mint a fresh logging allowance for every value they rotate through.

No **response content** distinguishes the throttle from an ordinary failed login, so this record is the only place an operator can tell a password-guessing campaign from a user who forgot their password. The qualification matters: response *timing* does differ, because a throttled attempt skips the password comparison, and claiming the log is the sole distinction without saying so would overstate the guarantee.

#### Scenario: The throttle is recorded
- **WHEN** a login attempt is refused by the per-account budget
- **THEN** one `panel_login_account_throttled` record SHALL be emitted at warning level, naming the submitted username, the limit and the window

#### Scenario: The subject is the address
- **WHEN** attempts for many different submitted usernames arrive from one address and are throttled
- **THEN** every record SHALL share the address as its suppression subject, so the existing per-subject caps bound the total volume

#### Scenario: No credential material is written
- **WHEN** the record is emitted
- **THEN** it SHALL contain no password, no session identifier and no value outside its declared field list

### Requirement: The new event's submitted username is covered by the existing field bound
The `username_submitted` field of `panel_login_account_throttled` SHALL be declared in the formatter's field allow-list with the same 64-character bound the existing login events already carry, so that adding the event introduces no unbounded log field. This change SHALL NOT widen that bound.

The bound already exists and is applied centrally by the formatter, so a caller-supplied username of any length already renders truncated. The requirement records that the new event inherits it rather than bypassing it — a new event declared without a bound would be the one way to reintroduce the problem.

#### Scenario: The new event declares the bounded field
- **WHEN** the field allow-list is inspected for `username_submitted`
- **THEN** it SHALL declare the same 64-character string bound that the existing login events rely on

#### Scenario: An over-long submitted username is already truncated
- **WHEN** a login attempt for a username longer than that bound is throttled and recorded
- **THEN** the emitted `username_submitted` value SHALL be truncated to the declared bound

#### Scenario: The budget key needs no truncation
- **WHEN** the per-account budget records a failure
- **THEN** its key SHALL be the account's row identifier rather than the submitted text, so it is bounded by construction

### Requirement: A plaintext internal hop SHALL be recorded once per process start as a catalogued event
The server SHALL declare an `internal_transport_plaintext` event in the security event catalogue at WARNING level with exactly the fields `reason` and `outcome`, and SHALL emit it at most once per hop per process start. `reason` SHALL be `database`, `embedding` or `rerank`; `outcome` SHALL be the database mode that admitted the plaintext session (`prefer` or `disable`) or `override` for the embedding or rerank plaintext override. The record SHALL NOT carry a host, port, URL, DSN, username, file path or any other value outside its declared fields, and its message SHALL be a constant.

Startup records normally stay on the bare logger because the catalogue's suppressor exists to bound flood channels. This one is catalogued anyway: it is a standing security fact that operators query by name, it is emitted at most three times per start, and a catalogued event is the only log shape with a stable name and a policed field set.

#### Scenario: Catalogue entry
- **WHEN** the event catalogue and the documented event table are compared
- **THEN** both SHALL contain `internal_transport_plaintext` with the fields `reason` and `outcome` and no others

#### Scenario: Database hop
- **WHEN** the server starts under `DATABASE_SSL_MODE=prefer` and the session is unencrypted
- **THEN** exactly one record SHALL be emitted with `reason` `database` and `outcome` `prefer`

#### Scenario: No endpoint identity in the record
- **WHEN** the embedding hop's record is emitted for `OLLAMA_URL=http://ollama:11434`
- **THEN** the serialised record SHALL NOT contain `ollama`, `11434` or `http://`

#### Scenario: No reranker identity in the record
- **WHEN** the rerank hop's record is emitted for `RERANK_URL=http://gpu-host:8081/v1/rerank`
- **THEN** the serialised record SHALL carry `reason` `rerank` and SHALL NOT contain `gpu-host`, `8081` or `http://`

### Requirement: A throttled key creation SHALL be recorded with the authenticated actor as its subject

The server SHALL invoke the security-event emitter exactly once for `key_creation_throttled`, at warning level, for each request the key-creation budget refuses on either creation route; whether that record reaches the log sink SHALL remain subject to the global per-subject suppressor. The event SHALL carry only `actor_user_id`, `actor_username`, `client_ip`, `route`, `method`, `reason` (`account_budget` or `address_budget`), `limit_count` and `window_seconds`. These field names already carry bounds in the formatter's allow-list, and this requirement SHALL NOT add or widen any field bound. The suppression subject SHALL be the same exact account identity the budget's account counter keys on (the `users` row identifier, or one fixed identity for the single-user operator). It SHALL NOT fall back to the client address, which SHALL appear only as the `client_ip` field, and it SHALL never be derived from a request body value. A refusal by the active-key cap SHALL NOT emit this event, and a non-admin unlimited request SHALL be recorded as `panel_forbidden` and not as this event.

#### Scenario: A budget refusal is recorded
- **WHEN** a create request on either route is refused by the key-creation budget
- **THEN** the emitter SHALL be invoked exactly once for `key_creation_throttled`, naming the refusing counter in `reason`, together with the limit and the window

#### Scenario: Rotating addresses do not mint log allowance in single-user mode
- **WHEN** the single-user operator's create requests are refused by the budget from a different trusted client address each time
- **THEN** every refusal SHALL be charged to one fixed suppression subject, so the suppressor bounds the records exactly as it would for one address

#### Scenario: Nothing outside the allow-list is written
- **WHEN** the record is emitted for a form request whose body carries a key name
- **THEN** the record SHALL contain no key name, no key material, no CSRF token and no value outside its declared field list

#### Scenario: A cap refusal is not a security event
- **WHEN** a create request is refused by the active-key cap
- **THEN** no `key_creation_throttled` record SHALL be emitted

### Requirement: A dropped refusal row SHALL be recorded once, with the weight it carried
The server SHALL invoke the security-event emitter exactly once for `usage_refusal_row_dropped`, at warning level, each time the refusal coalescer drops a planned row whose write was `unstorable`. The record SHALL carry only `tool`, `reason` (the row's marker, `rate_limited` or `slot_timeout`), `count` (the row's `1 + suppressed`) and `user_id` when the row is attributed. Its suppression subject SHALL be the subject `usage_log_failed` uses for the same row. Whether the record reaches the sink SHALL remain subject to the global per-subject suppressor. These field names already carry bounds in the formatter's allow-list, and this requirement SHALL NOT add or widen a field bound. The record SHALL NOT carry the row's parameters, the exception's message or a traceback, because the driver's message quotes the bound parameters. A failure to emit SHALL NOT raise into the request path or the housekeeping tick. The event SHALL be catalogued in `EVENT_FIELDS` and in the architecture note's event table. The emission is a best-effort account of the dropped weight: a suppressed record's `count` is not summed by the suppressor's summary, and the record does not name the principal or scope, so it SHALL NOT be relied on for exact reconciliation of coalescer counts.

#### Scenario: A drop is recorded with its weight
- **WHEN** the coalescer drops an unstorable planned row that represented four refusals
- **THEN** exactly one `usage_refusal_row_dropped` emission SHALL occur, with `count` 4 and the row's tool and marker

#### Scenario: Nothing outside the allow-list is written
- **WHEN** the dropped row's parameters contain note content and a vault path
- **THEN** the record SHALL contain neither, and no field outside its declared four

#### Scenario: A requeued row is not a drop
- **WHEN** a planned row's write fails for a non-data reason and is requeued
- **THEN** no `usage_refusal_row_dropped` emission SHALL occur

### Requirement: The registration path SHALL be carried on the existing single-outcome events, with exactly one emission per registration and per approval
The server SHALL NOT add an event for the client registration path. `oauth_client_registered` SHALL carry `registration_kind` `dcr` on every successful Dynamic Client Registration, and `oauth_consent_granted` SHALL carry `registration_kind` (`dcr` or `cimd`) on every consent approval, plus, for a Client ID Metadata Document approval, `cimd_host`, `cimd_ref` and `outcome` (`created`, `refreshed` or `unchanged`). Each successful `/register` SHALL cause exactly one emission and each approval exactly one emission.

#### Scenario: A DCR registration emits once and names its path
- **WHEN** `/register` succeeds
- **THEN** exactly one security record SHALL be emitted for it, `oauth_client_registered`, carrying `registration_kind` `dcr`

#### Scenario: A CIMD approval emits once and names its path
- **WHEN** a user approves `client_id=https://claude.ai/oauth/claude-code-client-metadata` for the first time
- **THEN** exactly one security record SHALL be emitted for the approval, `oauth_consent_granted`, carrying `registration_kind` `cimd`, `outcome` `created` and `cimd_host` `claude.ai`

#### Scenario: Catalogue entries
- **WHEN** the event catalogue and the documented event table are compared
- **THEN** `oauth_client_registered` and `oauth_consent_granted` SHALL declare the added fields in both, and no `oauth_client_registration_path` event SHALL exist

### Requirement: A CIMD client identifier MUST NOT appear in any security record
Wherever a submitted `client_id` begins with `https://`, at `/authorize`, at `/token` for both grant types and at `/revoke`, the record SHALL carry `cimd_host` (the canonical host when the value parses, otherwise absent) and `cimd_ref` (the first 16 hexadecimal characters of SHA-256 over the full submitted value) and SHALL NOT carry `client_id_submitted`. The rule SHALL be applied by one shared helper used by every OAuth emission site that records a submitted client identifier.

#### Scenario: A token-endpoint mismatch does not log the URL
- **WHEN** a code is exchanged with `client_id=https://a.example/x` that does not match the code's client
- **THEN** the `oauth_token_refused` record SHALL carry `cimd_host` `a.example` and a 16-hex `cimd_ref`
- **AND** it SHALL NOT carry `client_id_submitted` or the string `https://a.example/x`

#### Scenario: Revocation follows the same rule
- **WHEN** `/revoke` names an `https://` client_id that does not match the token
- **THEN** the `oauth_revoke_noop` record SHALL carry `cimd_host` and `cimd_ref` and no `client_id_submitted`

### Requirement: A CIMD refusal SHALL be recorded once as an authorization refusal with a closed client_metadata reason
Every refusal at `/authorize` arising from Client ID Metadata Document handling SHALL emit exactly one `oauth_authorize_refused` record whose `reason` is `client_metadata.` followed by one of `internal_id_submitted`, `url_invalid`, `url_not_canonical`, `fetch_cooldown`, `fetch_budget_exhausted`, `fetch_busy`, `ssrf_refused`, `fetch_failed`, `fetch_timeout`, `http_status`, `too_large`, `content_encoded`, `not_json`, `client_id_mismatch`, `document_invalid`, `redirect_uris_invalid`, `auth_method_unsupported`, `secret_present`, `grant_types_invalid`, `scope_invalid`, `redirect_uri_mismatch` or `metadata_changed`. The record SHALL NOT carry a resolved address, SSRF error text, a response status line or any document content.

#### Scenario: An SSRF refusal does not leak the address
- **WHEN** a CIMD URL resolving to `10.0.0.5` is refused
- **THEN** one `oauth_authorize_refused` record SHALL carry `reason` `client_metadata.ssrf_refused`
- **AND** the serialised record SHALL NOT contain `10.0.0.5`

#### Scenario: The subject is the address, never the host
- **WHEN** CIMD refusals naming many distinct hosts arrive from one address
- **THEN** they SHALL share one suppression subject, the trusted client address

### Requirement: Every /authorize and /token terminal path SHALL carry the RFC 8707 resource classification
Every security record emitted while handling a `GET` or `POST /authorize` or a `/token` request SHALL carry `resource_class`, one of `absent`, `accepted_1`, `accepted_2`, `accepted_3`, `accepted_4`, `unexpected`, `unclassified_rate_limited` or `unclassified_malformed`, and SHALL carry `resource_host` only when the class is `unexpected`. This SHALL include at least `oauth_authorize_refused`, `oauth_consent_granted`, `oauth_consent_denied`, `oauth_cross_user_client_refused`, `oauth_token_issued`, `oauth_token_refreshed`, `oauth_token_refused`, `oauth_code_replay_detected`, `oauth_code_replay_revocation_failed`, `oauth_refresh_reuse_detected`, `oauth_refresh_reuse_revocation_failed`, `oauth_token_rotation_failed` and, for `/token`, `rate_limit_exceeded`. The client-vanished refusal at `POST /authorize` SHALL emit `oauth_authorize_refused` with reason `client_vanished`. The `/token` rate-limiter refusal SHALL be recorded by the existing `rate_limit_exceeded` record with all its required fields and `resource_class` `unclassified_rate_limited`, and no other record. A request whose terminal path has no required outcome event — a successful consent render, the multi-user login redirect, an unhandled exception, or a framework validation failure — SHALL emit exactly one `oauth_resource_classified` record at INFO carrying only `resource_class`, `route` and, when `unexpected`, `resource_host`, with the trusted address as its subject. `resource_host` SHALL be the value's host in ASCII form or the constant `<unparseable>`, and no record SHALL carry the value's scheme, path, query or fragment. The `/token` rate-limiter refusal MUST NOT read or parse the request body. A framework validation failure at `GET /authorize` SHALL be classified from the query string only. One at `POST /authorize` or `/token` SHALL carry `unclassified_malformed` and MUST NOT read the body. The later change that enforces `resource` MAY rely on exactly this evidence — no `unexpected` on any of these records for 14 consecutive days, with `unclassified_rate_limited` and `unclassified_malformed` excluded, because a rate-limited client's value is observed on its next admitted request and a malformed request never reached the authorization server — and on nothing weaker.

#### Scenario: Only the host is recorded
- **WHEN** `resource=https://other.example/x?token=abc` is sent to `/token`
- **THEN** the outcome record SHALL carry `resource_class` `unexpected` and `resource_host` `other.example` and SHALL NOT contain `token=abc`

#### Scenario: A replay detection is classified
- **WHEN** a replayed authorization code with `resource=https://other.example/` revokes its family
- **THEN** the `oauth_code_replay_detected` record SHALL carry `resource_class` `unexpected`

#### Scenario: A throttled token request is classified
- **WHEN** `/token` refuses a request by its rate limiter
- **THEN** exactly one record SHALL be emitted for it, `rate_limit_exceeded`, carrying its required fields and `resource_class` `unclassified_rate_limited` and no `resource_host`
- **AND** the request body SHALL NOT be read

#### Scenario: A vanished client is an authorization refusal
- **WHEN** an approval finds the client row deleted by the sweep
- **THEN** exactly one `oauth_authorize_refused` record SHALL be emitted with reason `client_vanished` and a `resource_class`

#### Scenario: A malformed consent request is classified from its query
- **WHEN** `GET /authorize?resource=https://other.example/mcp` omits a required parameter and fails framework validation
- **THEN** exactly one `oauth_resource_classified` record SHALL carry `resource_class` `unexpected` and `resource_host` `other.example`

#### Scenario: A malformed POST is unclassified without a body read
- **WHEN** `POST /authorize` fails framework validation
- **THEN** exactly one `oauth_resource_classified` record SHALL carry `resource_class` `unclassified_malformed`, and the body SHALL NOT be read

#### Scenario: The follow-up gate is computable from the records
- **WHEN** the emitted `/authorize` and `/token` records of a period are counted by `resource_class`
- **THEN** every request handled in the period SHALL be represented by at least one record, and every record SHALL fall in exactly one of the eight classes

### Requirement: The new fields SHALL be allow-listed with declared types and bounds
`ALLOWED_FIELDS` SHALL declare `registration_kind` as a string of at most 8 characters, `cimd_ref` of at most 16, `resource_class` of at most 32, and `cimd_host` and `resource_host` of at most 253. `cimd_host`, `cimd_ref`, `resource_class` and `resource_host` SHALL be documented as server-derived values computed from a parsed request value, distinct from both a database-read identifier and a `_submitted` value, and none SHALL ever be a suppression subject. The existing bound on `client_id` SHALL be unchanged; `client_id_submitted` and `client_name_submitted` SHALL be bounded at 32 characters and SHALL carry only a `submitted_tag` value.

#### Scenario: The allow-list sweep covers the new fields
- **WHEN** the field allow-list AST sweep runs over `src/`
- **THEN** every emission of the new fields SHALL be in an event that declares it

### Requirement: OIDC linking SHALL be recorded by catalogued events that carry no provider identity
The catalogue SHALL declare `panel_oidc_linked` (`user_id`, `username`, `client_ip`, `route`) emitted after a first-login bind commits, `panel_oidc_link_set` (`actor_user_id`, `user_id`, `username`, `mode`, `client_ip`, `route`, with `mode` `expect` or `bind`) and `panel_oidc_link_removed` (`actor_user_id`, `user_id`, `username`, `count`, `client_ip`, `route`) emitted after the admin action commits, and SHALL document each in the event table. No OIDC event SHALL carry a subject, issuer, email, group, code, token, ID token, state, nonce, verifier, client secret or exception text.

#### Scenario: First-login bind
- **WHEN** a pending user binds at first sign-in
- **THEN** exactly one `panel_oidc_linked` record is emitted, followed by `panel_login_succeeded`, and neither contains the subject or the email

#### Scenario: Admin sets an expectation
- **WHEN** an admin sets an expected email
- **THEN** one `panel_oidc_link_set` record with `mode` `expect` is emitted and it does not contain the email

### Requirement: OIDC refusal reasons SHALL be a closed set that never names the resolved user
`panel_oidc_refused` SHALL carry a `reason` from exactly `capacity`, `state`, `provider`, `token`, `entitlement`, `unlinked`, `email_unverified`, `link_conflict`, `account` and `session_mint`, and SHALL NOT carry `user_id` or `username` for any reason.

#### Scenario: Unverified email refusal
- **WHEN** a pending bind is refused because `email_verified` is not true
- **THEN** the record's reason is `email_unverified` and it has no `user_id`

#### Scenario: Retired reason
- **WHEN** the catalogue's documented reasons are compared with the emitting code
- **THEN** `mapping` appears in neither

### Requirement: Key-based CIMD client authentication SHALL be recorded with closed reasons and MUST NOT log assertion or key material
Every refusal caused by `private_key_jwt` document rules, JWKS resolution or assertion verification SHALL be recorded on the endpoint's existing refusal event with a closed reason, and on no new refusal event:
- at `/authorize`, `oauth_authorize_refused` with `client_metadata.` followed by `jwks_uri_invalid`, `jwks_uri_cross_origin`, `jwks_inline_refused`, `signing_alg_unsupported`, `auth_method_downgrade`, `jwks_fetch_failed`, `jwks_fetch_timeout`, `jwks_http_status`, `jwks_too_large`, `jwks_content_encoded`, `jwks_ssrf_refused`, `jwks_not_json`, `jwks_invalid`, `jwks_private_key` or `jwks_no_usable_key`;
- at `/token`, `oauth_token_refused` with `invalid_client.<sub>` on a live credential and `invalid_grant.spent_code_<sub>` on a spent code;
- at `/revoke`, `oauth_revoke_refused` with `reason` `<sub>`.

The assertion subs are `assertion_missing`, `secret_presented`, `assertion_unexpected`, `assertion_type_invalid`, `assertion_malformed`, `assertion_header_invalid`, `assertion_alg_invalid`, `assertion_kid_unknown`, `assertion_key_ambiguous`, `assertion_signature_invalid`, `assertion_claims_invalid`, `assertion_audience_invalid`, `assertion_expired`, `assertion_lifetime_exceeded`, `assertion_not_yet_valid`, `assertion_replayed` and `assertion_replay_cache_full`.

The server SHALL also emit one `oauth_client_jwks_refetched` record per actual JWKS refetch attempt, for either trigger, and none for a cooldown skip or a cache hit. It SHALL be INFO, or WARNING when the outcome is `failed`. Its declared fields are exactly `client_id` (the resolved row), `cimd_host`, `client_ip`, `trigger` (`kid_miss` or `stale`), `outcome` (`updated`, `kid_still_absent` or `failed`), `reason` (a `jwks_*` sub when failed) and `route`.

No record SHALL carry an assertion or any part of one, a `jti`, a `kid`, a key or JWKS member, an unverified `iss`, a `jwks_uri`, or an `https://` client identifier.

#### Scenario: An assertion failure names its check and nothing else
- **WHEN** a ChatGPT refresh is refused because the assertion's `aud` is wrong
- **THEN** one `oauth_token_refused` record SHALL carry `reason` `invalid_client.assertion_audience_invalid`, the row's `client_id` and `cimd_host` `chatgpt.com`
- **AND** the record SHALL NOT contain the assertion, its `jti`, its `kid` or any URL

#### Scenario: A refetch is recorded once
- **WHEN** a kid-miss or stale refetch replaces a row's snapshot
- **THEN** exactly one `oauth_client_jwks_refetched` record SHALL be emitted with `outcome` `updated`, and the request's own outcome event SHALL be emitted as usual

#### Scenario: A failed stale refetch is recorded and the request proceeds
- **WHEN** a stale refetch fails and the request then succeeds on the stored snapshot
- **THEN** exactly one `oauth_client_jwks_refetched` record SHALL be emitted with `trigger` `stale` and `outcome` `failed`, and the request's success event SHALL be emitted as usual

#### Scenario: Catalogue entries
- **WHEN** the event catalogue and the documented event table are compared
- **THEN** `oauth_client_jwks_refetched` SHALL be declared in both with the same fields, and the documented reason lists of `oauth_authorize_refused`, `oauth_token_refused` and `oauth_revoke_refused` SHALL include the added values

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

