# OAuth: grant families, consent, scope

> Read before touching `src/oauth/`, the consent page, or anything that mints, rotates or revokes a token.

## In short: decisions not to undo

- API keys use `omcp_` prefix, stored as SHA-256 hashes
- **Unused dynamically registered OAuth clients expire** (#194).
  `oauth_clients.last_used_at` is stamped by consent approval, code exchange
  and refresh; migration 025 stamped every pre-existing row, so **NULL means
  "registered after 025 and never used"** and nothing registered before 025 is
  ever swept. The periodic cleanup deletes NULL-marked, unclaimed clients older
  than `OAUTH_CLIENT_UNUSED_EXPIRY_DAYS` (30; `null` disables, `0` is refused)
  with no child rows, via `FOR UPDATE SKIP LOCKED` and a re-check *inside* the
  lock — a single `DELETE … WHERE NOT EXISTS` cascades away a just-issued code
  under READ COMMITTED.
- **OAuth grants expire absolutely, and a replayed code revokes its family**
  (#325, #326, migration 029). `oauth_tokens.grant_issued_at` is set at the
  code exchange and inherited verbatim by every rotation, like `grant_id`;
  the deadline is that plus `OAUTH_GRANT_ABSOLUTE_LIFETIME_DAYS` (90, 1–365,
  **not disable-able**), derived from the *current* setting and enforced at
  both mint sites (clamped), the refresh (a live token past it: `invalid_grant`,
  nothing revoked; a rotated-away one is still #182 reuse), the middleware, the
  panel and the transfer credential predicate. Every `OAuthToken(` in `src/`
  passes `grant_issued_at=` (AST guard, Core inserts too; the server default
  is only for a rolling deploy). A spent code keeps its `grant_id` lineage and
  is retained 7 days past expiry; its replay revokes the family **only after
  full revalidation** (client, redirect URI, PKCE), with a response identical
  to an unknown code — and so does **every failed revalidation of a spent
  code** (reason only in the log). A live code keeps its specific refusals
  and the pre-#325 check order (expiry first).
- **OAuth Client ID Metadata Documents, DCR as the fallback** (#357, #420,
  migrations 036/038). An `https://` `client_id` at `/authorize` is fetched through
  `transfer.fetch_url_guarded` (no redirects, 10 s, 64 KiB, the SSRF deny list,
  pinned). Admission: cache, then **join an in-progress fetch before any
  charge**, a 30 s failure cooldown, the failed-auth salted 4,096-slot table
  (`OAUTH_CIMD_FETCHES_PER_ADDRESS_PER_MINUTE`, 10), 1 in flight per slot and
  8 per process. The URL must be canonical with **no `?`/`#`**, and the
  document's `client_id` byte-equal to it. One synthetic `oauth_clients` row
  per (URL, user), `cimd_` + HMAC under a `SECRET_KEY`-derived key, written
  only by an approve. The consent POST is pinned to the **authorization hash**
  (client_id, sorted redirect URIs, scope; never `client_name`). **The
  `cimd_` id is never caller input, and where it is refused differs by
  endpoint.** At `/authorize` it is refused before any lookup. At `/token`
  the credential and the unchanged #182/#325/#326 processing run first,
  then it is refused. At `/revoke` it is a concealed 200 (`{}`). `/token` and
  `/revoke` never fetch **the document**. **`private_key_jwt` is CIMD-only**
  (#420; `/register` still refuses it): the declared method is honoured, never
  downgraded; the document needs a same-origin `jwks_uri`, no inline `jwks`,
  an optional RS256/PS256/ES256 pin; `/authorize` fetches the JWKS with its
  own cache and a **second** per-address charge; the approve stores a
  normalised snapshot with its **origin** fetch time (038's four columns and
  three CHECKs), and a `private_key_jwt` row never becomes `none` — refused
  under `FOR UPDATE` *and* by the conflict update's `WHERE` (two first
  approvals race; L10 owner-accepted) — nor moves its snapshot backwards.
  `src/oauth/client_assertion.py` verifies the assertion at the one
  `_client_authenticated` position (one key, one alg; `jku`/`jwk`/`x5*`/`crit`
  refused; `aud` = issuer or `/token`, single-valued; zero `exp` leeway, 300 s
  life; `jti` single-use per client URL, a full cache refuses). A failed
  assertion never revokes; #182 reuse is unchanged (L7 owner-accepted). The
  JWKS refetch (kid miss, or snapshot > 24 h; 60 s cooldown per URI; a failed
  stale refetch falls back to the stored snapshot) runs only in a pre-phase,
  for an eligible credential, **before the main session, with no lock across
  the hop**, decides no response, and runs while CIMD is disabled. Consent shows the document's host and URL, never its
  `client_name`. Loopback redirects match on any port for CIMD only. `iss` is
  on every authorization redirect. RFC 8707 `resource` is **classified, never
  refused** (`resource_class` on every record; `invalid_target` waits for a
  14-day gate). CIMD rows with no code or token are swept after the #194
  age, whoever owns them.

## OAuth grant families

A `/authorize` approval is **one grant**; the token endpoint mints an
access/refresh pair from it and every rotation mints another pair.
`oauth_tokens.grant_id` (migration 014, NOT NULL, indexed) is what ties them
together, and it is the *only* way a family is ever resolved — the decision in
#64 was explicit that a second "find the family" path is how the bug comes
back. `src/oauth/grants.py` owns the primitives.

Why it exists: without it the panel could only offer per-row controls, and both
were near no-ops. Revoking the access row left the refresh token to mint a
fresh, identically-scoped pair on the client's next 401 retry (access tokens
live one hour). Downgrading the access row silently reverted, because
`_handle_refresh` copies the **refresh** token's scope. The revoked row then
vanished from the page, so the operator saw a blank space that read as success.

- **Invariant: one `grant_id` ⇒ one `(client_id, user_id)`.** Established at
  every write site and by 014's group key. Family writes therefore do **not**
  re-filter by `user_id` — under a broken invariant that predicate would turn a
  complete revocation into a partial one, which is the failure the whole thing
  exists to remove. `_assert_oauth_token_owner` still guards the token the
  operator names, and because a family cannot span users that covers it.
- **`lock_grant` is correctness, not tuning.** Under READ COMMITTED an
  `UPDATE … WHERE grant_id = :g` takes its snapshot at statement start, so rows
  a concurrent `_handle_refresh` *inserts* afterwards are invisible to it: the
  panel reports "revoked" and the client keeps the pair it just rotated into.
  Row locks cannot close that — the rows do not exist yet. Both sides take
  `pg_advisory_xact_lock` on the grant **before** touching any family row, so
  the order is total and nothing deadlocks; `_handle_refresh` does one unlocked
  `grant_id` lookup first because it cannot lock what it has not identified.
- **Revocation kills in-flight access tokens; rotation does not.** Letting the
  replaced access token run to its expiry is right for rotation and wrong for
  revocation — an hour of surviving write access after the operator clicked
  Revoke is exactly the defect.
- **A replayed refresh token revokes the family (#182).** Rotation is only
  half of ASVS V10.4.5. After a rotation exactly one party can hold the
  current refresh token, so a *second* presentation of one that was already
  rotated away means two parties hold the same credential — and the
  production clients register `token_endpoint_auth_method: none`, where
  possession is the entire credential. Without reuse detection the thief who
  redeems first keeps an identically-scoped, silently-renewing pair for the
  30-day sliding window while the legitimate client sees `invalid_grant` and
  quietly re-authorizes; the theft signal RFC 6819 §5.2.1.1 defines is thrown
  away. `_handle_refresh` therefore re-reads the row under the family lock and
  calls `revoke_grant_family` when that row's `revoked` flag is set.
  - **The evidence is the token hash, never the caller's `client_id`.** Both
    lookups used to append `client_id` when the caller supplied one, so a
    thief replaying the stolen token under *any other* `client_id` — or a
    garbage one — made the row look unknown, and the live family survived the
    very replay that proved the token had leaked. The lookup therefore filters
    on token hash and type alone. The caller's claimed identity is checked
    against the row afterwards, on the rotation path: a mismatch on a **live**
    token is the refusal it has always been and revokes nothing (a confused
    client must not be able to end someone's grant by guessing a `client_id`).
  - **The reuse decision reads the flag, it does not infer it.** An empty
    result set means "no row matched *some* predicate"; only `row.revoked`
    means "rotated away". Inferring the flag from emptiness is what let an
    unrelated predicate silently disable the whole detection.
  - **Reading a flag in Python makes `populate_existing` load-bearing.** A
    `SELECT … FOR UPDATE` whose row is already in the session's identity map
    hands back the *loaded* object with its pre-lock attribute values —
    SQLAlchemy does not overwrite them unless told to. The old shape was
    immune by accident (the `revoked` predicate lived in the WHERE clause, so
    the database decided); reading the attribute is not. The locked re-read
    therefore sets `execution_options(populate_existing=True)`, and the
    family lookup before the lock selects the `grant_id` **column**, not the
    entity, so it never populates the identity map to begin with.
  - **The lock is what makes it correct, not an optimization.** The grant lock
    is held from before the authoritative re-read, so nothing can rotate a new
    pair into the family between that read and this UPDATE. "Every live token"
    cannot be stale. `revoke_grant_family` re-takes the same
    transaction-scoped advisory lock, which is re-entrant.
  - **The response is constant in status, headers and body.** The reuse path
    returns the byte-identical `invalid_grant` body, the same 400, and the
    same headers as the not-found refusal — the caller must not learn whether
    it named a live family, whether anything died, or that detection exists.
    That is also why *every* database call on this path is guarded, rollbacks
    included: a failure after detection must not escape to the outer handler
    and answer 500 on the reuse path only.
    **Timing is not covered, and is an accepted residual**: the detection path
    takes the lock, reads twice and writes, so it is measurably slower than
    the not-found refusal. Equalizing it would mean doing the same work for
    every unknown token — a write path any unauthenticated caller could drive.
  - **Boundaries.** An *expired* refresh token that was never rotated is not
    reuse — its row is still `revoked == False`, so the handler reaches the
    expiry check and revokes nothing; a token dying of old age must not kill
    the family's live access token. An expired token that *was* rotated is
    still reuse: the flag is read before the expiry check, or a patient thief
    could simply wait out the 30 days. A token hash that matches no row
    revokes nothing (there is no family to name), and neither does a row that
    the cleanup deleted while this transaction waited for the lock. A family
    that is already fully revoked is a harmless no-op: `revoke_grant_family`
    flips zero rows, nothing is committed.
  - **One WARNING, on the path that killed something.**
    `oauth_refresh_reuse_detected` with `client_id`, `grant_id`, `user_id` and
    `revoked_tokens`, emitted through `security_events.emit` (#191). Two things
    changed with #190/#191 and neither is cosmetic. The identifiers are
    **structured fields** now rather than message text: the old code
    interpolated them into the message because the process formatter was
    `%(message)s` and anything left in `extra` never reached the operator —
    that formatter is gone, and the allow-listed fields are what an operator
    queries. And the record passes the **suppressor**, because a replayed
    refresh token is caller-driven and repeatable, so a bare `logger.warning`
    was an unbounded flood channel beside the bounded one. None of the fields
    is a secret and no token value or hash is ever among them. It is emitted
    only when live tokens were actually revoked: the not-found refusals are not
    reuse, and a second replay against an already-dead family has nothing new
    to report (it records the ordinary `oauth_token_refused`), so neither may
    drown the real alarm.
  - **A failed revocation logs the exception's class name and nothing else.**
    `oauth_refresh_reuse_revocation_failed` carries `error_type` and **no
    `exc_info`**. Not `logger.exception`, not `str(exc)`: SQLAlchemy renders the
    failing statement *and its bound parameters* into the error text, the engine
    does not set `hide_parameters`, and one of those parameters is the token
    hash. A log line is not a safe place for it.
  - **Residual: the record is written after the commit.** A crash in between
    keeps the revocation and loses the alarm. That is the right half to lose —
    the tokens are dead either way — and an outbox for one WARNING would add a
    failure mode larger than the one it closes.
- **Revocation takes effect at the next authenticated request; a request
  already in flight completes.** `APIKeyMiddleware` resolves the token once, at
  the start of the request, so a tool call authenticated microseconds before a
  revoke or downgrade commits still runs with the permission it was granted.
  Closing that would mean holding the grant lock across tool execution —
  arbitrary vault I/O, embedding calls, network fetches — trading a bounded,
  sub-second staleness for unbounded lock contention on every request. Accepted
  and documented, at the same optimistic level as `edit_note(expected=…)` and
  the transfer fingerprint check.
- **`/revoke` (RFC 7009) is family-scoped too**, which §2.1 explicitly permits.
  Anything narrower reproduces the near no-op for any client presenting its
  access token. It **authenticates the client** per its registered method and
  requires `client_id` to be **present and exactly equal** to the token's —
  without that, any holder of any token value ended a 30-day grant. Absence is
  not a match: a public client has no secret to check, so "omit `client_id`"
  would be a universal bypass proving nothing, and unlike `/token` there is no
  PKCE verifier binding the request to the initiating client. §2.2 governs the
  other direction: a foreign, unnamed or unknown token is answered 200 with
  nothing done, so the endpoint is not an oracle for who owns a token value.
  The only real error is naming the right client and failing to authenticate.
- **No token is minted without an owner, and the mint paths serialize with the
  multi-user bootstrap.** `register_submit` claims ownerless rows with
  `UPDATE ... WHERE user_id IS NULL`, whose snapshot is taken at statement
  start, so a mint committing afterwards left tokens belonging to nobody. Both
  token handlers take the *same* advisory key the bootstrap already held
  (`USER_BOOTSTRAP_LOCK_KEY` — a wire constant: changing it un-serializes the
  window during a rolling deploy) and, under `multi_user_mode`, refuse to mint
  a NULL-owner token at all. Lock order is bootstrap-then-grant on the only
  path that takes both; the panel takes the grant lock and never the bootstrap
  key, so there is no cycle.
- **The first-authorizer claim is `UPDATE ... WHERE user_id IS NULL
  RETURNING`**, not an ORM assignment on a row read from this transaction's
  snapshot — two users consenting to the same unbound client both saw NULL and
  the second write silently re-bound it. `_handle_refresh` and
  `src/mcp_server/auth.py` additionally refuse a grant whose owner is not the
  client's, so a legacy or race-created cross-user grant cannot rotate or
  authenticate.
- **The registered scope caps every path.** `src/oauth/scope.py` holds the one
  definition (`clamp_scope`, `client_can_write`, `token_has_write`); the OAuth
  routes, `src/mcp_server/auth.py` and the panel all use it. The panel refuses
  `readwrite` for a client not registered for it *and* clamps what it writes,
  and `_handle_refresh` re-clamps on every rotation — otherwise a scope raised
  above the registration survives forever (#67).
- **A `read` grant lists 20 tools, not 33** (#358; 19 of 28 before #428, 20 of 32 before #430). `tools/list` omits the thirteen
  write-required tools (`tool_permissions.WRITE_REQUIRED_TOOLS`) for an OAuth
  grant without `readwrite` — the preselected consent choice, so the common
  case. The list is decided per request from `token_has_write`, the same
  mapping the middleware and the panel badge use; a panel scope change shows on
  the client's next `tools/list` (no `list_changed` is sent, so a connector
  sees new write tools after it reconnects). A hidden tool called by name is
  still refused `permission_denied`. API keys are not filtered. See
  [vault tools](vault-tools.md), "Who sees which tools (#358)".
- **`authorize_post` refuses a client bound to a different user** (#68). Fixed
  at the source rather than by unioning the panel listing, which would hand the
  other user the owner's cascading Delete. Single-user mode cannot trigger it.
- **The panel lists revoked and expired rows, dimmed**, with one "Revoke
  access" control and one scope select *per grant*. Status also reads the
  owner's `User.is_active` ("Owner inactive") **and `has_vault_scope`** ("No
  vault scope"), both of which `APIKeyMiddleware` already enforces and the page
  used to badge green (#76). A no-vault-scope grant counts as dead: offering a
  Revoke and a scope select for a credential the middleware 401s is the same
  over-reporting of liveness, and that select could only ever write a scope the
  client is not registered for.
- **`/token`, `/revoke` and the consent `resource` read their form through
  `_text_form`**, which drops every file part and every value with a lone
  surrogate. A handler then sees a missing field; don't call `request.form()`
  in this module directly.
- **The token id in a panel scope change only names the grant.** The client's
  hourly refresh revokes the row the page was drawn from, so whether there is
  anything to change is read from the family, under its lock, with the page's
  own status rule. An expired access token beside a valid refresh token is live.
- **Never-approved clients are listed up to `UNUSED_CLIENTS_SHOWN` (20)**,
  newest first, with a line that says so. `/register` answers anyone, and the
  page runs statements for each client it lists.
- **Live rows are queried unbounded; only history is capped.** One `LIMIT` over
  all of a client's tokens applied *before* grants were identified let a chatty
  grant's rotations push another grant's live refresh token off the page —
  a working credential with no control to revoke it. Losing the tail of the
  history costs a row nobody can act on; losing a live row costs a revocation.
  When the history query hits its cap the page says so rather than printing a
  total it did not count.
- **A grant's permission is `any(token_has_write(...))` over its live rows.**
  014's backfill can legitimately merge two pre-014 sessions of one client and
  user, one `read` and one `readwrite`; reading the newest row alone showed
  "read" while an older live access token still held write. Such a family is
  marked "mixed", and saving the select writes one clamped scope across all of
  it — which is what makes it uniform again. `offline_access` is read the same
  way, so a write cannot strip the marker from a sibling that carried it.
- **014 verifies a pre-existing `grant_id` column rather than patching it.**
  The backfill is a partition only because the migration created the column;
  on a column somebody else added, `WHERE grant_id IS NULL` becomes a patch
  that hands a NULL row beside a stamped sibling a *fresh* id — splitting one
  grant in two, so revoking either leaves the other alive. It therefore refuses
  a wrong type, any NULL row, any id spanning more than one
  `(client_id, user_id)`, and an index of its name that is not *exactly* its
  index. That last check reads `pg_index` — table, `indisvalid`,
  `indpred IS NULL`, `indexprs IS NULL`, and exactly one key column equal to
  `grant_id`'s attnum. "Which column is it on?" is not enough: a partial index
  covers a subset of rows, an expression index cannot serve an equality lookup,
  a multi-column index leads with the wrong key, and an INVALID leftover from a
  failed `CREATE INDEX CONCURRENTLY` serves nothing — `CREATE INDEX IF NOT
  EXISTS` keeps all of them, and autogenerate compares index *names*, so the
  check would look installed while staying dirty forever.
- **`cleanup_expired_tokens` retains on `expires_at`, never `created_at`.** Its
  revoked branch used to have no age condition at all, so the indexer deleted
  every revoked token within five minutes — the same blank space the listing
  exists to prevent, just delayed. Revocation time is not stored, but a token
  can only be revoked while it exists (`R <= expires_at`), so a 7-day window
  measured from `expires_at` *guarantees* a revoked row stays visible for at
  least 7 days after revocation. `created_at` inverts that: a refresh token
  minted 30 days ago and revoked a minute ago would be purged at once. Once
  age-gated the revoked branch is a strict subset of the expiry branch, which
  is why the predicate is a single comparison rather than an `or_`.
  **That argument is specific to tokens and does not transfer to the panel
  session rows the same function purges** (#198): `user_sessions` *does* store
  a revocation time, and an administrative reset revokes every unrevoked row of
  a user including already-expired ones, so the session predicate takes the
  later of `expires_at` and `revoked_at`. Do not unify the two — see
  [control-panel.md](control-panel.md).

## A replayed authorization code revokes its family (#325)

RFC 6749 §4.1.2: if an authorization code is used more than once, the server
should revoke every token previously issued from it. Before #325 the lookup
carried `used == False` (and the caller's `client_id`) in its WHERE clause, so
a spent code matched nothing and was refused as unknown; `oauth_codes`
recorded no lineage; and the cleanup deleted every used code on the next tick.
The one signal the RFC defines for a stolen code — the legitimate client's
exchange failing because somebody else redeemed first — was thrown away, and
the thief kept the family.

- **Lineage: `oauth_codes.grant_id`** (migration 029), written in the same
  transaction that sets `used = True` and inserts the tokens. NULL means
  "unspent", or "spent before 029 / by a pre-029 process during a rollout".
- **The lookup is by `code_hash` alone**, `FOR UPDATE`,
  `populate_existing=True` — #182's two lessons applied to codes: the `used`
  flag is *read* off the locked row, never inferred from an empty result, and
  a caller-supplied `client_id` must not make a row look unknown. A caller
  `client_id` that differs from the row's is refused
  (`invalid_grant.client_id_mismatch`, the same constant body the unknown-code
  refusal uses) and revokes nothing.
- **Revalidate everything a first exchange validates, then decide.** The
  order forks on the locked row's `used` flag:
  - **spent:** client exists and authenticates → `redirect_uri` → PKCE →
    **the replay branch**. Code expiry is never checked on this path: a late
    replay is necessarily near or past the code's ten-minute life, and an
    expiry refusal would let the stolen family live.
  - **live:** client exists and authenticates → code expiry → `redirect_uri`
    → PKCE → ownerless / cross-user / scope → mark used + write lineage →
    mint. Exactly the pre-#325 order, so a live code — expired or not —
    answers every request as it always did.

  Everything up to PKCE is what a party must prove to *redeem* the code, so a
  replay that triggers revocation is exactly a second party able to redeem it.
  Revocation keyed on a code value alone would hand anyone who saw a code (a
  proxy log, browser history, a referrer) a way to end somebody's grant; with
  the verifier required, a party holding only the code cannot (L11).
- **A spent code fails revalidation exactly like an unknown code** (Codex
  review of #325). Spent codes are now retained for seven days and found by
  hash alone, so the specific refusals a live code gets ("PKCE verification
  failed", "redirect_uri mismatch", the `invalid_client` 401 for a failed
  secret or a vanished client, a mismatched `client_id`) would tell a holder
  of the bare code that it exists and was redeemed — something the pre-#325
  `used == False` lookup never disclosed. Every one of those failures on a
  spent code answers the unknown-code response (status, headers, body), and
  the specific check survives only in the bounded `oauth_token_refused`
  record as `invalid_grant.spent_code_<check>`
  (`client_id_mismatch`, `unknown_client`, `authentication_failed`,
  `redirect_uri_mismatch`, `pkce_verifier_invalid`,
  `pkce_verification_failed`). A **live** code keeps its specific responses:
  connectors debug against them, and they were already the answer for a live
  code, so they disclose nothing new. Do not "simplify" the fork away in
  either direction. Timing is outside this (L6).
- **The replay branch** (`_replay_spent_code`) is #182's reuse branch line for
  line: no lineage → refuse (`invalid_grant.code_reused`), nothing revoked or
  committed; otherwise `lock_grant` then `revoke_grant_family`, commit only if
  rows flipped. Lock order bootstrap → code row → grant → token rows; the
  refresh path takes bootstrap → grant and never a code row, the panel the
  grant only, so there is no cycle. The response is byte-identical (status,
  headers, body) to the unknown-code refusal and every DB call on the branch
  is guarded, rollbacks included. `oauth_code_replay_detected` (WARNING) only
  when live tokens were revoked, after the commit;
  `oauth_code_replay_revocation_failed` (ERROR, class name only, no
  `exc_info`) on failure.
- **Concurrent double exchange.** Both exchanges take the global bootstrap
  key first, so they serialize: the second's locked re-read sees `used = True`
  and the fresh `grant_id`, and if it presents the same verifier it is a
  valid replay that revokes what the first just minted. Exactly one 200, one
  400, zero live tokens, in either order — the RFC's behaviour, and the
  intended cost (L4).
- **Retention: seven days past the code's expiry, spent or not.** The cleanup
  predicate is `expires_at < now - 7d` alone. A code can only be spent before
  it expires, so every spent code and its lineage survive at least seven days
  after spending — the token rule and the token window. The replay this
  exists for is the legitimate client's own exchange (the thief never
  replays: it would only kill what it stole), which lands within seconds or
  minutes; seven days is three orders of magnitude of slack. The rows are
  cheap and secret-free (one per consent, the code stored as a SHA-256). The
  #194 client sweep is unaffected in practice: a client with a spent code has
  a stamped `last_used_at`.

## Grant families expire absolutely (#326)

Access tokens live one hour and each refresh token 30 days, but every
rotation mints a fresh 30-day refresh token — so before #326 a party that
rotated at least monthly (the connector, or a thief holding the current
refresh token) kept the grant for ever, and the consent page said none of it.

- **`oauth_tokens.grant_issued_at`** (migration 029, NOT NULL) is set once at
  the code exchange — one captured `now` on both rows — and copied verbatim by
  every rotation from the refresh row re-read under the grant lock: the same
  inheritance rule `grant_id` follows, so a family is uniform by construction.
  Not a grants table: a backfill per `grant_id`, an FK, its own cleanup and a
  new child table for the #194 sweep, for no gain.
- **Store issuance, derive the deadline** (`grant_deadline` in
  `src/oauth/grants.py`): `grant_issued_at + OAUTH_GRANT_ABSOLUTE_LIFETIME_DAYS`
  against the *current* setting. Storing the deadline would freeze each family
  to the policy it was minted under, so shortening the setting after an
  incident would touch nothing. Both directions take effect immediately;
  raising extends existing grants beyond what their consent page showed
  (accepted, L1). A missing issuance time (only a row built in memory, never
  flushed) fails closed.
- **Clamp at mint, refuse at the deadline.** Both mint sites:
  `access = min(now + 1h, deadline)`, `refresh = min(now + 30d, deadline)`,
  `expires_in = floor(access - now)`, and under one second left is a refusal.
  In `_handle_refresh` the deadline check sits **after** the reuse branch and
  the client checks and **before** the per-token expiry. **Precedence:** a
  rotated-away (revoked) refresh token is reuse first — family revoked, the
  generic constant `invalid_grant` body, no description — whether or not the
  deadline has passed, so a patient thief gains nothing by waiting and learns
  nothing from the response. Only a **live** refresh token at or past the
  deadline gets `invalid_grant.grant_lifetime_exceeded` ("grant lifetime
  exceeded; re-authorize"), and that revokes nothing: a grant reaching its end
  is not theft — #182's reasoning for an expired never-rotated token.
- **The middleware** refuses an access token whose family is at or past the
  deadline (401 `invalid_token`, `auth_failure` reason
  `grant_lifetime_exceeded`), immediately after its `expires_at` check, off
  the row it already loaded. Clamping guarantees this for every token minted
  since; the check exists for tokens minted before a *shortening*, so a
  shortened policy lands at the next request, not up to an hour later. Dead
  **at** the deadline (`now >= deadline`).
- **The panel** shows such a token `expired` (#76: never show live what the
  middleware refuses).
- **The transfer subsystem** re-validates the minting credential on its own,
  so `credential_expires_at` returns `min(expires_at, grant deadline)` for an
  `OAuthToken` and `_credential_ok` uses it — the mint window, redemption and
  the locked pre-publication re-check stay one predicate. See
  [file-transfer.md](file-transfer.md).
- **The setting** `OAUTH_GRANT_ABSOLUTE_LIFETIME_DAYS`: default 90, range
  1–365, **no disabled spelling** (a plain int, not a `NullableLimit`; empty,
  `null`, `none`, `0` fail at boot). The client sweep's kill switch exists
  because that sweep deletes things; nothing here deletes anything, and the
  worst outcome of a wrong value is a re-authorization. A disabled spelling
  *is* #326 — an ASVS L2 control one blank env line removes. The 365 ceiling
  keeps "absolute" meaning something. The rollback lever is raising the value.
- **Migration 029 starts every pre-existing family's clock at migration
  time** (owner decision): nobody is logged out by the deploy, and every
  existing connector re-authorizes at most 90 days after it (L2).
- **Consent discloses the effective lifetimes** (`consent_lifetimes()`): the
  access lifetime, the refresh lifetime "from its last renewal", and that
  renewal stops the absolute period **after the application first receives
  its tokens** — `grant_issued_at` is the code exchange, not the approval
  click, so the page never promises a deadline the server does not enforce
  (they are seconds apart, at most the code's ten minutes). Each value is the
  lesser of the per-token lifetime and the cap, so a 7-day policy shows 7 days
  everywhere. CSP-clean: a class in the nonce'd style block, no `style=`, no
  handler.

**Accepted limitations (#325, #326)** — recorded so they are not re-fixed
when re-reported.

- **L1 Raising the setting extends existing grants**, including beyond what
  their consent page showed. Owner's policy lever; lowering is the direction
  that matters and lands at the next request.
- **L2 Pre-029 families get up to 90 days from the deploy**, whatever their
  real age. Owner decision.
- **L3 Codes spent before 029, or by a pre-029 process during the rollout,
  carry no lineage**; their replay refuses and revokes nothing. Codes live ten
  minutes, so the window closes within minutes of the rollout.
- **L4 A client that retries a code exchange after losing the response loses
  that grant** and must re-authorize. RFC 6749 §4.1.2; indistinguishable from
  theft at the server. Owner-accepted.
- **L5 Replay detection lasts seven days past the code's expiry**; a later
  replay is an ordinary unknown-code refusal.
- **L6 Timing.** The replay branch locks, reads and writes, and a spent code's
  failed revalidation reads the client and hashes the verifier, so both are
  slower than an unknown-code refusal; status, headers and body are what is
  constant (#182's residual).
- **L7 The alarm is written after the commit**; a crash in between keeps the
  revocation and loses the record.
- **L8 A request already in flight at the deadline completes** — the
  middleware resolves the token once per request.
- **L9 Rolling-deploy gap.** Old pods mint unclamped tokens (bounded by the old
  30-day life, clamped at their next rotation by a new pod), rotations they
  perform restart that family's clock at the insert time (the column's server
  default, which exists only for this), and their cleanup still deletes used
  codes. Bounded to the rollout.
- **L10 Clock source.** Mint-time issuance and all comparisons use the
  application clock; the backfill and the server default use the database's.
  Seconds of skew against a 90-day window.
- **L11 Code-only theft cannot trigger revocation**, by design: the PKCE
  verifier is required, so a party holding only the code cannot end anyone's
  grant.

## Unused dynamic client registrations expire (#194)

`/register` is unauthenticated dynamic client registration by RFC 7591 and
`cleanup_expired_tokens` never touched a client row, so `oauth_clients` only
grew. The sweep that bounds it lives in the same function, on the same
five-minute tick, and deletes a registration only when **all three** of these
hold — re-checked under a row lock before anything is removed.

- **`last_used_at IS NULL`, a marker the OAuth routes stamp, and not a signal
  derived from what was already there.** All three derivable candidates are
  unsound, and the reasons are why the column exists rather than a note about
  how it was chosen. `user_id` is the first authorizing user, and in
  single-user mode the session user is `None`, so it stays NULL for *every*
  client in the deployment `DEPLOYMENT.md` walks a new operator through — "no
  owner" cannot mean "never used". Child rows cannot mean it either: an
  `oauth_codes` row (spent or not, since #325 — before it a **used** code was
  deleted the instant it was spent) and an `oauth_tokens` row are each deleted
  seven days after they expire, so a client that was genuinely used, whose
  grant was revoked and whose rows aged out, is indistinguishable from one
  that never was. And `usage_logs.actor_ref`
  survives credential deletion by design but records *tool calls*, not
  issuance, so a client that authorized and never called a tool has no row
  there — besides coupling OAuth retention to an analytics table whose own
  retention may change.
- **No `oauth_codes` and no `oauth_tokens` row, of any state.** Live, expired
  and revoked all count. A revoked token the operator can still see in the
  panel must never be cascaded away by this delete, which is #64's argument
  applied one table up.
- **`created_at` older than `OAUTH_CLIENT_UNUSED_EXPIRY_DAYS`** (30, `ge=1`).
  A dynamically registered client authorizes within seconds, so any gap over a
  few hours is already anomalous; thirty days is two orders of magnitude of
  slack while still bounding the table at about a month of the 3/min
  registration limiter's output. **The kill switch is `null`, not `0`** — the
  house rule: a control that deletes a registration the moment it is made
  reads to an operator as an outage rather than as a setting.

**Migration 025's backfill is what makes the first guard mean anything.** It
stamps a non-NULL marker on *every* row that existed when it ran — the newest
of the client's surviving code and token `created_at` values, or, where
neither survives, the migration's own transaction timestamp. So after 025 a
NULL marker can only mean "registered after 025 and never used", and the sweep
acts only on registrations whose entire history it can see. Leaving the
ambiguous rows NULL was the first draft, justified by "a dynamically
registered client re-registers transparently" — which is false in a reachable
case: RFC 7591 permits credentials to be packaged into client software by a
developer, and a confidential client configured by hand months ago, whose
token rows have long since been purged, would have lost its registration *and
its secret hash* on the first sweep, with no automatic recovery, because
registering again mints a different `client_id` and secret. A marker already
present is never overwritten, so the migration is safe to re-run.

**The lock ordering, and what the loser of the race sees.** A single
`DELETE ... WHERE NOT EXISTS (…)` looks equivalent and is not. Inserting an
`oauth_codes` row takes a `FOR KEY SHARE` lock on the parent client row
through the foreign key; the delete takes `FOR UPDATE`, so the two conflict
and serialise — but under READ COMMITTED, when the delete unblocks PostgreSQL
re-evaluates only the *target row's* own predicate and **not** the existence
subquery. The delete proceeds and `ON DELETE CASCADE` removes the
authorization code that was just issued. So the sweep:

1. `SELECT client_id … FOR UPDATE SKIP LOCKED`, a bounded batch in `id` order;
2. **re-reads the marker, the owner, the age and both child tables in a
   separate statement inside that lock** — a separate statement is the point,
   because it gets a fresh READ COMMITTED snapshot;
3. deletes only what still qualifies.

`/authorize`, the code exchange and the refresh each stamp the marker with an
`UPDATE … RETURNING` on the same parent row, in the same transaction as the
credential they issue, so the two paths contend for one row lock and one of
them wins cleanly. If the sweep wins, the stamp matches zero rows and the
handler returns **`invalid_client`** — an ordinary OAuth error, never a 500
and never a half-written grant. `SKIP LOCKED` leaves a contended row for the
next pass instead of stalling the maintenance tick behind one in-flight
consent. Each pass logs one INFO line with the count when it deletes anything:
a job that silently removes credentials cannot be audited.

**Accepted limitations, recorded so they are not re-fixed when re-reported.**

- **Never-used registrations created before 025 are never collected.** The
  backfill stamps them rather than risk deleting a hand-configured
  confidential client whose evidence was purged. The table is bounded going
  forward, not retroactively; an operator can remove such rows in the panel.
- **A client can be deleted between registering and first authorizing** if
  that gap exceeds the configured age. The *concurrent* race is safe; a
  30-day-delayed first authorization is not, and its response is a clean
  `invalid_client`.
- **`/register` still admits roughly 4,300 registrations per day per
  address.** This sweep bounds the residue, not the arrival rate.
- **A client registered *and* authorized inside `make deploy`'s
  migrate-then-recreate gap can end up NULL-marked**, because the previous
  image serves for those seconds without knowing the column. Declined as a
  code or process change: a client actually in use re-stamps itself at its
  next code exchange or refresh and an access token lives one hour, and before
  that the no-child-row guard covers it for about 37 days (a refresh token row
  survives 30 days and is purged seven days after it expires) — beyond the
  30-day age. The only registration that can still be NULL when the sweep can
  reach it is one created in a seconds-long window and then unused for over a
  month, which is exactly the population the sweep exists to remove. The cost
  if it happens is one re-registration; the lever for certainty during a
  rollback is setting the age to `null`.

## The consent page preselect

- **OAuth consent preselects "Read only" unconditionally — never bind `checked` to the requested scope.** On an HTML form the checked radio *is* the submitted value, so the preselect is the default grant, not a display detail. `/register` is unauthenticated and a DCR client that omits `scope` is registered `read readwrite offline_access`, so a requested-scope preselect lets one unchanged **Approve** click hand vault-wide write to any self-registered client (#63; #62 introduced exactly that and it was reverted). What #62 was right about is kept as *prose*: `authorize_get` passes `requested_write` (from the validated scope alone, ungated by the registered scope — display only) and `write_unavailable`, and the request box names the level asked for and says when the client cannot hold it. `_clamp_scope` in `authorize_post` is the enforcement boundary and is unrelated to any of this. The markup default is not enough on its own: Firefox restores a control's dynamic checked state across page loads in preference to it, so the form **and** every `name="scope"` radio carry `autocomplete="off"` — without them a user who once picked write gets that radio re-checked on a repeat visit to the same `/authorize` URL (clients reuse `state`/PKCE) and one Approve re-grants write after a revocation. The `.scope-option:has(:checked)` highlight lives in standalone rule blocks: a selector list is dropped wholesale when any part fails to parse, so grouping it would take the native-radio fallback down with it.

## The consent card identifies the client (#183)

`/register` is unauthenticated (RFC 7591), so **every** OAuth client on this
server registered itself, and every string it supplied — its `client_name`
above all — is attacker-chosen text. Before this, `authorize_get` passed that
name and nothing else: no destination, no identifier, no registration date, no
statement about what the server does and does not vouch for. A client calling
itself "Claude" with a redirect to an attacker's host rendered a page
indistinguishable from the real connector's, and `/authorize` sits behind
`chain-oauth@file`, so the reachable victims are exactly the panel users who
hold vaults. The card now carries an identity block, and
`src/oauth/trust.py` is the single definition of the two values derived from
the redirect URI.

| Element | Source | Notes |
| --- | --- | --- |
| Application | `client.client_name` | client-supplied text, escaped, never `\|safe` |
| **Destination** | `redirect_display_host(uri)` | host only — no scheme, path, port or userinfo. An unnameable host renders "Destination could not be determined" |
| **Client ID** | `client.client_id` | server-generated hex, the one identifier the client did not choose |
| **Registered** | `client.created_at`, UTC date, rendered "YYYY-MM-DD UTC" (the page carries no localisation script) | `getattr(..., None)` and "unknown" when absent: the column is server-defaulted, so a row constructed and not yet flushed carries `None` |
| **Standing notice** | static | unconditional, on every render |
| Badge or warning | `known_redirect_host(uri)` | exact host equality against `OAUTH_KNOWN_REDIRECT_HOSTS` |

- **`hostname`, never `netloc`.**
  `urlparse("https://claude.ai@evil.example/cb").netloc` is
  `"claude.ai@evil.example"`, whose left edge reads as the brand while the code
  goes to the right edge. `.hostname` strips userinfo and port and answers
  `evil.example`. Rendering `netloc` would hand an attacker the entire
  disclosure for the cost of one `@`.

- **The host is displayed as ASCII and is never decoded back.** A non-ASCII
  host is shown in its IDNA A-label (`xn--…`) form. A homograph host rendered
  decoded — `аpple.com` with a Cyrillic `а` — is indistinguishable on screen
  from the real one, which defeats the disclosure exactly as `netloc` does. So
  the path converts *to* punycode and never converts back. `to_ascii_host`
  uses the standard library's `idna` codec and answers `None` for an empty
  label, an over-long one, or one that cannot be encoded at all; every raise
  becomes the sentinel rather than an exception in a request handler.

- **Registration now requires a resolvable ASCII host, and stores the converted
  form.** `_valid_redirect_uri` used to check only `scheme == "https"`, a
  truthy `netloc` and the absence of a fragment — and `urlparse("https://@/cb")`
  has a `netloc` of `"@"`, truthy, while its `hostname` is empty. Such a row
  registered happily and would render a consent card with **no destination at
  all**. `_normalized_redirect_uri` therefore requires a non-empty host and a
  successful IDNA conversion and stores the A-label form, which is also what
  stops one host being registered in two spellings that render alike and
  compare differently: a Unicode row and its punycode twin show the same text
  while only one of them could ever match the allow-list. An **already-ASCII**
  URI is returned byte-identical rather than reassembled — rebuilding an
  authority is where an IPv6 literal loses its brackets and a percent-encoded
  userinfo character is lost — so the reassembly runs only on the narrow
  non-ASCII case, which cannot be an IPv6 literal. A registration naming two
  spellings that normalise to one host is refused as a duplicate; refusals
  reuse the existing `oauth_client_registration_refused` event with
  `reason="invalid_redirect_uri"`, no new event and no new reason code. Rows
  registered *before* this change may still carry an empty or non-ASCII host,
  so the sentinel is a live runtime state rather than a defensive
  impossibility: the template says the destination could not be determined and
  always takes the warning branch, never the badge.

- **The self-registration notice is unconditional.** Every render — badged or
  not — says the application registered itself, that registration is open to
  anyone, and that the displayed name was chosen by the application.
  Suppressing it for a recognised destination would restore exactly the page
  #183 was filed about, and an allow-listed *destination* still says nothing
  about the application that reaches it.

- **The badge is a statement about the destination, never "verified
  application".** Nothing on this server verifies an application; the only
  thing behind the badge is the operator's list of redirect hosts. A
  non-allow-listed host gets the stronger branch, which names the host, states
  that the authorization code for the vault is sent there, and advises Deny
  unless the user began the flow from that application.

- **Matching is exact host equality — a suffix test is the bug it looks like a
  convenience.** `endswith("claude.ai")` matches `evilclaude.ai`,
  `"claude.ai" in host` matches `claude.ai.evil.example`, and even
  `endswith(".claude.ai")` hands the badge to any subdomain an attacker can
  obtain, which neither real connector needs. So `known_redirect_host` is `==`
  against a lower-cased configured entry, and `src/config.py` **rejects at
  settings construction** an entry containing `*`, `/`, `@` or internal
  whitespace: a pattern is a container that will not start rather than a badge
  that silently never appears. Entries are stripped of outer whitespace (an
  operator writing `claude.ai, chatgpt.com` means two hosts), lower-cased and
  deduped; the field carries `NoDecode` for `fts_configs`' reason, because a
  bare `list[str]` is JSON-decoded by pydantic-settings and the CSV form an
  operator naturally writes would abort startup. **An empty list means
  everything is unverified**, which is the safe direction: clearing the setting
  produces warnings, never badges.

- **`authorize_post` is unchanged, and that is what makes the card honest.** It
  already re-validates the submitted `redirect_uri` against the client's
  registered list before minting anything, so the destination shown on the GET
  is the destination the code is delivered to. The read-only preselect below is
  also untouched.

## Client ID Metadata Documents (#357)

MCP 2026-07-28 deprecates RFC 7591 DCR in favour of OAuth Client ID Metadata
Documents (CIMD, `draft-ietf-oauth-client-id-metadata-document-00`). The
deprecation window is at least twelve months, so `/register` stays as the
fallback. Claude uses CIMD only when the AS metadata advertises **both**
`client_id_metadata_document_supported: true` and `none` in
`token_endpoint_auth_methods_supported`. Before this change only the second was
advertised, so every Claude connection registered a fresh DCR client (the
residue #194 sweeps). Claude Code could not connect at all: its document
declares `http://localhost/callback` and `http://127.0.0.1/callback`, which DCR
refuses, and the consent page's `form-action 'self' https:` blocked the 302 to a
loopback callback. The formal requirements are in
`openspec/specs/oauth-client-metadata-documents/`. The design, with every
Codex round, is in `openspec/changes/archive/*-oauth-cimd/design.md`.
`src/oauth/cimd.py` is the module.

**Detection.** A `client_id` beginning with the exact bytes `https://` is CIMD
and only CIMD; it is never looked up as a DCR id (DCR ids are 32 hex). With
`OAUTH_CIMD_ENABLED=false` it is an unknown client and the flag disappears from
the metadata. Clients then fall back to DCR, and existing CIMD grants keep
refreshing, because `/token` never fetches the document. (A `private_key_jwt`
client's JWKS refetch still runs while disabled; see
[`private_key_jwt` clients](#private_key_jwt-clients-420).)

**The URL** (`validate_client_id_url`, before any DNS) must meet every one of
these, or it is refused:
- ≤ 2,048 printable ASCII characters;
- **no `?` and no `#` anywhere**, because the identifier is stored and a query can carry a secret;
- no userinfo, and no literal or `%`-encoded `.`/`..` segment;
- a path other than empty or `/`;
- port 443 or 8443 (transfer's port policy, L1);
- **byte-equal** to `canonicalise(url).url`. Two spellings must never be two clients sharing one document.

**The fetch** goes through `transfer.fetch_url_guarded`, never a second client:
- `allow_http=False`, `max_redirects=0` (any 3xx is a refusal);
- a 10 s deadline and a 64 KiB cap, identity encoding only;
- the transfer deny list on every resolved address, with the connection pinned to the validated address and Host/SNI kept;
- `trust_env=False`.

`FetchResult.cache_control` is the one thing the fetch exposes beyond the body.
It is a parsed `CacheDirective(max_age, no_store)`, never a raw header.

**Admission, in this order.** A refusal spends nothing.
1. A cache hit charges nothing.
2. Joining an in-progress fetch of the same URL charges **nothing**. The join is evaluated before every cap.
3. A 30 s cooldown after a failed fetch of that URL (1,024 entries, oldest replaced). This is the bounded negative cache. No error is ever served *as a document*; the deviation from the draft's "MUST NOT cache error responses" is L4.
4. The per-address budget, `OAUTH_CIMD_FETCHES_PER_ADDRESS_PER_MINUTE` (10). This is **the failed-auth algorithm**, `rate_limits.salted_slot_index`, with its own table and salt:
   - 4,096 fixed slots, with slot 0 reserved for "no address";
   - a keyed BLAKE2b digest under a per-process salt;
   - a fixed 60 s window started by the first charge;
   - collisions merge two addresses (stricter, not choosable), and nothing is ever evicted, so churning addresses cannot refill a spent slot.
5. At most **1** fetch in flight per slot.
6. At most **8** fetches in flight per process.

One address can therefore hold one of the eight global slots and no more. Four slow hostile fetches from one address leave a Claude flow from another address unaffected (tested).

**Validation and the projection.** The document must:
- be a JSON object;
- have `client_id` byte-equal to the URL, and a non-empty `client_name` of at most 255 characters;
- have `redirect_uris` of 1–20 distinct entries, each either `https` with a resolvable ASCII host (the #183 rule, stored normalised) or `http` to exactly `localhost`, `127.0.0.1` or `[::1]`;
- have `token_endpoint_auth_method` absent, `none` or (since #420) `private_key_jwt`, and no `client_secret` / `client_secret_expires_at`. Any other method is `auth_method_unsupported`. A `private_key_jwt` document has further rules ([below](#private_key_jwt-clients-420)); a `none` document's `jwks_uri` or `jwks` is ignored, as before;
- name `authorization_code` / `code` in `grant_types` / `response_types` if those are present;
- if it has a `scope`, have a valid one naming `read` or `readwrite`. An absent scope means the DCR default.

The **authorization hash** covers only `{client_id, sorted redirect_uris,
sorted scope}`. `client_name` is outside it (Codex R2-2), so a name-only or
order-only edit never blocks a consent. A `private_key_jwt` projection (#420)
adds `token_endpoint_auth_method`, `jwks_uri` and
`token_endpoint_auth_signing_alg` (or JSON `null`), never key material, which
rotates. A `none` projection's hashed object is **byte-identical to the
pre-#420 one**: the three members are omitted, not set to `none`/`null`, so a
consent in flight across the deploy still matches. The method being in the
hash is what turns a `none` ⇄ `private_key_jwt` flip between GET and POST into
`metadata_changed`.

**Cache.** In-process LRU of 256 entries, keyed by the exact URL. The TTL is `max-age` clamped to
`OAUTH_CIMD_CACHE_MAX_SECONDS` (24 h). A missing header means 300 s, and
`no-store`/`no-cache` or a ceiling of 0 means not cached. An expired
entry is never served after a failed refetch.

**Redirect matching** is one function for GET and POST
(`cimd.redirect_uri_allowed`).
- **DCR** keeps exact membership.
- **CIMD**: an exact match, or a loopback `http` entry matched on **any port** with the same host literal and a byte-equal path and query. `localhost` never matches `127.0.0.1`. The code stores the exact requested URI, so `/token`'s comparison is unchanged.

**The synthetic row: one per (URL, user).**
- `client_id = "cimd_" + HMAC-SHA256(K, url + "\n" + owner)[:59]` (64 characters, so every `VARCHAR(64)` and log bound holds). `K = HMAC-SHA256(SECRET_KEY, "oauth-cimd-client-id/v1")`, so the id cannot be computed from a public URL and integer user ids (Codex R2-1). Rotating `SECRET_KEY` derives new ids, so the next consent makes a new row (L13).
- Migration 036 adds `client_id_metadata_url` (comment-marked so a re-run reconciles) and `ck_oauth_clients_cimd_shape`: the URL is present exactly when the id starts `cimd_`. Since 038 (#420) such a row has no secret and a method of `none` or `private_key_jwt`; 038's columns and CHECKs are [below](#private_key_jwt-clients-420).
- The row is written **only by an approve**, in the code's transaction. A single `INSERT … ON CONFLICT DO UPDATE` refreshes the name, URIs, scope and (since #420) the key source, and stamps `last_used_at`. Because the owner is in the id, #68's cross-user rule, the panel's per-user listing and its cascading Delete keep their meaning, and two users connecting Claude get two rows.
- A GET or a deny writes nothing, which is what removes DCR exhaustion.

**The consent pin (D7).** The GET puts the authorization hash into the signed
`oauth_state` cookie (`{"s": state, "m": hash}`; a DCR consent still carries
the plain string). The POST re-resolves under the cache and admission rules and
refuses `metadata_changed` when the hash differs. **The invariant is that the
approval binds the projection that was shown.** An origin edit inside a fresh
cache entry is not seen (L12). The code then pins the client, the exact
redirect URI and the clamped scope.

**What `/token` and `/revoke` may fetch** (revised by #420; this replaces
"`/token` never fetches"):
- `/token` and `/revoke` **never fetch the document**.
- They fetch a `private_key_jwt` row's pinned `jwks_uri` **only** through the
  pre-phase, never while holding a session, transaction or lock, and only on
  one of two triggers: the assertion's `kid` is missing from the snapshot, or
  the snapshot is older than 24 h.
- A failed stale refetch falls back to the stored snapshot. A successful
  refetch is authoritative, including when it removes the assertion's key.
- A withdrawn or changed document still ends nothing; revocation and the
  90-day absolute lifetime do (L2).
- The `jwks_uri` changes only at an approval.

Not fetching the document means a withdrawn or edited document never changes
an existing grant, and nothing an unauthenticated caller sends makes the token
endpoint fetch it. The JWKS is the exception because without it a key rotation
would strand every `private_key_jwt` grant. It is reachable only by a holder of
an eligible credential for that row.

**The order of checks per endpoint**, which is load-bearing (Codex round 3):

| Endpoint | Order |
| --- | --- |
| `GET /authorize` | session (multi-user) → response type → PKCE → scope → **`cimd_` prefix refused before any lookup** → CIMD: URL rules → admission → fetch → validation → redirect match → render (host, URL, prior approval only from (URL, authenticated user)); DCR: lookup with `client_id_metadata_url IS NULL` |
| `POST /authorize` | state (and the bound hash) → PKCE → scope → **`cimd_` prefix refused** → CIMD: session → re-resolve → hash pin → redirect match → clamp → deny (no row) / approve (upsert + code) |
| `/token` | the credential **first, unchanged**: code or refresh row by hash alone → spent-code fork / #182 reuse decision / #326 precedence → **then** the caller's `client_id`: a `cimd_` value refused (`invalid_client` 401 on a live credential; the unknown-code response on a spent code, which fails #325's full revalidation and revokes nothing) → a CIMD row matches only its URL. A replayed refresh token under `client_id=cimd_nonexistent` still revokes its family |
| `/revoke` | **`cimd_` prefix before the token lookup**, answered with the existing constant 200 response (`{}`) (`internal_id_submitted`, log only) → a CIMD row's `client_id` must equal its URL |

**#420 adds client authentication by assertion** at exactly the position
`_client_authenticated` always held; nothing else moves. The full order, new
steps in bold:

| Endpoint / credential | Order | Assertion failure answers | Revokes? |
| --- | --- | --- | --- |
| `/token` / `/revoke` pre-phase | **only for an eligible credential (live code with matching redirect URI and PKCE; live, in-lifetime refresh or revoke token; matching `client_id` if given) and only on a kid miss or a snapshot older than 24 h; no lock; decides no response, re-checked below** | — | never |
| `/token` code, **live** | bootstrap lock → code by hash `FOR UPDATE` → `cimd_` id refused → caller `client_id` vs row → client row exists → **client authentication** → code expiry → `redirect_uri` → PKCE → ownerless / cross-user / scope → mint | `invalid_client` 401, the existing body byte for byte; logged `invalid_client.<sub>` | no |
| `/token` code, **spent** | same up to the client row → **client authentication** → `redirect_uri` → PKCE → replay branch (revokes) | the unknown-code `invalid_grant` 400 byte for byte; logged `invalid_grant.spent_code_<sub>` | no. Only a fully revalidated replay, with a valid fresh assertion, reaches the replay branch |
| `/token` refresh, **rotated away** | bootstrap lock → grant id by hash → grant lock → row `FOR UPDATE` → **#182 reuse branch, unchanged: the assertion is not verified, recorded or consumed** | — (constant reuse `invalid_grant`) | yes, as today, for every client (L7) |
| `/token` refresh, **live** | … → `cimd_` id refused → caller `client_id` vs row → client row exists → **client authentication** → #326 grant deadline → token expiry → rotation | `invalid_client` 401, the existing body; logged `invalid_client.<sub>` | no |
| `/revoke` | `cimd_` prefix (constant 200) → missing token (200) → **pre-phase** → token by hash → unknown token (200) → client row → unknown client (200) → `client_id` present: mismatch → constant 200 (`client_mismatch`), match → **client authentication**; `client_id` **absent**: `private_key_jwt` row → **client authentication directly against the credential-resolved row** (the verified `iss`/`sub` bind it), any other row → constant 200 (`client_mismatch`, as before) → revoke family | `invalid_client` 401, the existing "right client, failed auth" case; `oauth_revoke_refused reason=<sub>` | no |

`<sub>` is one of `client_assertion.SUBS`. A DCR client keeps
`authentication_failed` (`client_auth_failed` at `/revoke`) byte for byte.

Every CIMD refusal at `/authorize` (URL, admission, fetch, validation,
redirect mismatch, internal id, metadata changed) answers the **constant
`{"error":"invalid_client"}` 400**. The sub-reason
(`client_metadata.<sub>`) is only on the one `oauth_authorize_refused`
record. No record ever carries an `https://` client_id: `cimd_host` plus
`cimd_ref` (16 hex of SHA-256) stand in for it at `/authorize`, `/token` and
`/revoke`.

**The consent page** shows the client identifier's **host** as the
application, the full URL as the client ID, the destination host, and "First
approved". It never shows the document's `client_name`, which is panel-only and
labelled "Self-described as". The standing notice says the server fetched a
document from that host and does not verify who operates it. An all-loopback
client gets a further "code goes to a program on this computer" warning.
`form-action` gains `http://localhost:*` and `http://127.0.0.1:*`
([control panel](control-panel.md)).

**The sweep.** `_expire_unreferenced_cimd_clients` runs on the same tick as
#194's. A CIMD row with no code and no token row of any state, whose
`last_used_at` is older than `OAUTH_CLIENT_UNUSED_EXPIRY_DAYS`, is deleted
**whoever owns it**: it is a re-derivable cache of a public document. It uses
the same `SKIP LOCKED` batch, in-lock re-read and `null` kill switch. Tokens
are retained seven days past expiry, so a row is never swept while a grant
row references it. The DCR sweep excludes CIMD rows explicitly. Each branch
logs its own INFO count.

**RFC 9207 / RFC 8707.**
- **`iss`:** every redirect `POST /authorize` issues (approve and deny, both kinds) carries `iss=<issuer>`, and the metadata advertises `authorization_response_iss_parameter_supported`.
- **`resource`** is **classified, never refused**, by owner decision.

  The classes are `absent`, `accepted_1`…`accepted_4` (`{base}/mcp`, `{base}/mcp/`, `{base}`, `{base}/`), `unexpected` (with `resource_host` only), `unclassified_rate_limited` and `unclassified_malformed`.

  The class is set once at handler entry and rides every record the request emits. A terminal path with no required outcome event emits one `oauth_resource_classified`: a consent render, the login redirect, an unhandled exception, or a framework 422 (route-aware handler in `src/main.py`, query only on `GET /authorize`, no body read elsewhere). The `/token` 429 carries the class on its existing `rate_limit_exceeded` record and reads no body.

  The follow-up that would refuse with `invalid_target` (#404) may rely on exactly this evidence: 14 consecutive days with no `unexpected` on any of these records, the two `unclassified_*` classes excluded. The query is in `DEPLOYMENT.md`.

**Accepted limitations (#357)**, recorded so they are not re-fixed when
re-reported:
- L1 Ports other than 443/8443 are refused.
- L2 A changed or withdrawn document does not end existing grants.
- L3 A `[::1]` callback is matched by the server, but CSP cannot name an IPv6 literal, so the browser may block the final hop.
- L4 The 30 s cooldown is a bounded negative cache.
- L5 After the single→multi-user bootstrap, a pre-bootstrap row and a per-admin row can coexist for one URL.
- L6 The cache, cooldown and budgets are per process.
- L7 Timing distinguishes a cache hit from a fetch.
- L8 A local program can claim a loopback callback; the page warns, and PKCE binds the exchange.
- L9 `resource` is not enforced (follow-up #404).
- L10 Colliding addresses share a budget slot.
- L11 Eight distinct addresses holding 10 s fetches can fill the global cap for 10 s.
- L12 An origin edit inside the freshness window is not seen at the POST.
- L13 `SECRET_KEY` rotation re-derives ids.
- L14 A client whose every POST is malformed never reaches the gate's evidence (nor the AS).

### `private_key_jwt` clients (#420)

ChatGPT's connector presents `client_id=https://chatgpt.com/oauth/client.json`,
whose document declares `token_endpoint_auth_method: private_key_jwt`,
`token_endpoint_auth_signing_alg: RS256` and a same-origin `jwks_uri`. #357
admitted only `none` documents, so every ChatGPT connection was refused
`auth_method_unsupported` at `GET /authorize`. #420 admits the method for CIMD
clients only. The formal requirements are in
`openspec/specs/oauth-client-metadata-documents/`; the design, with its review
rounds, is in `openspec/changes/archive/*-cimd-private-key-jwt/design.md`.
`src/oauth/cimd.py` holds the document and JWKS rules;
`src/oauth/client_assertion.py` holds assertion verification, the replay cache
and the pre-phase.

**The declared method is honoured, never downgraded.** ChatGPT's document
also lists `none` in `token_endpoint_auth_methods_supported`. Reading that as
permission to treat it as a public client would accept, unauthenticated, a
client that asked to be authenticated by key. Honouring the declared
`token_endpoint_auth_method` is the only reading under which the document's
author decides how its client authenticates.

**Document rules.** A `private_key_jwt` document must also:
- carry a `jwks_uri` that passes `validate_client_id_url` unchanged (the URL
  rules above), or it is `jwks_uri_invalid`;
- have that `jwks_uri` **same origin** as the `client_id` URL: scheme,
  canonical host and effective port (`jwks_uri_cross_origin`). The keys are
  trusted on the same basis as the document, so they must come from the same
  place (L14);
- carry **no** inline `jwks` (`jwks_inline_refused`), even beside a valid
  `jwks_uri`. One key source only (RFC 7591 §2);
- if it names `token_endpoint_auth_signing_alg`, name `RS256`, `PS256` or
  `ES256` (`signing_alg_unsupported`). That value then pins the algorithm;
  absent, any of the three is accepted.

**The JWKS at `/authorize`.** After the document validates, `GET` and `POST`
both call `cimd.resolve_jwks`: `GET` so the user is never shown a consent that
cannot complete, `POST` because it writes the snapshot. `POST` resolves it
before the approve transaction opens, so no session is held across the fetch.
Its admission chain mirrors the document's:

> JWKS cache hit → join an in-progress fetch of the same `jwks_uri` (both
> charged nothing) → the 30 s failure cooldown (the document's table, under a
> key no URL can be, so a JWKS failure never arms the *document's* cooldown) →
> **a second charge to the same per-address budget** → 1 in flight per slot →
> 8 per process → `fetch_url_guarded` (no redirects, 10 s, 64 KiB, deny list,
> pinned) → `validate_jwks`.

**Why a second charge.** A cached document charges nothing. If the JWKS rode
the document's charge, every cached-document `GET /authorize` would be a free
outbound request to the client's origin, an amplifier any caller could drive.
So each outbound request costs one unit. A ChatGPT consent spends at most 2 of
the address's 10 per minute, and nothing once both are cached.

The JWKS cache is a second LRU of 256 entries under the document cache's TTL
rules, and it stores only validated snapshots. Every `JwksSnapshot` carries an
immutable `fetched_at`: the moment its bytes left the origin. A cache hit
returns that time, never the time of the hit. **`jwks_fetched_at` is always
that origin time**, at an approval and at a refetch. Otherwise an approval
served from a 23 h-old cache entry would restart the 24 h staleness clock, and
a removed key could survive about 48 h (Codex spec R1-2).

The JWKS refusals are `client_metadata.jwks_fetch_failed`, `jwks_fetch_timeout`,
`jwks_http_status`, `jwks_too_large`, `jwks_content_encoded`,
`jwks_ssrf_refused`, `jwks_not_json`, `jwks_invalid`, `jwks_private_key` and
`jwks_no_usable_key`, plus the shared admission reasons `fetch_cooldown`,
`fetch_budget_exhausted` and `fetch_busy`. All of them answer the constant
`invalid_client` 400.

**JWKS validation** (`cimd.validate_jwks`), in order:
1. A JSON object whose `keys` is a list of 1–16 objects, or `jwks_invalid`.
2. Any key carrying `d`, `p`, `q`, `dp`, `dq`, `qi`, `oth` or `k` refuses the
   **whole set** (`jwks_private_key`). A publisher leaking private or
   symmetric keys is misconfigured, and none of its keys should be trusted.
   This is also what makes an `oct` key unreachable.
3. These keys are **ignored**, not refused:
   - `use` other than `sig`;
   - `key_ops` without `verify`;
   - `kty` other than `RSA`/`EC`, or EC other than `P-256`;
   - an `alg` outside the three, or one that does not fit the key type;
   - an RSA modulus under 2,048 or over 8,192 bits (computed from `n`; the
     upper bound also bounds verification cost);
   - an RSA exponent that is not an odd integer in 3…2³²;
   - a `kid` that is not a 1–256-character string without control characters;
   - a key that does not import as a public key in `joserfc`.
4. Two usable keys sharing a `kid` refuse the set (`jwks_invalid`), because
   ambiguous selection is not resolved by order. A set with no usable key is
   `jwks_no_usable_key`.

The snapshot is `{"keys": [...]}` holding only the usable keys, each reduced
to its public members (`kty`, `kid`, `alg`, `n`/`e` or `crv`/`x`/`y`).
Verification reads only the snapshot, so a later `joserfc` default cannot
widen what it accepts.

**The synthetic row and migration 038.** The pinned method is the existing
`token_endpoint_auth_method` column, which already read `none` on every CIMD
row. Reusing it means no second method column, no backfill, and no second
answer to one question that could disagree with the first. There are four
nullable columns: `jwks_uri`, `token_endpoint_auth_signing_alg`,
`jwks_snapshot` (JSONB) and `jwks_fetched_at`. The database enforces the shape:
- a `private_key_jwt` row is a CIMD row with no secret and with `jwks_uri`,
  `jwks_snapshot` and `jwks_fetched_at` all set;
- every other row has all four columns NULL;
- the alg is NULL or one of the three.

**A DCR row can never be `private_key_jwt`, and a `private_key_jwt` row
without keys cannot be represented.** See
[schema and migrations](schema-and-migrations.md#038-private_key_jwt-columns-on-oauth_clients-420).

**The approve upsert** writes the method, `jwks_uri`, alg, snapshot and
`jwks_fetched_at` (the snapshot's origin time) and refreshes them on conflict.
A later approval therefore refreshes the snapshot and re-pins the `jwks_uri`.
Three rules apply, each there because the obvious version was wrong:
- **A `private_key_jwt` row never becomes `none`.** When the row exists, it is
  read `FOR UPDATE` in the approve transaction. If it is `private_key_jwt` and
  the re-resolved document now says `none`, the approve refuses
  `client_metadata.auth_method_downgrade` and writes nothing. A refresh token
  issued to a key-holding client must never become redeemable without the key.
  The way out is the panel's Delete, which cascades that user's grants,
  followed by a fresh consent (L10, owner-accepted). `none` →
  `private_key_jwt` is allowed: it is the declared method taking effect, and
  that row's existing families must then present assertions.
- **The race guard.** Two *first* approvals of the same (URL, user) both find
  no row to lock, so `FOR UPDATE` cannot serialise them. The
  `ON CONFLICT DO UPDATE` therefore carries the same rule as its `WHERE`
  clause (never `private_key_jwt` → `none`), judged against the row as
  committed. An update the guard skips returns no row, and the approve rolls
  back with the same `auth_method_downgrade` refusal. Adversarial Codex round 1
  found the race, and a two-session real-Postgres test pins the fix. Do not
  reduce it to the `FOR UPDATE` check alone.
- **An approval never moves a stored snapshot backwards.** This case arises
  when a refetch landed after the consent's JWKS was cached. If the stored row
  has the same `jwks_uri` and a newer `jwks_fetched_at` than the approval's
  snapshot, the stored snapshot and time are kept. The rule is evaluated in
  the conflict update itself, against the row as it stands, not only on the
  earlier read, so a racing approval cannot regress it either. Without it, an
  approval served from a cache entry older than a refetch would re-admit a key
  the refetch had removed.

**Client authentication is one dispatcher**, `_client_auth_failure` in
`routes.py`. All three call sites (`/token` for both grants, and `/revoke`)
call it at the position `_client_authenticated` always held, on the row the
**credential** resolved inside the main transaction:
- **`private_key_jwt` row:** no `client_assertion` → `assertion_missing`. A
  `client_secret`, with or without an assertion → `secret_presented` (RFC 6749
  §2.3: one method per request). Otherwise `client_assertion.authenticate`
  runs.
- **`none` CIMD row:** `client_assertion` or `client_assertion_type` present →
  `assertion_unexpected`. This is the one behaviour change for `none` CIMD
  rows, and no known client sends either parameter. Otherwise the row
  authenticates trivially, as before.
- **DCR rows:** unchanged byte for byte. Assertion parameters are ignored
  (L6), and a failure is still `authentication_failed`.

**`authenticate`** runs these checks in order, each with its own sub:
1. `client_assertion_type` must be exactly
   `urn:ietf:params:oauth:client-assertion-type:jwt-bearer`
   (`assertion_type_invalid`).
2. The assertion must be ≤ 8,192 bytes of ASCII, a compact JWS of exactly
   three non-empty segments, with a header that decodes to a JSON object
   (`assertion_malformed`). JWE and the JSON serialisation are out.
3. Header (`assertion_header_invalid`, `assertion_alg_invalid`):
   - `crit`, `jku`, `jwk`, `x5u` or `x5c` present, or a `kid` that is not a
     1–256-character string → `assertion_header_invalid`. These are refused,
     not ignored: a key-bearing header is never a key source here, so its
     presence means a confused client or an attack.
   - `alg` must be `RS256`, `PS256` or `ES256`, and must equal the row's pin
     when there is one (`assertion_alg_invalid`). So `none` and `HS*` cannot
     be reached.
   - `typ` is not checked.
4. Key selection, from the row's `jwks_snapshot` only:
   - with a `kid`, the key with that `kid` (`assertion_kid_unknown` when
     absent);
   - without one, the single key compatible with the alg
     (`assertion_key_ambiguous` for zero or several, L3);
   - the key's type must fit the alg (RS*/PS* → RSA, ES256 → EC P-256), and
     its `alg`, when set, must equal the header's (`assertion_alg_invalid`).
5. `joserfc.jwt.decode` runs with **exactly one key and one algorithm**, so the
   library makes no selection of its own (`assertion_signature_invalid`). Our
   code judges every claim below, not the library's registry defaults.
6. `iss` and `sub` must be byte-equal to the **row's**
   `client_id_metadata_url`, and so must a submitted `client_id`
   (`assertion_claims_invalid`).
7. `aud` must be a string, or an array of exactly one string
   (`assertion_audience_invalid`). Its value must be the issuer
   (`settings.base_url`) or `{issuer}/token`; at `/revoke`, `{issuer}/revoke`
   is accepted too.
   - The issuer is what rfc7523bis recommends.
   - The token endpoint URL is what RFC 7523 §3 permits, what OIDC Core §9
     recommends, and what most client libraries send (L12).
   - Multi-valued arrays are refused, following rfc7523bis's
     audience-injection hardening.
8. Time, with `MAX_LIFETIME = 300` and `SKEW = 30`:
   - `exp`, `iat` and `nbf` must be finite numbers, never booleans
     (`assertion_claims_invalid`). `NaN` passes every comparison and `±inf`
     breaks the arithmetic; adversarial Codex round 1 found this.
   - `exp > now`, with **zero leeway** (`assertion_expired`).
   - `exp − now ≤ 330`, and with `iat`, `exp − iat ≤ 300`
     (`assertion_lifetime_exceeded`).
   - `iat` and `nbf` ≤ now + 30 (`assertion_not_yet_valid`).
9. `jti` must be a 1–256-character string (`assertion_claims_invalid`). It is
   then consumed in the replay cache (`assertion_replayed`,
   `assertion_replay_cache_full`).

**The replay cache** is in-process (the `--workers 1` contract,
[rate limits](rate-limits.md)). It holds 16,384 entries keyed by
SHA-256(`iss` "\n" `jti`), each held until its `exp`, and purges expired
entries before an insert.
- **It is keyed per client URL, not per row.** An assertion spent at one
  user's row cannot be spent again at another user's row for the same client.
- **A full cache refuses; it never evicts a live entry.** Evicting one would
  make its `jti` replayable (L2).
- **Only an assertion that passed steps 1–8 is recorded.** Unauthenticated
  garbage cannot fill the cache. Filling it takes about 50 validly signed
  assertions a second, against a `/token` limit of 10/min per address.

**The pre-phase** (`client_assertion.prephase`) is the only place the server
refetches a JWKS, and it is the narrow revision of "`/token` never fetches".
The handler awaits it **before** `async with async_session()`. It opens its
own short sessions and holds none across the network hop. A real-Postgres test
pins this: while the fetch is suspended, `pg_stat_activity` shows no
`idle in transaction` and `pg_locks` shows no lock. A lock held across a 10 s
fetch would be a stall any credential holder could cause.
1. **Gate.** The request carries an assertion that parses (steps 1–3, without
   the signature) and a credential: a `code`, a `refresh_token`, or a `token`
   at `/revoke`.
2. **Read and eligibility.** These run in a short read-only session that is
   closed before any I/O. Egress is keyed on an **eligible credential**, not on
   a `client_id` (Codex spec R1-1). All of these must hold:
   - for a code: unspent, unexpired, a matching `redirect_uri`, and a
     well-formed PKCE verifier whose S256 matches;
   - for a refresh or revoke token: unrevoked, unexpired, and inside its
     grant's absolute lifetime;
   - a submitted `client_id` matches the row, and is never a `cimd_` id;
   - the row is `private_key_jwt`;
   - the unverified `iss` equals the row's URL;
   - the assertion's alg equals the pin, when there is one.

   A rotated-away token is ineligible, so **the #182 reuse branch never causes
   a fetch**. These checks are **advisory**: they produce no response, record
   or write. The main transaction re-runs every check under its locks, so
   every existing response, #325's concealment and #326's refusal included, is
   what it would be without the pre-phase.
3. **Triggers.** There are two:
   - **kid miss:** the assertion's `kid` is not in the snapshot;
   - **stale:** `jwks_fetched_at` is older than `JWKS_MAX_AGE_SECONDS = 86400`.
     That equals the JWKS cache ceiling, so no snapshot is trusted longer than
     any cache entry could be.

   One refetch serves both. The event says `kid_miss` when both hold.
4. **Fetch.** The JWKS cache comes first. A hit is used for a kid miss only if
   it holds the `kid`, and for staleness only if it is within 24 h and newer
   than the row's time. Otherwise:
   - a 60 s per-`jwks_uri` cooldown applies (`JWKS_REFETCH_COOLDOWN_SECONDS`,
     1,024 entries, oldest replaced), armed at the end of every attempt,
     success or failure;
   - an in-progress refetch is joined;
   - the global in-flight cap of 8 applies;
   - the fetch is `cimd.fetch_jwks_guarded` (the `/authorize` fetch and
     `validate_jwks`).

   **There is no per-address charge.** The fetch needs a live credential for
   that row and is bounded to one per `jwks_uri` per minute process-wide.
   ChatGPT's token calls arrive from a shared egress pool, where an address
   budget would either be irrelevant or let one user's traffic block another's
   refresh. A busy cap is not an attempt, because nothing left the process, so
   it arms no cooldown and emits nothing.
5. **Write.** `UPDATE … SET jwks_snapshot, jwks_fetched_at WHERE client_id =
   :row AND jwks_uri = :uri_read AND jwks_fetched_at < :t` runs in its own
   short transaction, with `:t` the origin time. This is a compare-and-set: an
   approval that re-pinned a different `jwks_uri` meanwhile is never
   overwritten, and a snapshot never moves backwards.
6. **Failure** writes nothing and does **not** advance `jwks_fetched_at`, so
   the next request after the cooldown tries again. What happens next depends
   on the trigger:
   - stale only: the main phase verifies against the stored snapshot, so an
     outage at the client's origin never breaks an exchange or a refresh (L4);
   - kid miss: the main phase refuses `assertion_kid_unknown`.

**A successful refetch is authoritative.** It replaces the snapshot, so an
assertion whose `kid` the client has removed is refused `assertion_kid_unknown`
(the event's outcome is `kid_still_absent`). Removing a compromised key is
exactly what the stale trigger exists to honour.

**The refetch runs while `OAUTH_CIMD_ENABLED=false`.** The switch stops the
server accepting new CIMD clients and fetching documents named by
unauthenticated callers. Existing CIMD grants keep refreshing (#357). The
refetch fetches only a URL pinned on an approved row, for a credential holder.
Disabling it would strand every `private_key_jwt` grant at the client's next
key rotation and stop honouring key removal (L11). While the switch is off,
the metadata stops advertising `private_key_jwt`.

**`/revoke` without `client_id`.** For public clients, omitting it was a
universal bypass, and it stays the constant 200 for them. A `private_key_jwt`
caller may omit it. The assertion, verified against the credential-resolved
row with `iss`/`sub` equal to its URL, identifies and authenticates it (Codex
spec R1-3). With a live token:
- no assertion → 401 `assertion_missing`;
- malformed → 401 `assertion_malformed`;
- wrong `iss`/`sub` → 401 `assertion_claims_invalid`;
- valid → `{}` 200 and the family revoked.

That 401 is L15.

**Consequences, stated so they are not "fixed" later:**
- **A replayed, invalid or missing assertion never revokes anything.** Every
  assertion failure exits before any revocation write. The spent-code replay
  branch is reached only *after* a successful assertion. The #182 reuse branch
  never verifies, records or acts on one (L7).
- **Concealment is preserved.**
  - A spent code failing the assertion gets the unknown-code response.
  - A live credential gets the same `invalid_client` 401 for every sub.
  - `/revoke`'s `cimd_` and mismatch paths stay the constant 200.
  - The sub appears only on the record.
- **Cross-tenant.**
  - The assertion is always verified against the row the credential
    resolved, never a row looked up by URL.
  - Its `iss` must equal that row's URL.
  - Its `jti` is spent per client URL.

  The assertion proves "this is ChatGPT". The code with its verifier, or the
  refresh token, proves "this is user B's grant". No combination lets user A's
  credential reach B's grant.

**AS metadata**, only while `OAUTH_CIMD_ENABLED` is true:
- `token_endpoint_auth_methods_supported` is
  `["none","client_secret_post","private_key_jwt"]`;
- `token_endpoint_auth_signing_alg_values_supported` is
  `["RS256","PS256","ES256"]`.

Disabled, the document is byte-identical to before. `/register` still refuses
`private_key_jwt`, so the listing is true for CIMD clients only (L6). There are
no revocation-endpoint auth fields (L13).

**Logging.** No assertion, `kid`, `jti`, key, JWKS byte, `jwks_uri` or
unverified `iss` is ever logged. The new reasons and the
`oauth_client_jwks_refetched` event are in
[security event logging](security-event-logging.md).

**No new settings.** Every bound is a module constant:
- in `cimd.py`: `JWKS_MAX_KEYS`, `RSA_MIN_BITS`, `RSA_MAX_BITS`,
  `JWKS_CACHE_ENTRIES`;
- in `client_assertion.py`: `ASSERTION_MAX_BYTES`, `MAX_LIFETIME`, `SKEW`,
  `JTI_MAX_CHARS`, `REPLAY_CACHE_ENTRIES`, `JWKS_REFETCH_COOLDOWN_SECONDS`,
  `JWKS_MAX_AGE_SECONDS`.

The `OAUTH_CIMD_*` settings govern the `/authorize` JWKS fetch unchanged.

**Accepted limitations (#420)**, recorded so they are not re-fixed when
re-reported:
- L1 The `jti` replay cache is per process and is lost on restart. An assertion captured before a restart can be replayed within its ≤ 330 s life, but only together with a valid code and verifier, or a refresh token.
- L2 A full replay cache refuses valid assertions until entries expire. This is fail-closed by design.
- L3 An assertion without `kid` is refused when the snapshot has more than one key compatible with its alg.
- L4 A key the client removes stays usable through the stored snapshot for up to about 24 h after the last successful fetch, plus up to the 60 s cooldown. It stays usable for longer while the client's origin is unreachable or serves an invalid JWKS, because a failed stale refetch falls back to the stored snapshot (owner decision, 2026-11-07).
- L5 Timing distinguishes a request that triggered a refetch.
- L6 DCR clients cannot use `private_key_jwt` although the metadata lists it, and DCR clients that send assertion parameters have them ignored.
- L7 A rotated-away refresh token of a `private_key_jwt` client revokes its family without client authentication (#182 unchanged). A holder of an old refresh token can end the grant but not use it. **Owner-accepted 2026-11-07.**
- L8 The `jwks_uri` is pinned per row and changes only at an approval. A withdrawn document ends nothing.
- L9 Only RS256, PS256 and ES256 are supported. No EdDSA, no `client_secret_jwt`, no mTLS.
- L10 A `private_key_jwt` → `none` change in a client's document is refused at approval until the user deletes that client in the panel. **Owner-accepted 2026-11-07.**
- L11 The kid-miss and stale refetches run while `OAUTH_CIMD_ENABLED=false`.
- L12 The token-endpoint URL is accepted as `aud` besides the issuer, which keeps the residual audience-injection exposure of clients that build `aud` from a malicious AS's metadata.
- L13 The metadata advertises no revocation-endpoint auth methods, as before.
- L14 A compromise of the client's origin is a compromise of the client: the JWKS is trusted on the same basis as the document.
- L15 At `/revoke`, a holder of a live `private_key_jwt` client's token who omits `client_id` and the assertion gets `invalid_client` 401 rather than the concealed 200. That tells them the token is live, which a bearer token's holder can learn at `/mcp` anyway.
- L16 The pre-phase's eligibility checks run on an unlocked read. A credential that is spent, rotated or revoked concurrently can still cause one bounded refetch, which the cooldown caps. The main transaction decides the response.
