# oauth-authorization-integrity Specification

## Purpose
The integrity rules of the OAuth authorization server: consent that revalidates the session, preselects least privilege and identifies the client it asks about; grant families and their revocation, scope changes and reuse detection; the registered scope as a ceiling; one client bound to one user; the panel showing what the middleware enforces; authorization-code replay, retention and lineage; the absolute grant lifetime; and the expiry of unused dynamic registrations.
## Requirements
### Requirement: OAuth consent revalidates the browser session

Both OAuth authorization display and approval SHALL resolve the session identity through the server's single session-validation implementation, which requires a live, unrevoked, unexpired session row **and** an active user whose `session_version` matches the signed session. Missing, deleted, inactive, revoked, expired, or version-mismatched identities MUST NOT mint an authorization code and SHALL have their session cleared.

A cookie that has been logged out, or that belonged to a session revoked by a password change, an administrator reset, a deactivation or a delete, SHALL therefore be unable to display or approve a consent request — not merely unable to reach the panel.

#### Scenario: Password reset invalidates consent session
- **WHEN** a user's password reset increments `session_version` after the browser cookie was issued
- **THEN** an OAuth authorization GET or approval POST using that cookie SHALL require authentication again
- **AND** no authorization code SHALL be minted

#### Scenario: User is deactivated before approval
- **WHEN** an authenticated user is deactivated before submitting OAuth approval
- **THEN** approval SHALL be rejected as unauthenticated
- **AND** no authorization code SHALL be minted

#### Scenario: A logged-out cookie cannot approve a grant
- **WHEN** a consent form is opened, the user logs out in another tab, and the form is then submitted with the pre-logout cookie
- **THEN** approval SHALL be rejected as unauthenticated
- **AND** no authorization code SHALL be minted

#### Scenario: A revoked session cannot open the consent screen
- **WHEN** an authorization GET is made with a cookie whose session row has been revoked
- **THEN** the request SHALL be redirected to the login form rather than rendering the consent screen

### Requirement: Consent preselects the least privilege
The OAuth consent screen SHALL render the read-only access option as the preselected (`checked`) option on every request, and SHALL NOT render any write-capable option preselected. The preselection MUST NOT depend on the `scope` query parameter, on the client's registered scope, or on any other client-supplied input. Granting write access MUST therefore require an affirmative selection by the user in addition to approving the request. The screen MUST also prevent the browser from restoring a previously selected access level in place of the markup default, so that the preselection holds on a repeat visit to the same authorization URL.

#### Scenario: Write-capable client requests readwrite
- **WHEN** a client registered for `readwrite` starts an authorization request with `scope=readwrite`
- **THEN** the consent screen renders the read-only option preselected
- **AND** the read + write option is rendered but not preselected
- **AND** approving without changing the selection submits the read-only scope

#### Scenario: Read request
- **WHEN** an authorization request asks for `scope=read`
- **THEN** the consent screen renders the read-only option preselected

#### Scenario: Scope parameter omitted
- **WHEN** an authorization request omits the `scope` query parameter entirely
- **THEN** the request is treated as a read request
- **AND** the consent screen renders the read-only option preselected

#### Scenario: Browser state restore cannot revive an earlier write selection
- **WHEN** the consent screen is rendered
- **THEN** the form and every access-level control opt out of browser autofill/state restoration
- **AND** revisiting the same authorization URL after previously selecting read + write renders the read-only option preselected

#### Scenario: No option other than read-only is preselected
- **WHEN** the consent screen is rendered for any valid authorization request
- **THEN** exactly one access-level option carries `checked`
- **AND** that option is the read-only option

### Requirement: Consent discloses the requested access level
The OAuth consent screen SHALL name the access level the client requested, so that a user whose grant will be narrower than the request sees the difference rather than receiving a silent downgrade. When the client requested write access it is not registered to hold, the screen SHALL state that write access is not available to that client. When the client is registered for write access, the screen SHALL state that read-only is preselected and that write is granted only if the user selects it.

#### Scenario: Readwrite request from a write-capable client is named
- **WHEN** a client registered for `readwrite` requests `scope=readwrite`
- **THEN** the consent screen states that the client is requesting read + write access
- **AND** it states that read only is preselected and read + write is granted only if selected

#### Scenario: The preselect explanation is only shown where there is a choice
- **WHEN** the client is not registered for `readwrite`, so no read + write option is offered
- **THEN** the consent screen does not state that read + write is granted only if selected

#### Scenario: Read request is named
- **WHEN** a client requests `scope=read`
- **THEN** the consent screen states that the client is requesting read only access

#### Scenario: Read-only client requesting write is told write is unavailable
- **WHEN** a client registered only for `read` requests `scope=readwrite`
- **THEN** the consent screen states that the client is requesting read + write access
- **AND** it states that read + write is not available to that client
- **AND** no read + write option is offered

#### Scenario: Write-capable client is not told write is unavailable
- **WHEN** a client registered for `readwrite` requests `scope=readwrite`
- **THEN** the consent screen does not state that write access is unavailable

### Requirement: Consent renders client-supplied text as text
The OAuth consent screen SHALL render every client-supplied value it displays — the client name in particular — as escaped text, never as markup. Client registration is unauthenticated, so a client-supplied string that reached the page as markup could contribute a form control, including a preselected one, that an unchanged approval would submit. A `scope` query parameter that is not a known scope token SHALL be rejected with `invalid_scope` before any consent screen is rendered.

#### Scenario: Hostile client name is escaped
- **WHEN** a registered client's name contains markup, quotes, or a complete `<input ... checked>` element
- **THEN** the consent screen renders that name as text
- **AND** the page still carries exactly one checked control, the read-only option
- **AND** no additional access-level control appears

#### Scenario: Malformed scope is rejected before rendering
- **WHEN** an authorization request carries a `scope` value containing a token outside the known scopes
- **THEN** the server responds `invalid_scope` with HTTP 400
- **AND** no consent screen, form, or access-level control is produced

### Requirement: Consent marks the selected access level visibly
The OAuth consent screen SHALL visually distinguish the currently selected access level beyond the native radio indicator. The styling that provides this MUST degrade gracefully where the browser does not support it, leaving the native radio indicator as the fallback signal, and MUST NOT be grouped with styling the screen depends on for legibility.

#### Scenario: Selected option is highlighted
- **WHEN** an access-level option is selected on the consent screen
- **THEN** that option's container is styled distinctly from the unselected options

#### Scenario: Unsupported browser keeps a working screen
- **WHEN** the browser cannot parse the selected-option selector
- **THEN** only the highlight rules are dropped
- **AND** every other consent-screen rule, including the native radio indicator styling, still applies

### Requirement: Every OAuth token belongs to exactly one grant family
Every `oauth_tokens` row SHALL carry a non-null `grant_id` identifying the consent event it descends from. Both tokens minted from a single `/authorize` approval MUST share one `grant_id`, every token pair produced by a later rotation MUST inherit the `grant_id` of the refresh token it rotated, and a `grant_id` MUST belong to exactly one `(client_id, user_id)` pair.

#### Scenario: One consent produces one family
- **WHEN** an authorization code is exchanged at the token endpoint
- **THEN** the issued access token and refresh token SHALL carry the same, freshly generated `grant_id`

#### Scenario: Rotation stays inside its family
- **WHEN** a refresh token is exchanged for a new token pair
- **THEN** both new tokens SHALL carry the `grant_id` of the refresh token that was presented
- **AND** no new `grant_id` SHALL be generated

#### Scenario: Pre-existing tokens are backfilled without merging users
- **WHEN** migration 014 runs against a database whose tokens predate `grant_id`
- **THEN** every row SHALL receive a `grant_id`, one per distinct `(client_id, user_id)` group, with NULL `user_id` treated as a single group
- **AND** no `grant_id` SHALL be shared by rows belonging to two different users
- **AND** all rows sharing a `(client_id, user_id)` pair SHALL share one `grant_id`

#### Scenario: Re-running the migration preserves existing families
- **WHEN** migration 014 executes again against a database whose rows already carry a `grant_id`
- **THEN** no existing `grant_id` value SHALL be changed

### Requirement: Revoking an OAuth grant revokes every live token in its family
Panel revocation and the RFC 7009 revocation endpoint SHALL mark every non-revoked token sharing the target's `grant_id` as revoked, in a single transaction, including access tokens that have not yet expired. Revocation MUST NOT be satisfiable by a subsequent refresh.

#### Scenario: Revoking through the access token kills the refresh token
- **WHEN** an operator revokes a grant from the control panel using its access token row
- **THEN** the paired refresh token SHALL also be marked revoked
- **AND** a later refresh presenting that refresh token SHALL be rejected with `invalid_grant`

#### Scenario: Revocation covers tokens minted by an earlier rotation
- **WHEN** a grant has rotated one or more times and older non-revoked tokens are still within their lifetime
- **THEN** revoking the grant SHALL mark every one of those tokens revoked

#### Scenario: The RFC 7009 endpoint is grant-scoped
- **WHEN** a client presents any token of a grant to `POST /revoke`
- **THEN** every non-revoked token in that grant SHALL be revoked
- **AND** the endpoint SHALL still respond HTTP 200

#### Scenario: A different grant is untouched
- **WHEN** a client has two grants and one of them is revoked
- **THEN** no token belonging to the other grant SHALL be modified

#### Scenario: Revocation is not lost to a concurrent rotation
- **WHEN** a revocation and a refresh of the same grant execute concurrently
- **THEN** both SHALL serialize on a transaction-scoped lock keyed by that `grant_id`, taken before either reads or writes any token row of the family
- **AND** the outcome SHALL be either a rejected refresh or a revocation that also covers the newly minted pair

### Requirement: A scope change applies to every live token in the grant family
A scope change made from the control panel SHALL be written to every non-revoked token sharing the target's `grant_id` in one transaction, and MUST NOT be reverted by a subsequent rotation. Revoked tokens MUST keep the scope they carried when they were revoked. The token id the request names identifies the grant only: whether there is anything to change SHALL be decided from the family's live tokens, read under the family's lock. A token SHALL count as live here by the status rule the panel shows. When every token is revoked, or every unrevoked token has expired or its grant is past its absolute deadline, no scope SHALL be written and the operator SHALL be told which of the two it is.

#### Scenario: Downgrading the access row also downgrades the refresh row
- **WHEN** an operator changes a grant's scope to `read` using its access token row
- **THEN** the paired refresh token's scope SHALL also become `read`

#### Scenario: A downgrade survives the next refresh
- **WHEN** the client refreshes after the grant was downgraded to `read`
- **THEN** the newly minted tokens SHALL NOT carry `readwrite`
- **AND** the token response's `scope` SHALL NOT contain `readwrite`

#### Scenario: Revoked rows keep their historical scope
- **WHEN** a grant containing a revoked token has its scope changed
- **THEN** the revoked token's scope SHALL be left unchanged

#### Scenario: The page was drawn before the client refreshed
- **WHEN** an operator submits a change to `read` with the id of a token that a refresh has since rotated away
- **THEN** every live token of the grant SHALL carry the new scope

#### Scenario: Nothing is left to change
- **WHEN** a scope change names a grant whose tokens are all revoked
- **THEN** no scope SHALL be written and the page SHALL say that the access is already revoked

#### Scenario: The grant has expired
- **WHEN** a scope change names a grant whose unrevoked tokens have all expired
- **THEN** no scope SHALL be written and the page SHALL say that the access has expired

#### Scenario: Only the access token has expired
- **WHEN** a scope change names a grant whose refresh token is still valid
- **THEN** the new scope SHALL be written, because the grant is live

### Requirement: No path may grant a scope above the client's registration
`OAuthClient.scope` SHALL cap every grant that client can hold, on every path that writes a token scope: consent approval, authorization-code exchange, panel scope changes, and refresh-token rotation. A request for a scope the client is not registered for MUST NOT result in that scope being written.

#### Scenario: The token endpoint clamps the code's scope
- **WHEN** an authorization code carrying `readwrite` is exchanged and its client is not registered for `readwrite`
- **THEN** the issued tokens SHALL NOT carry `readwrite`
- **AND** the token response's `scope` SHALL NOT contain `readwrite`

#### Scenario: The panel refuses to raise a read-only client
- **WHEN** an operator submits `readwrite` for a grant whose client is registered `read`
- **THEN** no token scope SHALL be modified
- **AND** the request SHALL not be committed

#### Scenario: The panel does not offer an unavailable option
- **WHEN** the OAuth page renders a client registered without `readwrite`
- **THEN** the scope control SHALL NOT contain a `readwrite` option

#### Scenario: Rotation re-clamps against the current registration
- **WHEN** a token carrying `readwrite` is rotated and its client's registered scope no longer includes `readwrite`
- **THEN** the newly minted tokens SHALL NOT carry `readwrite`

#### Scenario: A legitimate write grant is preserved
- **WHEN** a `readwrite` token is rotated and its client is registered for `readwrite`
- **THEN** the newly minted tokens SHALL still carry `readwrite`

### Requirement: An OAuth client bound to one user MUST NOT mint grants for another
In multi-user mode, `authorize_post` SHALL reject an approval when the client is already bound to a different user than the authenticated session identity, and MUST NOT mint an authorization code. The token endpoint SHALL re-check the same condition before exchanging a code. Single-user mode SHALL be unaffected.

#### Scenario: A code for a client another user has since claimed is not exchangeable
- **WHEN** an authorization code stamped with one user is presented and its client is now bound to a different user
- **THEN** the exchange SHALL be rejected with `invalid_grant`
- **AND** no token SHALL be minted
- **AND** the code SHALL NOT be marked used

#### Scenario: A second user cannot authorize someone else's client
- **WHEN** an authenticated user approves consent for a client whose `user_id` is a different user
- **THEN** the request SHALL be rejected with HTTP 403 and `error: access_denied`
- **AND** no authorization code SHALL be minted
- **AND** the client's existing `user_id` SHALL be left unchanged

#### Scenario: The first authorizer still claims an unbound client
- **WHEN** an authenticated user approves consent for a client whose `user_id` is null
- **THEN** the client SHALL be bound to that user and the authorization code SHALL be minted

#### Scenario: Single-user mode is unaffected
- **WHEN** the server runs in single-user mode and a consent approval is submitted
- **THEN** the approval SHALL proceed regardless of any `user_id` stored on the client

### Requirement: The OAuth panel SHALL show the status the middleware enforces
The OAuth page SHALL derive each grant's status from revocation, expiry, the grant family's absolute deadline and the owning user's `is_active`, using the same scope-membership helper the authentication middleware uses, and SHALL list revoked and expired tokens rather than omitting them. The page MUST present one revocation control and one scope control per grant, never one per token row.

#### Scenario: A deactivated owner's grant is not shown as active
- **WHEN** a token's owning user has `is_active = false`
- **THEN** the grant SHALL be badged "Owner inactive" and SHALL NOT be badged "Active"

#### Scenario: Revoked tokens remain visible
- **WHEN** a grant has been revoked
- **THEN** its token rows SHALL still be listed with a "Revoked" status
- **AND** no revocation or scope control SHALL be offered for that grant

#### Scenario: Periodic cleanup does not erase a revocation
- **WHEN** the periodic token cleanup runs after a grant has been revoked
- **THEN** a revoked token SHALL only be deleted once its `expires_at` is more than the retention window in the past
- **AND** a token revoked while still within its lifetime SHALL therefore remain listed for at least that window after it was revoked

#### Scenario: One grant, one set of controls
- **WHEN** a grant's access and refresh tokens are both live
- **THEN** the page SHALL render exactly one revocation control and exactly one scope control for that grant

#### Scenario: The displayed permission is membership-based
- **WHEN** a token's scope is `offline_access readwrite`
- **THEN** the scope control SHALL show `readwrite` as the selected value
- **AND** that value SHALL be derived by the route from the token's scope, not supplied to the template independently

#### Scenario: A grant past its absolute deadline is not shown as active
- **WHEN** a grant family is at or past its absolute deadline while one of its tokens is unrevoked and before its own `expires_at`
- **THEN** that token SHALL be shown as expired and the grant SHALL NOT be badged "Active"

### Requirement: Deleting an OAuth client preserves its usage attribution
Deleting an OAuth client from the control panel SHALL leave every `usage_logs` row that client produced attributed to it by name. The delete MUST remain a delete — the cascades that remove the client's tokens, authorization codes and any transfer capabilities minted under those tokens are the point of it and MUST be preserved — and MUST NOT be replaced by marking tokens revoked, which a surviving client row can defeat by refresh.

#### Scenario: History stays readable after the client is deleted
- **WHEN** an operator deletes an OAuth client and then opens the usage view
- **THEN** every row that client produced SHALL still name the client
- **AND** no such row SHALL render as an unknown actor

#### Scenario: The stop is still a real stop
- **WHEN** an OAuth client is deleted
- **THEN** its access and refresh tokens SHALL be removed
- **AND** any outstanding transfer capabilities minted under those tokens SHALL be removed
- **AND** the client SHALL NOT be able to obtain new tokens

### Requirement: The delete confirmation states what the delete actually does
The control panel's OAuth client Delete control SHALL describe the operation it performs — that the client's tokens are deleted, that outstanding transfer links minted under them stop working, and that usage history keeps its attribution — and SHALL NOT describe it as revoking the client's tokens.

#### Scenario: The confirmation no longer promises a revocation
- **WHEN** the OAuth clients page is rendered
- **THEN** the Delete control's confirmation SHALL NOT describe the action as revoking the client's tokens

#### Scenario: The confirmation names the consequences
- **WHEN** the OAuth clients page is rendered
- **THEN** the Delete control's confirmation SHALL state that the tokens are deleted, that transfer links minted under them stop working, and that usage history remains attributed to the client

### Requirement: The OAuth scope rejections SHALL be JSON and not content-sniffable
The three responses that reject a caller-supplied `scope` — at client registration, at the consent request, and at the consent submission — SHALL be served as `application/json` and SHALL carry `X-Content-Type-Options: nosniff`, and this MUST hold as a property of the application's response path rather than of any one handler remembering to set the header. Each of the three echoes the offending scope tokens out of the request and into its body, so a browser that could be talked into re-interpreting the body as some other content type would be re-interpreting a string the caller chose.

The scope is those three JSON error bodies, and deliberately no wider. Reflecting caller-supplied input is *not* what makes a response subject to this requirement: the successful consent screen reflects the client's registered name and the caller's own authorization parameters, and it is HTML on purpose — "Consent renders client-supplied text as text" in this capability is what governs it, by requiring the reflection be escaped rather than by requiring a media type. Nothing here may be read as requiring an OAuth response that reflects caller input to be JSON.

The header is set today, for these responses and all others, by the application-wide security-header middleware. This requirement exists because nothing pinned it: reordering the middleware stack, or moving the OAuth routes onto a sub-application with its own stack, would remove it silently. No source change is required to satisfy this requirement — a regression test is.

#### Scenario: Invalid scope at client registration

- **WHEN** a registration request supplies a scope containing an unrecognised token
- **THEN** the response SHALL be `application/json` carrying `X-Content-Type-Options: nosniff`
- **AND** the offending token SHALL appear only inside the JSON body

#### Scenario: Invalid scope on the consent request

- **WHEN** an authorization request supplies a scope containing an unrecognised token
- **THEN** the response SHALL be `application/json` carrying `X-Content-Type-Options: nosniff`

#### Scenario: Invalid scope on the consent submission

- **WHEN** a consent submission supplies a scope containing an unrecognised token
- **THEN** the response SHALL be `application/json` carrying `X-Content-Type-Options: nosniff`

#### Scenario: Successful JSON responses carry it too

- **WHEN** an OAuth endpoint returns a successful `application/json` response
- **THEN** it SHALL carry the same header, so a regression that stamps only error paths is still detected

#### Scenario: The consent screen stays HTML and still carries the header

- **WHEN** a valid authorization request renders the consent screen, reflecting the client's registered name and the caller's authorization parameters into an HTML body
- **THEN** the response SHALL carry `X-Content-Type-Options: nosniff`
- **AND** this requirement SHALL NOT require that response to be `application/json`

### Requirement: A replayed refresh token revokes its grant family

The token endpoint SHALL treat the presentation of a refresh token whose stored row exists but is revoked as evidence that the token leaked, and SHALL revoke every still-live token in that token's grant family — access and refresh alike, including any pair minted by the rotation that revoked the presented token — in the same transaction, before responding.

The row SHALL be identified by the presented token's hash and token type alone, and never narrowed by any client identifier the caller supplied: a replayed token presented under another client's identifier, or under one that matches no client, SHALL still revoke its family. The reuse decision SHALL be taken from the revocation flag on the row read under the grant-family lock, not inferred from a query returning no rows, so that no additional predicate can silently disable the detection. The caller-supplied client identifier SHALL be checked against the row *after* the reuse decision: a mismatch against a **live** refresh token SHALL remain a refusal that revokes nothing, so that knowing a client identifier is never a way to end another party's grant.

The detection SHALL fire on exactly one condition: the token hash names an existing refresh-token row and that row is revoked. A token hash that names no row SHALL revoke nothing, because no family is identified. A refresh token that has **expired but was never rotated or revoked** SHALL NOT be treated as reuse — expiry is a token reaching the end of its life, not a second party holding it — and SHALL leave the family untouched; a token that was rotated away and has *since* expired SHALL still be treated as reuse. A family in which no live token remains SHALL be left as it is, with nothing committed.

The revocation SHALL be performed while the transaction already holds the grant-family lock taken before the row was read, so that no rotation can insert a token into the family between the read that detected the reuse and the write that revokes it.

The response to a detected reuse SHALL be identical in error code, HTTP status, headers and body to the response given for a refresh token that names no row at all, so that a caller cannot learn from the response whether it named a live grant, whether anything was revoked, or that reuse detection exists. Every database operation on the detection path — the revocation, its commit, and any rollback — SHALL be guarded so that a failure in any of them still produces that same response rather than a server error. Response *timing* is outside this requirement: the detection path performs strictly more work and is measurably slower, and that residual is accepted and documented rather than equalized.

The server SHALL record one WARNING-level event identifying the detection (`oauth.refresh_reuse_detected`), the client, the grant and the grant's owner, and SHALL NOT record any token value or token hash. Those identifiers SHALL appear in the record's rendered message, not only in structured metadata, because the deployed log format emits the message alone. That event SHALL be recorded only where live tokens were revoked, so neither the unknown-token refusal nor a repeated replay against an already-dead family produces one. A failure while revoking SHALL be recorded with the failing exception's class name only — never its message, rendered statement, bound parameters, or traceback, any of which can carry the token hash.

#### Scenario: A replayed refresh token kills the family it names

- **WHEN** a refresh token is exchanged successfully and the same original refresh token is then presented again
- **THEN** the second exchange SHALL be rejected with `invalid_grant`
- **AND** no new token SHALL be minted
- **AND** every token in that grant family SHALL be revoked, including the access token the rotation deliberately left live

#### Scenario: The current refresh token of that family is refused afterwards

- **WHEN** the refresh token minted by the rotation is presented after the replay was detected
- **THEN** it SHALL be rejected with `invalid_grant`
- **AND** no live token SHALL remain in the family

#### Scenario: A replay under a different client identifier still revokes the family

- **WHEN** a rotated-away refresh token is presented together with a client identifier that is not the one its row carries
- **THEN** the request SHALL be rejected with `invalid_grant`
- **AND** every live token in that grant family SHALL still be revoked
- **AND** the reuse event SHALL still be recorded

#### Scenario: A live refresh token named with the wrong client identifier is refused intact

- **WHEN** a live refresh token is presented together with a client identifier other than the one its row carries
- **THEN** the request SHALL be rejected with `invalid_grant`
- **AND** no token SHALL be revoked and no new token SHALL be minted
- **AND** no reuse event SHALL be recorded

#### Scenario: An unknown refresh token revokes nothing

- **WHEN** a refresh token that matches no stored row is presented
- **THEN** the request SHALL be rejected with `invalid_grant`
- **AND** no token of any grant SHALL be revoked
- **AND** no reuse event SHALL be recorded

#### Scenario: An already-revoked family stays revoked and answers the same

- **WHEN** a refresh token of a family whose tokens are all already revoked is presented
- **THEN** the request SHALL be rejected with `invalid_grant` carrying the same response body as an unknown refresh token
- **AND** the family's tokens SHALL remain revoked with nothing further committed
- **AND** no reuse event SHALL be recorded

#### Scenario: An expired but never rotated refresh token is not reuse

- **WHEN** a refresh token that is past its expiry but has never been rotated or revoked is presented
- **THEN** the request SHALL be rejected without revoking any token in its family
- **AND** no reuse event SHALL be recorded

#### Scenario: An expired token that was rotated away is still reuse

- **WHEN** a refresh token that was rotated away and has since passed its expiry is presented
- **THEN** every live token in its grant family SHALL be revoked
- **AND** the request SHALL be rejected with `invalid_grant`

#### Scenario: The refusal does not disclose the detection

- **WHEN** a replayed refresh token and an unknown refresh token are each presented
- **THEN** the two responses SHALL carry the same error code, HTTP status, headers and body

#### Scenario: A failure while revoking changes neither the answer nor the secrecy of the token

- **WHEN** the revocation, its commit, or the rollback that follows a failed commit raises
- **THEN** the response SHALL still be `invalid_grant` with the same status and body
- **AND** the recorded failure SHALL name only the exception's class, carrying no statement text, bound parameters, traceback, or token hash

#### Scenario: The reuse event names the grant and no secret

- **WHEN** a replay revokes live tokens
- **THEN** exactly one WARNING event SHALL be recorded whose rendered message names the client, the grant, the grant's owner and how many tokens were revoked
- **AND** it SHALL NOT contain the presented refresh token, any other token value, or any token hash

### Requirement: The consent screen SHALL identify the client it is asking the user to trust

The authorization display SHALL show, for a registered client, alongside the application's self-declared name, the **host** of the redirect URI the authorization code would be delivered to, the client identifier the server assigned at registration, and the date the client registered. For a Client ID Metadata Document client it SHALL instead show the **host of the client identifier URL** as the application, the full client identifier URL, the redirect host, and the date this user first approved the client (or that this is the first approval), and SHALL NOT render the document's self-declared `client_name` on the consent screen.

The host SHALL be derived from the redirect URI's host component alone — never from its authority string — so that a URI embedding a familiar name in its userinfo (`https://claude.ai@evil.example/cb`) displays the host the code actually reaches. It SHALL be displayed lower-cased and in its ASCII form; a non-ASCII host SHALL be displayed in its punycode form and SHALL NOT be rendered decoded, because a decoded homograph host defeats the disclosure entirely. The client identifier URL's host SHALL be derived and displayed by the same rules.

All client-supplied values on the screen SHALL be rendered as text, and the host SHALL be presented in its own labelled element distinct from the application name, so that a name chosen to look like a host cannot be mistaken for one.

When every redirect URI the client can use is a loopback address, the screen SHALL additionally warn that the code is delivered to a program on this computer and that any local program can claim that address.

The approval handler already re-validates the submitted redirect URI against the client's registered list (or, for a CIMD client, the validated document through the same matching function) before minting anything, so the destination shown on display is the destination the code is delivered to.

#### Scenario: The redirect host is shown

- **WHEN** the consent screen is rendered for a client whose redirect URI is `https://example.test/cb`
- **THEN** the screen SHALL show `example.test` as the destination the authorization would be delivered to

#### Scenario: Userinfo cannot disguise the destination

- **WHEN** the consent screen is rendered for a redirect URI of the form `https://claude.ai@evil.example/cb`
- **THEN** the destination shown SHALL be `evil.example`

#### Scenario: A non-ASCII host is shown in punycode

- **WHEN** the consent screen is rendered for a client whose redirect host is not ASCII
- **THEN** the host SHALL be shown in its punycode form and SHALL NOT be shown decoded

#### Scenario: The client identifier and registration date are shown

- **WHEN** the consent screen is rendered for a registered client
- **THEN** it SHALL show the server-assigned client identifier and the date the client registered

#### Scenario: A hostile name cannot impersonate the host field

- **WHEN** a client registers a name containing markup or a host-like string
- **THEN** it SHALL be rendered as text in the name element only
- **AND** the destination element SHALL still show the redirect URI's host

#### Scenario: A CIMD client is identified by its document host

- **WHEN** the consent screen is rendered for `client_id=https://claude.ai/oauth/claude-code-client-metadata` whose document names itself `Totally Not Claude`
- **THEN** the application element SHALL show `claude.ai` and the client identifier element the full URL
- **AND** the text `Totally Not Claude` SHALL NOT appear on the page

#### Scenario: Loopback-only destinations carry the extra warning

- **WHEN** the consent screen is rendered for a CIMD client whose document lists only `http://localhost/callback` and `http://127.0.0.1/callback`
- **THEN** the loopback warning SHALL be present

### Requirement: The consent screen SHALL state unconditionally that clients register themselves and are not verified

Every rendering of the authorization screen SHALL carry a notice about what the server has and has not verified. For a registered client it SHALL say that the application registered itself with this server, that registration is open, and that the displayed name was chosen by the application and is not verified here. For a Client ID Metadata Document client it SHALL say that the application identified itself with a document published at the displayed host, that this server fetched that document, and that it does not verify who operates that host. The notice SHALL be shown regardless of whether the client's redirect host is recognised, because the server verifies no application's identity under any circumstances.

#### Scenario: The notice is present for an unrecognised client

- **WHEN** the consent screen is rendered for a client whose redirect host is not on the operator's list
- **THEN** the self-registration notice SHALL be present

#### Scenario: The notice is present for a recognised client

- **WHEN** the consent screen is rendered for a client whose redirect host is on the operator's list
- **THEN** the self-registration notice SHALL still be present

#### Scenario: The CIMD notice is present

- **WHEN** the consent screen is rendered for a CIMD client, recognised destination or not
- **THEN** the notice SHALL name the document host and state that its operator is not verified

### Requirement: An operator-configurable allow-list of redirect hosts SHALL drive a known-client badge, and everything else SHALL carry a warning

The server SHALL accept an operator-configured list of known connector redirect hosts, defaulting to the connector hosts this deployment serves. When a client's redirect host is on that list the consent screen SHALL show a badge; when it is not, the screen SHALL show a warning that names the host, states that the authorization code will be sent there, and advises refusing unless the user began the flow from that application.

Matching SHALL be case-insensitive **equality** of the redirect URI's host against a configured entry. It SHALL NOT be a suffix, prefix, substring or wildcard match: `evilclaude.ai` and `claude.ai.evil.example` SHALL NOT match an entry of `claude.ai`. Configuration SHALL reject entries containing wildcard, path, userinfo or whitespace characters, so an operator who writes a pattern is told it is unsupported rather than silently given an entry that matches nothing.

An empty list SHALL mean that every client is unrecognised, so clearing the setting produces warnings rather than badges. The badge SHALL be worded as a statement about the **destination** being one the operator listed, never as a statement that the application, its name, or its intent has been verified.

#### Scenario: An allow-listed host shows the badge

- **WHEN** the consent screen is rendered for a client whose redirect host equals a configured entry
- **THEN** the known-client badge SHALL be shown
- **AND** the unverified warning SHALL NOT be shown

#### Scenario: A self-registered client without an allow-listed host shows the warning

- **WHEN** the consent screen is rendered for a client whose redirect host is not a configured entry
- **THEN** the warning SHALL be shown and SHALL name that host
- **AND** the known-client badge SHALL NOT be shown

#### Scenario: A look-alike host does not earn the badge

- **WHEN** the consent screen is rendered for a redirect host that contains a configured entry as a prefix, suffix or substring without equalling it
- **THEN** the warning SHALL be shown

#### Scenario: An empty list means nothing is recognised

- **WHEN** the operator configures an empty list of known redirect hosts
- **THEN** every consent screen SHALL show the warning

#### Scenario: A pattern entry is rejected at configuration time

- **WHEN** the operator configures an entry containing a wildcard, a path separator, an at-sign or whitespace
- **THEN** configuration SHALL fail with a message saying patterns are not supported

### Requirement: Client registration SHALL require a redirect URI with a resolvable ASCII host

Dynamic client registration SHALL reject a redirect URI whose host component is empty, and SHALL reject one whose host cannot be converted to its ASCII (IDNA A-label) form; a host that converts SHALL be stored in that converted form. The existing requirements — HTTPS scheme, no fragment — are unchanged and are not sufficient on their own.

The current check accepts any non-empty authority, so `https://@/cb` registers: its authority is `"@"` and truthy while its host is empty, and the consent screen would then have no destination to disclose at all — defeating the identification requirement above at registration time rather than at display time. Normalising to the A-label at registration also ensures a host cannot be stored in two forms that render alike and compare differently.

Because rows registered before this requirement may hold an empty or non-ASCII host, the consent screen SHALL degrade safely rather than assume: a redirect URI whose host cannot be determined SHALL be shown as such, SHALL take the unverified-warning branch, and SHALL NOT be eligible for the known-client badge under any configuration.

#### Scenario: A redirect URI with no host is refused at registration

- **WHEN** a client registers with a redirect URI of the form `https://@/cb`
- **THEN** registration SHALL be refused as an invalid redirect URI

#### Scenario: A non-ASCII host is normalised at registration

- **WHEN** a client registers with a redirect URI whose host is not ASCII and does convert
- **THEN** registration SHALL succeed and the stored redirect URI's host SHALL be its ASCII form

#### Scenario: A host that cannot be converted is refused

- **WHEN** a client registers with a redirect URI whose host cannot be converted to an ASCII form
- **THEN** registration SHALL be refused as an invalid redirect URI

#### Scenario: A pre-existing hostless redirect never earns the badge

- **WHEN** the consent screen is rendered for a client registered before this requirement whose redirect URI has no determinable host
- **THEN** the destination SHALL be shown as undetermined
- **AND** the unverified warning SHALL be shown and the known-client badge SHALL NOT be

### Requirement: Unused dynamically registered OAuth clients expire
The maintenance job SHALL delete a dynamically registered OAuth client when it has never been used, holds no authorization code and no token of any state, and was registered longer ago than a configured age. `/register` is unauthenticated dynamic client registration, so nothing else bounds the table; today the cleanup job deletes codes and tokens and never touches a client row, and registrations accumulate without limit.

"Never been used" SHALL be read from a durable per-client marker stamped whenever an authorization code or a token is issued for that client, and MUST NOT be inferred from the absence of child rows alone: authorization codes and tokens are deleted seven days after they expire, so a client that was genuinely used, whose rows have aged out, becomes indistinguishable from one that never was. It MUST NOT be inferred from the client having no owner either, because a client authorized in single-user mode is never bound to a user.

The sweep SHALL act only on registrations whose entire history the marker covers. Every client that existed before the marker was introduced is stamped by the migration that introduced it, so an absent marker can only mean a registration made after that point and never used. A client whose evidence of use was purged before the marker existed SHALL therefore never be a candidate — it cannot be distinguished from a hand-configured confidential client, which dynamic registration does not re-provision, because registering again mints a different identifier and secret.

The age SHALL be configurable with a sane default, SHALL refuse a zero-day window, and SHALL be disable-able outright. Each pass SHALL log the number of clients it deleted, because a job that silently removes credentials cannot be audited.

#### Scenario: A never-used client older than the age is deleted
- **WHEN** the maintenance pass runs and finds a client with no recorded use, no code row, no token row, and a registration older than the configured age
- **THEN** that client SHALL be deleted

#### Scenario: A never-used client younger than the age is kept
- **WHEN** the same client is younger than the configured age
- **THEN** it SHALL NOT be deleted

#### Scenario: A client that has ever been used is kept
- **WHEN** a client carries a recorded use, however old, and holds no live token
- **THEN** it SHALL NOT be deleted, whatever its age

#### Scenario: A client holding a live token is kept
- **WHEN** a client has an unexpired, unrevoked access or refresh token
- **THEN** it SHALL NOT be deleted

#### Scenario: A client holding a revoked or expired token is kept while that row survives
- **WHEN** a client's only token rows are revoked or expired but have not yet been purged
- **THEN** the client SHALL NOT be deleted, so a deletion can never cascade away a token row the operator can still see

#### Scenario: A client with a pending authorization code is kept
- **WHEN** a client has an unused, unexpired authorization code
- **THEN** it SHALL NOT be deleted

#### Scenario: A registration predating the marker is never swept
- **WHEN** the sweep runs against a client that was registered before the use marker existed and holds no surviving code or token row
- **THEN** it SHALL NOT be deleted, whatever its age, because the migration stamped its marker rather than leaving it absent

#### Scenario: A client bound to a user is kept
- **WHEN** a client has been claimed by an authorizing user
- **THEN** it SHALL NOT be deleted, because a claimed client has by definition completed an authorization

#### Scenario: Expiry can be switched off
- **WHEN** the configured age is set to the disabled value
- **THEN** no client SHALL be deleted by this pass

#### Scenario: A zero-day window is refused
- **WHEN** the configured age is set to zero days
- **THEN** startup SHALL refuse the configuration rather than delete registrations as they are made

#### Scenario: The deletion is counted
- **WHEN** a pass deletes one or more clients
- **THEN** it SHALL log the number deleted

#### Scenario: Usage attribution survives the expiry
- **WHEN** a client is deleted by this pass and `usage_logs` rows reference tokens it owned
- **THEN** those rows SHALL keep their recorded actor kind, label and reference, exactly as they do when an operator deletes a client from the panel

### Requirement: The expiry sweep MUST NOT race an in-flight authorization
The sweep SHALL lock each candidate client row for update and re-evaluate every eligibility condition inside that lock before deleting, and an authorization that loses the race SHALL fail with an ordinary OAuth client error rather than a server error or a partially written grant. A single conditional delete is not sufficient: inserting an authorization code takes a foreign-key lock on the client row, but when the delete unblocks the database re-evaluates only the target row's own predicate and not the existence subquery, so the delete proceeds and cascades away the code that was just issued.

#### Scenario: An authorization commits first
- **WHEN** an authorization stamps the client's use marker and inserts its code while the sweep is evaluating that client
- **THEN** the sweep SHALL observe the stamped marker inside its lock and SHALL NOT delete the client
- **AND** the issued code SHALL survive

#### Scenario: The sweep commits first
- **WHEN** the sweep deletes a client while an authorization for it is in flight
- **THEN** the authorization SHALL fail with an OAuth client error, SHALL NOT raise an unhandled server error, and SHALL leave no code, token or grant behind

#### Scenario: A contended row is deferred, not forced
- **WHEN** a candidate row is already locked by another transaction
- **THEN** the sweep SHALL skip it and leave it for a later pass rather than waiting on it

#### Scenario: The sweep is bounded per pass
- **WHEN** a pass finds more candidates than its batch size
- **THEN** it SHALL delete at most one batch and leave the remainder for subsequent passes

### Requirement: A spent authorization code SHALL record the grant family its exchange issued
When the token endpoint exchanges an authorization code it SHALL record, on the code row and in the same transaction that marks the code used and inserts the tokens, the `grant_id` of the family it mints. A code spent before this record existed carries none and is treated as having no lineage.

#### Scenario: The first exchange records its lineage
- **WHEN** an authorization code is exchanged successfully
- **THEN** the code row SHALL be marked used and SHALL carry the `grant_id` shared by the issued access and refresh tokens

#### Scenario: A refused exchange records nothing
- **WHEN** an exchange is refused before minting (for example by a failed PKCE check)
- **THEN** the code row SHALL remain unused and SHALL carry no `grant_id`

### Requirement: A replayed authorization code SHALL revoke the grant family its first exchange issued, and only after full revalidation
The token endpoint SHALL resolve an authorization code by its hash alone — never narrowed by the code's used flag or by any client identifier the caller supplied — and, when the resolved code is already spent, SHALL revoke every still-live token in the grant family recorded on it, provided the request first passes every check a first exchange must pass: the caller's client identifier, where supplied, equals the code's; the client exists and authenticates by its registered method; the redirect URI equals the code's; and the PKCE verifier is well-formed and matches the code's challenge.

A replay that fails any of those checks SHALL be refused and SHALL revoke nothing, because revocation keyed on a code value alone would let anyone who observed a code end another party's grant. Such a refusal of a spent code SHALL be identical in error code, HTTP status, headers and body to the response for a code that names no row, so that a holder of the bare code cannot learn that it exists or was spent; the specific failed check SHALL appear only in the bounded refusal record. A code that is not yet spent SHALL keep the specific refusal responses and the check order it had before this change, including the code-expiry check preceding the redirect-URI and PKCE checks. For a spent code the code's expiry SHALL NOT be checked, so that a replay arriving after the code's ten-minute lifetime still revokes the family. A spent code with no recorded lineage SHALL be refused with nothing revoked.

The revocation SHALL be performed while holding the grant-family lock, so no rotation can insert a token into the family between the decision and the write. The response SHALL be identical in error code, HTTP status, headers and body to the response for a code that names no row, and every database operation on the replay path — the revocation, its commit and any rollback — SHALL be guarded so a failure still produces that response. Response timing is outside this requirement.

The server SHALL emit one WARNING-level event `oauth_code_replay_detected` carrying the client, grant, owner and number of tokens revoked, only when live tokens were revoked and only after the commit; a replay that revokes nothing SHALL produce the ordinary token-refusal record; a failure while revoking SHALL be recorded with the exception's class name only. No record SHALL carry a code, verifier, challenge or any hash.

#### Scenario: A valid replay revokes the issued family
- **WHEN** a code is exchanged successfully and the same code is presented again with the same client, redirect URI and PKCE verifier
- **THEN** the second request SHALL be rejected with `invalid_grant`
- **AND** every token of the family the first exchange issued SHALL be revoked, including its unexpired access token
- **AND** one `oauth_code_replay_detected` event SHALL be recorded

#### Scenario: A replay with a wrong verifier revokes nothing
- **WHEN** a spent code is presented with a PKCE verifier that does not match its challenge
- **THEN** the request SHALL be rejected with `invalid_grant`
- **AND** no token of the issued family SHALL be revoked
- **AND** no replay event SHALL be recorded

#### Scenario: A replay with a wrong redirect URI or client revokes nothing
- **WHEN** a spent code is presented with the correct verifier but a different redirect URI, a different client identifier, or a failing client secret for a confidential client
- **THEN** the request SHALL be refused and no token of the issued family SHALL be revoked

#### Scenario: A spent code's failed revalidation is indistinguishable from an unknown code
- **WHEN** a spent code is presented with a wrong or malformed PKCE verifier, a wrong or missing redirect URI, a client identifier other than the code's, or a failing or missing client secret for a confidential client
- **THEN** the response SHALL be identical in HTTP status, headers and body to the response for a code that names no row
- **AND** nothing SHALL be revoked
- **AND** the refusal record SHALL name the failed check and SHALL carry no code, verifier, secret or redirect URI

#### Scenario: A live code keeps its specific refusals
- **WHEN** a code that has not been spent is presented with a wrong PKCE verifier, a wrong redirect URI or a failing client secret
- **THEN** the response SHALL be the same specific refusal it was before this change
- **AND** an expired live code SHALL be refused as expired regardless of its redirect URI or verifier

#### Scenario: A replay after the code's expiry still revokes
- **WHEN** a spent code is replayed with valid client, redirect URI and verifier after the code's own expiry has passed
- **THEN** the issued family SHALL be revoked

#### Scenario: A concurrent double exchange leaves no live family
- **WHEN** two exchanges of one code with the same valid client, redirect URI and verifier are submitted concurrently
- **THEN** exactly one SHALL succeed and the other SHALL be rejected with `invalid_grant`
- **AND** after both complete, no token of the family the successful exchange issued SHALL be live

#### Scenario: The replay response does not disclose the detection
- **WHEN** a valid replay is rejected and, separately, a code that names no row is presented
- **THEN** both responses SHALL be identical in HTTP status, headers and body

#### Scenario: A spent code without lineage revokes nothing
- **WHEN** a spent code that carries no recorded `grant_id` is replayed with valid client, redirect URI and verifier
- **THEN** the request SHALL be rejected with `invalid_grant`, nothing SHALL be revoked and nothing committed

#### Scenario: A replay against an already-revoked family records no alarm
- **WHEN** a valid replay names a family with no live token left
- **THEN** the request SHALL be rejected with `invalid_grant` and no `oauth_code_replay_detected` event SHALL be recorded

### Requirement: Authorization codes SHALL be retained, spent or not, until seven days past their expiry
The maintenance pass SHALL delete an authorization code row only when its `expires_at` is more than seven days in the past, and MUST NOT delete a code because it is used. Since a code can only be spent before it expires, every spent code and its lineage SHALL remain available to replay detection for at least seven days after it was spent.

#### Scenario: A spent code survives the next maintenance pass
- **WHEN** the maintenance pass runs shortly after a code was exchanged
- **THEN** the spent code row SHALL NOT be deleted

#### Scenario: A spent code is deleted after the window
- **WHEN** the maintenance pass runs and a spent code's `expires_at` is more than seven days in the past
- **THEN** that code row SHALL be deleted

#### Scenario: Replay detection ends with the window
- **WHEN** a code is replayed after its row has been deleted by the maintenance pass
- **THEN** the request SHALL be refused as an unknown code and nothing SHALL be revoked

### Requirement: Every OAuth grant family SHALL carry an issuance time that rotation inherits and never resets
Every `oauth_tokens` row SHALL carry a non-null grant issuance time. Both tokens minted by an authorization-code exchange MUST carry the time of that exchange, and every token pair produced by a rotation MUST carry, unchanged, the issuance time of the refresh token it rotated, read under the grant-family lock. Every construction of a token row in application code MUST set the issuance time explicitly rather than relying on a database default.

#### Scenario: One exchange, one issuance time
- **WHEN** an authorization code is exchanged
- **THEN** the access and refresh tokens SHALL carry the same issuance time, equal to the exchange time

#### Scenario: Rotation does not restart the clock
- **WHEN** a refresh token is rotated several times
- **THEN** every token minted by those rotations SHALL carry the issuance time of the original exchange

#### Scenario: No mint site relies on the default
- **WHEN** the test suite inspects every token-row construction in `src/`
- **THEN** each SHALL pass the issuance time explicitly

### Requirement: Grant families SHALL expire absolutely at their issuance time plus the configured lifetime
A grant family's absolute deadline SHALL be its issuance time plus `OAUTH_GRANT_ABSOLUTE_LIFETIME_DAYS`, evaluated against the current setting. Every access and refresh token minted for a family MUST expire no later than that deadline, and the `expires_in` returned with an access token MUST state its clamped lifetime. Refresh-token reuse detection SHALL be decided first and is unchanged by this requirement: a presented refresh token whose row is already revoked (rotated away or revoked outright) SHALL revoke every live token in its family and receive the generic constant `invalid_grant` replay response, with no re-authorization description, whether or not the family is past its deadline. Only a live, unrevoked refresh token presented at or after the deadline, or with less than one second remaining, SHALL be refused with `invalid_grant` and a description asking the client to re-authorize; that refusal SHALL mint nothing and SHALL revoke nothing. The MCP authentication middleware SHALL refuse an access token whose family is at or past its deadline. Single-use rotation and family revocation SHALL be unchanged.

#### Scenario: Far from the deadline nothing is clamped
- **WHEN** a refresh is performed when more than 30 days remain before the family's deadline
- **THEN** the new access token SHALL expire one hour after the refresh, the new refresh token 30 days after it, and `expires_in` SHALL be 3600

#### Scenario: Near the deadline both tokens are clamped
- **WHEN** a refresh is performed two days before the family's deadline
- **THEN** the new refresh token SHALL expire exactly at the deadline
- **AND** the new access token SHALL expire one hour after the refresh

#### Scenario: Within the last hour the access token is clamped too
- **WHEN** a refresh is performed 30 minutes before the family's deadline
- **THEN** both new tokens SHALL expire at the deadline and `expires_in` SHALL equal the seconds remaining, rounded down

#### Scenario: At the deadline the client must re-authorize
- **WHEN** a live refresh token is presented at or after its family's deadline
- **THEN** the request SHALL be rejected with `invalid_grant`
- **AND** no token SHALL be minted and no token SHALL be revoked

#### Scenario: A shortened policy takes effect at the next request
- **WHEN** the configured lifetime is lowered so that a family is past its new deadline while it still holds an unexpired access token
- **THEN** that access token SHALL be refused by the MCP middleware with `invalid_token`
- **AND** a refresh of that family SHALL be rejected with `invalid_grant`

#### Scenario: Reuse detection survives the deadline
- **WHEN** a refresh token that was rotated away is presented after its family's deadline
- **THEN** every live token in the family SHALL be revoked and the request SHALL be rejected with `invalid_grant`
- **AND** the response SHALL be byte-identical to the unknown-token refusal, carrying no re-authorization description

#### Scenario: Concurrent refreshes near the deadline
- **WHEN** the same live refresh token is presented by two concurrent requests one day before the deadline
- **THEN** exactly one SHALL rotate, minting tokens that expire no later than the deadline
- **AND** the other SHALL be treated as reuse and leave no live token in the family

### Requirement: The absolute grant lifetime SHALL be configurable within bounds and MUST NOT be disable-able
`OAUTH_GRANT_ABSOLUTE_LIFETIME_DAYS` SHALL default to 90 and SHALL accept whole days from 1 to 365. Startup SHALL refuse zero, a value above 365, and every empty or "off" spelling (empty, `null`, `none`), because an absolute lifetime that one blank setting removes is the defect this requirement closes.

#### Scenario: The default applies
- **WHEN** the setting is not configured
- **THEN** the absolute lifetime SHALL be 90 days

#### Scenario: Out-of-range and off values are refused
- **WHEN** the setting is `0`, `366`, empty, `null` or `none`
- **THEN** settings construction SHALL fail naming the setting

#### Scenario: The bounds are accepted
- **WHEN** the setting is `1` or `365`
- **THEN** settings construction SHALL succeed with that value

### Requirement: The consent screen SHALL disclose the effective credential lifetimes
The `/authorize` consent page SHALL state, on every render, the access-token lifetime, that it is renewed by a refresh token valid for a stated period from its last renewal, the absolute period — counted from when the application first receives its tokens, i.e. the authorization-code exchange that follows approval, which is the family's `grant_issued_at` — at which renewal stops and the user must approve again, and that access can be revoked from the control panel. The page MUST NOT state that the period runs from approval. Each stated period SHALL be derived from the configured policy and SHALL NOT exceed it: the access lifetime is the lesser of one hour and the absolute lifetime, the refresh lifetime the lesser of 30 days and the absolute lifetime. The disclosure SHALL comply with the panel content security policy — no inline style attribute and no inline event handler.

#### Scenario: Default policy is disclosed
- **WHEN** the consent page renders under the default setting
- **THEN** it SHALL state a 1 hour access lifetime, a 30 day refresh lifetime and a 90 day absolute lifetime

#### Scenario: A short policy is not overstated
- **WHEN** the absolute lifetime is configured to 7 days
- **THEN** the page SHALL state a 7 day refresh lifetime and a 7 day absolute lifetime, and no period longer than 7 days

#### Scenario: The disclosed period is anchored to the exchange, not the approval
- **WHEN** a user approves consent and the client exchanges the resulting code several minutes later
- **THEN** the family's `grant_issued_at` SHALL equal the exchange time, not the approval time
- **AND** the family's deadline SHALL be the configured lifetime after the exchange

#### Scenario: The disclosure is CSP-clean
- **WHEN** the rendered consent page is inspected
- **THEN** it SHALL contain no `style=` attribute and no `on*=` event-handler attribute

### Requirement: Migration 029 SHALL start the absolute clock of every pre-existing grant family at migration time
Migration 029 SHALL set the issuance time of every `oauth_tokens` row that exists when it runs to the migration transaction's timestamp, one value for all rows, so that no pre-existing grant is past its deadline when the migration completes and every pre-existing family reaches its deadline the configured lifetime after the migration.

#### Scenario: Existing connectors keep working after the deploy
- **WHEN** a family that existed before the migration refreshes immediately after it
- **THEN** the refresh SHALL succeed and the new tokens SHALL carry the migration's timestamp as their issuance time

#### Scenario: Old families are not treated as expired
- **WHEN** a family whose first token was created more than 90 days before the migration is inspected after it
- **THEN** its issuance time SHALL be the migration's timestamp, not its original creation time

### Requirement: An OAuth form field that is not text SHALL count as missing
`/token` and `/revoke` SHALL treat any form field that arrives as a file part, or whose decoded value contains a lone surrogate, as a field that was not sent. `POST /authorize` SHALL do the same for `resource` and SHALL answer 422 when one of its declared fields arrives as a file part. No such field SHALL cause a 5xx response or an unhandled exception.

#### Scenario: A credential sent as a file
- **WHEN** `code`, `code_verifier` or `refresh_token` reaches `/token` as a file part
- **THEN** the response SHALL be the `invalid_request` 400 of a missing parameter

#### Scenario: A revocation token sent as a file
- **WHEN** `token` reaches `/revoke` as a file part
- **THEN** the response SHALL be the constant 200 of a missing token

### Requirement: A consent state that does not match SHALL be refused whatever characters it holds
`POST /authorize` SHALL answer the `invalid_state` 400 to any `state` that differs from the one in the signed cookie, characters outside ASCII included, and SHALL NOT raise an unhandled exception for it.

#### Scenario: A state outside ASCII
- **WHEN** a consent is posted with a valid state cookie and `state=%C3%A9`
- **THEN** the response SHALL be the `invalid_state` 400

### Requirement: The OAuth panel SHALL bound the never-approved clients it lists
`/admin/oauth` SHALL list every client in the viewer's scope that was ever approved, and at most the 20 newest that never were, that is, clients with no recorded use and no token. When it leaves some out it SHALL say so. The statements the page runs for never-approved clients SHALL be bounded by that cap, however many have registered.

#### Scenario: A flood of registrations
- **WHEN** thousands of clients have registered and none was approved
- **THEN** the page SHALL list the 20 newest of them and every approved client, SHALL state that older registrations are not listed, and SHALL run no more statements than when the cap is just exceeded

