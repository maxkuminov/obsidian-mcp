# Usage attribution

> Read before touching `usage_logs`, `_log_usage`, or the actor columns on `transfer_tokens`.

## In short: decisions not to undo

- **Tool-body outcomes are typed internally.** Only the terminal `BodyOutcome`
  (or `ReadNoteResult` private outcome) drives usage classification; never
  infer failure from prose or a note's forged `MCP-REFUSAL` text. Partial writes
  retain publication uncertainty and cannot claim `nothing_written`. Body
  refusals remain executed work; shadow pressure cannot replace their actual
  outcome.
- **Bookkeeping writes commit asynchronously; credential writes never do**
  (#279). `SET LOCAL synchronous_commit = off` is issued in exactly three
  places — the `api_keys.last_used_at` UPDATE (itself skipped when the stamp
  is < 60 s old), `_insert_usage`, and quota admission — so a Postgres crash
  can lose up to ~600 ms of usage rows or quota increments (L1/L2, the latter
  undercounting in the caller's favour). Token rotation/revocation, code
  exchange and transfer-token writes stay synchronous; an AST test pins the
  allow-list. The async commits were sized for PGDATA on a spinning disk
  (~40–100 ms per fsync'd commit); since 2026-09-23 the reference deployment's
  PGDATA is on NVMe (~2.5 ms), so they now matter far less, but they stay.

## Usage attribution is denormalised, because the credential can be deleted

`usage_logs` carries `actor_kind` (`api_key` | `oauth`), `actor_label` (the
key's name or the OAuth `client_name`) and `actor_ref` (the key's `omcp_`
prefix or the `client_id`) — migration 015, all nullable, all written at call
time. `/admin/usage` renders them and keeps its LEFT JOINs only as the
fallback for rows written before 015.

The join alone was the bug (#77). Both FK columns are allowed to lose their
target while the log row stays, and both do so on the operator's most urgent
path: `usage_logs.oauth_token_id` is `ON DELETE SET NULL` and
`oauth_tokens.client_id` is `ON DELETE CASCADE`, so deleting an OAuth client
unattributed every line it had produced; `usage_logs.key_id` has **no
`ON DELETE` at all**, so the panel `UPDATE usage_logs SET key_id = NULL` before
deleting a key, with the same effect. An operator who stops a suspect
credential and then opens the Usage page to see what it did was shown
"unknown" for exactly the rows they came to read.

- **The label is bound by `APIKeyMiddleware`, not looked up by `_log_usage`.**
  `current_actor` (a ContextVar beside `current_user_id` / `current_vault_root`
  in `src/auth/session.py`) is set from the credential row the middleware has
  already loaded, and it is read *before* the tool runs rather than seconds
  later when the credential may be gone. The API-key branch has the `APIKey`;
  the OAuth branch gets `client_name` from **the token lookup itself**, which
  `outerjoin`s `oauth_clients` and returns `(token, client_owner,
  client_name)` — one statement feeding the cross-user check and the label, so
  an ownerless OAuth request still issues exactly one query, as it did before.
  Do not add a second `oauth_clients` select; that is a round trip on the
  hottest path in the server. `_actor_columns()` returns `{}` when the
  ContextVar is unset, so a writer outside a request keeps the pre-015 row
  shape.
- **A dangling FK must not take the row down with it.** A tool call can outlive
  its own credential — the operator deletes the key or the client while a slow
  call is running — and the insert then names a row that is gone. `_log_usage`
  catches **only** `foreign_key_violation` (SQLSTATE 23503), rolls back and
  retries **once** with `key_id`/`oauth_token_id` cleared and `actor_*` kept;
  that is the same end state the panel's own key delete produces, so the reader
  already handles it. `user_id` is dropped only when it is the constraint that
  failed, because the panel scopes a non-admin's page by `user_id`. Since #193
  it also **returns whether the row landed** — `True` inserted, `False` gave
  up. Swallowing every failure is still right for the success path (a call that
  has already written to disk must not be failed by its own bookkeeping), but
  the one caller that has to *report* the audit could not otherwise tell:
  `_tracked`'s exception handler emits `tool_usage_log_failed` on `False`, so
  the log distinguishes "the tool failed and here is its row" from "the tool
  failed and the row is missing". Coalesced refusal writers also retain their
  pending counts when a row does not land. The
  error arrives wrapped twice and the layers carry different things: SQLAlchemy's
  `.orig` is the asyncpg *dialect's* error (SQLSTATE, no constraint name),
  whose `__cause__` is asyncpg's own (constraint name). `_error_chain` walks
  both and falls back to the message text — reading `orig.constraint_name`
  alone finds nothing and silently degrades every recovery to "assume it was
  `user_id`". An unresolvable name deliberately clears all three: losing the
  scoping beats losing the row. The broad `except` stays last: usage logging
  must never fail a call that already did its work.
- **`True` means "committed and visible", not "durable across a server
  crash" (L2, performance-2026-09 #279).** `_insert_usage` issues
  `SET LOCAL synchronous_commit = off` as the first statement of its
  transaction, for the initial insert and the FK-cleared retry alike, so the
  usage row no longer waits on a WAL flush (~40–50 ms when PGDATA was on an
  HDD; ~2.5 ms since the reference deployment moved it to NVMe on 2026-09-23). An asynchronously committed row is visible to every other session
  at commit, so `write_usage_row` still returns `True` only after a commit a
  second session can read, and the writer lease, the single FK retry and the
  #193 coalescer requeue are unchanged (save the #310 drop of an unstorable
  row, below). What is weakened is durability across
  a **PostgreSQL server or host crash**: rows committed in the preceding
  ~600 ms (`3 × wal_writer_delay`) can be lost. An application crash or
  restart loses nothing committed, and WAL is flushed in order, so a later
  synchronous commit (a revocation, say) is never kept while an earlier async
  row is lost. `SET LOCAL` ends with the transaction; it does not ride the
  pooled connection into the next checkout
  (`tests/integration/test_perf_async_commit_pg.py`). The same window applies
  to the `api_keys.last_used_at` stamp, which is also written at most once per
  60 s per key now (L5), so the panel's "last used" is accurate to a minute.
- **It is a snapshot, not a view.** 015's backfill is guarded on
  `actor_kind IS NULL` and so is any re-run. Re-deriving the label from the
  credential's present state would rewrite history on every rename. A row
  carrying a label beside a NULL `actor_kind` is therefore an *error*, not
  something to fix up: the guard would relabel it from whatever credential it
  points at now, overwriting an attribution 015 did not write.
- **The three columns are one owned unit, and the COMMENT marker is what owns
  them.** 015 creates all three and stamps each with
  `denormalised actor, written at call time (015_usage_log_actor)`; on a
  re-run it completes only a set that is all present, exactly typed, nullable,
  default-free **and marked**, and refuses anything else (a partial set, a
  `NOT NULL` column, a foreign one) naming what it found. `downgrade()` drops
  only marked columns, all-or-nothing. Type and width are a coincidence anyone
  could reproduce; the marker is the only evidence that *this* scheme wrote the
  values, which is the whole basis for showing them to an operator as an audit
  trail. The same string is declared on the model columns
  (`UsageLog._ACTOR_COLUMN_MARKER`) so `alembic check` compares it — keep the
  two byte-identical or the check goes dirty.
- **Nothing is invented.** 015 labels a row from the credential its own FK
  points at, or leaves it NULL — no guess-by-`user_id`, because two of a
  user's keys are different actors. A NULL row renders
  "unknown (credential deleted)", which is a gap in the audit trail rather
  than a gap in the data, and says so.
- **The OAuth Delete was not weakened to protect the log.** Replacing it with
  a per-token revoke is a *worse* stop — per #64 a client whose row survives
  refreshes its way back — so the delete keeps all four cascades
  (`oauth_tokens`, `oauth_codes`, `transfer_tokens`, and the `SET NULL` on
  `usage_logs.oauth_token_id`) and the confirm text changed instead: it now
  states that the tokens are deleted, that transfer links minted under them
  stop working, and that the usage history stays attributed. **Do not
  interpolate `client_name` into that `confirm()`** — Jinja escapes an
  apostrophe to `&#39;`, the HTML parser restores it before the JS string is
  parsed, and the `onclick` throws, which submits the form *unconfirmed*.
- **`usage_logs.key_id` still has no `ON DELETE`, deliberately.** That is
  unchanged here and the panel still NULLs it by hand; the whole point is that
  the label survives it, which
  `tests/integration/test_schema_check.py::test_the_label_survives_the_panel_deleting_an_api_key`
  runs as the real two-statement sequence.
- **Transfer rows carry the actor from mint** (migration 017, the 015 register:
  marker-owned nullable columns on `transfer_tokens`, snapshot never re-derived,
  orphan-label refusal before any backfill). `mint_token` splices in the actor
  `APIKeyMiddleware` already bound — one shared reader,
  `src.auth.session.actor_columns`, so mint and `_log_usage` cannot drift in
  truncation — and `_log_row` copies it at redemption. The backfill labels
  `transfer_tokens` only, from the row's own FK; it writes nothing to
  `usage_logs`, because no usage row references the token that produced it.
  The honest gap is rows written between 015 and 017: they keep join-only
  attribution and render as unattributable when the joins miss. The label
  authorises nothing — redemption still resolves the credential row.
- **A transfer token names at most one minting credential**, and since 017 the
  database says so: `ck_transfer_tokens_one_credential`
  (`key_id IS NULL OR oauth_token_id IS NULL`), created and marked by 017 and
  resolved through `pg_constraint` — a same-named `CHECK (true)` would satisfy
  a lookup by name. Both NULL stays legal; that is the single-user and sandbox
  shape. It exists because nothing in a two-credential row records *which* of
  them minted it, so the API-key backfill would have labelled such a row purely
  by running first and the OAuth statement's `actor_kind IS NULL` guard would
  then have skipped the row it had just mislabelled — an invented attribution,
  rendered to an operator as an audit trail. 017 refuses such rows by id before
  either backfill, and `transfer.Identity.__post_init__` refuses the same state
  in the app. Unreachable today (`APIKeyMiddleware` clears both ContextVars and
  fills one branch), which is why it is asserted rather than assumed.
- **The deploy window is declared, not closed.** The deploy migrates and *then*
  recreates, so a mint served by the old code between 017's backfill and the
  recreate inserts a row with all three actor columns NULL. That is the tail of
  the same 015→017 gap: it renders through the join fallback like every pre-017
  row and degrades only if the credential is later deleted. Symmetric with
  016's treatment (NULL record ⇒ re-derive; NULL label ⇒ join fallback). No
  barrier and no quiesce: the window is seconds long and the fallback works.


## What reaches `params` is rendered, not trusted (#310)

`usage_logs.params` is JSONB, and what goes into it is the caller's own
arguments (bound by `named_params()`, top-level strings truncated by
`_truncate_params`) plus server telemetry (`timing.current()`, which includes
`result_paths` and `source_path`, which are vault paths). SQLAlchemy serialises it with a plain
`json.dumps`, because no `json_serializer` is set on the engine. Python's JSON
layer accepts three things PostgreSQL's `jsonb` refuses, each with a class-22
SQLSTATE:

- **U+0000** in a string. `json.dumps` writes `"\u0000"` and `jsonb` refuses it (22P05).
- **An unpaired surrogate.** `json.dumps` writes the escape and `jsonb` refuses it.
- **A non-finite float.** `json.dumps` writes the bare `NaN` / `Infinity`, which is not JSON (22P02).

All three arrive over the wire, because the Streamable HTTP transport parses
the body with `json.loads`. Unrendered, the row was lost. A NUL in any logged
argument therefore kept a call out of `usage_logs`, and the
`argument_not_encodable` refusal (#149) lost its own row because the row
quoted the surrogate it refused. The coalesced refusal rows were also
retried forever (see [rate limits](rate-limits.md)).

**The renderer** is `render_usage_params` in `src/services/usage_params.py`.
It runs **once**, at the top of `_write_usage_row_admitted`, which is the one
function every MCP-side row passes through after every telemetry and
observation merge. The FK-cleared retry is built from its output. It does not
run in `named_params()`, the place the issue first suggested, because that
would have missed the telemetry merge, and a telemetry path such as `source_path` can hold a
surrogate-escaped non-UTF-8 filename. An absent `params` stays absent and
`None` stays `None`.

- **The decision is per top-level key.** A top-level value is stored byte for
  byte unless it contains, at any depth, an unstorable string (key or value),
  a non-finite float, a non-string key, or a non-JSON type. A clean row is
  unchanged and has no marker.
- **Inside a rendered value, every string follows one grammar:** `\` → `\\`,
  U+0000 → `\x00`, an unpaired surrogate → `\udXXX` (lowercase, what
  `backslashreplace` emits). Every backslash then begins exactly one of those
  sequences, so a NUL the caller sent (`\x00`) cannot be confused with the
  literal four characters `\x00` (stored `\\x00`). `\0` was rejected because it
  is ambiguous against a following octal digit.
- **Other conversions.** Non-finite floats take the #154 tokens `.nan` / `.inf`
  / `-.inf` (`vault.non_finite_token`). Tuples and sets become lists. Any other
  non-JSON value becomes its escaped `str()`. Non-string keys become their
  string form, and **the first key wins** a post-render collision, which is
  the indexer's `_jsonb_value` rule.
- **`params["rendered_params"]`** is a sorted list of the rendered top-level
  keys. The name is reserved, and a test enumerates every tool parameter and
  marker to prove it.
- **Total and unbounded in depth.** The walk is iterative with no depth limit.
  A container already on the current path becomes `<cycle>`. A value that
  cannot be rendered (a raising `__str__`) becomes `<unrenderable>` and is
  listed, and the server's markers on the row survive.
- **Length.** Truncation runs first and counts code points, so a stored
  top-level string is at most 6 × 200 + 1 characters. Nested strings were
  never truncated, and they grow by at most 6×.
- **Not covered: the transfer rows** (`upload_file`, `download_file`,
  `src/transfer/routes.py` `_log_row`). They are written in their own session
  from a `transfer_tokens.path` that PostgreSQL already stored as `text`, plus
  an integer, so they cannot carry any of the three values. A test pins the
  shape.

Accepted, audit-only ambiguities:

- **L1.** A rendered NaN (`".nan"`) and a caller-sent string `".nan"` in the
  same value look the same.
- **L2.** A non-string key can collide with a string key. That is reachable
  only through `transforms` or in-process callers, because JSON keys are
  strings.
- **L4.** A non-finite *server-measured* timing would render as a token and
  break the unguarded `::double precision` cast in
  `usage_stats.phase_breakdown`. Those timings are monotonic-clock deltas, so
  this cannot happen.

`write_usage_row` still returns a bool. `write_usage_row_outcome` returns
`landed | failed | unstorable`, and `unstorable` (class 22, 54000, a bare
`UnicodeEncodeError`, classified by the indexer's `poison_sqlstate`) is what
the refusal coalescer drops instead of requeueing.


## The read-only consumer (#160)

`/admin/performance` aggregates `usage_logs` and writes nothing. The SQL lives
in `src/services/usage_stats.py`; two things about it are load-bearing.

- **One predicate for "the body did not run", enumerated, never broad.**
  `_tracked` refuses some calls *before* the tool body executes and logs the
  refusal like any other call — same tool, same actor, a `duration_ms` of
  roughly zero, a `response_size` of the refusal string. Those rows are real
  history and stay in the log, but folding them into a latency percentile is how
  a tool that is refusing five thousand times an hour comes out looking fast. So
  the aggregates filter on `pre_body_refusal_sql()` and the per-tool refusal
  count uses **the same expression**: one helper, two consumers, no drift. Two
  hand-written predicates agree until somebody adds a third marker to one of
  them.

  It matches exactly nine things and nothing else: `over_quota: true` (the
  quota gate, #162, declared here ahead of the gate that writes it so the two
  land as one contract), `error = 'no_vault_assigned'`,
  `error = 'argument_not_encodable'`, the three vault-root quarantine
  markers the same admission gate writes (#199) —
  `error = 'vault_root_overlap'`, `error = 'vault_root_unexaminable'` and
  `error = 'vault_root_not_ready'` — and the rate controls' two (#188, #194),
  `error = 'rate_limited'` and `error = 'argument_too_long'`, plus enforced
  concurrency admission's `error = 'slot_timeout'` (#261; `enforce` only — a queue-mode overrun is not a refusal). A broad match — `params ? 'error'`, or
  `params->>'error' IS NOT NULL` — is wrong in a way that is invisible on the
  page: `_VAULT_REASSIGNED_MARKER`, `_CONFIRMATION_UNAVAILABLE_MARKER` and
  `_ANCHOR_LOST_AT_PUBLISH_MARKER` are written by tools whose bodies *ran*,
  resolved a vault, did the work and then refused to publish. Excluding those
  hides the slowest write path in the server from the one view built to find
  slow paths. **Every marker added to `_tracked` has to be classified
  deliberately** — pre-body or not — and only the pre-body ones belong in the
  predicate.

  **The classification rule, stated once: a marker belongs to exactly one side
  of the body/no-body line, and two branches on opposite sides may never share
  a value.** `vault_anchor_lost_at_publish` exists because that rule was broken
  once. `_confirmed_publication`'s `VaultAnchorUnavailable` branch logged
  `no_vault_assigned` — reasonable-looking, since both mean "no usable vault
  root" — but the admission gate writes that value *before* any body runs while
  this branch is reached from inside a mutating tool that has already resolved
  a root, read the note and computed the write. Filed under the pre-body value
  (reachable through the #88 race) the most expensive refusal the server logs
  was silently absent from every percentile. When a new refusal reads like an
  existing marker, check which side of the line it is on before reusing the
  string; a new value costs nothing and a shared one mis-measures in a
  direction nobody can see from the page.

  **The register, as of #261.** Pre-body: `no_vault_assigned`,
  `argument_not_encodable`, the three vault-root quarantine markers
  `vault_root_overlap`, `vault_root_unexaminable` and `vault_root_not_ready`
  (#199), the boolean `over_quota` (#162), and the rate controls' two —
  `rate_limited` (either per-principal token bucket, with `rate_limit_scope`
  saying which) and `argument_too_long` (the declarative argument length cap),
  both written by gates that run *above* the tool body and neither of which
  did any work at all (#188, #194), plus `slot_timeout` for an enforced tool
  admission miss before quota. Post-body:
  `vault_assignment_changed`, `vault_confirmation_unavailable`,
  `vault_anchor_lost_at_publish`, `find_related`'s two operational
  failures, `related_source_not_found` and `related_source_not_embedded`, and
  the two the security-event change added — `permission_denied` (#192) and
  `tool_exception` (#193) — and `provider_input_rejected` (#194), which is
  post-body **although its caller-facing code is `argument_too_long`**: the
  body ran, resolved a vault and made a network round trip before the
  provider could reject the input, so enumerating it as a refusal would drop a
  real provider call out of the percentiles. That the operator-facing marker
  and the caller-facing code differ here is the classification rule applied,
  not an oversight: they answer different questions.

  Two `params` keys travel with `rate_limited`: `rate_limit_scope`, a
  **string** no reader casts (`principal` or `principal_write`, so a
  write-bucket refusal is never attributed to the general bucket), and
  `suppressed`, an **integer** read with a *guarded* cast. `suppressed` exists
  because `rate_limited` rows are **coalesced**: at most one row is written per
  `(principal, tool, marker, scope)` per `MCP_REFUSAL_LOG_INTERVAL_SECONDS`,
  and every reader must take a row to stand for `1 + suppressed` refusals
  rather than for one. The count is exact only after a flush — the indexer tick
  and the lifespan shutdown both drive one — and an abrupt kill loses at most
  one interval per key, which is the deliberate trade against a durable write
  per refusal, the amplification the coalescer exists to stop. A deferred flush
  writes from a **template captured when the window opened**, so it reads no
  ContextVar and needs no live credential; a row whose foreign key no longer
  resolves lands through the same 23503 recovery below. `argument_too_long` is
  deliberately **not** coalesced: it is refused below the general bucket, so
  its rate is already bounded by that bucket and a second mechanism would buy
  nothing.

  `slot_timeout` uses the same coalescer and guarded refusal weight, with
  `concurrency_scope` naming the saturated dimension and `queue_ms` recording
  the measured wait. An immediate miss has a zero wait budget; positive waits
  share one deadline. The admission gate precedes quota and opens no database
  session while waiting. Its permit, once granted, covers quota, the body and
  the audit tail, and is released even on cancellation. Only `enforce` writes
  this marker; `queue` never does (below).

  **Provenance: which mode and configuration wrote the row (#188 D8).**
  Whenever `MCP_CONCURRENCY_MODE` is not `off`, **every** row `_tracked`
  writes carries `params.concurrency = {"v": 2, "mode": "<mode>", "epoch":
  "<12 hex>"}` — executed calls, unpressured calls, every pre-body refusal,
  the coalesced `rate_limited` / `slot_timeout` templates, `tool_exception`
  rows and writer-merged rows. It is stamped by one helper
  (`_with_provenance`), and a coalescer template captures it **when the window
  opens**, so a deferred flush carries the mode and epoch the refusal happened
  under, not the ones live at flush time. `epoch` hashes every
  `mcp_concurrency_*` setting except `mode`, plus the tool-class mapping
  version: a mode change keeps it, any limit change moves it. The readiness
  evaluator reads **only** rows where `params->'concurrency'->>'v' = '2'` and
  requires one mode and one epoch per window, so a row without the object —
  anything written before #188, or in `off` — is invisible to every count and
  denominator rather than read as "no pressure". It is unconditional on
  purpose: marking only pressured rows would leave the denominator undefined
  (SR1-2).

  **`concurrency_shadow` (schema 2)** is attached only to the existing real
  usage row:

  ```json
  {"shadow": true, "schema": 2, "code": "auth_concurrency_limited",
   "basis": "observed_occupancy_zero_wait",
   "configured_wait_ms": {"transport": 2000, "tool": 5000},
   "observations": [{"stage": "auth", "scope": "global", "limit": 2},
                    {"stage": "tool", "scope": "light", "limit": 4}]}
  ```

  Observations are deduplicated, ordered by pipeline stage (request, auth,
  tool, writer) and capped at four, and the deciding observation is never the
  one truncated. Every shadow observation is a zero-wait capacity miss, so
  `code` is the **earliest** stage's — `slot_timeout` for the tool stage,
  `<stage>_concurrency_limited` otherwise. Before #188 it was the *last*
  observation's, which under-reported tool pressure about 11× to anyone
  counting by `code`; **tool pressure is counted from `observations`, never
  from `code`** (the evaluator's containment test is `observations @>
  [{"stage": "tool"}]`). `configured_wait_ms` reports the waits shadow did
  *not* apply. Earlier calls still ran, so this is an occupancy projection,
  not a replay of which requests enforcement would have admitted.

  **`concurrency_queue` (schema 2)** is the queue-mode counterpart:

  ```json
  {"schema": 2, "overrun": true, "code": "slot_timeout",
   "observations": [{"stage": "auth", "scope": "global", "limit": 2,
                     "waited_ms": 40, "overrun": false},
                    {"stage": "tool", "scope": "light", "limit": 4,
                     "waited_ms": 5000, "overrun": true}]}
  ```

  Observations include ordinary waits (`waited_ms > 0`, `overrun: false`) and
  overruns, ordered the same way. `code` is the earliest **overrun**'s, and
  `null` when nothing overran: an ordinary wait never sets a code, so the
  example's auth wait followed by a tool overrun reads `slot_timeout`.
  Truncation keeps the earliest overrun even behind four earlier waits.

  Both objects **annotate and never classify.** They replace no actual
  `error`, `body_outcome` or quota field and enter neither `executed_sql` nor
  `pre_body_refusal_sql`. A queue overrun whose body ran is executed work; an
  overrun the quota gate then refused carries `over_quota: true` and is an
  ordinary pre-body refusal. Request and auth observations reach a row only
  when the request got as far as a tool call; transport pressure without one
  goes to the bounded security event and the request-level
  `concurrency_counters` instead of an invented, unattributed usage row.

  **Timing keys.** `queue_ms` (the tool-stage wait) is recorded whenever the
  mode is not `off` — zero in shadow, which never waits — and is what E4/E5
  read in queue. `transport_queue_ms` (request plus auth wait, from
  `APIKeyMiddleware`) is recorded in queue and enforce only. Both are plain
  JSON numbers read through a `jsonb_typeof` guard.

  Every `write_usage_row` caller, including background coalescer flushes,
  acquires the shared writer permit before opening any database connection.
  The permit covers initial insert, rollback and FK retry; the failed session
  closes before the retry opens. The writer's own observation is merged into
  the same row through the same stage-ordered function — never a second row.
  Enforced writer-capacity failure returns `False`, counts `writer_refused`
  and emits `usage_log_failed` with `reason=concurrency_capacity`; a queue
  writer overrun **still writes the row** and counts `writer_overrun`.
  Coalesced counts remain pending on either `False` or cancellation;
  cancellation still propagates. Writer shadow pressure does not delay or drop
  a row.

  **What the page does with that, concretely.** The per-tool refusal count on
  `/admin/performance` is `sum(1 + suppressed) FILTER (WHERE <the predicate>)`,
  not `count(*)` — `refusal_weight_sql()` in `src/services/usage_stats.py`.
  Every non-coalesced marker carries no `suppressed` key, reads as NULL and
  weighs 1, which is what an uncoalesced refusal is, so one expression is
  correct for the whole enumerated set and there is no second code path. The
  figure is exact only *after a flush*: a window still open holds refusals no
  row represents yet, and the tick or the shutdown is what lands them.

  The cast is guarded on the `result_count` precedent
  (`src/services/search_analytics.py`) and **length-bounded** —
  `~ '^[0-9]{1,9}$'`, no sign, since a count cannot be negative. Both halves of
  that matter: `params` is JSONB whose contents this module does not control,
  and an unguarded `::bigint` on a non-numeric *aborts the statement* rather
  than returning NULL, which renders the whole window as an error page instead
  of one row with a wrong figure — while a length-unbounded `^[0-9]+$` admits a
  forty-digit literal that overflows `bigint` and raises in exactly the same
  way. A value failing the guard weighs 1: the row is still a refusal, only its
  suppressed tail is unreadable, and losing a tail beats losing the window.

  `related_source_not_found` and `related_source_not_embedded` were classified
  by the rule above and land on the post-body side: the body ran, resolved the vault and queried the database before
  either branch could be reached, so enumerating them as refusals would drop a
  real database round trip out of the percentiles. They are two values rather
  than one because they are different facts with different fixes — a caller
  naming a note that does not exist, and the embed pass not having reached a
  note that does. They exist at all because those branches used to log
  nothing: a `find_related` that never got as far as looking was
  indistinguishable in the log from one that looked and found nothing, and
  `/admin/search-analytics` reads the second as the signature fact about what
  a vault does not hold. The marker is what keeps the first out of that count.

  **The three quarantine markers are three and not one**, and they are not
  `no_vault_assigned`. They are all written by the admission gate, so they are
  all unambiguously pre-body — the classification rule above decides that for
  them rather than leaving it to judgement — but each names a different fact
  an operator acts on differently. `vault_root_overlap`: this account's root
  collides with another active account's, and the fix is an assignment or a
  mount corrected, with a second account involved. `vault_root_unexaminable`:
  the root could not be opened, so no overlap could be *ruled out*; the fix is
  a mount restored and there is no second account — recording it as an overlap
  would send an operator looking for a peer that was never observed.
  `vault_root_not_ready`: no snapshot has been published in this process yet,
  so nothing about the account is wrong at all. The lifespan publishes
  synchronously before the app serves, which makes a burst of that third value
  in the usage log the signal that detection is failing — a fact neither of
  the other two can carry. Reusing `no_vault_assigned` for any of them would
  tell an operator that an administrator unassigned a user whose users page
  plainly shows an assignment.

  The caller-facing wording for all three comes from `src/services/vault.py`
  and **names no other user, no other vault path and no note path**. The
  marker is the operator's half of that split: `usage_logs` says which reason
  refused the call, and the panel, the log line and the `indexer_runs` row are
  where the affected accounts and roots are named. The guard behind them — the
  two root checks, the snapshot's tri-state and the five pass entry points that
  publish it — is in
  [vault-roots-and-tenancy.md](vault-roots-and-tenancy.md).

  **`permission_denied` and `tool_exception` are post-body, and that is a
  decision, not an oversight.** Both are written by `_tracked`'s own code
  rather than by a tool body, which is exactly the shape that reads like a
  pre-body refusal, so the reasoning is recorded here rather than re-derived:

  * `permission_denied` is recorded at `_require_write`'s single definition, so
    all nine gated call sites inherit it — and `_require_write` is called from
    *inside* a tool body that has already passed the vault gate, the argument
    screen and the quota gate, and has already **spent its quota slot**. A
    refusal that consumed a slot and ran three gates did not have "no body".
    The accepted cost, stated because it is visible on the page: a read-only
    credential probing `create_note` five thousand times contributes five
    thousand near-zero rows to that tool's percentiles (residual R5). The
    honest fix is to move the write gate up into `_tracked`, which changes
    quota accounting and refusal ordering for nine tools; instead the refusal
    was made *visible* on `/admin/usage`, where an operator can see a
    read-only credential apparently writing for what it is.
  * `tool_exception` is by definition a body that ran — it is written by the
    handler that guards `await fn(...)` and nothing else. A tool that raises
    after eight seconds of I/O is the slowest path there is, and the one view
    built to find slow paths must see it. It also **wins over any post-body
    marker the body recorded before raising**: a `find_related` that recorded
    `related_source_not_found` and then raised is logged as `tool_exception`,
    because the exception is the outcome.

  Neither is in `PRE_BODY_REFUSAL_ERROR_MARKERS`, and adding either is not a
  tuning knob: it would drop those rows out of every percentile and move them
  into the refusal count, silently.

  **`error_type` is a reserved `params` key of type string** — the exception's
  class name, written only beside `error = 'tool_exception'`. It is reserved
  for the same reason `embed_ms`, `db_ms` and `over_quota` are: a reader reads
  it. Unlike those three, **no reader casts it** — `/admin/usage` selects it as
  text and renders it, so a row carrying nonsense there degrades to a nonsense
  label rather than a 500. It is still a class name and nothing else: a writer
  with something else to say about a failure uses a different key. Note that
  `error` (the marker) and `error_type` (the class) are two keys, never one —
  the marker is a closed vocabulary this register enumerates, and the class
  name is not.

  **Returned body outcomes are typed and post-body** (#263, closing R1).
  `tool_outcomes.BodyOutcome` carries a closed marker, caller Refusal and
  `refused`/`partial` disposition. Only the terminal result reaches the existing
  usage row as `error` and `body_outcome`; constructing a discarded helper
  outcome records nothing. The register is `BODY_MARKERS` in that module,
  including the six write-precondition codes and broad `validation_failed`
  where an existing ValueError catch cannot honestly name a narrower cause.
  These markers do **not** join the pre-body predicate: the body ran and quota
  admission already happened. Empty results, no-op edits, status lookups and
  ordinary note text containing a forged sentinel stay successful. Structured
  reads carry their outcome privately, outside their wire schema. A move that
  committed its rename but lost rewrites or metadata repair is `partial`;
  a later publication failure retains its existing usage-marker precedence
  even when the caller needs the moved note's `concurrent_write` code.
  Concurrency shadow metadata is namespaced separately and cannot replace an
  actual error or create a second request. Body exceptions still take
  `tool_exception` precedence; cancellation does not invent completion.

  Both halves are `COALESCE(..., false)`: `params` is nullable and `->>` on a
  missing key yields NULL, so without them the negation used by the executed
  filter would be NULL and PostgreSQL would drop every ordinary row on the
  floor. The marker strings are mirrored from `tools.py` rather than imported,
  because #162's quota gate imports `usage_stats` from `tools.py` and an
  import the other way closes the cycle. `over_quota` therefore travels in the
  *other* direction — imported by the writer from `usage_stats` — and is the
  one marker in the register with a single definition rather than a pinned
  pair; `tests/test_issue_160_refusal_predicate.py` pins the two copies equal, and
  `tests/integration/test_issue_160_performance_pg.py` seeds a row carrying
  some *other* `params.error` value and asserts it stays in the aggregates.

- **Phase timings are read where they exist, never zeroed.** `embed_ms` and
  `db_ms` come from `src/services/timing.py` and only search tools record them.
  The breakdown filters on `(params->>'embed_ms') IS NOT NULL` rather than
  `COALESCE(..., 0)`: treating a missing key as zero would drag every mean
  toward the number of tools that do not measure, which is not a fact about
  anything.

  **The casts are unguarded, and that is a constraint on future writers.** The
  page evaluates `(params->>'embed_ms')::double precision` and
  `(params->>'over_quota')::boolean` on every row of the window that carries the
  key. PostgreSQL raises on a value it cannot cast and the raise is not caught,
  so a single row whose `params` carries `embed_ms: "fast"` or
  `over_quota: "yes"` takes `/admin/performance` down with a 500 for the whole
  window that row falls in — for every user, until it ages out. Hence the rule:
  **`params` keys named `embed_ms`, `db_ms` and `over_quota` are reserved, and
  anything logging them must log a number, a number, and a real boolean.** A
  writer that wants to record something else about a phase gives it a different
  key. (`src/services/timing.py` is the only writer today and it records floats;
  the quota gate #162 must record a JSON boolean, not the string `"true"`.)

The page's one non-`usage_logs` source is the "Recent passes" card, which reads
`indexer_runs` (written by the indexer, see
[indexing and embeddings](indexing-and-embeddings.md)). Its owner column is
**joined live** from `users`, which is the opposite of the rule below and
deliberately so: an actor is a historical fact about who made a call, so it is
denormalised and survives the credential; an owner is a live fact about who a
row belongs to, the FK is `ON DELETE SET NULL`, and a stored label would go on
asserting whose vault a pass indexed after that user no longer exists.

Actor attribution on the slowest-requests table is the denormalised
`actor_*` columns first and the LEFT JOINs as the fallback — the same
`_usage_actor` reader `/admin/usage` uses, for the same reason (#77): resolving
by join alone renders "unknown" for precisely the credential an operator has
just deleted and come to investigate.


## The per-key daily quota (#162)

`api_keys.daily_request_limit` is a nullable integer: NULL is unlimited and is
what every key carries until an operator sets one. Enforcement lives in
`_tracked`, the same decorator the vault gate and the unencodable-argument
screen live in, and the code is `src/services/quotas.py`.

- **The counter row is the lock, and that is the whole design.** Migration 020
  adds `quota_counters(key_id, day, count)` with the composite PK `(key_id,
  day)` and an `ON DELETE CASCADE` FK to `api_keys`. Admission is one
  statement — `INSERT … VALUES (:k, :d, 1) ON CONFLICT (key_id, day) DO UPDATE
  SET count = quota_counters.count + 1 WHERE quota_counters.count < :limit
  RETURNING count`. A returned row admits; no row refuses. PostgreSQL evaluates
  that `WHERE` while holding the conflicting row's lock, so exactly `limit`
  calls are admitted per UTC day however many arrive at once. A
  `COUNT`-then-decide over `usage_logs` passes a sequential boundary test and
  fails a concurrent one — two calls both read "99 used, limit 100" and both
  run — which is why
  `tests/integration/test_issue_162_quotas_pg.py::test_exactly_n_tool_bodies_run_under_more_than_n_concurrent_calls`
  releases twenty tasks from one barrier onto a pool wide enough to hold them
  and counts *tool body executions*, not admissions. The composite PK is
  load-bearing rather than tidy: it is the arbiter `ON CONFLICT` names, and a
  single-column PK of the same name is a quota that never resets.
- **The gate is the last pre-body gate.** It runs after credential/vault
  resolution and after the argument screen, so a call refused for having no
  vault or for carrying an unpaired surrogate consumes nothing — a slot spent
  on a call that was never going to run is a slot an operator cannot account
  for. It commits in its **own** transaction, on its own pooled connection,
  released before the tool body starts: holding a connection across the body
  would turn a five-connection pool into a five-concurrent-call server.
- **Refusals never consume; admitted failures do.** The guarded UPDATE declines
  at the ceiling, so an agent looping on the refusal cannot push the number
  past it, and the next UTC day admits exactly `limit` again. An admitted call
  whose body then raises has already spent its slot and nothing gives it back.
  Both directions are deliberate: incrementing on completion would admit
  unboundedly many concurrent calls, and refunding a failure makes a tool that
  always fails free.
- **The marker is imported, not mirrored.** `over_quota` is the one `params`
  key that is a JSON **boolean**, and `tools.py` takes it from
  `src.services.usage_stats.OVER_QUOTA_PARAM` rather than declaring a second
  copy. That is the direction the import can run — `usage_stats` mirrors *its*
  two string markers from `tools.py` because the reverse would close a cycle —
  and it means the writer and the pre-body refusal predicate cannot disagree
  about the key's name at all. `usage_stats` enumerated it ahead of this gate
  shipping so the two would land as one contract. It must stay a real boolean:
  the performance page's cast is unguarded (see the reserved-keys rule above),
  and a row carrying the string `"true"` takes `/admin/performance` down with a
  500 for every user until it ages out.
- **The day is UTC, computed in Python and bound as a parameter** — never
  `now()::date`, which is the server's timezone. A limit that resets at an hour
  nobody administering it can name is not a limit anybody can reason about, and
  the refusal quotes the next UTC midnight verbatim so an agent can back off
  rather than spin.
- **Consumption is admissions since the limit was enabled, not requests since
  midnight.** The NULL-to-limited transition deletes the key's current-day
  counter row in the same transaction as the limit write; a limited-to-limited
  change keeps it. So a key that made forty calls this morning with no limit set
  reads 0/100 the moment a limit of 100 is set, and the keys page says so. The
  alternative charges an operator for traffic that was explicitly unlimited when
  it happened, which is the surprise that gets a limit turned off again. Raising
  a limit keeping the count is the same rule from the other side: those calls
  *were* admitted under a quota, and forgiving them would make "lower the limit"
  a way to grant more calls.
- **A key with no limit issues no quota statement at all.** The ceiling rides on
  the request as `current_daily_request_limit`, bound by `APIKeyMiddleware` from
  the `APIKey` row it has already loaded — the same "the row is in hand, do not
  add a round trip" rule the actor label follows. So the common case is two
  ContextVar reads and no SQL, and there is no query to regress on rather than a
  query whose result happens to be permissive.
  `tests/test_issue_162_quota_gate.py` counts statements, because nothing on any
  page would reveal that property going wrong.
- **OAuth is exempt by construction, not by a list.** The OAuth branch never
  sets the limit, so the default None stands; any future credential kind is
  exempt the same way until somebody deliberately binds a ceiling for it. v1
  exempts OAuth because panel OAuth is the operator, and an operator locked out
  by a ceiling they set on themselves cannot raise it.
- **A database failure is not silently "unlimited", and not silently anything
  else either.** If the admission statement raises, the exception is logged
  (`quota_admission_failed`, with the key id, the accounting day and the
  exception type) and re-raised, so the call does not run. Swallowing it would
  mean a database blip quietly disables every configured ceiling, which is the
  one failure mode nobody would notice; keys with no limit never reach the code,
  so nothing that was working before can start failing because of it. The log
  line matters because the raise happens *before* `_log_usage` — an enforcement
  outage would otherwise leave no record anywhere naming the key it happened to.
- **The refusal's reset instant comes from the admission, never from a second
  clock read.** `admit()` reads the clock once to pick the accounting day and
  returns it on the `Admission`; `quota_refusal_message` is handed
  `Admission.reset_at` and recomputes nothing. A refusal that straddles UTC
  midnight otherwise decides against day D and then describes day D+1's
  midnight as though it were D+2's, telling an obedient agent to back off for
  nearly two days when its quota was milliseconds from resetting — a
  self-inflicted outage produced entirely by the one non-deterministic thing on
  the path. `reset_instant` therefore takes a **date**, not a clock reading, so
  the mistake cannot be reintroduced by passing `now`.
- **Only tool calls consume quota; `/transfer/*` redemptions do not.** The
  public transfer routes are served by `src/transfer/`, not by an MCP tool, so
  they never pass through `_tracked` and never touch the counter. What consumes
  the slot is the **mint** — `request_upload`, `request_download` and
  `import_from_url` are ordinary `_tracked` tools — so a key that reaches its
  ceiling can still complete uploads and downloads for capabilities it minted
  earlier, and cannot mint new ones. That is the intended shape: a capability is
  a promise already made, and revoking it belongs to the transfer token's own
  expiry and to key revocation, not to a daily request ceiling. It does mean the
  quota bounds requests to the *server*, not bytes over the wire.
- **Zero is refused at both layers.** `daily_request_limit` is constrained to
  NULL or 1..1,000,000 by `ck_api_keys_daily_request_limit` and by the panel's
  own validation. Zero would make the guarded UPDATE decline every call forever,
  and a key that refuses everything reads to its operator as an outage rather
  than as a setting — revoking the key is the way to stop it. Both layers,
  because a constraint is what makes the invariant true of the data and a
  message is what makes it fixable.
- **Counter rows are pruned opportunistically**, by the admission whose
  `RETURNING count` is 1 — the INSERT branch, i.e. the first call of a new UTC
  day for that key. The **trigger is per-key; the scope is global**: that one
  call deletes *every* key's rows older than the cutoff, not just its own,
  which is the only reason the table stays bounded — what accumulates is rows
  belonging to keys nobody is calling any more, and a per-key prune is by
  construction never run for those keys again. At most once per key per day,
  never on the contended path, and its failure is swallowed: a call that has
  already been admitted must not be turned into an error by housekeeping. The
  accepted cost is that the request which happens to be a key's first of the
  day pays for the housekeeping, before `admit()` returns — one indexed DELETE
  over a table holding at most one row per key per retained day, rather than a
  background scheduler this server does not otherwise need.


## The filtered usage views (#162)

`/admin/usage` reads through `src/services/usage_filters.py`, a peer of
`usage_stats.py` rather than part of it: that module answers the performance
page's question and has its own load-bearing rule about which rows count as
executed. They share the window vocabulary by import, because two lists of
selectable windows is how two pages start disagreeing about what "7d" means.

- **The owner scope is not a filter.** `user_id` appears twice and the two are
  different things. The scope is the viewer's tenancy — NULL for an admin, their
  id otherwise — and it is applied unconditionally, after everything the client
  sent; the `user=` filter is only an admin's choice of whose rows to read and is
  not offered to a scoped viewer at all. A non-admin cannot widen their view by
  editing the query string, which
  `tests/test_issue_77_usage_attribution.py` and the PG module both pin.
- **Unknown filter values clamp to "no filter"**, never to a 422 and never to a
  value passed through to SQL — the same treatment `normalize_window` gives an
  unknown window, for the same reason: the selectors are links and a stale
  bookmark should render. The fallback is always the *less* specific view, and
  the scope clause is applied on top of it either way.
- **Deleted actors keep their line.** The per-actor totals group by the
  denormalised `actor_*` columns and fall back to the LEFT JOINs, which is
  `_usage_actor`'s rule verbatim: a credential the operator has just deleted and
  come to investigate must not render as "unknown" (#77). The key selector can
  only offer keys that still exist, so the unfiltered view is where that history
  lives, and that is stated in the module rather than left to be discovered.
- **`ix_usage_logs_key_id_created_at`** (migration 020) is what makes the
  per-key filter a range scan instead of a window scan that discards most of
  what it reads.


## Search result telemetry (#161)

The search tools record three more `params` keys — `result_count`,
`result_paths` and (`find_related` only) `source_path` — through the same
`timing` holder the phase timings ride on. The contract, the byte budget and
why the budget is enforced at the record site rather than downstream are
written down in [search](search.md); what belongs here is what they mean for
this table.

- **They are reserved keys with declared types**, for the reason `embed_ms`,
  `db_ms` and `over_quota` are: a reader casts and unnests them.
  `result_count` is an int, `result_paths` a JSON array of strings,
  `source_path` a string. A writer with something else to say about a result
  set uses a different key.
- **The reader guards its casts anyway.** The performance page's casts are
  unguarded and that is a standing constraint on future writers; the analytics
  page took the other half of the deal as well — it tests
  `params->>'result_count'` against an integer pattern and
  `jsonb_typeof(params->'result_paths') = 'array'` before reading either. Both
  belts, because the failure mode is a 500 on the whole window for every user
  until the bad row ages out, and the search keys are written on the hottest
  read path in the server.
- **`_truncate_params` does not see them.** `_tracked` truncates the *named*
  arguments and then merges the holder over the top. That is why the paths
  value carries its own 10-path / 2048-byte bound, and why `find_related`'s
  grouping key is the separate `source_path` and not the named `path`, which
  is cut at 200 characters and would collapse distinct long paths onto one row.
- **`hybrid_search` (#354) reserves six more keys**, written through the same
  holder: `arms` (string, `"both"` or `"keyword_only"`), `semantic_unavailable`
  (string, `"provider_error"` or `"provider_input_rejected"`, present only on a
  keyword-only row), `keyword_rows`, `semantic_rows` and `overlap` (ints: notes
  in the keyword arm, in the semantic arm, and in both) and `rrf_k` (int, the
  fusion constant used). Its `result_count` / `result_paths` are the rows it
  **rendered** after the response bound, not the service's page. **A
  keyword-only row carries no `error` marker**: the embedding provider failed
  but a real, labelled result was returned, so the row stays analysable on
  the panel and minable by the search-eval harness, unlike
  `semantic_search`'s provider failure, which is a refusal or an exception.
- **The reranker (#367) reserves five keys** on `semantic_search` and
  `hybrid_search`: `rerank` (bool, the argument, on every row of both tools),
  and on a `rerank=true` row `reranked` (bool, always), `rerank_reason`
  (string, one closed code such as `timeout` or `not_configured`, only when
  `reranked` is false), `rerank_ms` (int, the exchange time, only when a
  request was sent), `rerank_candidates` (int, the candidate notes scored or
  considered) and `rerank_documents` (int, #402: the documents allocated to
  them, at most `RERANK_MAX_DOCUMENTS`). `result_paths` are the rendered rows in final, reranked order.
  **`reranked: false` is not an error marker**: the call returned the honest,
  labelled unreranked page, so the row stays analysable and minable.
- **Search confidence (#389) reserves three keys**, on every **page** of
  `semantic_search` and `hybrid_search` (the zero-result and keyword-only
  pages included) and whatever `SEARCH_LOW_CONFIDENCE_SIMILARITY` is:
  `confidence` (string, `"ok"` or `"low"`, the header token the page
  carried), `top_similarity` (float rounded to three decimals: the best
  similarity of the call's candidate set before rerank and the cap, present
  only when a candidate existed — so absent on a keyword-only page and an
  empty one) and, on `hybrid_search` only, `keyword_all` (int, the
  `match: all` keyword note count, the rule's evidence). They are recorded
  with the threshold at its default 0 so the calibration recipe has evidence
  from day one. **None is an `error` marker**, and a refusal — including
  `semantic_search`'s provider-input rejection — records none of them. A row
  is "post-change" for the harness's `confidence` tabulation exactly when it
  carries `confidence`; the search-eval export projects all three.

**The identity rule for anything reading these keys: `(usage_logs.user_id,
path)`, matched NULL-safely.** A path is unique only within an owner —
`uq_notes_metadata_user_id_file_path` says so in the schema, with
`NULLS NOT DISTINCT` — so `Daily/2026-08-29.md` names a different note in each
user's vault. A grouping or coverage join on the path alone would merge two
tenants' analytics into one row and tell each of them things about the other's
vault. `IS NOT DISTINCT FROM` rather than `=` because both sides are nullable
and both are NULL in exactly the shape that matters most: single-user mode
writes NULL on every log row and every note, and `usage_logs.user_id` is
`ON DELETE SET NULL`, so a deleted user's rows join the ownerless slice rather
than vanishing. That is the honest reading — those rows *are* now unattributed
— and it is the same treatment the ownerless indexer passes get.

## What the task tools log (#428)

The task tools log through the same `_tracked` named-parameter list and the
#310 renderer as every other tool. **Ids and flags, never task text.**

| Tool | Logged arguments | Result-side keys |
| --- | --- | --- |
| `complete_task` | `path`, `id`, `done_on`, `dry_run`, `expected_hash` (as presence: `true` / `false`) | `task_refresh`, `task_write_attempts` |
| `update_task` | `path`, `id`, `status`, `clear`, `dry_run`, `expected_hash` (presence) | `fields` (the **names** of the fields set), `task_refresh`, `task_write_attempts` |
| `add_task` | `path`, `section`, `dry_run`, `allow_duplicate` | `similar_count`, `task_refresh`, `task_write_attempts` |
| `move_task` (#430) | `path`, `id`, `to_path`, `to_section`, `dry_run`, `allow_duplicate`, `resume`, `expected_hash` and `to_expected_hash` (each as presence) | `move_outcome`, `task_refresh` (source), `task_refresh_to` (destination), `task_write_attempts` (as `<phase 1>/<phase 2>`) |
| `task_agenda` | `date`, `days`, `folder`, `tags`, `exclude_tags`, `scope` | |
| `list_tasks` | the #350 arguments plus every new one, `text` included | |

- **Never logged**: the `text`, `append_context` and `context` of a write
  tool, and any field value `update_task` sets (the due date, the rule
  text): only the field names. A task's description is note content.
- `list_tasks(text=…)` **is** logged, like `keyword_search`'s `query`: it is
  the caller's search terms, not note content, cut at 200 characters as
  every top-level string is.
- `task_refresh` is `refreshed`, `lagged:<code>` (`lock_timeout`,
  `root_changed`, `not_indexed`, `superseded`, `not_utf8`,
  `derivation_failed`, `error`) or `skipped` (a dry run or a no-change call:
  nothing was published). A lag is **not an error marker**: the write
  stands, and the response said `index: may lag (<code>)`.
- **Since #432 `edit_note`, `set_frontmatter`, `write_file` and
  `delete_note` carry `task_refresh` too**, as `refreshed` or
  `lagged:<code>`, and **only when a refresh (or `delete_note`'s clear)
  was attempted**: a write to a note with no checkbox on either side logs
  exactly the params it logged before. Their responses never mention it,
  so the usage row is the only record of a lag.
- `task_write_attempts` appears only when the in-call conflict retry ran (2
  or 3); `similar_count` is the number of similar open tasks `add_task`
  listed.
- **`move_task` (#430)** records `move_outcome` — `moved`, `moved_within`,
  `resumed`, `no_change`, `incomplete:<reason>` (the `task_move_incomplete`
  reason) or `uncertain` (`publication_uncertain` at the destination); none
  for a dry run or a refusal. `task_refresh` is the source's refresh and
  `task_refresh_to` the destination's (`skipped` for a dry run, for a
  `resume`, which publishes no destination bytes, and for the source of a
  partial outcome). `task_write_attempts` reads `<phase 1>/<phase 2>` (for
  example `1/2`: the source removal was retried once) and appears only when
  either phase retried. The outcome is classified from the typed
  `BodyOutcome` only: `task_move_incomplete` and `publication_uncertain` are
  `disposition="partial"`.
- Attribution, actor columns and change-feed principals are exactly
  `edit_note`'s, with `tool` set to the task tool's name (`move_task`
  records one `modified` event per note it published).

## The change feed's actor columns (#351)

`note_events` carries its own denormalised attribution, written by the tool
at call time rather than joined from `usage_logs` (whose row is written after
the body, asynchronously committed, carries no path list for write tools and
is pruned on its own schedule — a time join would be fuzzy by a tick and wrong
whenever a person and an agent edit in the same tick). `actor_kind` and
`actor_label` come from the same `actor_columns()` as `usage_logs` (same
widths, same truncation), so a deleted key's events keep its name. **`actor_ref`
is deliberately not copied**: the feed never renders it, and a column nobody
reads is a column somebody later renders. `principal_kind` / `principal_ref`
(`("api_key", id)` or `("oauth", grant_id)`, the rate-bucket identity) exist
for one comparison — `get_changes(by="me")` and the `(you)` marker — and are
**never rendered and never used for authorization**. A transfer upload's
event carries the minting principal and the token row's actor. Index-pass
events carry none of these columns (a CHECK enforces it) and render
`human/sync`.
