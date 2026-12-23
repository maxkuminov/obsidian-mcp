# Schema drift and migrations

> Read before writing or reviewing a migration.

## In short: decisions not to undo

- **A new column, CHECK or index on `note_tasks` must be added to migration
  032's `LATER_*` allow-lists, and a new unit on `task_settings` to 039's
  `LATER_SETTINGS_*` lists**, each with its exact marker, or a stamp-back
  re-run of that migration refuses it. See "032's allow-list" and "039's
  allow-list" below.
- **Internal hops have one transport policy each** (#184, #185). Database TLS
  is `DATABASE_SSL_MODE` only (default `prefer`; a TLS key in `DATABASE_URL`
  or any `PGSSL*` variable is refused); strict modes are an explicit
  `SSLContext` in both engines, refuse every Unix-socket route before
  connecting, and the lifespan exits on an unencrypted session. The active
  embedding URL must be `https` or loopback unless `EMBEDDING_ALLOW_PLAINTEXT`,
  and every embedding HTTP client comes from `embedding_http_client`
  (`trust_env=False`, no redirects). The optional reranker (#367) is a third
  hop under the same policy: `RERANK_URL` judged by the same parser with its
  own `RERANK_ALLOW_PLAINTEXT`, every client from `rerank_http_client`. See [indexing and embeddings](indexing-and-embeddings.md).
- **The app is never the PostgreSQL superuser** (#324). The lifespan reads
  `rolsuper` for `current_user` after the transport assertion and exits
  unless `DATABASE_ALLOW_SUPERUSER=true` — every deployment, by owner
  decision; k3s (`obsidian_mcp`, non-superuser) passes. The compose bundles
  bootstrap as `postgres` (password in gitignored `postgres.env`, postgres
  service only; the app service blanks `POSTGRES_PASSWORD`) and create
  `obsidian_mcp` NOSUPERUSER owning its database, validated before `initdb`
  by `docker/postgres-entrypoint.sh`. Migrations need only database
  ownership + `TEMP`; `test_nonsuperuser_migrations_pg.py` gates it, so a
  new extension goes in the init scripts, never a migration. Pre-#324
  compose volumes convert by hand with `docker/upgrade-split-db-roles.sql`
  (nothing automatic).

## Schema drift is not only what `alembic check` sees

`alembic check` autogenerates against the live database and reports what it
would emit. It compares tables, columns, nullability and indexes — it does
**not** compare CHECK constraint predicates. So it is the cheap gate, not the
whole gate.

Issue #53 found both kinds at once. The models declare nine columns NOT NULL
that their migrations left nullable (`api_keys.is_active/created_at`,
`notes_metadata.indexed_at`, `oauth_clients.created_at`,
`oauth_codes.used/created_at`, `oauth_tokens.revoked/created_at`,
`usage_logs.created_at`) — `alembic check` sees that, and a freshly migrated
001→012 database has it too, so it was a migration bug. Separately, the CHECK
`ck_oauth_clients_auth_method_secret` that migration 010 creates was **absent
on the live database** while `alembic_version` read 012 — `alembic check`
cannot see that at all, and neither can a lookup by constraint name, which a
same-named `CHECK (true)` would satisfy while enforcing nothing. (038, #420,
later replaces that CHECK's definition to admit `private_key_jwt` with no
secret, keeping 013's COMMENT marker so this downgrade still reads it; see
[038](#038-private_key_jwt-columns-on-oauth_clients-420).)

Migration `013_schema_reconciliation` fixes both and enforces the *complete*
010 shape rather than just the missing piece, because how the live database
lost the constraint is unknown. Its rules, all load-bearing:

- The constraint is resolved through `pg_constraint` — `conrelid`, `contype`,
  `convalidated`, and `pg_get_constraintdef` compared against the canonical
  predicate — never by name. The canonical rendering is derived at runtime from
  an empty scratch table (`CREATE TEMP TABLE … (LIKE oauth_clients)`) so it is
  the server's own normalization, not a hand-written string pinned to one
  Postgres major.
- The server default is compared **exactly** — `pg_get_expr` on `pg_attrdef`
  against a canonical default derived the same way, by setting it on a scratch
  `TEMP` table and reading it back. A substring test would accept
  `'not_client_secret_post'`, and autogenerate does not compare server defaults
  at all, so this comparison is the only thing that sees that drift.
- **Rows are never mutated to satisfy a constraint, and nothing the constraint
  reads is written before the constraint has been verified.** The offender
  query runs over the raw rows *first*, and a NULL `token_endpoint_auth_method`
  counts as an offender. **Do not "simplify" this by backfilling the NULL to
  `client_secret_post` before the check** — that was the first draft and review
  caught it. A CHECK passes when its predicate is NULL, so such a row really
  can exist on a drifted database; backfilling it manufactures a passing row,
  i.e. invents an auth method for a client and lets it authenticate with
  whatever secret it happens to carry. Only after the check passes does 013
  touch the column's type/default/NOT NULL — declarative fixes that write no
  row value, and `SET NOT NULL` then needs no backfill because a NULL would
  already have raised. A violating row makes the migration raise, naming the
  `client_id`s; the transaction rolls back and the deploy aborts before the
  container is recreated. If the column is *absent*, 013 refuses rather than
  adding it — 010 always adds it, so its absence means guessing an auth method
  for every existing client.
- `LOCK TABLE oauth_clients IN SHARE ROW EXCLUSIVE MODE` is held from before
  the offender check to the end, so no insert can land between the check and
  `ADD CONSTRAINT`. `lock_timeout=10s` / `statement_timeout=60s` make a
  blocked migration fail fast instead of stalling the deploy; they are **per
  statement / per lock acquisition**, not a budget for the transaction. 013
  `RESET`s both at the end of `upgrade()`: `SET LOCAL` lasts for the
  transaction, and `alembic/env.py` runs *every* pending revision in one, so a
  later revision would otherwise inherit them. 014 does the same for the same
  reason.
- **Lock order is child-first.** The five other tables are backfilled and set
  NOT NULL before `oauth_clients` is locked, matching the app's own direction
  (`src/oauth/routes.py` locks `oauth_codes` `FOR UPDATE`, then reads
  `oauth_clients`, then inserts `oauth_tokens`), so a concurrent OAuth request
  queues behind the migration instead of closing a wait cycle with it. That is
  an ordering guarantee, not an absence of contention: the residual behaviour
  is rollback-and-retry — past `lock_timeout` the whole transaction aborts and
  the deploy fails before the container is recreated. Re-run when quiet.
- Downgrade drops the constraint **only if it carries 013's COMMENT marker**.
  A fresh 001→013 database got its constraint from 010, so downgrading to 012
  must keep it. NOT NULL is never relaxed on downgrade — that would re-create
  the drift the migration exists to remove.
- The scratch `TEMP` tables mean the migration role needs the **TEMP
  privilege** on the database. The deploy's owner role has it; a locked-down
  migration role may not.

`tests/integration/test_schema_check.py` is the gate, and **`make test-schema`
is how you run it** — throwaway `pgvector/pgvector:pg16` up, module, container
removed pass or fail. Run it before any deploy that carries a migration; it
never reads the deploy `.env` or touches the live database. The target sets
`OMCP_REQUIRE_SCHEMA_INTEGRATION=1`, which turns the module's opt-in
`PGVECTOR_TEST_ADMIN_URL` skip into a hard failure — a gate that silently skips
because nobody exported the URL is not a gate. (Plain `pytest tests/` still
skips it, which is what you want on a machine with no Postgres.) It asserts
`alembic check` clean *and* the catalog directly *and* that the two forbidden
inserts are actually rejected, across fresh / drifted / impostor-constraint /
violating-row / NULL-method / missing-column / wrong-default / wrong-type /
`client_secret_hash NOT NULL` / nullable-method / stamp-back / downgrade paths.
Idempotence is exercised by `alembic stamp 012` then `upgrade head`, not by a
second `upgrade head` — the latter is a no-op at the alembic level and proves
nothing about the migration body.

The same module also gates **014**'s backfill, which `alembic check` is blind to
in a different way: it sees the column, its NOT NULL and its index, and nothing
about *which rows got which grant*. So the 014 cases assert the grouping
directly — one family per `(client_id, user_id)`, never a family spanning two
users, never a user's rows split across two families — plus stamp-back
idempotence (which must not re-stamp existing `grant_id`s) and the downgrade.

## 023: `indexer_state`, `chunks_truncated`, and why the CHECK is not tidiness

Migration 023 owns two units and backfills neither.

**`indexer_state (key varchar(64) PK, value text NOT NULL, updated_at
timestamptz NOT NULL DEFAULT now())`** holds three facts about the index as a
whole: the embedding fingerprint, the keyword fingerprint, and the embed
rotation cursor. A table rather than columns on an existing row because there
is no singleton row to hang them on — `users` is per tenant, `notes_metadata`
is per note, and `indexer_runs` is an append-only display history nothing reads
for a decision.

**The `ck_indexer_state_key` CHECK closes the key set, and that is a
correctness constraint rather than hygiene.** A key read from this table that
does not exist reads as *absent*, and absent is precisely the state that makes
the startup fingerprint guard **adopt** the current configuration instead of
refusing. So one mistyped key silently disables, for ever and on every start,
the guard whose entire job is to stop a same-dimension model swap from mixing
two vector spaces in one column. `ck_indexer_runs_trigger` exists for the
weaker version of the same argument, where a typo produces a mislabelled row.
Adding a key is therefore a migration, which is correct: every key here has a
startup or a scheduling consequence.

The constraint is resolved through `pg_constraint` — `conrelid`, `contype`,
`convalidated`, and `pg_get_constraintdef` against the server's own rendering
derived from a scratch `TEMP` table — **never by name**, per 013's rule, and it
carries 023's marker as its constraint comment. `alembic check` does not
compare CHECK predicates at all, so a same-named `CHECK (true)` would satisfy
every name-level lookup while enforcing nothing.

**Nothing is backfilled, and that is 016's argument.** Deriving a fingerprint
at migration time would assert that the stored vectors and tsvectors were
produced by the configuration the `.env` carries *now* — which is exactly the
claim the fingerprint exists to test, and exactly the reassignment-lag mistake
016 refuses to make with vault provenance. An absent fingerprint means
"unknown", the only true statement available at migration time, and the
application's startup adoption rule owns it from there. Because 023 writes no
row, a stamp-back re-run cannot erase a fingerprint the application has since
recorded.

**`notes_metadata.chunks_truncated BOOLEAN NOT NULL DEFAULT FALSE`** is 022's
shape for 022's reasons: the constant server default keeps it a catalogue-only
`ADD COLUMN` on a table carrying a `tsvector` and two GIN indexes, and `false`
is the *true* value for every pre-existing row, because every row that exists
when 023 runs was embedded by a chunker that had no cap and could not truncate.
A pre-existing object of either name is refused, not adopted, for the reason
022 refuses one: the vector tools read the column as whether a note's embedding
covers the whole note, and a wrong value either hides a capped note from an
agent or invents a cap that never happened.

**On the way *down*, the two units are decided independently.** `upgrade()`
refuses as a whole — an unrecognised object of either name means the database
is not what 023 assumes and nothing should be created against it. `downgrade()`
does not: it drops each unit only if that unit carries 023's marker, prints
which unmarked object it is leaving and why, and completes. The first
implementation raised there too, which rolled the whole downgrade back — so a
foreign `chunks_truncated` also preserved the `indexer_state` table 023 *did*
create, and the downgrade could not run at all until an operator deleted
somebody else's column by hand. One unit's provenance is not a veto over the
other's; the two share a revision, not a lifecycle. The skip is `print`ed
rather than logged because `alembic/env.py` never calls `fileConfig`, so
`alembic.ini`'s logger configuration is not applied and a `logger.warning` from
a migration body reaches nothing — and a silent skip is indistinguishable from
a completed drop.

**023 pins `SET LOCAL search_path TO public`** and asserts afterwards that the
unqualified name really resolves to `public.indexer_state`. 021 introduced the
pin and `RESET`s its own at the end of `upgrade()`, so a later revision in the
same transaction inherits nothing — the gate's redirected-`search_path` case
found 023 creating its table in the decoy schema before the pin was added.
Pinning rather than passing `schema="public"` to each `op.*` call is
deliberate: a schema-qualified table in alembic's eyes does not match a model
that declares no schema, and `alembic check` would report drift for ever after.

**The gate's asserted head moves with the chain, and `023` was the head for
about a day.** `HEAD_REVISION` in `tests/integration/test_schema_check.py`
reads `024` at the time of writing — 023 landed with
`index-integrity-hardening` and 024 (`user_sessions`) chained from it out of
the sibling `panel-sessions-and-consent` change — and 023 is asserted as a
revision *in the chain*, through its own fresh, stamp-back, impostor and
downgrade cases, rather than as the head. Raising the literal is a required
part of adding a migration, not a chore beside it: the assertion is the only
thing that makes "head" a value somebody chose. Left behind, the module would
pass on a database migrated past it, and its guarantee — that the revisions it
exercises are the revisions that will run — would quietly become a guarantee
about a *prefix* of them. **The earlier waves' cases stay.** 013's, 014's,
016's, 017's and 022's cases assert facts about those migrations' bodies that
no later revision restates; a gate rewritten around only the newest wave stops
testing the reconciliations the earlier ones exist to perform.

## 024: `user_sessions`, and why no cookie was grandfathered

Migration 024 creates one table, `user_sessions`, and **writes no row on any
path**. It chains from **023** (`down_revision = "023"`, the
`index-integrity-hardening` migration) and must not be merged or migrated ahead
of it; the `schema-integrity` spec delta names that ordering, and the gate's
asserted `HEAD_REVISION` moves `017 → 024` as a *modification* of the existing
head requirement rather than a second requirement beside it.

**`id` is `sha256(sid)`, and that is a schema decision, not an application
one.** The signed panel cookie carries a `secrets.token_urlsafe(32)`
identifier; the column stores its hex digest, `varchar(64)` — byte for byte the
shape `api_keys.key_hash` and `transfer_tokens` already use. The reason lives
in this note: **a `pg_dump` of this database is protected data**, taken before
every migration and retained thirty days, and the invariant is that it holds
password, API-key, OAuth and transfer-token *hashes* and deliberately no
plaintext credential. Storing the identifier verbatim would make every retained
dump a file full of live panel sessions — the invariant inverted, by one
column. The digest is unkeyed on purpose: 256 bits of CSPRNG output has nothing
to brute-force, and an HMAC under `SECRET_KEY` would make the table unreadable
after a rotation an operator may need to perform.

**The `ON DELETE CASCADE` is verified through `pg_constraint.confdeltype`,
never by constraint name.** A permanent user delete removes that user's
sessions with no handler code at all, and `User.sessions` declares
`passive_deletes=True` so the *database* cascade is what fires rather than a
per-row ORM delete that would leave the schema's cascade untested. A same-named
FK pointing at another table, or one that deletes with `SET NULL` against a NOT
NULL column, satisfies every name-level lookup while being a different
constraint. Both indexes — `ix_user_sessions_user_id` for the revocation
predicate and `ix_user_sessions_expires_at` for the purge — are resolved
through `pg_index` as column lists plus uniqueness, validity and whether they
are partial or over an expression, which is 019's and 021's rule: a name
recreated on another column keeps the name an existence check looks for while
the scan has nothing to lean on.

**Marker-owned, in 016/017/022/023's shape — a bare `create_table` is not the
house shape.** A module-level `MARKER` is stamped as a `COMMENT ON TABLE` in
the same transaction as the create and mirrored in `src/models/db.py` as
`_USER_SESSIONS_TABLE_MARKER`, so `alembic check` compares it like any other
attribute. Where the table already exists, 024 **verifies the complete shape it
would have created** — every column's type and nullability, the primary key,
the `created_at` server default, the FK's delete action, each index — and
**refuses**, naming what disagreed, rather than patching it.

**Complete, not minimal, and that distinction is the whole check.** The
constraint set and the index set are compared as *sets*: a table that has
everything 024 makes **plus** something it does not is not 024's table, so any
`UNIQUE`, `CHECK` or `EXCLUSION` constraint and any index beyond the two named
ones (and the primary key's own, read from the catalogue rather than assumed by
name) is refused and named. A subset check looked sufficient and was not — the
damaging addition is precisely the one every other check passes. `UNIQUE
(user_id)` added by hand leaves the marker, the columns, the primary key, the
cascading foreign key and both indexes exactly as 024 created them, and then
the **second** session a user opens, and every re-issue that follows their own
password change, fails on a constraint no handler has a branch for. `CHECK
(revoked_at IS NULL)` is the same trap one layer down: it makes revocation
itself raise, so logout, the administrative reset and the password change all
fail. And a bare `CREATE UNIQUE INDEX` creates no `pg_constraint` row at all,
which is why the index set is checked as well as the constraint set rather than
either one standing in for the other. `IF NOT EXISTS`
would be worse than raising: it adopts *any* table of that name, and the
session validator would then be authorizing browsers against a schema nothing
verified. The primary key and the server default are read for a reason
autogenerate makes necessary — it compares neither. A table whose PK has been
dropped reports as being in perfect agreement with the model while two rows
could claim one session-identifier hash, and validation reads exactly one row
per hash; a wrong `created_at` default is quieter still, leaving every column,
constraint and index exactly as 024 made them while the recorded age of every
session is wrong. `downgrade()` drops the table **only if it carries 024's
marker**.

**Nothing is backfilled, and a stamp-back re-run cannot sign anyone out.**
There is nothing to backfill *from*: a session that predates the table has no
identifier the registry could resolve, and inventing rows for the cookies
currently in flight would grandfather exactly the credentials the change exists
to invalidate. Because the reconciliation path writes and deletes nothing, the
gate's `alembic stamp 023` then `upgrade head` preserves existing rows — a gate
exercise must not log a live user out.

**Why grandfathering was rejected, in one line:** `get_active_session_user`
requires the cookie to carry both `user_id` and `sid`, so a correctly-signed
pre-deploy cookie is refused rather than accepted. Accepting it would keep
#198's replay window open for a further seven days after the fix shipped. The
cost is that the first deploy of this migration signs every live panel session
out exactly once — two production users, two logins.

024 pins `SET LOCAL search_path TO public` and asserts afterwards that the
unqualified name really resolves to `public.user_sessions`, for 021's reason
and 023's repetition of it: 021 and 023 both `RESET` the path at the end of
their own `upgrade()`, so a later revision in the same transaction inherits
nothing and **024 needs its own pin**. Creating the registry in a decoy schema
would leave the validator finding no row for any cookie, i.e. every user locked
out of the panel. `lock_timeout` / `statement_timeout` are set and `RESET` for
013's reason.

## 026: `notes_metadata.stat_*`, and why the CHECK is the point (#282)

The index pass skips reading a note when the file's current
`(size, mtime_ns, ctime_ns, inode)` equals the tuple recorded for the bytes
that produced the row's `content_hash` (the stat shortcut, see
[indexing and embeddings](indexing-and-embeddings.md#the-stat-shortcut-282-d10d11)).
026 adds the four columns — `stat_size`, `stat_mtime_ns`, `stat_ctime_ns`,
`stat_ino`, all `BIGINT NULL`, no default, no backfill — and the CHECK
`ck_notes_metadata_stat_all_or_none`.

- **Not `file_size` / `modified_at`.** `modified_at` is `timestamptz`, i.e.
  microseconds, which rounds away exactly the precision the racy rule reasons
  about, and both keep a display meaning a comparison key must not be coupled
  to.
- **The inode is stored signed** (`ino − 2**64` when `ino ≥ 2**63`): `BIGINT`
  is signed, and some filesystems issue inode numbers above `2**63`.
- **NULL is load-bearing**: it means "read and hash this file on the next
  pass". It is what every pre-existing row reads after 026 (so the first pass
  after deploy records stats through the unchanged-hash refresh, ~4 k UPDATEs
  once), what a racy stat is recorded as, and what `move_note` writes. A
  backfill would have to invent a stat for bytes the migration never read.
- **The CHECK keeps a half-recorded tuple out**: neither a stat nor its
  absence. Alembic does not compare CHECK predicates, so the model declares it
  (last in `NoteMetadata.__table_args__`) and the schema gate asserts it
  through `pg_constraint` **by definition**, never by name — 013's rule, since
  a `CHECK (true)` under the right name enforces nothing. The canonical
  rendering is measured off a scratch TEMP table at migration time (013/019/
  023's device) and pinned in the gate.
- **Reconcile, don't adopt.** The stamp-back re-run meets its own columns, so
  each column is verified — `bigint`, nullable, no default, 026's comment
  marker — and a same-named column of any other shape is refused by name (an
  `integer` `stat_ino` would truncate inode numbers into false matches, i.e. a
  note whose edits are never read). A CHECK carrying 026's name with another
  definition, more than one CHECK with 026's definition, a `NOT VALID` one, or
  one without 026's constraint marker is refused likewise.
- **`downgrade()` drops only marked objects**, each decided on its own marker
  (023's per-object skip, printed to stdout). Dropping them loses every
  recorded stat, which is safe: the previous build neither reads nor writes
  them, and a re-upgrade leaves every row NULL.

`search_path` is pinned and asserted, and `lock_timeout` / `statement_timeout`
set and `RESET`, for 024's and 025's reasons. The gate's head literal is
`026`; its 026 cases cover the fresh shape, the chain from 025, no backfill,
CHECK enforcement, stamp-back idempotence with row data preserved, the
impostor column and CHECK refusals, and both downgrade directions.

## 027: `notes_metadata` reloptions, the `halfvec` index, and an `include_object` hook (#283)

027 does two things, both invisible to `alembic check`
(rationale in [search](search.md#the-halfvec-index-half-precision-picks-candidates-full-precision-ranks-them-283)):

- sets `autovacuum_vacuum_scale_factor = 0.02` and
  `autovacuum_vacuum_insert_scale_factor = 0.02` on `notes_metadata` — **no
  VACUUM** in the migration, because VACUUM cannot run in the one transaction
  alembic runs the chain in (`make db-vacuum-notes` is the fallback);
- when `EMBEDDING_DIMENSIONS` ≤ 2000, builds
  `ix_note_embeddings_embedding_halfvec_hnsw` over
  `(embedding::halfvec(D)) halfvec_cosine_ops` from
  `src/services/vector_index.py`, then drops 008's
  `ix_note_embeddings_embedding_hnsw`. New first, old second, so a failed build
  leaves the database as it was. Above 2000 neither exists.

**Why the index is excluded from autogenerate, and exactly it.** It is not on
the model. Declaring it would put an operator class inside an index
expression, and Alembic 1.19 on SQLAlchemy 2 *does* compare expression indexes
on PostgreSQL (`_skip_functional_indexes` runs only when `not sqla_2`): it
strips `::type` casts by regex and then either reports spurious drift or skips
with a warning. Left undeclared and uncompared, the reflected index would read
as a drop and `alembic check` would be dirty for ever. So `alembic/env.py`
passes `include_object` to **both** `context.configure` calls, and it returns
false for one object only: `type_ == "index"` and `name ==
vector_index.INDEX_NAME`. Every other index — the legacy name included — is
compared as before. `tests/test_perf_vector_index.py` evaluates the hook
against every name the metadata carries, under every object type, and pins
that exactly one is excluded. Widening the exclusion is how real drift gets
hidden; the test exists so it cannot happen quietly. 008's index was removed
from `NoteEmbedding.__table_args__` in the same change that drops it — which
also ends a latent dirty check on deployments above 2000 dimensions, where the
model declared an index the database never had.

**The catalogue is the check.** Because Alembic sees neither half, the schema
gate asserts them directly: `pg_class.reloptions` for both scale factors; for
the index, `pg_get_indexdef` (the `((embedding)::halfvec(D))` expression at the
configured dimension, `m='16'`, `ef_construction='64'`), `indisvalid`, and the
operator class through `pg_opclass` (`halfvec_cosine_ops`), plus the legacy
index's absence. It is 019/021/024's rule for indexes: a name is not evidence.

**Reconcile, don't adopt.** A stamp-back re-run finds the index already built.
It is accepted only if it is valid and its `pg_get_indexdef` equals, text for
text, what `create_index_sql(D)` produces on a scratch TEMP table of the same
column type — measured on the running server, not guessed (026's device). The
gate asserts the OID is unchanged, i.e. reconciled rather than rebuilt. Any
other index under that name — `vector_cosine_ops`, another dimension, other
build parameters — is refused and named, because the queries' ORDER BY would
match nothing and search would silently become a sequential scan. The probe runs on
every upgrade at *D* ≤ 2000, so the migration role needs the database's TEMP
privilege (PUBLIC has it by default); a role without it fails 027
transactionally *after* the index build, and the whole migration rolls back.

**Build cost and timeouts.** The build is non-concurrent under `SET LOCAL
maintenance_work_mem = '512MB'` and a 15-minute `statement_timeout`, with a
10 s `lock_timeout` so a migration queued behind a live pass fails fast.
~17.5 k × 1024 builds in tens of seconds, during which writes to
`note_embeddings` wait — acceptable in the deploy's migrate step. `search_path`
is pinned and asserted, and everything set is `RESET` at the end.

**`downgrade()`** resets both reloptions, recreates 008's index
(`IF NOT EXISTS`) when *D* ≤ 2000, and drops the half-precision one.

The gate's head literal is `027`, with `026` in the chain. Its 027 cases: the
fresh shape at 1024 (the spec's scenario) and at the gate's own 64, no index
above 2000, the chain from 026 replacing the legacy index, stamp-back
idempotence without a rebuild, three impostor refusals, and downgrade at both
sides of the 2000 limit. Each asks `alembic check` too.

## 028: `concurrency_counters` and `concurrency_runs`, and why a flip needs a table (#188)

The concurrency rollout (shadow → queue → enforce, see
[rate limits](rate-limits.md#durable-evidence-provenance-event-time-counters-and-a-run-watermark))
is certified by a readiness evaluator, and some of what it must know never
reaches a usage row: a request refused or overrun at the transport stage, a
writer overrun, a pool checkout timeout in the panel or `/token`. #261 forbids
an ownerless usage row per pressured request (an unauthenticated flood would
become writes), the security-event log rotates and cannot be windowed, and
since-boot in-process counters die with the process. So 028 creates two tables
— owner-approved 2026-09-23 — and **writes no row**: there is nothing to
backfill from.

- **`concurrency_counters`**: primary key `(bucket_start timestamptz, epoch
  text, mode text, metric text)`, `count bigint NOT NULL DEFAULT 0`,
  `max_value integer NULL`, and `ix_concurrency_counters_bucket_start` for the
  window scan and the prune. `bucket_start` is the **event-time** minute — the
  minute the request completed or the checkout timed out, never the flush
  time; flush-time buckets moved incidents across window boundaries (SR2-4).
  `max_value` is NULL except for the two gauges (`pool_high_water`,
  `transport_wait_max_ms`). The primary key is what the flush's
  `ON CONFLICT DO UPDATE` (count added, max taken as the greater) conflicts on;
  without it two rows could claim one bucket.
- **`concurrency_runs`**: one row per process run — `run_id uuid` primary
  key, `epoch`, `mode`, `started_at`, `completed_through` (the
  completed-interval watermark), `clean_shutdown bool NOT NULL DEFAULT false`,
  `lossy bool NOT NULL DEFAULT false`, and `ix_concurrency_runs_started_at`.
  The table exists because heartbeat spacing alone could not tell a clean
  recreate from a hard kill with a quick restart (SR2-3): a gap is covered only
  after a run whose `clean_shutdown` is true.
- **The closed sets live in the database.** `ck_concurrency_counters_metric`
  (the ten metrics), `ck_concurrency_counters_mode` and
  `ck_concurrency_runs_mode` (`off | shadow | queue | enforce`). A typo'd
  `pool_checkout_timout` would make a real pool timeout invisible to the
  criterion that blocks the flip on it — a false PASS — so, as 023's closed
  key set, adding a metric is a migration. The sets are **pinned in the
  migration**, not imported (a migration must keep describing the schema it
  created, 019/023's rule), mirrored in `src/models/db.py`
  (`CONCURRENCY_METRICS`, `CONCURRENCY_MODES`), and the schema gate asserts the
  migration, the models, `concurrency.METRICS` and the mode literal all agree.
- **Marker-owned, and refuse rather than adopt** (023/024's shape). Each table
  carries a `COMMENT ON TABLE` marker mirrored on the model, so `alembic check`
  compares it; each CHECK carries a constraint-comment marker. A pre-existing
  table of either name is verified against the **complete** shape — columns
  and nullability, primary key, the three server defaults, the CHECK set **by
  definition** (measured off a scratch TEMP table, 013's device, since
  autogenerate does not compare CHECK predicates), and the exact index set —
  and, on any disagreement, `upgrade()` refuses **as a whole before creating
  anything**, naming what disagreed. Adopting a shape nothing verified would
  let it certify a false PASS. A stamp-back re-run meets its own shape and
  keeps the rows it finds.
- **`downgrade()`** decides each table on its own marker, drops only a marked
  one, and prints what it leaves.
- `search_path` is pinned to `public` and asserted (the flush and the
  evaluator read unqualified names), with `lock_timeout` 10 s /
  `statement_timeout` 60 s set and `RESET`, for 021's, 024's and 025's
  reasons. The CHECK probe needs the TEMP privilege, as 013's does.

**Writes and retention.** `src/services/concurrency_counters.py` owns every
write: `register_run()` at lifespan start inserts the run with
`completed_through = started_at`; `flush()` every 60 s is **one transaction** —
drain, one multi-row upsert, run-row update to `completed_through =
floor_minute(t)` (exactly `t` and `clean_shutdown = true` at shutdown) — and it
commits **synchronously**. It is one statement a minute whatever the traffic,
and it stays off #279's `synchronous_commit` allow-list: a watermark that could
be lost in a crash would claim coverage for buckets that are not there. Pruning
deletes counters with `bucket_start` and runs with `completed_through` older
than **35 days** (never the current run), at most hourly and in its own
transaction, so a failed prune never rolls back a flush. The readiness report's
`DAYS` is capped at 35 for that reason.

The gate's head literal is `028`, with `027` in the chain. Its 028 cases: the
closed sets agree with the application, the fresh shape typed, marked and
enforced, a metric or mode outside the set rejected, the chain from 027 with no
rows written, stamp-back acceptance keeping rows, creation in `public` under a
redirected `search_path`, the impostor-shape refusals, and downgrade.

## 029: `oauth_codes.grant_id` and `oauth_tokens.grant_issued_at` (#325, #326)

Two columns, owned as one marked unit (each carries 029's `COMMENT` marker,
mirrored byte-identically in `src/models/db.py` so `alembic check` compares
it). The *why* of both lives in [oauth-and-grants.md](oauth-and-grants.md);
what is here is the schema side.

- **`oauth_codes.grant_id varchar(64) NULL`**, no default, no index (codes are
  looked up by the unique `code_hash`), no FK (there is no grants table), **no
  backfill**: a code spent before 029 has no recoverable lineage, and NULL is
  what says so.
- **`oauth_tokens.grant_issued_at timestamptz NOT NULL DEFAULT now()`**. Every
  pre-existing row is stamped with **the migration transaction's timestamp —
  one value for all rows** (owner decision: no connector is logged out by the
  deploy, and every family stays uniform). It is added nullable, stamped
  `WHERE grant_issued_at IS NULL`, then defaulted and constrained, rather than
  leaning on `ADD COLUMN … DEFAULT now()`'s fast-default evaluation, so the
  backfill reads as what it is and a value already present is never
  overwritten (the stamp-back re-run changes nothing).
- **Why a server default, when 025 refused one.** 025's default would have
  been a lie the sweep acts on. Here the risk runs the other way: during a
  rolling deploy the previous image serves on the migrated schema and inserts
  tokens without the column, and without a default that is a NOT NULL
  violation — a 500 on every token exchange for the rollout. With one, an
  old-image row gets its insert time (bounded, L9). The default's own hazard
  — a future mint site that forgets to copy the value silently restarts its
  family's clock, i.e. #326 again — is closed by an **AST guard**
  (`tests/test_oauth_grant_lifetime.py`) requiring every `OAuthToken(`
  construction under `src/` to pass `grant_issued_at=` explicitly, the same
  device that pins the async-commit allow-list. Application code must never
  rely on the default.
- **Autogenerate does not compare server defaults**, so the gate verifies
  `now()` through the catalogue (`pg_get_expr`) or nowhere, and the migration
  itself refuses a same-named column without it.
- **Reconcile or refuse, both columns before either is touched**: a marked
  column of the exact shape is reconciled; anything else (wrong type, a
  nullable `grant_issued_at`, one without the default, a NOT NULL `grant_id`,
  a missing marker) is refused naming the column and the disagreement, and
  nothing changes. `downgrade()` checks both markers before dropping either.
  `lock_timeout` / `statement_timeout` set and `RESET`; `search_path` pinned
  to `public` and `RESET`; `oauth_codes` before `oauth_tokens`, the
  application's own lock direction.

The gate's head literal is `029`, with `028` in the chain. Its 029 cases: the
fresh shape (types, nullability, default, markers) with `alembic check` clean,
the chain from 028, the one-timestamp backfill over pre-existing tokens (and no
lineage invented for spent codes), stamp-back changing no value, the
impostor-shape refusals (atomic across both columns), and downgrade of marked
and unmarked columns. `tests/integration/test_oauth_grant_lifetime_pg.py`
additionally upgrades a 028 database holding a live family and refreshes it
immediately after.

## 030: `notes_metadata.derived_under` (#311)

Per-row re-derive progress: a SHA-256 hex digest of the root facts a
re-deriving pass observed, bound to the row's path, hash and extraction
version (see [indexing and embeddings](indexing-and-embeddings.md#re-derive-progress-311)).
`varchar(64) NULL`, no default, no index, 030's comment marker declared in the
ORM so `alembic check` compares it.

- **No backfill: every existing row reads NULL.** A backfill from the recorded
  provenance would assert a derivation the migration never observed (016's
  rule) and could never match anyway: a re-derive happens only when the
  observed facts differ from the recorded ones, so a digest of the recorded
  facts never equals what a re-derive expects. A scope in re-derive at deploy
  time pays one more full re-derive, then progresses.
- **Reconcile, don't adopt** (026's shape). On the stamp-back re-run a
  same-named column must be `character varying(64)`, nullable, without a
  default and carrying the marker; anything else is refused by name, because a
  marker column of unknown provenance is a row the pass may treat as already
  derived.
- **`downgrade()` drops only a marked column** and prints a skip otherwise.
  Safe: the previous build neither reads nor writes it, and a re-upgrade
  leaves every row NULL.

`search_path` pinned and asserted, `lock_timeout` / `statement_timeout` set
and `RESET`. The gate's head literal is `030`; its cases cover the fresh
shape, the chain from 029, no backfill, stamp-back with a recorded marker
kept, four impostor-column refusals, and both downgrade directions.

## 031: `notes_metadata.body_excerpt`, and the in-SQL re-head (#344)

031 is a column **and** a data step, and the data step is the point.

- **The column**: `body_excerpt text NULL`, no default, 031's comment marker
  declared in the ORM, deferred with raiseload like `content_tsvector`. The
  first `KEYWORD_EXCERPT_CHARS` characters of exactly the text a row's keyword
  vector was built from, written in the same UPDATE as the vector by the
  incremental pass and the rebuild, preserved by both move paths. **No
  backfill**: nothing in the database holds the body (`chunk_text` is
  embed-time, masked, capped and stale under #200), so the excerpt arrives
  with each note's next write or with one `make rebuild-tsvectors`, and
  startup logs how many rows still lack one. Reconcile-or-refuse on a re-run
  (030's shape); a column of another shape is text of unknown origin that
  `keyword_search` would present as the note's own.
- **The re-head, with no file access.** Every pre-031 vector is entirely
  weight `D` (`to_tsvector` emits no other weight), so `head(title, aliases)
  || ts_filter(content_tsvector, '{d}')` over stored columns equals a fresh
  build byte for byte on the first application — measured on PostgreSQL 16 —
  and ranking is right at deploy with no operator step. Three rules make it
  safe:
  - **the generation lock first**, under a 10 s `lock_timeout`: with `make
    deploy` stopping the app before a pending migration and k8s
    `Recreate`-ing, a holder is a pass someone left running against the
    deploy order, and the migration fails naming it rather than waiting;
  - **the stored fingerprint's configs**, not the environment's: the body
    lexemes were built under those, and a head under another stemmer is the
    mixed-configuration vector the startup guard exists to refuse. Absent →
    the environment's (what adoption would bless); unreadable → refuse by
    name, as the guard does;
  - **skip a row that already carries a weight-`A` lexeme.** `ts_filter`
    keeps the body's absolute positions as the previous concatenation
    assigned them, so a second application shifts them by the previous head's
    length (`'beta':1A 'bodi':3 'text':4` against a fresh `bodi:2 text:3`);
    the predicate makes the stamp-back re-run byte-idempotent. Matching,
    phrases and `ts_rank_cd` are invariant under the shift, which is why the
    move paths (which do re-head repeatedly) are specified on those and not
    on bytes.

  **031 imports the live builders** (`fts.rehead_tsvector_sql`,
  `fts.aliases_text`) rather than freezing a copy, so a later builder change
  changes what 031 does on a fresh database. That is intended: the
  migration and the writers must build the same bytes (the builders sort
  the configs for the same reason — the fingerprint stores them sorted).

  Each UPDATE runs in a savepoint; SQLSTATE 54000 leaves that row unchanged
  and logged by id (its next edit or the rebuild writes it through the
  halving retreat); any other error fails the migration whole.
- **`downgrade()` restores the old semantics, not only the schema** (Codex
  r1 #4): under the lock it sets every vector to `ts_filter(content_tsvector,
  '{d}')` — no `A` lexeme survives, so the previous image sees no title-only
  matches and its later D-only writes do not mix with headed rows — and only
  then drops a marked column.
- **The deploy order is part of the migration.** An old-image process
  serving between 031's commit and its own replacement could `move_note` a
  note 031 had just re-headed: it rewrites `title` and `file_path` but keeps
  the headed vector, and the new image then serves the old stem at weight
  `A` for ever (neither the unchanged-hash scan nor 031's skip predicate
  revisits it). So `make deploy` stops the app before `alembic upgrade head`
  whenever `alembic current` differs from `alembic heads`, `DEPLOYMENT.md`
  says stop → migrate → start for a hand-driven stack, and k8s already has
  no overlap (`Recreate` + the migrate initContainer).

The gate's head literal is `031`; its cases cover the fresh shape and the
byte-exact re-head, the chain from 030, the stamp-back byte-idempotence, the
stored-fingerprint configs versus the environment and the absent case, five
unreadable fingerprints refused, a synthetic 54000 row left behind, four
impostor-column refusals, the downgrade stripping every head and keeping
every body lexeme, and the foreign-column downgrade. `alembic check` is clean
after each.

## 032: `note_tasks` and `tasks_truncated` (#350)

032 creates one derived table and two per-note bits, and writes no row.

- **`note_tasks`**: one row per checkbox list item, keyed by `note_id`
  (`notes_metadata.id`, `ON DELETE CASCADE`) with **no path and no owner** —
  both come from the join, so no move writer has a second column to keep in
  step and no task can be listed under another tenant. `UNIQUE (note_id, line)`
  (one checkbox per line; it also catches a double insert), CHECKs on `state`
  (`open`/`done`/`cancelled`) and `priority`, `ix_note_tasks_note` and
  `ix_note_tasks_state_due`, `tags varchar(128)[]` with `tags_cut`, the table
  comment marker `task rows derived per note (032_note_tasks)`.
- **`notes_metadata.tasks_truncated`** and **`tasks_failed`**, both `BOOLEAN
  NOT NULL DEFAULT false` (metadata-only ADD), each with its own marker:
  the per-note cap bit (`links_truncated`'s lifecycle) and the isolated
  task-derivation failure bit (never a quarantine).
- **No backfill in SQL**: the rows need the bodies. Extraction version 4 makes
  the first pass after deploy re-derive every note once, without re-embedding.
- **Reconcile or refuse**, 028's shape for the table (columns, PK, defaults,
  CHECKs, UNIQUE, FK, index set, marker — complete, not minimal) and 022's for
  the columns, every pre-existing unit verified before anything is created;
  `downgrade()` drops only marked units. The schema gate covers fresh upgrade,
  stamp-back re-run, the cascade, and an impostor of each unit. `alembic check`
  sees the table, the columns and their comments through the ORM mirror
  (`NoteTask`, `_NOTE_TASKS_TABLE_MARKER`, `_TASKS_TRUNCATED_COLUMN_MARKER`,
  `_TASKS_FAILED_COLUMN_MARKER`); it does not compare CHECK predicates, which
  the gate asserts through the catalogue.
- `note_tasks` is **derived** for backups (#348): schema-only in `make
  db-backup` and the Kubernetes backup Job.
- `change-feed` (#351) owns 033.
- **Since 039, 032 carries an allow-list** (see "039" below): its complete
  comparison of `note_tasks` leaves out exactly 039's named units with their
  exact markers.

## The session TimeZone is UTC

Every DateTime column is `timestamptz` and the application reasons in UTC
(the quota's accounting day, the usage chart, the dashboard's "Requests
Today"). SQL `date_trunc` on a `timestamptz`, `now()::date` and
`timestamptz`-to-text casts follow the **session's** `TimeZone`, which
defaults to the server's — UTC in the `pgvector/pgvector` image, the host's
zone on a typical distro-installed Postgres. So both engines (`src/database.py`
and `alembic/env.py`) send `timezone: UTC` in asyncpg's `server_settings`,
from one constant in `src/services/db_session.py`. Before this, on a non-UTC
server the usage chart's day buckets began at the server's local midnight but
were labelled with the UTC date (a day early east of UTC) and "Requests Today"
counted from local midnight while the per-key quota counted from UTC midnight.

The pin is a backstop. The queries whose answer depends on a zone also say
UTC on their own — `date_trunc(field, ts, 'UTC')` in `chart_series` (the
three-argument form needs PostgreSQL 12; the floor is 16) and a
Python-computed UTC midnight (`quotas.utc_day_start`) bound into "Requests
Today" — so they stay right on a connection that did not come through either
engine (a test fixture, `psql`). `tests/integration/test_utc_time_pg.py` runs
them on sessions set to `Asia/Kolkata` and `America/Los_Angeles`. New SQL time
arithmetic should do the same: bind a UTC instant computed in Python, or name
the zone.

## Database transport (#184)

Before this change the engine passed no `ssl` argument and `DATABASE_URL`
carried none, so asyncpg's default `sslmode=prefer` applied: it tries TLS, and
against a server with `ssl=off` it is told no and **silently** reconnects in
cleartext. Every note body, every credential-hash lookup and every usage row
crossed a shared bridge network in the clear, and nothing said so. The code is
`src/services/transport_security.py`; the validator is
`Settings._validate_database_transport`.

**One setting.** `DATABASE_SSL_MODE`, libpq's vocabulary, stripped and
case-folded, default `prefer`:

| Mode | `connect_args["ssl"]` | Semantics |
| --- | --- | --- |
| `disable` | `False` | plaintext |
| `prefer` (default) | `"prefer"` | asyncpg's advisory TLS with plaintext fallback — exactly the pre-change behaviour |
| `require` | `SSLContext`, `CERT_NONE`, no hostname check, TLS ≥ 1.2 | encrypted, **unauthenticated**, no fallback |
| `verify-ca` | `SSLContext`, `CERT_REQUIRED`, `DATABASE_SSL_CA_FILE` only | chain verified, hostname not checked |
| `verify-full` | as `verify-ca`, plus `check_hostname` | chain and hostname (the host in `DATABASE_URL`) verified |

`allow` is not offered — it tries plaintext first. `prefer` is the default
because any stricter one is an outage on a server without TLS; the downgrade
it permits is made **visible**, not prevented (below).

**Why a context and not asyncpg's mode strings.** With a *string* mode of
`require` or above, asyncpg consults `sslrootcert`, `$PGSSLROOTCERT` and
`~/.postgresql/root.crt`, and — libpq-style — `require` **silently upgrades
to verification** when such a file exists. With an `ssl.SSLContext`, asyncpg
sets its internal mode to non-advisory and wraps the connection with that
context: no plaintext retry, no environment variable, no home-directory file.
The context's own `verify_mode` / `check_hostname` are the whole policy.
`verify-*` requires `DATABASE_SSL_CA_FILE`; there is no system-store fallback
(point the setting at the image's bundle explicitly for a publicly-trusted
certificate). The one deliberate difference from libpq: a CA file with
`require` is **refused**, not treated as `verify-ca`.

**Conflicting inputs are refused, never reconciled.** SQLAlchemy passes every
`DATABASE_URL` query key to `asyncpg.connect()` as a keyword and then lets
`connect_args` override it, so `?ssl=disable` plus a strict context silently
becomes the context — and the reverse order is one refactor away. So at
settings construction, in every mode: a TLS key in the URL's query (`ssl`,
`sslmode`, `sslrootcert`, `sslcert`, `sslkey`, `sslcrl`, `sslpassword`,
`sslnegotiation`, `direct_tls`, case-insensitive) and any `PGSSL*`
environment variable are refused, naming `DATABASE_SSL_MODE`. So are a CA with
a non-verifying mode, a verifying mode without a CA, half a client
certificate pair, a client pair under `disable`/`prefer`, and any named file
that is missing, not a regular file, unreadable or not loadable. Messages never
echo the URL or its password.

**Two connection creators, one helper.** `src/database.py`'s engine (shared by
the app, `src/mcp_stdio.py` and both maintenance scripts) and
`alembic/env.py`'s migration engine both take `database_ssl_connect_args()`.
Alembic validates the URL it actually resolves (`DATABASE_URL`, else
`alembic.ini`) with the same `validate_database_url_transport` **before** it
builds its engine. Offline mode (`alembic upgrade --sql`) opens no
connection. `db-init`, `db-backup`/`restore` and `record-backup.sh` run
`psql`/`pg_dump` inside the database container over its local socket and are
unaffected.

**Unix sockets under a strict mode (D3a).** A socket never carries TLS, and
asyncpg ignores the context for one — so a strict mode reached through a
socket would open a plaintext session in exactly the processes that run no
startup assertion. Under `require`/`verify-*`, before any connection:

- any socket-shaped host token in the URL is refused — the netloc host
  (also after percent-decoding; SQLAlchemy 2.0 passes `%2Frun%2F…` through
  undecoded, so it is refused as fail-closed), and every `?host=` value, split
  on repeats and commas, beginning with `/` or `@`. A **mixed** multi-host
  list is refused although one entry is TCP: asyncpg would try the socket too;
- the **effective** host list — what the asyncpg dialect's own
  `create_connect_args` produces, so SQLAlchemy's netloc/query precedence and
  `host=h:p` splitting are the real ones — is refused when it is empty or
  contains an empty host (`?host=:5432` becomes `host=''` even beside a TCP
  netloc), because asyncpg then falls back to `$PGHOST` and to its implicit
  default, which starts with the socket directories; or when any entry is a
  socket path;
- a `service`/`servicefile` query key, and `PGHOST`, `PGHOSTADDR`, `PGSERVICE`
  or `PGSERVICEFILE` in the environment, are refused: each can supply a host
  this check cannot see.

Under `disable`/`prefer` a socket is local and stays permitted.

**Every new strict connection is checked (D3b).** Under a strict mode both
engines carry a pool `connect` listener that runs `SELECT ssl FROM pg_stat_ssl
WHERE pid = pg_backend_pid()` on each **new** connection (never per checkout)
and discards it with `DatabaseTransportError` when it is not encrypted. D3a
should make that unreachable, so it raises rather than exits.

**The startup assertion (D4).** `check_database_transport()` is the lifespan's
first database contact, before `_check_embedding_dim`, so a transport failure
is reported as itself. It reads `pg_stat_ssl` for its own backend (readable by
an unprivileged role). Under a strict mode, an unencrypted session, a missing
row, or a connection that could not be established (the server refused TLS or
the certificate did not verify) logs CRITICAL — the error's class only, never
its text, which can carry the DSN — and exits. Under `prefer`/`disable` a
plaintext session emits one `internal_transport_plaintext` security event
(`reason=database`, `outcome=<mode>`). Either way one line is logged:
`Database transport: mode=… encrypted=… tls_version=… server_verified=…`, where
`server_verified` comes from the mode (`verify-*` only), never from the
session. Sandbox mode skips it with the other database checks.

**Accepted limitations.**
1. `prefer` still downgrades: the default is a *reported* downgrade, not a
   prevented one. Prevention is `require` or above, which needs server TLS.
2. `require` is encrypted but unauthenticated; an active interposer can
   terminate it with any certificate. `verify-full` is the target.
3. Under `prefer` the startup probe inspects one connection; a later pooled
   one could land differently if the server's TLS setting changes while the
   app runs. Strict modes check every new connection.
4. No `prefer` warning outside the FastAPI lifespan: alembic, `mcp_stdio` and
   the maintenance scripts enforce strict modes but do not warn under `prefer`.
6. `verify-full` checks the name in `DATABASE_URL`'s host, so a Docker service
   name must appear in the server certificate's SAN — an issuance requirement.

## Database roles: the app is never the superuser (#324)

Before #324 the two bundled compose stacks set `POSTGRES_USER=obsidian_mcp`,
which the PostgreSQL image makes the **bootstrap cluster superuser** (OID
10), and the app connected as it: a compromised app could read every
database, run `COPY … PROGRAM` inside the postgres container and alter
roles. Every bundle now has the role model the Kubernetes bundle always had.

| | Role | Attributes | Owns |
| --- | --- | --- | --- |
| Bootstrap | `postgres` | superuser | the cluster, the `vector` extension and its member objects |
| Runtime and migrations | `obsidian_mcp` | `LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS` | database `obsidian_mcp` and every object the migrations create |

Load-bearing rules:

- **Migrations need only ownership and `TEMP`.** The migration role must own
  the database (which gives it `CREATE` on `public` through
  `pg_database_owner`) and hold `TEMP` (PUBLIC has it by default; 013, 019,
  023 and 027 use temp tables). `vector` is installed by the superuser in
  the privileged init phase, so 001's `CREATE EXTENSION IF NOT EXISTS
  vector` is a no-op. **A migration must not need anything else** — no
  `CREATE EXTENSION` of a new extension, no `ALTER SYSTEM`, no role DDL, no
  other database. `tests/integration/test_nonsuperuser_migrations_pg.py`
  runs `upgrade head` and `check` as a fresh `NOSUPERUSER` owner in CI; a
  migration that needs more fails there. A new extension goes into the
  init scripts (`docker/db-init-compose.sh` and
  `deploy/kubernetes/postgres/configmap-initdb.yaml`) and a documented
  manual step for existing installs.
- **The server refuses a superuser session.** The lifespan reads `rolsuper`
  for `current_user` right after the transport assertion
  (`src/services/database_role.py`, skipped in sandbox mode) and exits with
  a CRITICAL line unless `DATABASE_ALLOW_SUPERUSER=true`, which logs a
  WARNING instead. It applies to every deployment, by owner decision: the
  property is the ASVS requirement, and the server is the only component
  that sees the real session. Alembic does not check (it is an operator's
  one-shot, and the test harnesses and `make test-schema` legitimately
  migrate as `postgres`); on an authentication failure (`28P01` / `28000`
  anywhere in the wrapped exception chain) `alembic/env.py` prints one line
  pointing at the upgrade script.
- **The admin password never reaches the app container.** It lives in
  `postgres.env`, loaded only by the postgres service; the app service sets
  `POSTGRES_PASSWORD: ""` in `environment:` so a value left in `.env` by
  the old instructions is overridden (`environment` beats `env_file`). The
  compose file builds `DATABASE_URL` from `OBSIDIAN_DB_PASSWORD`, so there
  is one statement of the runtime password.
- **Validation happens before `initdb`.** A failing init script leaves
  `PG_VERSION` behind and the image never runs init again, so weak
  passwords are refused by `docker/postgres-entrypoint.sh` before the image
  entrypoint runs. The init script writes `started`, then `complete`, to
  `$PGDATA/obsidian-mcp-init.state`; a volume left at `started` is refused
  with recovery instructions. A volume with **no** marker is a pre-#324 one
  and is allowed, because it must start for the conversion.
- **Existing clusters are converted by hand, once.**
  `docker/upgrade-split-db-roles.sql` renames OID 10 to `postgres` from a
  temporary superuser's session (a session cannot rename its own role, and
  OID 10 cannot lose `SUPERUSER`), creates the new `obsidian_mcp`, and moves
  ownership catalog by catalog — `REASSIGN OWNED` refuses the bootstrap
  role, whose objects have no `pg_shdepend` rows. "User object" means
  `oid >= 16384` outside the extension closure (`deptype 'e'`, plus
  recursively `deptype 'i'`, which catches an extension type's array type).
  Default privileges (`pg_default_acl`) move too, as a diff against
  `acldefault`. All of it is one transaction ending in a self-check that
  names any object still owned by OID 10 and rolls back. Note: on PG 16
  `ALTER TYPE … OWNER` on a range does **not** move its multirange, so
  multiranges are moved explicitly. The real-container test
  (`tests/integration/test_upgrade_split_db_roles_pg.py`) seeds every
  category and asserts through the catalogs.

  Two things the script does that look optional and are not (Codex review
  of #324). **After the commit it terminates every other OID-10 client
  backend and fails unless none is left:** a session that logged in as the
  old `obsidian_mcp` is still OID 10 afterwards, i.e. still a superuser
  under the new name, for as long as it stays connected. The procedure also
  stops the app first and restarts postgres before the app comes back.
  **"Already split" runs the full self-check:** role names plus `rolsuper`
  also match a half-converted cluster (database owned by `postgres`, a
  `CREATEDB` runtime role, objects left with OID 10), which must be refused
  with what is wrong, not reported as done. The check also refuses a
  runtime role that is a member, directly or through another role, of any
  role with `SUPERUSER`/`CREATEDB`/`CREATEROLE`/`REPLICATION`/`BYPASSRLS`
  (`GRANT postgres TO obsidian_mcp` passes a `rolsuper` test but allows
  `SET ROLE postgres`), and any extension not owned by OID 10. Every session that sends a
  password sets `log_statement = none` and `log_min_error_statement =
  panic` first, because the default `error` level logs a failing
  `ALTER ROLE … PASSWORD` with its password.

**Accepted limitations** (full list in the change's design): password
strength is length, charset and a placeholder list, not entropy; the
superuser check is point-in-time at startup; the runtime role owns its
tables and could drop them (there is no separate migrator role, as in
Kubernetes); `postgres` can still log in over `mcp_internal` with the admin
password; the upgrade script relies on local-socket `trust`; nothing proves
an upgraded install's new runtime password differs from the old superuser
password; a failure in the image's own init before our script runs leaves
no marker and is not detected by the wrapper; the server's startup refusal
checks the session role's own `rolsuper`, not membership in a privileged
role (the upgrade script's self-check does catch that shape; L14).

## Backups are protected data, not just a rollback tool

A `pg_dump` of this database is the complete text of every tenant's notes
(`note_embeddings.chunk_text`), every search query ever logged, and every
password, API-key, OAuth and transfer-token hash. Before 2026-09-04 the
dumps were written with the caller's umask (0664) into a 0775 directory, were
never pruned (95 files, 7.4 GB, back to March), and the directory was
bind-mounted read-write into the application container in direct
contradiction of the "container cannot see backups" invariant that
`control-panel.md` documents for `backups_log` (ASVS assessment findings
#181, #186, #187). The rules now:

- **`make db-backup` runs under `umask 077`, `chmod 600`s the dump, keeps the
  directory `0700`, and verifies the archive (`gzip -t`) before recording
  it.** A dump that does not verify is deleted and the target fails, so
  `make deploy` refuses to migrate.
- **Retention is bounded:** dumps older than `BACKUP_RETAIN_DAYS` (30) are
  pruned after the new one is verified and recorded, never below
  `BACKUP_RETAIN_MIN` (7) most-recent files and never the one just taken.
  Retention is the operator's, not the container's: nothing in `src/`
  touches the directory.
- **The directory is never mounted into the container.** `docker-compose.yml`
  carries no `/app/backups` volume, and `make deploy` / `make status` run
  `check-no-backups-mount`, which fails if `docker inspect` shows one. This
  is the enforcement of the invariant `control-panel.md` states; do not add
  the mount back "for convenience" — `docker/record-backup.sh` exists
  precisely so the container never needs it.
- **`.env` and `postgres.env` are `0600`.** `.env` carries `DATABASE_URL`
  or `OBSIDIAN_DB_PASSWORD` and `SECRET_KEY`; `postgres.env` carries the
  bundled stacks' superuser password. `make init` sets both modes, and a
  second local account on the host is the reason this matters.

Encryption at rest for the dumps is not implemented; if it is added, keep a
restore-tested copy with separately managed keys before switching it on, or
the backup stops being a backup.

### Derived vs durable tables (#348)

Twenty-two tables, two kinds. **Six are a cache of the vault plus
settings** and are dumped schema-only by `make db-backup` and the Kubernetes
backup Job (`pg_dump --exclude-table-data=<table>` for each; `BACKUP_FULL=1`
dumps their rows too):

| Table | Rebuilt by |
| --- | --- |
| `notes_metadata` | the index pass (full-hash at startup; keyword vectors included) |
| `note_links` | the index pass per note, and the one-shot backfill when empty |
| `note_tasks` | the index pass per note, beside the link rebuild (#350); restored empty together with `notes_metadata`, so the first pass rebuilds both |
| `note_embeddings` | the embed pass, which embeds every note without a current vector |
| `indexer_runs` | nothing — display history the panel lists, read for no decision |
| `indexer_state` | startup *adopts* the current fingerprints when absent; the rotation cursor restarts at the first tenant |

The schema (DDL, the `halfvec` expression index, `alembic_version`) is still
in the dump, so a restore followed by `alembic check` is clean, and an empty
index over a non-empty vault is the ordinary first-start case — the #309
guard refuses the *inverse* (an empty root over a populated index). The
other **sixteen are durable and are why backups and alembic cannot go away**:
`users` (including the index-provenance columns, which survive a restore and
let the first pass classify the root), `api_keys`, `oauth_clients`,
`oauth_codes`, `oauth_tokens`, `transfer_tokens`, `user_sessions`,
`usage_logs`, `quota_counters`, `backups_log` (the panel's backup-age
source), `concurrency_counters` and `concurrency_runs` (the #188 readiness
evidence `make concurrency-report` reads, together with `usage_logs` — it
never reads `indexer_runs`, which is why the pass history can be derived), and
the change feed's `note_events`, `note_event_scopes` and `note_event_gaps`
(#351: history, sequence counters and retention watermarks are not in the
vault, and a cursor survives a restore only if events and counters return
together), and `task_settings` (#428: a user's saved timezone, exclusions
and write behaviours exist nowhere else). `tests/test_backup_derived_tables.py` pins both lists against
`src/models/db.py`; a new table fails it until classified. The restore
runbook is in `DEPLOYMENT.md` (compose) and `docs/deployment-kubernetes.md`.

## 033: `content_changed_at` and the change-feed tables (#351)

033 adds `notes_metadata.content_changed_at` (nullable, backfilled with
`COALESCE(modified_at, indexed_at)`, then `NOT NULL DEFAULT now()`, marked)
and three marked tables: `note_events` (bigserial surrogate `id`, plain
`user_id`, per-scope `seq` with `UNIQUE (user_id, seq) NULLS NOT DISTINCT`,
the kind/source/reason/path/principal CHECKs), `note_event_scopes`
(`user_id` unique `NULLS NOT DISTINCT`, `last_seq`, the retention watermark
`pruned_through_seq` / `pruned_at`) and `note_event_gaps`.

**No foreign key on any of them.** An FK from an event to `users` would take
`FOR KEY SHARE` on the `users` row *after* the index pass holds
`notes_metadata` row locks, while a permanent user deletion takes the `users`
row first and then cascades into those rows — the cycle the indexer already
documents (`ProvenanceLockUnavailable`). And an event must outlive its
`notes_metadata` row. Cleanup is explicit: `delete_user` purges the scope
under the feed lock taken last, and retention removes rows of user ids that
no longer exist. Alembic compares neither CHECK predicates, `NULLS NOT
DISTINCT` nor the absence of an FK, so the schema gate asserts all three
through `pg_constraint`.

The re-run reconciles rather than adopts: a pre-existing table is compared
with a TEMP twin built from the very DDL the revision would run (columns,
every constraint definition, index columns, the marker), and anything else is
refused by name before anything is created; `downgrade()` drops only marked
units. The three tables are **durable** for backups (above): history,
sequence counters and watermarks cannot be rebuilt from the vault, and a
cursor stays valid across a restore only if events and counters come back
together (L8: a restore rolls `last_seq` back, so a later cursor is refused
and the agent restarts from a date).

## 034: the chunk locator, the prefix and the chunking version (#355)

034 adds five nullable, marked columns with no default, **no backfill** and no
index: `note_embeddings.heading_path text[]` (`{}` for section 0),
`section_ordinal integer` (integer, because a 10 MiB note can hold more than
32,767 headings) and `embed_prefix text` (≤ 300 characters, app-enforced), and
`notes_metadata.embedded_chunking_version smallint` and
`embedded_input_digest varchar(64)`. NULL is the truthful pre-034 value
everywhere: a legacy chunk with no section, a note certified under the old
chunker. The embed backlog re-selects such notes per note (see
indexing-and-embeddings.md, "Heading-aware chunks"); the stored embedding
fingerprint is untouched, so nothing refuses at startup.

Two CHECKs, added `NOT VALID` then `VALIDATE`d so the scan of
`note_embeddings` holds only `SHARE UPDATE EXCLUSIVE`:
`ck_note_embeddings_heading_meta` (the three row columns all NULL, or all set
with `section_ordinal >= 0` and `(section_ordinal = 0) = (cardinality(
heading_path) = 0)`) and `ck_notes_metadata_embedded_chunking_version` (NULL
or `>= 1`). Both are resolved through `pg_constraint` by definition, measured
off a TEMP twin, and carry constraint markers (not compared by `alembic
check`); the schema gate asserts them.

**Reconcile or refuse.** On a re-run a same-named column must have the exact
type, be nullable, carry no default and 034's marker, and a CHECK of 034's
name must have 034's definition, be validated and be marked; anything else is
refused by name before anything changes. `search_path` is pinned and
asserted; `lock_timeout` / `statement_timeout` are set and `RESET`. Only table
ownership is needed (`test_nonsuperuser_migrations_pg.py`).

**The downgrade deletes and un-certifies.** In one transaction holding the
generation lock (`pg_advisory_xact_lock(8029183045093649969)`, written
literally): `embedded_content_hash = NULL` for every note holding a row with a
non-NULL `embed_prefix`, delete those rows, then drop only the marked
constraints and columns. The 033 build reuses a vector on exact `chunk_text`
alone, so a vector of a prefixed input left behind would be reused as the bare
chunk's. Those notes are absent from semantic search until the old build
re-embeds them (L7). Both tables stay **derived** for backups (#348).

## 035: tags in the keyword vector (#391)

035 adds, alters and drops **no schema object**; `alembic check` stays clean.
It is a data step on 031's model, in one transaction: `lock_timeout 10s`,
`statement_timeout 15min`, `search_path` pinned and the qualified table
asserted (all `RESET`), the generation lock (`pg_advisory_xact_lock(
8029183045093649969)`, literal, pinned by `tests/test_migration_035_literals.py`)
before the first row is read, and the configs from the stored
`fts_fingerprint` (present → its `configs`; absent → the environment's;
unreadable → refuse naming the key, nothing changed).

**The rewrite.** Per row with a vector, in id order, `content_tsvector =
head(title, aliases, tags) || ts_filter(content_tsvector, '{d}')` through the
shared `rehead_tsvector_sql`, from the stored `title`, `aliases_text(
frontmatter)` and `tags_text(tags)` — no file access. Two predicates in the
UPDATE's own `WHERE`: `length(ts_filter(content_tsvector, '{b}')) = 0` (a row
already carrying a tags part is skipped — `rehead` is not
position-idempotent, so this is what makes a stamp-back re-run byte-equal)
and `length(<tags part>) > 0` (a row whose tags produce no lexeme is already
what the new builder writes, since an empty `B` part shifts nothing). 035
composes no `to_tsvector(` itself: `fts.tags_tsvector_sql` gives the
predicate's tags part. A D-only row (031 left it at the size limit) is
re-headed byte-exactly; a headed tagged row keeps body positions shifted by
the old head's length (#391 L1).

**The size preflight, then all-or-nothing.** Before the first UPDATE, a
read-only estimate per row the rewrite would change: `S(ts_filter(v, '{d}'))
+ S(head(title, aliases, tags))`, with `S(v)` = Σ over `unnest(v)` of the
lexeme's bytes rounded up to even plus `2 + 2 × npos` when it has positions
(`size_sql` in the migration). Measured on the gate: for a concatenation
that crosses the limit, `S` equalled the size PostgreSQL reported (1,049,880
both); the design measured four under on another case. `S` is within four
bytes of PostgreSQL's count — not a strict upper bound — and the 64-byte
margin absorbs that. Any estimate above 1,048,511 (the 1,048,575 limit less 64) aborts
naming the count and every id, before anything is written. The rewrite has no
savepoints: any row error, 54000 included, fails the migration naming the
row id and SQLSTATE (never the path, the bound parameters or text — the
driver error is not chained), with nothing committed. The operator's
read-only pre-merge statement in `DEPLOYMENT.md` sums `S(a) + S(d) + S(b)`
over the stored parts separately (never `S` of the merged vector, where a
lexeme shared by title and body is stored once), strips U+0002/U+0003 from
the tags as `tags_text` does, and additionally flags every candidate with no
`A` lexeme (`d_only`), since such a row gains its whole head in 035. The gate
runs that statement verbatim and asserts that every id 035's preflight
rejects (a D-only row, a shared-lexeme row, a sentinel-tag row, Codex's position-saturation row) is flagged. The tags part is bounded per tag — each tag's full form and its `/`-expanded form parsed as separate documents — and the multi-config form combines the per-config parses with `UNION ALL` (a deduplicating `UNION` under-counts; an `english,simple` case pins it).

**Downgrade** takes the generation lock and sets `ts_filter(content_tsvector,
'{a,d}')` on every row carrying a `B` lexeme; a lexeme in both the tags and
the body keeps its body positions.

**Cost.** Measured on the gate container (PostgreSQL 16, local): 4,265
synthetic rows of 1,800 words and three tags each — preflight ≈ 10 s,
rewrite ≈ 27 s, the alembic run 28–41 s. Every rewritten row is a new tuple
version (027's vacuum thresholds). Only table ownership is needed
(`test_nonsuperuser_migrations_pg.py`).

## 036: `oauth_clients.client_id_metadata_url` (#357)

One nullable `VARCHAR(2048)` and one CHECK, `ck_oauth_clients_cimd_shape`.
The URL is present exactly when `client_id LIKE 'cimd\_%'`, and such a row is
`token_endpoint_auth_method = 'none'` with no secret hash. (038 widens the
method to `none` or `private_key_jwt`, still with no secret.) There is no backfill:
every existing row is a DCR registration and already satisfies it.
`client_id` is **not** widened. The synthetic id is `cimd_` + 59 hex of an
HMAC, so `oauth_codes.client_id`, `oauth_tokens.client_id` and both
`actor_ref` columns keep `VARCHAR(64)`.

**Re-runnable by reconciliation**, 025's rule. The column carries a comment
marker mirrored in `src/models/db.py`
(`_OAUTH_CLIENT_CIMD_URL_COLUMN_MARKER`), so `alembic check` compares it. A
re-run adopts the column only when its type, nullability, default and marker
are its own. It adopts the CHECK only when `pg_get_constraintdef` equals what
PostgreSQL prints for 036's own definition, which it reads from a `NOT VALID`
probe created and dropped in the same transaction. Otherwise it refuses and
names the difference.

**The downgrade refuses while any CIMD row exists**, naming the count. Dropping
the column would leave rows no URL can reach, and deleting them would cascade
their grants. Delete those clients in the panel first.
`tests/integration/test_oauth_cimd_migration_pg.py` pins the refusal and the
CHECK.

## 037: OIDC account links on `users` (#416)

Six nullable columns on `users`, in two triples, and five named constraints.
No new table, no foreign key, no backfill.

| column | type | meaning |
| --- | --- | --- |
| `oidc_issuer` | `VARCHAR(2048)` | issuer the subject is bound under (exact `iss`) |
| `oidc_subject` | `VARCHAR(255)` | the bound `sub` |
| `oidc_linked_at` | `TIMESTAMPTZ` | when the binding was made |
| `oidc_expected_issuer` | `VARCHAR(2048)` | issuer a pending expectation was set under |
| `oidc_expected_email` | `VARCHAR(254)` | the normalized expected email |
| `oidc_expected_set_at` | `TIMESTAMPTZ` | when the admin set it (drives the 7-day expiry) |

- `uq_users_oidc_identity UNIQUE (oidc_issuer, oidc_subject)` — one identity,
  at most one user. NULLs are distinct, so unlinked rows never collide.
- `uq_users_oidc_expected UNIQUE (oidc_expected_issuer, oidc_expected_email)`
  — two users cannot wait for one address, so a match is never ambiguous.
- `ck_users_oidc_bound_complete` / `ck_users_oidc_expected_complete` — each
  triple is all NULL or all set.
- `ck_users_oidc_not_both` — a row is never bound and pending at once.

All five are declared on the ORM model, so `alembic check` stays clean. The
email is stored already normalized, which is why a plain UNIQUE suffices: a
`lower()` expression index would not autogenerate cleanly. The btree row
bound (2,048 + 255 plus overhead) is under PostgreSQL's 2,704-byte index row
limit; `OIDC_ISSUER` is validated to ≤ 2,048 characters and `sub` to ≤ 255.

**Columns, not a `user_oidc_identities` table, because a table needs an FK to
`users`**, and an FK to `users` is what reopened the permanent-deletion
deadlock for the change-feed tables (033). On the row, deleting a user removes
its link with no purge step, and the user-row lock every admin action already
takes covers the link. #415 kept its mapping in the environment, so there was
nothing to migrate: every existing row reads NULL in all six, meaning "not
linked".

**Marker-owned, reconcile or refuse** — 029's and 030's shape, applied to
eleven objects:

- Each column carries `OIDC account link (037_oidc_account_links)` as its
  COMMENT, mirrored byte-identically as `_OIDC_LINK_COLUMN_MARKER` in
  `src/models/db.py` and passed as `comment=`, so `alembic check` compares it
  (a drift shows as a pending `alter_column(comment=…)`). The migration's
  `COLUMN_MARKER` and the model constant must stay identical.
- Each constraint carries `OIDC account link constraint
  (037_oidc_account_links)`. Autogenerate does not compare constraint
  comments, so the gate reads them from the catalogue.
- **All eleven objects are checked before anything is touched.** A same-named
  column is adopted only with the exact type, nullable, no default and the
  marker; a same-named constraint only with the canonical
  `pg_get_constraintdef` (measured off a scratch TEMP table, 013's device, so
  it is the server's own normalization), `convalidated` and the marker.
  Anything else is refused by name and nothing changes — **including the right
  shape without a marker**: an unmarked object has unknown provenance, and
  adopting it would let `downgrade()` drop something 037 did not create. A
  relation squatting a constraint's name is refused too.
- `downgrade()` decides each object on its own marker, constraints before
  columns, and prints a skip line for each unmarked one. **It loses every
  link**; the docstring says so.
- `search_path` is pinned to `public` and asserted, `lock_timeout` /
  `statement_timeout` are set, and all are `RESET` afterwards. Nothing needs
  superuser; `test_nonsuperuser_migrations_pg.py` runs it as the owning role.

**The gate.** `HEAD_REVISION` in `tests/integration/test_schema_check.py` is
`"037"`. Its 037 cases: chains from 036 and is head; a fresh upgrade has the
exact marked shape (per column: type, nullability, absent default,
`col_description`; per constraint: `pg_get_constraintdef`, `convalidated`,
`obj_description`); the upgrade from 036 leaves existing users unchanged with
all six NULL; a stamp-back re-run over the marked shape changes nothing; the
valid row shapes are admitted and every invalid one rejected (half-bound,
half-pending, bound-and-pending, a duplicate identity, a duplicate
expectation, setting an expectation on a bound row); impostor refusals for a
column (wrong type, NOT NULL, a default, unmarked) and for a constraint (wrong
definition, `NOT VALID`, unmarked), all eleven checked before any is created;
a squatting index name refused; a partial marked set adopted and completed;
downgrade drops marked objects and keeps users, skips unmarked ones, and a
downgrade to 036 followed by a re-upgrade recreates the shape identically
with `alembic check` clean.

## 038: `private_key_jwt` columns on `oauth_clients` (#420)

Four nullable columns and three CHECKs, so the synthetic CIMD row can pin how
its client authenticates at `/token` and `/revoke` and which keys it
authenticates against. There is no backfill, and every existing row reads NULL
in all four.

| column | type | meaning |
| --- | --- | --- |
| `jwks_uri` | `VARCHAR(2048)` | the document's pinned, same-origin JWKS URL |
| `token_endpoint_auth_signing_alg` | `VARCHAR(16)` | the document's pinned alg, if it declared one |
| `jwks_snapshot` | `JSONB` | the validated, normalised `{"keys": [...]}` that verification reads |
| `jwks_fetched_at` | `TIMESTAMPTZ` | the snapshot's **origin** fetch time, which drives the 24 h stale refetch |

**The method is the existing `token_endpoint_auth_method` column** (010,
reconciled by 013). It already reads `none` on every CIMD row, which is exactly
what an existing CIMD client is. A second method column would need a backfill
and would be a second answer to the question `_client_authenticated` already
asks of this one, and the two could disagree.

**The CHECKs:**
- `ck_oauth_clients_auth_method_secret` is **replaced**. Its `none` and
  `client_secret_post` clauses are unchanged, and a third admits
  `private_key_jwt` with no secret hash. The replacement keeps the
  constraint's COMMENT. 013 marks this CHECK, and 013's downgrade reads that
  marker, so dropping the marker here would silently change what a later
  downgrade to 012 does.
- `ck_oauth_clients_cimd_shape` (036) is **replaced**. A metadata URL exists
  exactly when the id starts `cimd_`, and such a row has no secret and a
  method in (`none`, `private_key_jwt`).
- `ck_oauth_clients_private_key_jwt_shape` is **new**:
  - `private_key_jwt` implies a CIMD row with `jwks_uri`, `jwks_snapshot` and
    `jwks_fetched_at` all set;
  - any other method implies all four new columns NULL;
  - the alg is NULL or one of `RS256`, `PS256`, `ES256`.

  A DCR row can never be `private_key_jwt`, and a `private_key_jwt` row
  without keys cannot be represented. That is the database's half of "a
  key-holding client never authenticates without its key".

**Re-runnable by reconciliation**, 036's rule. These are the rules:
- `search_path` is pinned to `public` and asserted, `lock_timeout` /
  `statement_timeout` are set, and all are `RESET` at the end.
- Each column carries a comment marker (`created by
  038_oauth_cimd_private_key_jwt: …`), mirrored byte-identically by the
  `_OAUTH_CLIENT_PKJWT_*_MARKER` constants in `src/models/db.py`, so
  `alembic check` compares it. Every column is judged before any is added. A
  column is adopted only with the exact type, nullable, no default and its
  marker. Anything else is refused by name, and nothing changes.
- A replaced CHECK is handled by its current definition:
  - 038's definition is kept;
  - its predecessor's definition (left by a stamp-back) is replaced;
  - an absent CHECK is created;
  - anything else is refused.

  Definitions are compared with what this server prints for a `NOT VALID`
  probe constraint created and dropped in the same transaction, never with a
  hand-written rendering.
- The new CHECK is adopted only when it has 038's definition, is validated,
  and carries `CONSTRAINT_MARKER`.

**The downgrade refuses while any `private_key_jwt` row exists**, naming the
count. Dropping the columns would leave grants whose client can no longer
authenticate. Delete those clients in the panel first; their grants go with
them. Otherwise the downgrade drops the new CHECK and the four columns and
restores 036's exact two CHECK definitions, carrying their comments. 036's own
downgrade then still refuses while any CIMD row exists. Nothing needs
superuser: table ownership suffices, and `test_nonsuperuser_migrations_pg.py`
runs it as the owning role.

**The gate.** `HEAD_REVISION` in `tests/integration/test_schema_check.py` is
now `"038"`. Its 038 cases:
- 038 chains from 037 and is head;
- the `private_key_jwt` shapes on a fresh database;
- an absent `ck_oauth_clients_private_key_jwt_shape` is recreated (#53's
  test);
- 013's marker survives the upgrade and the downgrade.

Every existing `none` / `client_secret_post` enforcement case is kept.
`tests/integration/test_oauth_cimd_pkjwt_migration_pg.py` covers the rest:
- the upgrade over DCR and `none` CIMD rows leaves them unchanged and valid;
- a re-run reconciles, and a predecessor definition left by a stamp-back is
  replaced;
- foreign or unmarked columns and constraints of our names are refused;
- the CHECK matrix;
- the downgrade refusing with a `private_key_jwt` row present.

## 039: task ids, the refresh columns and `task_settings` (#428)

039 creates exactly what the task tools need and writes no row.

- **`note_tasks`** (derived) gains `task_key char(12)`, `key_ordinal` and
  `key_count` (`integer`), `description_key char(16)`, `text_fold text`,
  `tag_prefixes varchar(128)[]`, `recurrence varchar(256)`, `created` and
  `cancelled` (`date`), `context text`, all NULL until the version-5 pass
  re-derives the row, plus `recurrence_cut` and `context_cut`
  (`BOOLEAN NOT NULL DEFAULT false`). `ck_note_tasks_key_shape`: the key
  triple is all NULL, or all set with `1 ≤ key_ordinal ≤ key_count`. Indexes:
  `ix_note_tasks_tag_prefixes` (GIN, the hierarchical tag filters) and
  `ix_note_tasks_open_desc` (`description_key WHERE state = 'open'`, the
  duplicate lookup). The columns are nullable so a rolling deploy with the
  previous image keeps working: its inserts write NULLs, which the CHECK
  admits, and it never reads them.
- **`notes_metadata.tasks_source_hash varchar(64)`** and
  **`tasks_refreshed_at timestamptz`**, nullable: which bytes a note's task
  rows describe, and when a task tool last refreshed them (the invariant and
  R1–R4 are in [indexing and embeddings](indexing-and-embeddings.md#the-write-time-task-refresh-428)).
- **`task_settings`** (durable): `id`, `user_id` (FK `users.id`
  `ON DELETE CASCADE`, `UNIQUE NULLS NOT DISTINCT`, NULL being the
  single-user scope), `timezone varchar(64)` (NULL: the server default),
  `excluded_folders varchar(1024)[]` and `excluded_note_tags varchar(128)[]`
  (`NOT NULL DEFAULT '{}'`, at most 32 each, enforced by the service), four
  nullable booleans (`set_done_date`, `set_cancelled_date`,
  `set_created_date`, `next_recurrence_below`; NULL means the environment
  default) and `updated_at`. No row means every value is the default, so a
  deployment that never saves the panel card behaves as before. It is dumped
  with its rows (see "Derived vs durable tables").
- **No table rewrite.** Every new column is nullable or has a constant
  default; the CHECK's validation and the two index builds scan
  `note_tasks` once. `lock_timeout` 10 s and `statement_timeout` 60 s are
  set and `RESET`, `search_path` is pinned, no extension is created, and
  nothing needs superuser (`test_nonsuperuser_migrations_pg.py`).
- **Reconcile or refuse**, 032/038's shape. Every unit carries a
  `… (039_task_tools)` comment marker, mirrored byte-identically in
  `src/models/db.py` so `alembic check` stays clean (the partial and GIN
  indexes are declared with `postgresql_where` / `postgresql_using`). Each
  column is verified by type, nullability, default and marker; the CHECK by
  its validated definition against a scratch probe; each index by its full
  `pg_get_indexdef` against a probe; the table against a TEMP twin of its own
  DDL plus the foreign key's printed definition. Any other same-named object
  is refused by name before anything is created.
- **032's allow-list.** 032 compares `note_tasks` completely, so a stamp-back
  that re-runs 032 over a head database would refuse 039's units as foreign.
  032 therefore leaves out **exactly** 039's named columns, CHECK and two
  indexes, each only with its exact 039 marker (`LATER_COLUMNS`,
  `LATER_CONSTRAINTS`, `LATER_INDEXES`, byte-identical to 039's literals). Any
  other name, or the right name with any other comment, is still compared and
  refused; nothing is inferred from a comment's shape. **A future revision
  that adds a unit to `note_tasks` must extend those lists on purpose**, or
  the stamp-back re-run of 032 will refuse it.
- **Downgrade** drops only marked units, each decided on its own, printing
  what it leaves and why. It drops `task_settings` **with its rows**,
  printing the count: the saved task settings are lost, and the previous
  build does not read them. A column read by a surviving unmarked CHECK or
  index is kept; but PostgreSQL drops a foreign, unmarked index on a dropped
  039 column along with it (L20).
- **The gate.** `tests/integration/test_schema_check.py`'s 039 cases cover a
  fresh upgrade, the stamp-back to 038 and re-upgrade, and an impostor of
  each unit. (`HEAD_REVISION` is `"040"` since #434.)
- **Since 040, 039 carries an allow-list too** (see "040" below), for
  `task_settings`.

## 040: the task rule on `task_settings` (#434)

040 adds exactly three columns and two CHECKs to `task_settings` and writes
no row. Why the rule exists is in [vault tools](vault-tools.md), "The task
rule (#434)".

- **Columns**: `task_rule varchar(8)` (nullable; NULL means "the server's
  rule", `TASKS_RULE` / `TASKS_RULE_TAGS` / `TASKS_GLOBAL_FILTER` as one
  unit), `task_tags varchar(128)[] NOT NULL DEFAULT '{}'` (≤ 32, enforced by
  the service, mirroring `excluded_note_tags`) and `global_filter
  varchar(64)` (nullable; NULL rather than empty means none).
- **CHECKs**, which make an unevaluable stored rule unrepresentable:
  `ck_task_settings_task_rule` (`task_rule IN ('all','fields','filter')`,
  NULL passes) and `ck_task_settings_global_filter` (`(global_filter IS NULL
  OR btrim(global_filter) <> '') AND (task_rule IS DISTINCT FROM 'filter' OR
  global_filter IS NOT NULL)`). The service also takes a per-scope advisory
  lock before reading the row and treats a violation of the second at flush
  as its readable refusal; the query side still treats any rule it cannot
  evaluate as `all` and says so, so a manual edit cannot drop rows uncounted.
- **No data written.** No row is updated; `ADD COLUMN … DEFAULT '{}'` is
  metadata-only on PostgreSQL 16, and both CHECKs admit every existing row
  (NULL, `'{}'`, NULL). `search_path` pinned, `lock_timeout` /
  `statement_timeout` set and `RESET`, no superuser, no extension
  (`test_nonsuperuser_migrations_pg.py` covers 040).
- **Reconcile or refuse**, 039's shape. Every unit carries an exact
  `… (040_task_rule)` comment marker (`task rule kind`, `task rule task
  tags`, `task rule global filter text`, `task rule kinds`, `a filter rule
  has its filter text`), mirrored byte-identically in `src/models/db.py`
  (both CHECKs in `TaskSettings.__table_args__`) so `alembic check` stays
  clean. A column is verified by type, nullability, default and marker; a
  CHECK by its validated definition against a TEMP-table probe and its
  marker; a same-named object of another shape, or without the marker, is
  refused by name before anything is created. `downgrade()` drops only
  marked units, the CHECKs first.
- **039's allow-list, the second after 032's.** 039 compares `task_settings`
  completely against a TEMP twin of its own DDL, so a stamp-back to 038 that
  re-runs 039 over a 040 database would refuse the table as foreign. 039
  therefore leaves out **exactly** 040's three columns and two CHECKs, each
  only with its exact 040 marker (`LATER_SETTINGS_COLUMNS`,
  `LATER_SETTINGS_CONSTRAINTS` in `039_task_tools.py`, byte-identical to
  040's literals), exactly as 032 does for 039's `note_tasks` units. Any
  other extra column or constraint, or one of these names with another
  comment, is still compared and refused. 032's list is untouched (040 adds
  nothing to `note_tasks`). **A future revision that adds a unit to
  `task_settings` must extend 039's lists on purpose.**
- **The previous image.** An already-running v1.3.0 process keeps working
  against 040 (it never reads the new columns; its inserts leave them NULL,
  `'{}'`, NULL, which the CHECKs admit). A restarted v1.3.0 image cannot
  start: its migration step ends at 039 and 040 is an unknown revision.
  Rollback is roll-forward, or `alembic downgrade 039` **with the 040-aware
  image** first, which drops the columns and with them every saved task
  rule, task tag and filter text (L6).
- **The gate.** `HEAD_REVISION` is `"040"`. The 040 cases cover a fresh
  upgrade, stamp-backs to 039 and to 038 over head (both reconcile, 039's
  allow-list exercised), impostors (an unmarked `task_rule`, a
  `task_tags varchar(64)[]`, an unmarked CHECK), both CHECKs refusing their
  bad rows, and the upgrade → `downgrade 039` → upgrade round trip, which
  asserts 039's exact `task_settings` shape after the downgrade and
  `alembic check` clean at the end. Running `alembic check` under the
  039-era models after the downgrade is not available in this tree and is
  not claimed.
