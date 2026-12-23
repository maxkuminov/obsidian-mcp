# Indexing and embeddings

> Read before touching the indexer, the embed pass, the tsvector writers, or the panel actions that pause them.

## In short: decisions not to undo

- **A TEI server must prove its identity before it gets a vector request**
  (#425). `/embed` has no model field, so `verify_tei_server` compares `GET
  /info` with `TEI_EMBEDDING_MODEL` (exact) and `TEI_EMBED_BATCH_SIZE`, in one
  5 s `wait_for` (a phase timeout cannot bound a trickling body). The process
  exits only on a proven mismatch; a vector is requested only after a match.
  Unreachable or unusable answers serve with embedding withheld, re-checked at
  most every 30 s (a late mismatch never exits). The optional secret
  `TEI_API_KEY` (#426) goes as a per-request bearer on `/embed`, `/info` and
  the panel `/health` only (`_tei_auth_headers`, never a client default; unset
  sends the pre-#426 requests), is never shown, and a 401/403 is inconclusive,
  never a mismatch, with a reason naming the setting.
- **The indexer trusts `(size, mtime_ns, ctime_ns, inode)` and runs off the
  loop** (#278, #282). The scan runs in `asyncio.to_thread`, ahead of the
  generation lock (C1–C8 in `indexing-and-embeddings.md`); an unchanged stat
  skips the read. Stats inside the 2 s racy window of read start are not
  recorded. A full-hash pass runs at process start, every
  `INDEX_FULL_HASH_INTERVAL_HOURS` (24) and on panel Reindex, and the scope
  stays due until one commits with no read failure — so an edit that keeps all
  four stat fields is found within that interval (perf-L3).
  `INDEX_STAT_SHORTCUT=false` for network/FUSE/FAT vault mounts.
- **Indexer failure is counted and reaches `/health`; HTTP stays 200** (#308).
  `src/services/indexer_health.py` holds per-scope consecutive index/embed
  failures and incomplete re-derives, a tick-level enumeration counter and
  "task not running", updated from **every** entrypoint (startup, periodic in
  both modes, panel Reindex). Any counter at `INDEXER_DEGRADED_AFTER_FAILURES`
  (3), a dead task or a quarantined note makes `/health` `status: "degraded"`
  — counts only, no path/error/user id — and logs one CRITICAL, re-armed on
  reset. Never turn it into a non-200: `/health` is the liveness probe, and a
  restart cannot fix vault content. In single-user mode an index failure no
  longer skips the embed stage, and `cleanup_expired_tokens` runs in the
  tick's `finally`. A note whose own write fails with SQLSTATE class 22 or
  54000 (move, upsert row, keyword vector at the floor, links) is
  **quarantined**: the attempt rolls back, the pass re-runs without it (≤
  `INDEXER_QUARANTINE_RETRIES_PER_TICK`, 5), and while its hash is unchanged
  it is absent from the index — row deleted, never served stale — without
  being a read failure or failing the pass. In-process; the full keyword
  rebuild is excluded and stays atomic.
- **Re-derive progress is per row** (#311, migration 030).
  `notes_metadata.derived_under` is a digest of the root facts a re-deriving
  pass observed, bound to the row's path, hash and extraction version; only
  the re-derive tail writes it non-NULL, for rows it fully derived, and any
  writer that mutates a row's extracted link state without changing those
  fields (`move_note`, the move branch, the link backfill) clears it. A
  repeated re-derive rewrites only rows not derived under the current root;
  the stamp records only when an in-transaction re-read finds every surviving
  row current, after re-resolving every link target. A skip (including an
  unlisted directory) withholds only over a row that is not current.
- **Chunks are heading-aware, and the chunking format is per note, not in
  the fingerprint** (#355, #367, migration 034). `chunk_note_bounded` splits
  at ATX headings with `vault._scan_headings` itself (each heading's own text;
  heading lines excluded; a headings-only note falls back to whole-body
  chunking), so a chunk's
  `section_ordinal` is the `#N` `read_note(section=…)` resolves. The provider
  input is `embed_prefix + "\n\n" + chunk_text` (`Title > H > H`, tags line
  if ≤ 300 chars); `chunk_text` stays un-prefixed. `certify_embedded` stamps that version and
  `embedded_input_digest`; the upsert clears certification on a changed
  title/tags and the full-hash pass re-checks the digest. A version change
  re-selects notes through the backlog (budgeted in **every** mode, after
  real edits) under `IS DISTINCT FROM CHUNKING_VERSION`, never `<`/`>`;
  vector responses carry `index_transition: N …` while the caller's scope
  has notes **holding vectors** of another generation (the query is echoed
  as one escaped line), and `/health` only `indexer.rechunk:
  in_progress|complete`, never a number. Rows print `§ "<path>" (#N)` /
  `§ (top of note)`, withheld on stale and pre-034 rows; previews are one
  line from the uncut chunk. Every embedding call passes `kind=query|
  document`; `EMBEDDING_QUERY_INSTRUCTION` is queries-only and outside the
  stored fingerprint (in the logged retrieval fingerprint). A heading-scan
  change bumps `CHUNKING_VERSION`.
- **No chunk is shorter than the minimum; `CHUNKING_VERSION` is 2** (#390,
  no migration). `CHUNK_MIN_CHARS = 200` and the 200-char boundary lookback
  are **constants** in `embeddings.py` (never settings or fingerprint fields;
  changing one is a version bump); the effective minimum is
  `min(200, W // 2)`, `W = CHUNK_SIZE × 4`. Every length is `clen` (ASCII
  whitespace runs collapsed, stripped; `CLEN_SQL` is its tested SQL twin);
  stored `chunk_text` is the raw, unstripped window. Short sections group
  forward (a short tail backward; a sole short group stands alone only in a
  whole-short note, else the whole body is one group at 0); a group is its
  contiguous cleaned span, inner heading lines included, then windowed at a
  line/word start within the lookback, cuts admissible only at `clen ≥ m`,
  the last two windows re-balanced, overlap starts never past the cut. The
  locator is the **deepest** `#N` whose `read_note` body contains the chunk.
  The provider input collapses whitespace runs > 8 (`EMBEDDED_TEXT_FORMATTERS`,
  frozen per version, never edited; a prefix/separator change clears it);
  reuse needs the stamp to be a key, equal prefixes and
  `fmt[stamp](stored) == fmt[current](new)`. The embed completion line reads
  `(S submitted, R reused)`; the harness's `chunk_lengths.under_min` must be
  0.
- **A pass does not prune what it could not see** (#309). Rows at or beneath
  a directory the walk could not list (or type) are neither pruned nor
  move-paired, and the run is recorded `walk incomplete` (failed); under a
  re-derive it withholds the stamp only over a row not yet re-derived (#311). An
  unlistable root, or an empty root over an existing index, raises
  `IndexIndeterminate` with nothing deleted — unless an admin confirmed the
  emptying in the panel: a single-use, 15-minute, in-process permission
  (`src/services/empty_prune.py`) taken by the scope's next pass either way.
  The provenance discard is the stated exception. A wrong but non-empty
  mount is not detected (L1) — see
  [indexing and embeddings](indexing-and-embeddings.md).
- **Sync-conflict copies can be left out of the index, opt-in** (#392,
  no migration). `INDEX_EXCLUDE_CONFLICT_FILES` (default false,
  deployment-wide) matches a **basename** against the six source-cited
  patterns in `src/services/conflict_copies.py`. The match is strict: a
  literal marker plus a full timestamp right before `.md`. An exact-match
  title is excluded too (L1). It is a third not-indexable reason, decided
  at the scan before any stat or read: seen (never a move source), never
  upserted or a move destination, any row pruned with cascades, and never
  a skip, a pass failure, a `walk incomplete`, or a `/health` change. The
  feed records `deleted reason=not_indexable` (CHECK-fixed reasons), and
  nothing for a row-less copy. The files stay readable and writable by
  path. `create_note` and a successful `move_note` onto such a name append
  one notice line, byte-identical when off. See
  [indexing and embeddings](indexing-and-embeddings.md),
  "Excluded sync-conflict copies (#392)".
- Wikilink graph extracted from note bodies into `note_links`; resolved at index time with same-folder-first preference
- **Task rows are derived state keyed by note id** (#350, migration 032).
  `note_tasks` has no path and no owner column — both come from the
  `notes_metadata` join, so a task cannot outlive, precede or be listed
  under another tenant than its note — and is written by the index
  pass, right after the link rebuild, for the same changed list, from the
  scan's buffered bodies (`src/services/tasks.py`, fence-aware, the #218
  rule), and since #428 also by the task tools' write-time refresh (next
  bullet), never by any other writer. Extraction version 4 is the backfill (no re-embed). **A
  task-derivation failure is isolated to that note's task rows**: per-note
  savepoint, one retry, then `tasks_failed` — never the quarantine, never a
  skip, never a pass failure. `list_tasks` always reports the not-yet-scanned
  (`extraction_version < 4`), could-not-be-indexed and capped counts, each
  even at zero; its cursor carries an owner discriminator and a filters
  digest, never an id. See [indexing and embeddings](indexing-and-embeddings.md)
  and [vault tools](vault-tools.md).
- **The change feed is `note_events`, written at the moment the server
  knows** (#351, migration 033). Tools write attributed events (actor label,
  exact principal, tool) after their confirmed publication; the index pass
  writes only what it discovers, unattributed (`human/sync`), as its
  attempt's **final statement**, and suppresses its own line when the latest
  MCP event at the path already says the same (same canonical hash, same
  delete reason, or the same move latest at *both* endpoints). Every insert
  goes through `change_feed.append_events`, which assigns a **per-scope
  `seq` under the scope's two-key advisory lock held to commit** — so an
  `ev:<seq>` cursor is exact (nothing committed later can sit at or below a
  returned `next_since`) and reveals no other tenant's volume; the feed lock
  is the last lock a transaction takes. **No foreign keys** on the three
  feed tables (an FK to `users` reopens the permanent-deletion deadlock);
  `delete_user` purges the scope explicitly, feed lock last. `move_note`'s
  event is in its metadata transaction (all or nothing; a failure leaves the
  move for the pass to record `human/sync`); file-only tools append after
  publishing, bound to the root they ran under (re-checked under the lock,
  `change_feed_root_changed`), and never change a tool's result. One
  canonical note hash (`src/services/note_hash.py`) serves the indexer and
  every event. A first pass over an empty scope is one `reset`, a provenance
  discard purges the scope and appends `reset`, a pass itemises at most
  `CHANGE_FEED_MAX_EVENTS_PER_PASS` and a failed pass append leaves a durable
  `note_event_gaps` row (a `gap` line later) — the feed never fails a pass.
  Retention (age, per-scope cap that always applies, newest kept, watermark
  for `history_truncated`) runs in the tick's `finally`.
  `notes_metadata.content_changed_at` moves **only** in the upsert, only on a
  hash change (`now()`, not mtime); `get_recent` / `list_notes` gain
  `since`/`until`/`order_by`/`cursor` with keyset paging, and a call using
  none of them is byte-identical.

## Embedding providers
- `EMBEDDING_PROVIDER=ollama` (default) — uses `OLLAMA_URL` and
  `EMBEDDING_MODEL`; sequential `/api/embed` requests of at most
  `OLLAMA_EMBED_BATCH_SIZE` inputs each (default 16, 1–256; `1` is the
  pre-#281 one-chunk-per-request shape). A query is a one-element array.
- `EMBEDDING_PROVIDER=openai` — requires `OPENAI_API_KEY` (validated at
  startup). Uses `OPENAI_BASE_URL` (default `https://api.openai.com/v1`)
  and `OPENAI_EMBEDDING_MODEL` (default `text-embedding-3-small`). Native
  batching: up to 96 inputs per `/v1/embeddings` POST, with sub-batching
  for larger lists. Retries 429/5xx with exponential backoff, max 3
  attempts.
- `EMBEDDING_PROVIDER=tei` — Hugging Face Text Embeddings Inference, native
  protocol. Uses `TEI_URL` and `TEI_EMBEDDING_MODEL`. `/embed` has no model
  field, so the name is compared with the server's `GET /info` `model_id`
  ("TEI server identity" below) and recorded in the fingerprint. Sends
  `{"inputs": [...], "truncate": true}` to `/embed`, in slices of at most
  `TEI_EMBED_BATCH_SIZE` (default 16; a client batch above the server's
  `--max-client-batch-size`, 32 on TEI 1.8.3 unless set, is refused with 413).
  The default matches Ollama's safe size because large full-size batches can
  exceed the 60 s request timeout on a shared GPU. Retries 429/5xx and
  transport errors with exponential backoff, max 3 attempts, under one 90 s
  deadline per slice. Use this provider when the embedder exposes only
  `/embed`; when it also serves `/v1/embeddings`, `openai` works as well.
- `EMBEDDING_DIMENSIONS` (default 1024) controls both the pgvector column
  width and the `dimensions` param on OpenAI requests.
- Reset workflow: `make reset-embeddings` (or **Settings → Danger zone →
  Reset embeddings** in the panel) drops & recreates `note_embeddings.embedding`
  at the configured dim and clears every `embedded_content_hash`. The next
  indexer pass re-embeds the vault.
- Dimension-mismatch guard: lifespan startup queries `pg_attribute` for
  the live column dim and `sys.exit(1)`s if it disagrees with
  `EMBEDDING_DIMENSIONS`, with a log message pointing to
  `make reset-embeddings`.
- pgvector version guard (`_check_pgvector_version`, next to the dim guard in
  `src/main.py`): reads `pg_extension.extversion` for `vector` and
  `sys.exit(1)`s below **0.8.0**, naming `hnsw.iterative_scan`. Skipped in
  sandbox mode and when the extension is not installed yet (alembic's job).
  See "Filtered vector search" in [search.md](search.md) for why an older
  backend fails *silently* without it.

### Reference deployment (2026-10-31)

The reference deployment moved from Ollama `bge-m3` to Ollama
`qwen3-embedding:0.6b` (1024 dimensions, so `EMBEDDING_DIMENSIONS` stayed
1024) with
`EMBEDDING_QUERY_INSTRUCTION="Instruct: Given a question, retrieve the notes that answer it\nQuery: "`
— queries only; documents get no instruction, and the instruction is
outside the stored fingerprint. The switch was the documented procedure:
`.env` change, the refused start, `make reset-embeddings` (or the
equivalent k8s job), then a full re-embed — ~4,200 notes in about 84
minutes on an 8 GiB Quadro P4000 shared by Ollama and the reranker. The
later `CHUNKING_VERSION` 2 re-chunk reused ~65% of the vectors.

**No harness A/B was run for the switch** (owner-waived). What was
observed, on one user's vault and not as a benchmark: strong
cross-language recall between English and Russian queries and notes, and
`hybrid_search` as the day-to-day default. The way to measure it on
another vault is the search-evaluation recipe in `DEPLOYMENT.md`.

`bge-m3` stays the code default and fully supported: the stored-fingerprint
guard refuses to start a deployment whose model changed, so a changed
default would break every existing install that never set
`EMBEDDING_MODEL`. The mutable-tag limitation (L1, under "The settings
fingerprints") applies to `qwen3-embedding:0.6b` exactly as to `bge-m3`.

### The embedding hop's transport (#185)

Every chunk the indexer embeds and every `semantic_search` / `find_related`
query crosses this hop, and an interposing peer can do worse than read it: it
can answer with vectors of its choosing, which is a **silently wrong search
result** an agent acts on. So the endpoint is held to a policy at boot and every
client that talks to it is built one way. The code is
`src/services/transport_security.py`; the validator is
`Settings._validate_embedding_transport`.

**The scheme policy** applies to the **active** provider's URL only —
`OLLAMA_URL` under `EMBEDDING_PROVIDER=ollama`, `OPENAI_BASE_URL` under
`openai`, `TEI_URL` under `tei`. The inactive one is never dialled, so validating it would refuse a
deployment for a setting it does not use. In order:

0. **The raw string is checked before any parser sees it.** Leading or trailing
   whitespace, or any C0 control character or DEL anywhere, refuses. Nothing is
   normalised: the string the validator approves is byte-for-byte the one the
   providers interpolate (`f"{settings.ollama_url}/api/embed"`) and the report
   prints.
1. **`httpx.URL` is the only parser.** It is the parser the clients use, so the
   host the policy judges is the host the request dials. `urllib.parse.urlsplit`
   strips leading whitespace and deletes embedded tab/CR/LF, so it approves
   strings httpx rejects (`' https://x/v1'` has no scheme to httpx); it is used
   nowhere in the policy, and a differential test holds the policy to httpx's
   verdict wherever the two disagree. A parse error, a scheme other than
   `http`/`https`, no host, any userinfo, or a port outside 1–65535 refuses —
   and the message never echoes userinfo.
2. `https` is accepted.
3. `http` to a **literal** loopback host is accepted — `localhost`, 127.0.0.0/8,
   `::1`, bracketed or not, with a trailing dot — using the same fail-closed
   `_is_loopback_host` as the sandbox guard. No DNS resolution: a name that
   resolves to loopback is non-loopback. `127.0.0.1.evil.example` is a DNS name;
   `http://127.0.0.1@evil.example` dials `evil.example` and is refused by rule 1
   anyway.
4. `http` to anything else is accepted **only with
   `EMBEDDING_ALLOW_PLAINTEXT=true`**; the refusal names both remedies (`https`
   with `EMBEDDING_CA_FILE`, or the override).
5. **`MCP_SANDBOX_MODE`** skips rules 0–4 and the CA-with-`http` refusal —
   everything that depends on the endpoint URL, since sandbox never calls a
   provider. It never skips the CA file's own validity.

**Why the override defaults to refusal** (owner decision, 2026-09-22), when
the database hop's default is the permissive `prefer`: the two are not
symmetric. `prefer` at least *attempts* TLS and becomes encrypted the day the
server enables it; an `http://` URL never will — it stays cleartext until
someone edits it, and a warning in a log nobody reads is how #185 went
unnoticed. The override makes the plaintext hop a written decision in the
operator's own `.env`, costs one line (`.env.example` ships it beside the
`http://ollama:11434` default), and is removed the day the hop gains TLS. When
it admits a non-loopback `http` URL, the lifespan emits
`internal_transport_plaintext` (`reason=embedding`, `outcome=override`) once
per start; loopback `http` does not, because that traffic never leaves the
network namespace.

**`EMBEDDING_CA_FILE`** pins the trust anchor for an internal CA. It is checked
(exists, regular file, readable) and **parsed at settings construction** with
`ssl.create_default_context(cafile=…)`, which loads that file only; the
context is kept on the settings object and reused, and the file is never read
again. Parsing lazily in the factory was wrong: the OpenAI provider makes no
startup call and Ollama's warm-up swallows failures, so a bad CA would have
booted "healthy" and failed every embedding. The file is refused with an
`http` URL — a trust anchor on a hop with no TLS verifies nothing — and it is
checked in every mode, sandbox included.

**One client factory**, `embedding_http_client(timeout)`, builds every HTTP
client aimed at the embedding endpoint: every provider and the panel's Ollama
reachability ping. It sets:

- **`trust_env=False`.** httpx otherwise reads the environment for every
  client: `HTTP(S)_PROXY` / `ALL_PROXY` would carry an approved loopback `http`
  hop to a remote proxy in cleartext, `SSL_CERT_FILE` / `SSL_CERT_DIR` would
  silently replace the trust anchor, and `.netrc` would add credentials. The
  policy judged the URL; with the environment off, the URL is the whole hop.
  The cost is that embeddings cannot go through an ambient proxy (accepted
  limitation 9 of the change).
- **`verify=`** the parsed `EMBEDDING_CA_FILE` context, else **certifi's
  bundle**, built once. That is what `verify=True` already meant, stated
  rather than implied so it does not depend on `trust_env` and the startup
  line can name it (`verify=certifi` / `ca-file` / `n/a`). The operating
  system's store is never consulted.
- **`follow_redirects=False`**, httpx's default written down: a redirect is the
  one way a validated `https` endpoint could hand the request to an `http://`
  one after boot.

A test sweeps `src/services/embeddings.py` and `src/control_panel/routes.py`
for any direct `httpx.AsyncClient(` / `httpx.Client(` construction, so a fourth
call site cannot bypass the factory silently.

**The startup line**, logged once by `log_embedding_transport()` right after
the database probe: `Embedding transport: provider=… scheme=… host=… port=…
verify=… plaintext_override=…` — scheme, host and port only, never the path,
query or userinfo. `plaintext_override=True` means the override is what
admitted this hop (plaintext to a non-loopback host).

### The rerank hop (#367)

The optional reranker is the **third outbound hop** (after the database and
the embedding endpoint), and it reuses the embedding hop's policy rather than
inventing one (design D1, D3, D8):

- `RERANK_URL` (empty = absent) is judged by `classify_embedding_url` and the
  same plaintext rule, with its **own** flag, `RERANK_ALLOW_PLAINTEXT`:
  `EMBEDDING_ALLOW_PLAINTEXT` does not admit a plaintext reranker. A violation
  refuses boot; the address class is not restricted (an internal reranker is
  expected on a private or loopback host — the opposite of `import_from_url`'s
  SSRF policy, because this URL is operator configuration, never caller
  input). `MCP_SANDBOX_MODE` skips the URL policy.
- The **trust anchor is shared**: an `https` reranker is verified against the
  `EMBEDDING_CA_FILE` context when set, else certifi. Because that file is
  refused while the embedding URL is plain `http`, a loopback-`http` Ollama
  plus an `https` reranker under a private CA cannot share it; that reranker
  needs a publicly trusted certificate (L10). The embedding rule is not
  relaxed.
- Every client comes from `transport_security.rerank_http_client`
  (`trust_env=False`, no redirects, two pooled connections); the AST guard
  covers `src/services/rerank.py`. `log_rerank_transport()` writes one
  `Rerank transport: scheme=… host=… port=… verify=… plaintext_override=…`
  line when `RERANK_URL` is set, and `internal_transport_plaintext`
  `reason=rerank outcome=override` for a non-loopback `http` URL.
- The startup probe (both document orders, 10 s) needs no database. **Its
  failure never exits**: it disables reranking with one CRITICAL, the server
  serves, and a background re-probe (60 s doubling to 10 min) re-enables it.
  A reranker outage must not take down the vault; every `rerank=true` answer
  states the absence, and `/health` reports `rerank: disabled` without
  touching `status`. Under `MCP_SANDBOX_MODE` there is no probe, no
  transport line and no re-probe; the state is `disabled` (`probe_skipped`)
  with a URL, else `absent`.

The query-time behaviour is in [search](search.md), "Reranking (#367)".

### One pooled client per provider, and Ollama batches (#281)

**D14 — the shared client is built by the factory, never beside it.** Each
provider used to open and close an `httpx` client per request, so every chunk
and every search query paid a new TCP (and TLS) handshake. Each provider now
keeps one pooled client (`_SharedClient` in `embeddings.py`), and it is
obtained **only** by calling `embedding_http_client(timeout)` — so
`trust_env=False`, `follow_redirects=False` and the pinned CA context hold for
the pooled instance by construction, and the sweep above stays green with no
exemption. The client is:

- **created lazily and keyed to the running event loop.** A pooled
  connection belongs to the loop that opened it; pytest's per-test loops and
  the maintenance scripts' `asyncio.run` would otherwise inherit a client
  bound to a dead loop and fail in ways that look like provider outages. A
  client whose loop is not the running one (or that is closed) is dropped and
  rebuilt — dropped, not closed, because closing it would need the loop it
  belongs to.
- **closed in the lifespan's shutdown** (`close_provider_client()`), after the
  indexer task has been cancelled and awaited and before `engine.dispose()`.
- **given its timeout per request**: every `post(..., timeout=)` carries 30 s
  for Ollama and 60 s for OpenAI and TEI (the Ollama/OpenAI values are
  unchanged; the client-level timeout is the same number). Pool limits are
  httpx's defaults.

**D15 — Ollama embeds through fixed-size `/api/embed` batches.** `embed_batch`
splits the chunk list into consecutive slices of `OLLAMA_EMBED_BATCH_SIZE` and
sends each as one request with an `input` array, awaited under
`asyncio.wait_for(..., 30.0)`. Every response must carry exactly
`len(slice)` vectors, in input order, or the batch raises and no vector of it
is used; `embed_note`'s whole-note cardinality check stays above it. The
input-limit translation (#194) is unchanged. OpenAI keeps its 96-input
batching and retry contract; native TEI uses `TEI_EMBED_BATCH_SIZE` (default
16) and its own retry contract. Both are adapted to the shared client only.
Why the size is fixed and there is still no aggregate deadline is the D5
bullet under "Indexing decisions" below.

### TEI server identity and the embedding gate (#425)

The rule: **the process exits only on positive evidence of a mismatch, and a
vector is requested only on positive evidence of a match.** `/embed` has no
model field, so without this check a wrong server would fill the index with
vectors from another model.

`verify_tei_server()` makes one `GET /info` through the factory-built client,
with the whole exchange inside a 5 s `asyncio.wait_for` (an httpx `timeout=`
bounds each phase, so a trickling body would otherwise hold the lifespan).
The lifespan calls it after the fingerprint guards, under `tei` only and
below the sandbox short-circuit.

| `/info` result | Startup | Embedding |
| --- | --- | --- |
| 200, `model_id` equal and batch within the limit | proceeds | allowed for the process lifetime |
| 200, `model_id` differs (exact comparison) or `max_client_batch_size` < `TEI_EMBED_BATCH_SIZE` | one CRITICAL, `sys.exit(1)` | n/a |
| transport error, the 5 s bound, non-200, non-object body, no usable `model_id` | one CRITICAL, keeps serving | withheld |

An absent or non-integer `max_client_batch_size` passes with a WARNING: too
large a batch fails loudly with a 413 and cannot produce wrong vectors. The
gate lives in `TeiProvider`, so maintenance scripts that never run the
lifespan are covered. While unverified each call fails as an ordinary
provider failure carrying the last reason, with at most one re-check per
30 s; concurrent callers see the stamped check time and fail fast rather
than start another. A late mismatch fails every call and logs one CRITICAL
per verdict change, and does **not** exit: a process serving reads and writes
should not die from a sibling's rollout. A corrected server recovers without
a restart. Once verified, a process does not check again (L2 in the change's
design: a server replaced mid-process is not noticed until restart).

**Do not exit on an unreachable server.** TEI is often a sibling that takes
minutes to load a model; an exit becomes a crash loop that takes keyword
search, reads and writes down too. Ollama and OpenAI do not exit either.
**Do not proceed on one either.** Unreachable at startup and wrong a minute
later is what one rollout restarting both pods looks like, which is why the
check gates traffic instead of warning once as the reranker probe does.

Every 200 is validated before any vector of it is used: a JSON list holding
exactly one row per input, each row a list of `EMBEDDING_DIMENSIONS` finite
numbers (a boolean is not a number; `NaN` and `Infinity` parse in Python and
are refused here because pgvector would refuse them later). A malformed or
non-JSON 200 is a `RuntimeError` naming the row and width, never input text,
and is not retried. Each slice is bounded by `TEI_SLICE_DEADLINE_SECONDS`
(90 s: one timed-out 60 s attempt, its backoff and a normal-speed retry); the
bound is per slice, so D5's argument against aggregate deadlines is intact.

**Over-limit chunks are truncated (owner decision).** With `truncate: true` the
server embeds the leading tokens, the rest of that chunk is unsearchable by
vector and the note is certified with no marker, the same terms as Ollama's
truncation. So TEI raises no `ProviderInputTooLarge`: a 413 is an ordinary
non-retried provider failure, and the phrase `less than \d+ tokens` is not in
the shared list, because `max_tokens must be less than 4096 tokens` from an
OpenAI gateway would otherwise tell an agent to shorten a query that was never
the problem. Observed on TEI 1.8.3: `truncate: true` answers 200 past both the
256-token and the 64,000-character validation; the only remaining refusal is
the 2 MB body limit (`--payload-limit`), a separate `413 Failed to buffer the
request body`, out of reach at any default chunk size.

### `TEI_API_KEY` (#426)

An optional secret for a TEI started with `--api-key` or behind a
bearer-protected gateway. These are the decisions not to undo:

- **Three requests carry it, passed per request.** `POST /embed`, the
  identity check's `GET /info` and the panel's `GET /health` each pass
  `headers=embeddings._tei_auth_headers()`, the only reader of
  `get_secret_value()`. It is never a client default and never in
  `embedding_http_client`, because that factory also builds the Ollama and
  OpenAI clients. A test pins the setting to `config.py`, `embeddings.py` and
  `transport_security.py`, and pins the reranker against the helper. Unset
  passes `headers=None`, so the requests are exactly the pre-#426 ones (the
  test holds the header lists captured on `aafb9f0`).
- **Never shown.** `SecretStr` (masked `repr`), `hide_input_in_errors` (or
  pydantic prints the raw env dict in every validation error), fixed-text
  messages, and no response body, URL or header in any failure text. A
  sentinel test sweeps logs, pages, exceptions, stored failures and
  fingerprints. An integration test does the same for `indexer_runs.error`
  and `/admin/health`.
- **Format check in `Settings`, under `tei` only, no I/O.** Blank means unset.
  Surrounding whitespace is stripped (a Secret file's newline), and anything
  outside U+0021 to U+007E refuses boot. An absent key always passes, so the
  alembic init container starts without the Secret.
- **401/403 are never a mismatch.** At `/info` they are `inconclusive`, with
  `TEI_API_KEY is not set` or `the server rejected TEI_API_KEY`, and the
  auth reason is its own CRITICAL verdict. Otherwise "unreachable, then 401"
  would log only the first line. At `/embed` they are a non-retried
  `RuntimeError` through `_post_with_retries`' `refuse` hook (OpenAI passes
  none), with one ERROR line per run of failures, re-armed by a 200. They
  leave the verified state alone: a key says nothing about the model.
- **A plaintext remote hop is admitted with one WARNING.**
  `EMBEDDING_ALLOW_PLAINTEXT` already sends every note in clear, and refusing
  would push operators to turn TEI authentication off.
- **Not in either fingerprint.** Changing the key needs a restart, not a reset.

Accepted (change design L1–L6): restart to rotate; the key crosses an
admitted plaintext hop in clear; no reranker key; no panel indicator; the key
lives in process memory and in the container environment; a key with
deliberate surrounding whitespace cannot be matched.

### Chunk-vector reuse (#281, D16)

A stored vector is reused for a chunk whose **provider input** is
byte-identical to the one a stored chunk of the same note was embedded from —
since #390, equal `embed_prefix` and `fmt[stored version](stored chunk_text)
== fmt[current version](new chunk_text)` over the frozen
`EMBEDDED_TEXT_FORMATTERS`, any version in that table being eligible — so an
append or a metadata-only edit no longer re-embeds the whole note. A reused vector attached to text it was not computed
from — or computed by another model — would be a silently wrong search result,
so reuse is gated three ways, and a doubt anywhere re-embeds:

1. **Look up, then end the transaction.** On the certified path only (the two
   production callers, which end their own read transaction before calling),
   `_lookup_reusable_vectors` reads the note's `(id, chunk_text, embedding)`
   rows and the stored embedding fingerprint, then **commits before any
   provider I/O** — or rolls back and re-raises on an error. Holding even an
   `AccessShareLock` on `note_embeddings` across the provider call would close
   the #206 cycle against a reset, which takes the generation lock and then
   needs the table exclusively (`ALTER TABLE … TYPE`).
2. **Fingerprint present and equal.** Reuse is eligible only when the stored
   fingerprint is `MATCH`. `ABSENT` claims nothing about the rows, so it
   disables reuse (it still certifies, as before); `DIFFERS` and `UNREADABLE`
   disable it and are then refused under the lock as always.
3. **The reused rows survive, checked under the lock.** `_generation_matches`
   takes `reused_rows` (row id → chunk text). After acquiring the generation
   lock and re-reading the fingerprint, it requires the fingerprint to be
   present (an absent table or row now refuses when anything was reused) and
   every reused id to still exist **for this note with the same text**. Row ids
   come from a sequence and `note_embeddings` rows are never updated in place,
   so a surviving id is the same row with the same vector. A reset between the
   lookup and the check deletes every row, so the check fails — the one
   interleaving the fingerprint cannot see, a reset under an unchanged
   fingerprint after a model-artifact change (fingerprint L1).

Only the chunks without a stored vector are sent; the provider's answer must
carry exactly one vector per chunk **sent**, and the note is certified only on
full coverage of the **requested** (capped) list, reused and fresh together.
Then `certify_embedded`, and every row — reused and new — is deleted and
re-inserted in document order, exactly as before. No partial row surgery.

**Accounting.** `on_provider_call` fires with the number of chunks sent and
not at all when nothing is sent, so a note whose every chunk is reused is not
an attempt and debits no budget. A `GENERATION_MISMATCH` counts as an attempt
**if and only if** a provider call was issued: an all-reuse note that loses a
reset race reports the mismatch with `attempted` unchanged.

**L6 — reused vectors.** A reused vector is the provider's answer from when
that chunk was first embedded. Batched and single requests can differ by
numeric noise, so a note mixing reused and fresh vectors is not bit-identical
to a from-scratch embed. The vector is assumed to be a function of (model,
text) alone; the fingerprint names the model.

**The key is the exact embedded input (#355, amended by #390).** Reuse
requires, in addition to the three gates above, that the note's
`embedded_chunking_version` be a key of `EMBEDDED_TEXT_FORMATTERS` (NULL never
is; at #355 this was "equal to `CHUNKING_VERSION`"), that the row's
`embed_prefix` equal the new chunk's, and that the row's `chunk_text` under
its stamped version's formatter equal the new chunk's text under the current
one. A row with a NULL prefix (pre-034) is never a candidate, and the
under-lock check compares the stored row's own `(chunk_text, embed_prefix)`
pair, not the text alone.
The locator (`heading_path`, `section_ordinal`) is not in the key: a reused
vector is re-inserted with the new chunk's locator, so a heading inserted above
a section re-embeds nothing and still records the shifted ordinals. See
"Heading-aware chunks (#355)" below.

## Heading-aware chunks (#355)

**Sectioning.** `chunk_note_bounded` (`src/services/embeddings.py`) splits the
frontmatter-stripped body `read_note` scans, with `vault._scan_headings`
itself (imported, never copied: a heading inside fenced or inline code is not
a boundary). Section *k* is heading *k*'s **own** text — one terminator past
its `line_end` (the `_section_body_span` step) up to the next heading of **any**
depth — and section 0 is the text before the first heading. `read_note(section=
"#k")` returns a superset (the subsections too), so the guarantee is
*containment*: every chunk with ordinal *k* is a substring of that section's
body with the whole-body fence spans removed. Cleaning uses the spans of one
`scan_fences(body, BODY)` call per note; windowing is `chunk_text_bounded` per
section with **one cap counter across sections**, stopping one past
`MAX_CHUNKS_PER_NOTE` so `chunks_truncated` keeps its meaning. Heading lines
are not chunk text. The heading path is the enclosing chain (each step to a
strictly shallower heading, `_path_chain_match`'s rule), components cut at 200
characters with `…`. A change to the heading scan is now also a
`CHUNKING_VERSION` bump.

**The zero-chunk invariant.** A note with no headings is one group, chunked
exactly like `chunk_text_bounded(clean_for_embedding(body), min_chars=m)`
(since #390; #355's "byte-identical to the pre-change chunker" ended with the
minimum and the word-boundary windows below). A note whose sections are all
empty but whose cleaned body is not (headings only) is chunked as one group of
the whole cleaned body at ordinal 0, so a note has zero chunks exactly when
`chunk_text_bounded(clean_for_embedding(body))` gives it zero: `CERTIFIED_EMPTY`, #127's convergence exceptions
and the exclusion sweep's probe (which now calls `chunk_note_bounded`) keep
their meaning.

**The prefix.** The provider input is `embedding_input(prefix, chunk)` =
`prefix + "\n\n" + embedded_text(chunk)` (`embedded_text` is the identity at
version 1 and collapses whitespace runs longer than 8 at version 2, #390);
`prefix` is `build_embed_prefix(title, path,
tags)`: `Title > H1 > … > Hk`, each component whitespace-collapsed and cut at
80, outer headings replaced by one `…` until the breadcrumb fits
`EMBED_PREFIX_MAX_CHARS` (300; the title and innermost heading always fit),
then a `tags: a, b` line only if the whole prefix still fits. The row stores
the prefix (`embed_prefix`) and the un-prefixed `chunk_text`.

**The reranker is a second reader of that input (#402).** A `rerank=true`
call rebuilds each fetched row's provider input from the stored columns —
`embed_prefix + "\n\n" + EMBEDDED_TEXT_FORMATTERS[embedded_chunking_version](chunk_text)`,
the reconstruction vector reuse relies on — and sends it as the rerank
document (`rerank.embedding_document`). Only a stamp that is a key of the
table reconstructs; a NULL or unknown stamp (a later version read after a
rollback) sends the note's title alone. So a change to `build_embed_prefix`,
the separator or a formatter is also a rerank-input change: it bumps
`CHUNKING_VERSION` as before, and the eval-gate row applies to the reranker
too. Because the stored prefix is what is sent, a title or tag edit is
reflected only once the next pass has re-embedded the note; until then the
row is stale (the upsert clears `embedded_content_hash`) and sends no stored
text. See [search](search.md), "Reranking (#367)".

**The certification covers the input (D3a).** `certify_embedded` stamps, in
its one conditional UPDATE, `embedded_chunking_version = CHUNKING_VERSION` and
`embedded_input_digest` (SHA-256 of the canonical JSON of the ordered provider
inputs, `[]` for an empty or excluded note) on every certifying branch. The
index upsert clears `embedded_content_hash` in the same statement when the
stored `title` or `tags` are `IS DISTINCT FROM` the new ones (a re-derive, an
extraction-version re-upsert, a frontmatter edit); both move paths already
clear it unconditionally. As a backstop, every full-hash pass (which keeps
every body for this) recomputes the digest of what the current code would send
for each note certified under the current version — CPU only, no provider call
— and clears certification on a NULL or differing digest, in the pass
transaction under the generation lock.

**The re-embed is a per-note backlog, outside the stored fingerprint.** A
fingerprint change refuses startup and its reset empties semantic search, and
clearing every `embedded_content_hash` would mark every result stale. So the
chunking format is a per-note stamp instead. The embed backlog, the
dashboard pending count and the progress endpoint share
`embedded_chunking_version IS DISTINCT FROM CHUNKING_VERSION` (never `<` or
`>`, so a rollback to a lower version re-selects notes stamped higher;
`vectors_not_current_sql` / `_expr`). The `index_transition:` marker and
`/health` use the narrower `legacy_vectors_sql` / `_expr`: the same version
test **and** the note holds vector rows — a generation mix, not a note that
simply has not been embedded yet (the harness's `legacy_chunked_notes` is the
same definition). Each is paired SQL text and expression; a test checks they
agree and greps `src/` for an ordered comparison. Staleness is unchanged (`embedded_content_hash IS DISTINCT FROM
content_hash`), so a version-only note is fresh and keeps its preview. The
model, and the space, are unchanged and stay in the refusing fingerprint; the
mix still changes ranking (L1), so the vector tools declare it.

**Ordering and the budget in every mode.** The backlog SELECT sorts
content-stale notes first, then version-only ones (`version_only`), each
`modified_at DESC`. `EmbedBudget.enter_version_only()` applies the budget to
the version-only segment **whatever `_active_scope_count`**: in a single-scope
pass it starts enforcement there with a fresh allowance (at-least-one-note and
note-boundary rules unchanged) and `leave_version_only()` restores the
unbudgeted state for the sweep; a multi-scope pass is budgeted across both
segments as before. A stop is not a failure.

**`/health` stays non-volumetric.** Each embed stage counts its scope's
notes holding vectors of another generation at its end and stores the count
in `indexer_health` (process memory). `/health` exposes only
`indexer.rechunk: "in_progress" | "complete"`, process-wide — beside the
"counts only, no path/error/user id" rule, this field carries **no number at
all**, because the endpoint is unauthenticated and a count would be
tenant-derived. "Not yet counted" is not "zero pending": after a process
start the state reads `in_progress` until every known scope's embed stage
has counted (production read `complete` over 4,206 pre-034 notes for the
minutes before the first embed stage); a disabled indexer
(`MCP_SANDBOX_MODE`) reads `complete`. It never affects `status` or the HTTP code, and no counter
keys on backlog size or pass length. Exact per-owner counts live on the panel
and in the owner-scoped `index_transition:` line.

**No build overlap in the supported deployments (L2).** The repository's
Kubernetes bundle is one replica with `strategy: Recreate`, migrating in an
init container; compose `make deploy` stops the app first. Only a deployment
modified outside the repository (rolling update, second replica) can have a
033 build write after 034: such a note keeps legacy rows (NULL locator, never
reused) until its next edit or the next full-hash backstop.

**Accepted limitations (#355).**
- **L1** — during the transition, legacy and heading-era vectors coexist, so
  which notes fit a bounded page depends on re-embed progress; declared on
  every vector response by `index_transition:` until the scope drains.
- **L2** — see above.
- **L3** — an edit not yet scanned leaves a fresh-looking row whose `#N` may
  name another section; `read_note` returns the `heading` to check.
- **L4** — a tag edit, or a title change, re-embeds the whole note (every
  prefix changes), undoing #281's reuse for metadata edits.
- **L5** — the `§` path quotes note-controlled heading text; it cannot forge
  the ordinal, but its words are the author's.
- **L6** — only ATX headings are boundaries, as in section addressing.
- **L7** — `alembic downgrade 033` deletes heading-era vectors; those notes
  are absent from semantic search until the old build re-embeds them.
- **L8** — `EMBEDDING_QUERY_INSTRUCTION` is not checked against the model.
- **L9** — searches during the re-embed may wait up to one batch on a shared
  Ollama.
- **L10** — heading components and the prefix are cut at fixed lengths,
  marked `…`.
- **L11** — the full-hash backstop holds every note body for the pass, once
  per interval and at startup, the memory profile of a re-derive.

### A minimum chunk length and word-boundary windows (#390, chunking version 2)

Live, a four-word chunk ("in the Email Triage log") ranked first for a
paraphrase query, and another row's preview was "lves". A chunk that short is
mostly its own prefix, so its vector is the note's topic and outranks real
passages; and the windowing cut fixed 2,048-character slices with no word
boundary, leaving four-character tails. Both are fixed at chunking time.

- **One length, `clen`.** Every rule — the minimum, a section's shortness, cut
  admissibility, tail balancing, the harness's `under_min` — measures the
  *collapsed length*: runs of the six ASCII whitespace characters (U+0009–
  U+000D, U+0020) collapsed to one space, then stripped, in code points.
  `embeddings.clen` and `embeddings.CLEN_SQL` are one pair; a PostgreSQL test
  checks they agree. The stored `chunk_text` is the **raw** window,
  unstripped, as single-window chunks always were (previews trim).
- **The minimum is a constant.** `CHUNK_MIN_CHARS = 200` and
  `CHUNK_BOUNDARY_LOOKBACK_CHARS = 200` live in `embeddings.py`: not
  settings, not fingerprint fields, no validator. The effective minimum is
  `m = min(200, W // 2)` with `W = CHUNK_SIZE × 4`, so every previously valid
  `CHUNK_SIZE` (1 included, `m = 2`) still starts. Changing either constant is
  a `CHUNKING_VERSION` bump.
- **Grouping.** Over the unchanged `_note_sections`, a section is *short* when
  its cleaned `clen` is non-zero and below `m`. A group opens at a non-empty
  section and extends forward while short; a group still short at the end
  joins the previous group; a sole short group stands alone only when the
  whole cleaned note is short (L7), otherwise the note becomes one whole-body
  group at ordinal 0 (the sixty-empty-headings-then-`x` outline). A group's
  text is its **contiguous** raw span cleaned with the whole-body fence spans,
  so a merged chunk keeps the inner heading lines and is still one substring
  of the note; a one-section group is exactly #355's section text.
- **Windows.** A window of `W` is cut at the last line start, else the last
  word start, within `L = min(200, W // 10)` of its limit, and hard only when
  that range holds none (L4). A cut is taken only when *admissible* (the
  window before it reaches `m`); a window that is mostly whitespace extends
  to the first admissible word start past the limit whose window keeps
  `clen ≤ W`, else the first admissible position. When the text after a cut
  falls below `m`, the last two windows are **re-balanced** over their span
  `S`. A *valid split* leaves both **actual** slices at `clen ≥ m` (measured
  after their own boundary whitespace is stripped — the implementation
  review's `A×199 + space×1700 + "x " + B×199` stranded a 199 otherwise). The
  cut is the valid split nearest the collapsed midpoint from the first
  non-empty tier of: word starts within `W` raw on both sides; any position
  within `W` raw on both sides (the hard cut clamped into `[end − W, a + W]`,
  so `A×300 + space×1822 + B×175` gives 249/2048, not a 2,059-raw chunk); word
  starts; positions. At `S ≤ 2m` the span is one window unless that exceeds
  `W` raw and an in-bound valid split exists. With no valid split at all
  (which needs `S ≤ 2m + 1`) the span is one window when `S ≤ W`; only at
  `W ≤ 400` can `S > W` too, leaving the pure midpoint cut (L10). With overlap the next start
  is `max(cut − overlap × 4, a + 1)`, and after a balance
  `min(cut, max(cut − overlap × 4, end − W, a + 1))`, each snapped forward to
  a word start **never past the cut**, so every non-heading cleaned character
  is in some chunk (Codex r1 B2's skipped `B`s).
- **The bound.** Every chunk has `clen ≤ W`; its raw length exceeds `W` only
  by whitespace, when no valid in-bound split exists (L3), counted as
  `raw_over_window`. The provider never receives those runs: `embedded_text`
  collapses every run longer than 8 whitespace characters to one space
  (stored text untouched), so a chunk within `W` raw keeps #355's `W + 302`,
  and an over-window one exceeds it by at most `7r + 2` (`r` interior runs of
  2–8, plus kept leading and trailing whitespace).
- **The locator** is the deepest heading `N` whose `read_note(section="#N")`
  body span (`vault._section_body_span`, imported) contains the chunk's raw
  span, recovered through the cleaned-to-raw offset map; 0 when none does, and
  0 for the whole-body groups. An unmerged chunk keeps its own section; a
  short lead merged into its first child keeps the parent; merged siblings
  take their common parent or 0 (L1). Containment and ordinal parity hold by
  construction, and a property test asserts them, coverage and the bounds.
- **Reuse across versions.** `EMBEDDED_TEXT_FORMATTERS = {1: identity,
  2: collapse runs > 8}` is frozen per version, like `_EXTRACTION_CLEANERS`. A
  stored vector is reused when its note's stamp is a key of the table (NULL
  never is), its prefix equals the new chunk's, and `fmt[stamp](stored text)
  == fmt[2](new text)` — the input it was built from equals the input that
  would now be sent. A frozen entry is never edited; a formatter change adds
  an entry; a prefix-builder or separator change clears the table to its own
  entry; a golden test pins every entry. The under-lock re-check compares the
  stored row's own `(chunk_text, embed_prefix)`. Every other version
  comparison stays strict (the backstop's `= :cv`).
- **The transition** is #355's, unchanged: the backlog (`IS DISTINCT FROM 2`),
  the `index_transition:` marker, `/health` `rechunk: "in_progress"` and the
  rollback rule. The embed stage's completion line now reads
  `Embedding complete…: N notes, X chunks (S submitted, R reused)` — counts
  only — where `S` is the provider work and `R = X − S`, both over the
  certified notes of the pass.

**Accepted limitations (#390).** L1 merged locators are coarser; L3 a chunk
may exceed `W` raw by whitespace only; L4 an unbroken run (base64, a URL, CJK
without spaces) is cut hard; L5 lengths are code points, not tokens; L6 the
second transition repeats #355's L1; L7 a note whose whole cleaned text is
below `m` keeps its one short chunk (`whole_short`); L8 a rollback to a
version-1 build re-embeds every note stamped 2; L9 the live "lves" row was not
traced to its note; L10 at `CHUNK_SIZE ≤ 100` single-character words around a
tail's midpoint can leave one chunk below `m` (never at the default window).
A note whose cleaned body is only NBSP (Unicode, not ASCII, whitespace) now
yields one chunk where #355 yielded none.

## Indexing decisions

- Embeddings: pluggable provider, `EmbeddingProvider` Protocol with three
  implementations (Ollama, OpenAI, native TEI). Single `EMBEDDING_PROVIDER`
  env var picks the backend; `get_provider()` is a cached singleton. Default is
  Ollama bge-m3 at 1024 dim, 512 token windows inside heading-aware
  sections (#355), no overlap, each chunk embedded under a
  `Title > Heading` context prefix. Every call declares `kind="query"` or
  `kind="document"`; `EMBEDDING_QUERY_INSTRUCTION` is applied to queries
  only, in `get_embedding` / `get_embeddings_batch`.
- **Each embed pass ends with an exclusion reconciliation sweep** (#127). The
  backlog selects on `embedded_content_hash IS NULL OR != content_hash`, so it
  is driven entirely by *content* changes and an `EMBEDDING_EXCLUDE_PATTERNS`
  edit reached nothing: adding a pattern left an excluded note answering
  `semantic_search` for ever, removing one left a now-included note stamped
  with zero vectors, hash-equal, never re-selected, silently absent. The sweep
  therefore reads the rows the backlog *cannot* see — certification-current
  (`embedded_content_hash IS NOT DISTINCT FROM content_hash`, owner-scoped) —
  and writes only where the config and the stored vectors disagree. **Every
  write goes through `certify_embedded`'s `id + content_hash + file_path`
  predicate, stamp before delete, per-note commit — never a delete by id**: a
  move changes `file_path` with an unchanged `content_hash`, so a decision
  about an excluded path would otherwise delete the vectors of a row that is
  now included and record it embedded with none. Convergence is defined for a
  *completed* sweep, with three declared exceptions — zero-chunk notes (already
  correct, and deliberately never rewritten, which is the one file read the
  sweep repeats per pass), bytes that no longer hash to the row (the backlog
  owns it next pass), and a failed provider call (left unstamped). A pause
  stops it between notes; the next pass runs a fresh, idempotent sweep.
  **It no longer runs every tick** (#282, D13): it is gated in memory on the
  patterns' fingerprint plus a *clean* completion — see
  [the sweep gate](#the-exclusion-sweep-gate-d13).
- **Both move paths recompute the stem-derived `title`** (#127). It falls back
  to the filename stem, so a rename left `Alpha` on a note called `Beta.md`
  for ever — a move changes no content, so the scan never revisits the row.
  The indexer's id-preserving branch binds the title from the entry it already
  parsed for the new path; `move_note` reads the moved file through the
  destination target's descriptor after `_verify_the_moved_inode`, parses it
  with `parse_frontmatter` and derives through the same `_note_title`. **Not a
  SQL `CASE` over the stored JSONB**: that disagreed with `_note_title` on
  every falsy title (`false`, `0`, `[]`, `{}`, `""` all fall back to the stem)
  and trusted a copy that can be older than the file. The JSONB derivation
  survives only as the read/parse-failure fallback, declared best-effort.
- **Note text is NUL-free from the decode point on** (#308, D1/D2). See
  [the section below](#nul-free-derivation-not-indexable-paths-and-the-re-derive-stamp-308).
  PostgreSQL `text` cannot hold U+0000, and one NUL in a body failed the
  keyword-vector UPDATE and rolled the owner's whole pass back every tick for
  8.5 days. `read_note_at` removes it before hashing; the shared title and tag
  rules and the JSONB boundary remove it from frontmatter-derived strings; a
  link whose decoded target contains it is not a link.
- **A non-finite frontmatter number is converted at each JSON boundary, never
  at the parse** (#154). It is valid YAML and invalid JSON, so left alone it
  aborts the whole batch; coerced at the parse it would rewrite the note's own
  bytes through `set_frontmatter`. One shared token helper, `.nan` / `.inf` /
  `-.inf`, keys included — see [the section below](#non-finite-frontmatter-numbers-and-the-one-title-rule-154),
  which also names the one title rule every surface shares.
- **The keyword vector is `A(title) || A(aliases) || B(tags) || D(body)` and
  stores its excerpt** (#344 and #391, migrations 031 and 035). One builder,
  `fts.index_tsvector_sql`, produces the fragment for every writer — title
  parts for every config, then aliases parts, then tags parts (the bullet
  below), then the pre-031 content parts byte for byte; ranking is a
  title-versus-tags-versus-body competition under `RANK_WEIGHTS` — and the same
  UPDATE writes `body_excerpt`, the first `KEYWORD_EXCERPT_CHARS` characters
  of exactly the prefix the successful attempt bound. The title is the row's
  (the shared `note_title` rule); the aliases are `fts.note_aliases` over the
  parsed frontmatter — `aliases` then `alias`, a list's scalars or a scalar
  string comma-split like a scalar `tags`, rendered as the title rule renders
  a scalar, NUL and the headline sentinels removed, the joined text cut at
  2,048 characters so the head stays small against the 1 MiB limit (the
  halving retreat shrinks the **body** bind only). The same list comes from a
  freshly parsed mapping and from the stored JSONB, which is what lets the
  rebuild and `move_note` parse while 031 reads the column. **Both move paths
  re-head the vector** (`fts.rehead_tsvector_sql`: `head ||
  ts_filter(content_tsvector, '{d}')`), because the title is derived from the
  path and both preserve the vector — #127 D3's class, one column over — and
  both do it as every tsvector writer does, under the generation lock with
  the fingerprint re-read (the pass at its head; `move_note`'s metadata
  transaction as its first two statements, a wait past the statement timeout
  or a mismatch aborting it into the partial-outcome report the next pass's
  move detection repairs). `rehead` keeps the body's lexemes, weights and
  relative positions but shifts its absolute positions by the previous head's
  length on each application; `@@`, phrases and `ts_rank_cd` are invariant,
  an edit rebuilds the vector, and positions saturate only after thousands of
  consecutive renames. The rebuild recomputes title and aliases from the
  bytes it verified and writes the excerpt in its certified UPDATE; the
  fingerprint it records still certifies configs only (weights are not
  configuration, and a `FINGERPRINT_VERSION` bump would invalidate the
  embedding fingerprint too). See [search](search.md#keyword-ranking-the-disjunctive-fill-and-the-snippet-344).
- **Tags enter the vector at weight `B`, between the head and the body**
  (#391, migration 035): `A(title) || A(aliases) || B(tags) || D(body)`.
  The tags text is `fts.tags_text` over the list `vault.extract_tags`
  returns — exactly what `notes_metadata.tags` stores — one line per tag
  with a nested tag's `/`-segments appended (`ctx/phone ctx phone`), cut at
  2,048 characters on a whole line (the head stays small against the 1 MiB
  limit; the halving retreat shrinks only the body). Every builder takes a
  required `tags_bind`, and every writer passes one: the **incremental
  pass** binds `tags_text(entry["tags"])`, the same entry whose `tags`
  column the upsert wrote in that transaction (bind name `tags_text`, so it
  cannot collide with the `tags` column bind); the **indexer move-pair**
  binds the entry parsed for the new path (`head_tags`); **`move_note`**
  derives the tags from the destination read through `extract_tags(body,
  frontmatter)` and, when that read or parse fails, falls back to the
  caller's **own** row's stored `tags`, selected with the stored frontmatter
  in the one owner-predicated statement (best-effort, self-healing at the
  next content change, like the title fallback); the **rebuild** binds
  `extract_tags` over the bytes it verified (off the loop). Only migration
  031 builds without tags (`tags_bind=None`), so an upgrade from 030 runs
  031's A-only re-head and then 035. **A tag edit rewrites the vector**: tags
  come from the note's bytes, so a frontmatter or inline tag change changes
  `content_hash`, the note enters `to_upsert`, and the tsvector UPDATE runs
  for it in the same pass — no extraction-version bump. #355's rule (the
  upsert clears `embedded_content_hash` when title or tags change) is
  independent: it governs re-embedding, not the keyword vector. Migration
  035 re-heads the stored vectors in SQL (see [schema and
  migrations](schema-and-migrations.md#035-tags-in-the-keyword-vector-391));
  both move paths' re-head replaces the tags part along with the title and
  aliases (`head(title, aliases, tags) || ts_filter(v, '{d}')`). See
  [search](search.md#tags-in-the-keyword-vector-391).
- **The keyword vector attempts the full note and retreats per note** (#127).
  Both writers bound `content[:100000]`, so every term past that was invisible
  to `keyword_search` on a note the tool still reported. `write_tsvector_bounded`
  attempts the whole body, halving down to a floor of **exactly** 100,000
  characters — today's statement — with each attempt in its own savepoint and
  the `try` **outside** `async with session.begin_nested()`, so the error
  unwinds through the context manager's rollback and leaves the outer
  transaction usable. A floor failure propagates out of the helper, and the
  two callers then differ (#308, D3): in the **incremental pass** a floor
  failure with a poison SQLSTATE (class 22 or 54000) **quarantines that note
  and the pass re-runs without it**, committing the rest — see
  [the quarantine](#the-poison-note-quarantine-308-d3-d5); any other floor
  failure still aborts the pass with nothing committed. The **full rebuild**
  (`_rebuild_tsvectors_single_scope_for_tests`, and the all-scopes driver) is
  excluded from the quarantine and is **atomic** — its every-500 intermediate
  commits are gone, so a floor failure rolls the whole rebuild back and
  surfaces to the operator instead of leaving a keyword index half-built under
  two FTS configs that no periodic pass would repair. Verified against a real PostgreSQL
  (`tests/integration/test_tsvector_bounded_pg.py`); a mocked savepoint cannot
  show the driver's aborted-transaction state clearing.
- **The rebuild certifies what it writes, and the reason is that nothing else
  would ever repair it.** It snapshots the table once and then reads the vault
  note by note, while a keyword vector is rewritten again only when a note's
  `content_hash` changes — both move paths preserve `content_tsvector` and the
  scan skips an unchanged hash. So a row it steps over, or writes stale bytes
  into, stays on the *previous* `FTS_CONFIGS` for ever: `'running'` stored as
  the english stem `run`, never matching a `simple` query. Two shapes did
  exactly that — a note moved after the snapshot failed its old-path read and
  was a silent `continue`, and an UPDATE by `id` alone overwrote a concurrent
  pass's `tsvector(C2)` with `tsvector(C1)` while the hash stayed `C2`, so every
  later scan skipped it. The snapshot now retains owner, path and hash, the
  bytes are verified against that hash, and the UPDATE names all four and
  requires exactly one row. A zero-row update, a read failure or a hash mismatch
  is **never** routed through the halving retreat (that addresses size, not
  staleness): it re-reads the current owner-scoped row — gone → safely absent,
  moved or advanced → retried against the fresh values within
  `MAX_REBUILD_REREADS`, and still recording the same path and hash →
  `TsvectorRebuildAborted`, rolling the single transaction back rather than
  committing around it.
- **`OllamaProvider.embed_batch` has no aggregate deadline** (#127 D5); the
  30 s per-request `wait_for` is the only liveness bound. The old fixed 300 s
  whole-batch budget could fire only when every request was individually
  healthy — i.e. exactly on a note with more chunks than 300 s of normal
  latency covers, which then never certified and was re-selected every tick: a
  permanent 300 s burn under `index_pass_lock` that could never finish. A
  *proportional* replacement re-introduces the same boundary one size class up
  and was rejected. **Batching (#281, D15) keeps that argument because the
  batch size is fixed**: each request carries at most `OLLAMA_EMBED_BATCH_SIZE`
  inputs whatever the note's size, so the 30 s bound covers the same amount of
  work on a two-chunk note and a thousand-chunk one. A per-note or
  proportional batch size would make one request's answer time grow with the
  note and bring the size class back, so neither the deadline nor a
  note-derived batch size may return. `OpenAIProvider` keeps its own contract.
  The cost is a giant note holding the pass for 30 s × requests once; the
  pause is honoured at the next note boundary, as always. `embed_note` still
  refuses to certify partial chunk coverage.
- Indexer runs on startup then every 5 minutes. Change detection is by
  content hash, **with a stat shortcut** (#282): a file whose
  `(size, mtime_ns, ctime_ns, inode)` equals the tuple recorded for its row's
  bytes is not read, and a full-hash pass — at process start, from the panel's
  Reindex, and every `INDEX_FULL_HASH_INTERVAL_HOURS` — reads everything. The
  walk runs off the event loop and ahead of the generation lock (#278). See
  [the scan section](#the-scan-off-the-loop-and-ahead-of-the-lock-278-282).
  Each periodic tick ends with `prewarm_search_caches()` **inside**
  `index_pass_lock`: one `get_embedding("warmup")` (Ollama only — a remote API
  has no warm state) and one HNSW probe with a deterministic non-zero unit
  vector, the whole thing under a single 15 s `asyncio.wait_for`. It exists
  because `semantic_search` is bimodal (≈0.47 s warm, ≈17.5 s cold: 14 s of
  Ollama reloading bge-m3, 3 s of HNSW pages missing from a 128 MB shared
  `shared_buffers`) and the median gap between calls has grown to ~28 min.
  It logs and swallows ordinary failures (the indexer's failure counters in
  `indexer_health` must not react to it) but **re-raises `CancelledError`** so lifespan shutdown
  still stops the loop. Since #283 the probe (`probe_statement()`) orders by
  `vector_index.order_expr` — the same half-precision expression the two
  vector queries order by — so it warms the `halfvec` index the search
  actually walks, and `_hnsw_index_exists` looks up `vector_index.INDEX_NAME`.
  Above 2000 dimensions there is no index and the probe is skipped, as before.
  `tests/integration/test_prewarm_probe.py` EXPLAINs the probe against an index
  built by `vector_index.create_index_sql`.
- **The dashboard's "Last run" is an in-process heartbeat, not
  `max(notes_metadata.indexed_at)`.** `indexer.last_index_run_at` /
  `last_index_run_ok` are stamped at the end of the startup pass and of every
  periodic tick (`False` in the `except Exception` branch; `CancelledError` is
  a `BaseException` so shutdown is not recorded as a failure). `indexed_at`
  only moves for notes a pass actually upserted or moved, so a pass over an
  unchanged vault writes it nowhere and a healthy indexer looked stalled for
  days on an idle vault — an invitation to reach for the Danger zone and
  re-embed the whole vault for nothing (#78). `max(indexed_at)` is still shown,
  under its own label "Last change detected". No migration and no per-tick
  write: it answers "is *this process's* loop alive", which is a property of
  the process, and it resets to `None` on restart until the startup pass lands.

- **Link extraction is capped per note, and a capped note says so** (#203).
  Extraction was unbounded: one 10 MiB note of `[[a]] ` yields 1.75 M
  `ExtractedLink` objects, an 802 MiB peak against a 2 GB container, multiplied
  by every such note in one pass. `MAX_LINKS_PER_NOTE` (10,000, in
  `src/config.py`) bounds it. The cap is applied in **document order** across
  both link kinds — the extractor runs two sequential loops, so "the first N"
  taken per loop would make a note of 20,000 wikilinks lose every markdown link
  in the file — and the same retreat philosophy as the keyword vector applies:
  the degradation is *declared*, never silent. A capped note keeps its first N
  rows, gets `notes_metadata.links_truncated` set (migration 022), is logged
  once at ERROR naming the path and the cap, and `get_links` answers
  `truncated: true`. **The column is the point, not the log line.** The
  ops-health error buffer is 100 entries and process-lifetime, so the line
  naming a note capped at deploy time is gone by the next restart while the
  capped rows persist — and `get_links`/`get_backlinks`/`get_neighborhood`
  would go on reporting the capped set as complete, which is the
  silently-wrong-answer failure this server ranks highest. **A capped note is
  NOT a skip**, and that is deliberate: A.7a's skip list withholds a
  re-derive's certification, so a tenant with one generated MOC would be held
  in re-derive mode indefinitely with no repair that could ever end it — a
  self-inflicted DoS on the machinery that exists to detect foreign rows. The
  claim A.7a makes is structural, and a capped note does not falsify it: the
  truncation is deterministic and the rows written are exactly the rows
  derived. The carve-out is written at the `skips` declaration in
  `_index_vault_pinned` and in `_format_skips`, which are the two places a
  future reader would look.
- **The link rebuild writes per note; the body buffer is a separate,
  documented residual** (#203). `_update_links_for_changed` used to accumulate
  every changed note's rows into one `new_rows` list and insert the lot at the
  end, so peak link-row memory scaled with the number of *changed notes* — and
  a re-derive makes every note changed. Each note's rows are now inserted
  before the next note's are extracted, so the peak is one note's worth (at
  most `MAX_LINKS_PER_NOTE`) plus one 1,000-row insert batch, whatever the
  vault's size; the one-shot backfill flushes on the same rule, checked after
  every note. Measured by the instrumented test in
  `tests/test_asvs_indexer_bounds.py`: four notes of 2,500 links each peak at
  2,500 buffered rows, against 10,000 for the old shape. What this does **not**
  bound is `path_to_content`, the buffer the scan fills for the tsvector loop
  and the link rebuild reads: it holds every changed note's parsed body for the
  pass, and a re-derive holds the whole vault's. That is bounded by the
  write-side note cap times the number of changed notes and is unchanged here —
  an accepted residual on #203, recorded rather than quietly conflated with the
  link-row bound this fixed.
- **Extraction runs off the event loop.** The scan itself does too since #278
  — see the section below. The indexer's changed-path rebuild,
  the one-shot backfill and the scan's `extract_tags` all dispatch through
  `asyncio.to_thread`. The honest caveat, which the tests state rather than
  hide: a thread only yields between `re` calls, never inside one, so this
  bounds the stall to the longest *single* scan step, not to zero. The linear,
  bounded grammars are what make that step short; `to_thread` on a quadratic
  grammar would have moved a multi-minute burn off the loop without shortening
  it. The observable the tests assert is the dispatch itself — a timing
  assertion against a concurrent request is a flake generator on a shared
  runner.

## The scan, off the loop and ahead of the lock (#278, #282)

A cold pass over the production vault froze the event loop for 235 s — every
request, `/health` included — because the walk, the stat, the read and the
SHA-256 ran on the loop, inside the pass's locked transaction. And every idle
tick re-read and re-hashed every note to learn that none had changed.

### The scan runs in one worker-thread call (D8)

`_scan_vault(root_fd, snapshot, *, force_read, re_derive, stop)` is one
synchronous function that `asyncio.to_thread` runs whole: the
`discover_markdown_files_at` walk, the shortcut stat, the read, the pre-read
`fstat` and the hash. It returns, per discovered path, the hash, the recordable
stat and — only where the pass will need it (path absent from the snapshot,
hash differs, stale extraction marker, or a re-derive) — the body; plus the
`skips` list. The walk's one-descriptor-per-depth property is unchanged
because the generator is drained inside the thread. `parse_frontmatter`,
`extract_tags` and the grammar check are dispatched per changed note.

The embed paths offload per note: the backlog's read, hash and parse; the
exclusion sweep probe's read, hash, parse, `clean_for_embedding` and
`chunk_text_bounded`; and `embed_note`'s clean and chunk.

**Cancellation.** A thread cannot be cancelled, so the scan checks a
`threading.Event` between files. `_run_scan` awaits the thread under
`asyncio.shield`; on `CancelledError` it sets the event, **waits for the
thread to stop** (at most one file) and only then re-raises — so lifespan
shutdown waits for one file, not a 177 s walk, and the pinned root descriptor
is never closed (and its number reused) under a live walk. The honest bound
from the extraction note applies: SHA-256 and `read()` release the GIL, so the
loop is free during the I/O-bound walk; a single pathological `re` step is
still one step.

The acceptance criterion — `/health` answers and a concurrent coroutine makes
progress while a pass is reading — is `tests/test_perf_scan_offload.py`, as a
binary progress assertion, not a timing bound.

### The walk moves ahead of the generation lock (D9)

The pass is now: provenance (multi-user, own committed session) → the
**snapshot** `S` (owner-scoped `file_path, content_hash, extraction_version`
and the four stat columns, read in its own session and **committed**) → the
walk → the locked transaction. The constraints, and how each is kept:

- **C1 — advisory before any row or table lock** (D7c3). The pass
  transaction's first lock-taking statement stays
  `acquire_generation_lock_unbounded`. Unchanged: the walk takes no database
  lock at all.
- **C2 — no table lock held across an advisory wait.** A plain SELECT holds
  `AccessShareLock` until transaction end ("Discovery SELECTs end their
  transaction before provider work"). So the pre-walk snapshot —
  `file_path, content_hash, extraction_version` and the four stat columns,
  owner-scoped — is read in **its own session and committed before the walk
  starts**. It is never held open across the walk or the lock wait.
- **C3 — one commit for one filesystem snapshot.** Every mutation (move
  UPDATE, upsert, grammar invalidation, prune, link rebuild, tsvector write,
  stat refresh, provenance stamp) stays in the single locked transaction and
  commits together, so a failure cannot pair a new hash with stale derived
  rows. Unchanged.
- **C4 — decisions are made against the locked state.** Under the lock the
  pass re-reads the same owner-scoped rows (`L`). For every walked path whose
  `L` row equals its snapshot row (`S`) in presence, hash, extraction version
  and stat, the walk's result stands. For any path where they differ — another
  process's pass, `move_note`, or a reset committed in between — the path is
  **re-processed under the lock** (read + hash via `to_thread`, decided against
  `L`). `existing`, move detection and `deleted_paths` are computed from `L`,
  never from `S`.
- **C5 — a row that changed since the snapshot is never pruned by an older
  walk.** A path in `L` that the walk did not see and whose `L` row differs
  from `S` (including "absent from `S`" — e.g. a `move_note` that landed
  mid-walk) is **deferred**: not pruned, not paired as a move, left for the
  next pass. Under a re-derive a deferral of a row not derived under the
  current root is appended to `skips`, so A.7a withholds the stamp exactly as
  for any other unprocessed path (#311). Today's pass
  has the same race at a narrower width (the walk and `move_note` already
  interleave); this rule makes the wider window no worse.
- **C6 — provenance and the FTS fingerprint.** `_reconcile_provenance` still
  runs first in its own committed session and decides `re_derive` before the
  walk; `_assert_fts_generation_current` still runs immediately after the
  lock. Unchanged.
- **C7 — `index_pass_lock` covers the whole pass**, walk included, so no two
  passes in one process interleave. Unchanged.
- **C8 — the quarantine snapshot is consulted before the pass**
  (`_refuse_quarantined_pass`). Unchanged.

The safety argument: the walk is filesystem-only and was never protected by
the database lock (a file could change under a locked walk before this too);
the lock protects *rows*, and every row decision is still taken under it
against rows read under it. What moved is only the time at which bytes are
read, which C4/C5 reconcile. What it buys: the lock and the open transaction
are held for the mutation phase (seconds), not the walk (minutes), so L5b
shrinks and no transaction sits idle holding back the vacuum horizon. The
regressions are `tests/integration/test_perf_scan_pg.py` (a `move_note`
between snapshot and lock is not pruned; another process's upsert is
re-decided; `pg_stat_activity` shows no open transaction during the walk; a
reset racing the walk neither deadlocks nor lets old decisions land) and the
extended `test_issue_206_lock_ordering_pg.py`.

### The stat shortcut (#282, D10–D11)

Migration 026 records, per row, `stat_size`, `stat_mtime_ns`, `stat_ctime_ns`
and `stat_ino` (signed 64-bit) — all NULL or all set (the CHECK).

- **Source.** The recorded tuple is always the `os.fstat` of the descriptor
  whose bytes were hashed, taken **before** the read (`read_note_at`). A write
  after the fstat changes the stat, so the next pass re-reads: the failure
  direction is a wasted read, never a stale row. The comparison uses
  `os.stat(name, dir_fd=parent_fd)`, **following** a leaf symlink as the read
  does, so a retargeted `.md` symlink presents its new target's inode.
- **Racy stats are not recorded, and recency is measured at read start**
  (Codex spec review r1, MAJOR). `t_start = time.time_ns()` is taken before
  the pre-read `fstat` (in code: before `read_note_at` opens the file, which
  is strictly earlier and can only make more stats racy). If
  `max(mtime_ns, ctime_ns) ≥ t_start − STAT_RACY_WINDOW_NS` (2 s), or either
  is later than `t_start`, the stat is written NULL and the next pass hashes
  the file — git's racy-clean rule. Measuring at hash completion was wrong: a
  slow read could outlast the window while a writer rewrote already-read bytes
  in the same timestamp tick. Measured at read start, any later write either
  lands in a later tick (a changed stat) or shares a tick within 2 s of
  `t_start`, which is never trusted. The kernel's coarse clock lags
  `time.time_ns()` by at most a tick; the window absorbs it.
- **Eligibility.** A path skips its read iff `INDEX_STAT_SHORTCUT` is on, the
  pass is not a full-hash pass, not a re-derive (or, since #311, the row is
  derived under the current root), the row's extraction marker is current, the
  row's stat is non-NULL, and all four fields equal. Otherwise it
  is read and hashed exactly as before.
- **Refresh.** When a read's hash equals the row's but the stat differs or is
  NULL (a `touch`, a no-op save, the first pass after 026), the pass writes the
  new stat with a conditional UPDATE (`WHERE id AND file_path AND
  content_hash`) inside the locked transaction; otherwise such a file would be
  re-read every tick. New and changed rows carry the stat in their upsert; the
  id-preserving move carries the new path's stat. **`move_note` writes NULL**
  (carrying it would be sound — the stat names an inode state — but one extra
  read per move buys not having to argue it).

**Every way a file can change without changing those four fields, and what
bounds it (D11).** The expensive failure is a silently stale row; this is the
complete list known.

| # | Mechanism | Plausible here? | Bound |
| --- | --- | --- | --- |
| 1 | Same-size in-place rewrite sharing the recorded stat's timestamp tick, landing during or after the read (including a slow read that outlasts the window) | Rare (editors and this server write by rename → new inode; appends change size) | **Closed on local filesystems** by the racy rule measured at read start. Remote/FUSE clocks: row 6 |
| 2 | `mmap` writes: mtime/ctime move at the first write fault after writeback, so later same-page writes can leave them unchanged until the next cycle | Unusual for notes | Backstop |
| 3 | Restore with preserved mtime (`rsync -a`, `cp -p`, `tar x`, restic/borg) | Yes | **Not a hole**: userspace cannot set ctime (`utimensat` sets it to now), and these tools usually create a new inode |
| 4 | btrfs/zstd: transparent compression, CoW, reflinks, dedupe, defrag | This host | **Not a hole**: `st_size` is logical; CoW and dedupe change extents, not content; a content write moves mtime/ctime as anywhere. Inodes are per-subvolume, but comparison is per path |
| 5 | Subvolume/snapshot rollback or replacement — of the root, or of a child subvolume inside it | Possible | **Partially covered.** Provenance re-derive runs only for multi-user scopes and observes only the pinned root. Otherwise btrfs snapshots preserve inode *and* ctime, so a restored file presents the `(ino, ctime_ns)` of the state it was snapshotted in, which matches a row only if the row was recorded from those same bytes. The residual (one content state reached twice with identical fields, or a colliding inode from another subvolume at the same path) falls to the backstop |
| 6 | Network / FUSE: attribute caching (NFS `actimeo`, CIFS, FUSE `attr_timeout`), synthetic inodes, server clock skew defeating the racy rule | Not on this host | `INDEX_STAT_SHORTCUT=false` for such mounts; backstop |
| 7 | FAT/exFAT: 2 s mtime granularity, no true ctime, synthesised inodes | Not on this host | The 2 s window; `INDEX_STAT_SHORTCUT=false` recommended; backstop |
| 8 | Clock set backwards so a later same-size write reproduces an earlier `(mtime_ns, ctime_ns)` | Needs root and a ns coincidence | Backstop |
| 9 | Offline modification (disk image edited, fsck/debugfs) while the server is down | Operator action | The first pass after process start is a full-hash pass |
| 10 | Row changed by another writer between the snapshot and the lock | Yes (deploy overlap, `move_note`) | C4/C5 re-decide or defer under the lock |

### The backstop: a full-hash pass (D12)

`index_vault` decides it, so every entry point inherits it: a pass is a
full-hash pass when the panel's Reindex passes `full_hash=True`, or the
scope's `_last_full_hash[scope]` (process memory, monotonic clock) is absent —
the first pass after a restart — or older than
`INDEX_FULL_HASH_INTERVAL_HOURS` (default 24, `ge=1`). A full-hash pass reads
and hashes every file, ignoring stats, and forgets the scope's clean-sweep
record so the embed pass that follows sweeps.

**The clock advances only on success.** `_last_full_hash[scope]` is set only
when a full-hash pass commits having **read and hashed every discovered
file's bytes**, with no other path left unprocessed (Codex r2: the scan
catches read and parse failures and still commits, so commit alone would let
a skipped file hide for another interval). **A present-but-not-indexable path
does not block** (verifier, wave 1; generalised by #308 D7): a file whose
bytes are not valid UTF-8 was read in full, and a path that is unencodable or
over-long can never be indexed, so a full-hash pass every tick could verify
nothing more. None of them is a skip at all any more — any row at such a path
is deleted (see [#308](#nul-free-derivation-not-indexable-paths-and-the-re-derive-stamp-308)).
Everything else blocks — walk failures and read errors (`ScanResult.unverified`,
plus C4's re-read), a missing buffered body, a parse failure, the
keyword-vector and link-rebuild skips, a C5 deferral under re-derive. A pass that aborts, is
refused or cancelled, or commits with a blocking skip leaves the scope due,
and every following pass for it is again a full-hash pass until one succeeds.
A forced pass (`full_hash=True`) removes the scope's timestamp before any
refusal or filesystem work (Codex r1, wave 1), so a forced pass that fails
cannot fall back on an earlier success. A persistently unreadable file keeps
its scope on full-hash passes every tick, and it is visible as a logged
warning.

### The exclusion-sweep gate (D13)

For each scope the sweep runs iff the pass is a backstop pass **or**
`_swept[scope]` is not `sha256(json(EMBEDDING_EXCLUDE_PATTERNS))`. `_swept`
is set only by a **clean** sweep: every selected row visited with no pause, no
budget stop, no exception, no read failure, no provider failure or generation
mismatch, no `StaleCertification`, **and no hash-mismatch skip**. Zero-chunk
rows do not block it. It is forgotten on a backstop pass (so "the backstop
sweeps regardless"), on a re-derive, and by `clear_sweep_state()` in the two
in-process reset routes (`reset_embeddings`, `trigger_reembed`).

*Why a hash-mismatch skip blocks the record* (Codex spec review r1, MAJOR):
the A→B→A edit. The scan reads A; the note is saved as B before the sweep
reaches it, so the sweep skips it on a mismatch; undo restores A before the
next scan. The row is hash-equal and certification-current again, so the
backlog never selects it — a gate that recorded completion would leave a
now-included note absent from search until the backstop.

*Why it preserves #127's convergence.* Once the invariant holds under
patterns *P*, every other route to a certification-current row applies the
current *P* or clears the stamp: the backlog's two branches read the current
patterns; both move paths NULL the stamp; a reset NULLs every stamp.
`EMBEDDING_EXCLUDE_PATTERNS` has no runtime writer, so a pattern change means a
restart, and a restart forgets `_swept`. *Rejected:* a persisted fingerprint
(buys skipping one 0.2 s startup sweep, costs a cross-process false agreement
and an `indexer_state` key), and a persisted zero-chunk marker (removes only
the zero-chunk re-reads, not the per-row `EXISTS` probes behind the 7.98 M
index scans, and a stale marker is exactly a silently absent note).

### Accepted limitations (performance-2026-09)

Labelled `perf-L*` as in the change's design, so distinct from the #200–#206 `L*` list below.

- **perf-L3 — stat-shortcut staleness.** An edit that changes none of
  `(size, mtime_ns, ctime_ns, inode)` is not *detected* until the next
  **successful** full-hash pass of its scope — at most
  `INDEX_FULL_HASH_INTERVAL_HOURS` (24 h) after the previous successful one; a
  failed or incomplete one does not restart the clock. It is detected earlier
  if the file's stat changes again. Detection commits the new `content_hash`,
  which makes keyword search current at once and makes `semantic_search` mark
  the note `stale: true` (#200). **Semantic convergence** then follows the
  ordinary backlog under the existing budgets, provider availability and
  pause flag, and can take further passes. Network, FUSE and FAT mounts should
  set `INDEX_STAT_SHORTCUT=false`.
- **perf-L4 — exclusion sweep skipped between backstops.** A second process running
  with different `EMBEDDING_EXCLUDE_PATTERNS` (a deploy overlap, a one-off
  container) could certify rows that disagree with this process's patterns
  without triggering a sweep here. Bounded by the 24 h backstop sweep.
- **perf-L7 — deferred rows.** C5 defers a row changed mid-walk to the next pass;
  that note's row, and its search presence, can lag by one extra pass.

## NUL-free derivation, not-indexable paths and the re-derive stamp (#308)

Two NUL bytes in two agent-written notes wedged one user's indexer for 8.5
days: `text` cannot hold U+0000, the keyword-vector UPDATE raised
`CharacterNotInRepertoireError` at the floor, the pass's one transaction rolled
back, and every tick re-upserted and re-vectorised ~5,000 notes and threw the
work away (~650 GB/day of writes). The third route to "one note takes its
owner's index down" after #126 (title) and #154 (non-finite JSON). The rules
below close the NUL route and two same-class routes a bug hunt found;
[the per-note quarantine](#the-poison-note-quarantine-308-d3-d5) bounds the
*class*.

- **NUL is removed at the one decode point, before hashing** (D1).
  `read_note_at` returns the text with every `\x00` removed and logs one
  WARNING per read naming the vault-relative path and the count, never
  content. Every indexer reader goes through it — the scan (`_read_and_hash`),
  the C4 re-read and the raw-body fallback (`_rescan_one`), and via
  `read_note_beneath` the embed backlog, the reconciliation sweep, the link
  backfill and the tsvector rebuild — so the scan's `content_hash`, the embed
  pass's `StaleCertification` check and the rebuild's certification are all
  computed over the same text. **A perpetual re-index loop would need some
  reader to strip and another not to**; keep every new reader on this
  function. The indexer is the only writer of `notes_metadata.content_hash`.
  A NUL-free note's text and hash are unchanged, so the deploy re-indexes
  nothing. The file's bytes are never modified; `a\0b` is searchable as `ab`
  (removal, not a space or U+FFFD — declared). Not stripping at each DB
  boundary instead is deliberate: five-plus boundaries, and the one missed is
  the next #308.
- **Frontmatter-derived strings are NUL-free too** (D2), because YAML's
  `"\0"` escape makes a NUL from NUL-free bytes. `vault.note_title` and
  `vault.extract_tags` — the one derivation shared by the indexer, `read_note`
  metadata and `move_note` — remove it (a title that is nothing but NUL falls
  back to the stem); `_jsonb_value` removes it from every string key and value
  on its walk, keeping #154's first-key-wins rule for a key that collides after
  removal. **The parsed mapping `read_note` returns and `set_frontmatter`
  re-serialises is not touched**, so setting an unrelated key never rewrites
  the escape. `extract_tags` also drops a tag over `MAX_TAG_BYTES` (1,024
  UTF-8 bytes): `tags` has a GIN index and a key over ~2.7 KB raises 54000,
  which would cost the whole note for one tag. The shared helper reports the
  dropped sizes through its `dropped=` list and never logs itself (it is on
  `read_note`'s request path, where #190 forbids a caller-drivable bare
  WARNING); the indexer passes the list and logs one WARNING per note naming
  the path and the sizes, never the tag.
- **A NUL-bearing link is not a link** (D2). Markdown hrefs are
  percent-decoded, so `[x](bad%00target.md)` yields U+0000 from NUL-free text;
  removing it would invent a link to `badtarget.md`, a different file. The
  extractor drops a markdown link whose decoded target (or raw label) contains
  NUL, and a wikilink/embed with a NUL anywhere in target, anchor or alias.
  The markdown `#anchor` is never decoded or stored apart from `link_text`
  (where `%00` stays three characters), so it is deliberately not examined:
  dropping `[x](a.md#%00)` would change storable rows and need an extraction
  version bump. No row that could exist today changes, so there is no bump.
- **Paths and contents the index can never hold are present but not
  indexable, decided at the scan** (D7). A filename that is not valid UTF-8
  (`os.scandir` hands back a surrogate-escaped `str`, which asyncpg refuses at
  the first bind — the move UPDATE or the batch upsert — exactly the #308
  wedge), a path longer than `file_path` (`MAX_PATH_CHARS`, 1,024 — 22001 at
  the same sites), and a file whose bytes were read in full but are not valid
  UTF-8. `_scan_vault` checks `is_encodable(rel)` and the length before it
  stats or reads, and classifies a `UnicodeDecodeError` the same way; the C4
  locked re-read re-reads a content-classified path whose row moved under the
  walk and applies the same rule, as does the raw-body fallback. Such a path
  is kept in `seen` (so it is not "vanished"), excluded from `to_upsert` and
  from move pairing (added to the prune set *after* move detection), and any
  row at it is deleted through the ordinary prune — embeddings and outgoing
  links cascade, inbound links fall back to dangling. One WARNING per path per
  pass, rendered with `backslashreplace` (`_loggable_path`) so the line can
  always be written. **It is not a skip**: it withholds neither a re-derive's
  stamp (its row is gone, so nothing foreign survives at it) nor the
  backstop's clock. Before this a Latin-1 rewrite of an indexed note left its
  row in place — the path was `seen`, so neither upserted nor pruned — and
  `semantic_search` served the old content as current. **A file that cannot be
  read (EACCES, EIO, ENOENT, a dangling symlink) is deliberately not in this
  class**: its row may be the correct row for a file merely unreadable at that
  moment, so it is kept. A decode failure differs because the bytes *were*
  read and provably are not the bytes the row was derived from.
- **A skip withholds the re-derive stamp only if it could hide a row** (D8).
  The completeness rule (A.7a) exists so a skipped path cannot leave the
  previous vault's row certified under the new root; a skip can do that only
  if a row exists at that path. So `withholding` — not `skips` — decides:
  a read, C4 re-read, raw-body or parse skip on a path with a row in the
  **locked** rows; any directory the walk could not list (anything beneath
  could have a row); a C5 deferral (it has a row by construction); and the
  keyword-vector and link-rebuild skips (paths already in `to_upsert`). A read
  skip on a row-less path, and every D7 path, do not withhold. The old
  rationale for withholding on *any* skip — "a re-derive parses and upserts a
  vault the pass already reads in full" — stopped being true with the stat
  shortcut (#282): a re-derive forced every file into `to_upsert` with a
  keyword-vector UPDATE and a link rebuild, so one never-indexed unreadable
  file made a **full-scope rewrite every tick, for ever**, #308's write
  amplification by a route the spec accepted. (A row-*backed* unreadable file
  still did, until [#311](#re-derive-progress-311) made re-derive progress
  per row; the "has a row" test is now "has a row not derived under the
  current root".) All skips are still logged; the
  withholding ones are named as the offenders. The pass reports what happened
  on its return value: `index_vault` returns an `IndexPassResult` — still the
  `(notes_scanned, notes_indexed)` two-tuple every caller unpacks — whose
  `rederive` is `None` (not a re-derive), `"recorded"`, `"incomplete"` (a
  withholding skip; `rederive_incomplete` is True) or `"unrecorded"` (nothing
  withheld it but the NOWAIT stamp lost a lock or the assignment moved), and
  whose `not_indexable` counts D7 paths. Failure accounting counts an
  incomplete re-derive toward the scope's degradation; `"unrecorded"` counts
  the same way (its consequence is the same full-scope re-derive next tick),
  so only a lock or assignment race that persists for
  `INDEXER_DEGRADED_AFTER_FAILURES` passes reaches degraded.

### The poison-note quarantine (#308, D3, D5)

D1/D2/D7 close the routes known today; the quarantine bounds the class, so the
next unforeseen value costs one note rather than its owner's whole index.

- **A poison failure** is a database error whose SQLSTATE is class 22 (data
  exception) or 54000 (program limit exceeded) — `poison_sqlstate`, which
  reads the first SQLSTATE on the SQLAlchemy wrapper / driver chain — raised
  in an **incremental** pass by a write attributable to one note: the
  id-preserving **move** UPDATE (with its `target_path` rewrite), its row of
  the **batch upsert**, its **keyword vector** at the floor, or its **link**
  inserts. asyncpg's client-side refusal of an unencodable bind (a lone
  surrogate) surfaces as `asyncpg.exceptions.DataError` with sqlstate
  `22000`, so it is in the set without a special case. (The routes a YAML
  `"\ud800"` has to those writes — title, tags, JSONB values — are already
  closed by `coerce_text` and the frontmatter scrub; the quarantine is the
  backstop.)
- **Each site runs in a savepoint**, `try` outside `begin_nested()`
  (`_savepoint_poison`). A batch upsert statement that fails with a poison
  SQLSTATE is **replayed one row at a time**, each row in its own savepoint,
  and **every** row that fails alone is named; if none does, the original
  error is re-raised — a statement-level failure is not attributable to a
  note. The tsvector and link sites carry on past a poison note so the stage
  names all of them; the move site does the same per move.
- **Restart, not repair-in-place.** The stage raises `PoisonNote`; the
  attempt's whole transaction rolls back; the notes are quarantined; and
  `_index_vault_pinned` re-runs `_index_vault_attempt` — from the generation
  lock and classification, moves included — against fresh copies of the
  scan's verdicts. The walk is not repeated. Repairing in place would leave
  `moved_new_paths` and the `to_upsert` exclusions describing undone writes.
  At most `INDEXER_QUARANTINE_RETRIES_PER_TICK` (5) restarts per scope per
  invocation; beyond it `QuarantineRetriesExhausted` fails the pass as an
  ordinary failure (counted by `indexer_health`), and the notes found so far
  stay quarantined for the next tick. It lives in `index_vault`, so the
  startup pass, the periodic pass and the panel's Reindex now all get it.
- **A quarantined note is absent, never stale.** The registry is in-process,
  `(owner, rel_path) → (content_hash, sqlstate, at)`. After the C4 re-read, a
  file whose current hash equals its quarantined hash is moved from `files`
  to `not_indexable` — the D7 mechanism: not upserted, never a move source or
  destination, and any row at it deleted through the ordinary prune with its
  embeddings and outgoing links. Keeping the old row would let
  `semantic_search` serve superseded content as current (it only compares
  `embedded_content_hash` with `content_hash`). A moved note whose move fails
  loses its source row as a vanished file.
- **A quarantine is not a read failure.** The bytes were read and hashed and
  the row is absent by decision, so it neither withholds a re-derive's stamp
  (no row survives at the path to be foreign) nor keeps the scope due for a
  full-hash pass. Without both, one quarantined note would re-arm a
  whole-scope rewrite every tick — #308 by another route.
- **Cleared** when the note next indexes (its content changed and no longer
  fails), when its file is gone from the walk, when the scope is discarded on
  reassignment, or when a user leaves the active set; not persisted, so a
  restart re-learns each poison note for one rolled-back attempt.
- **Visible where the operator looks** (D5): one ERROR per quarantine (path via
  `backslashreplace`, SQLSTATE, never content or the driver's message), the
  pass's `indexer_runs.error` reads `quarantined N note(s): <path>, …` (at
  most five, then `…`), and `/health` counts them as `quarantined_notes`
  (`degraded`, no paths). **A quarantining pass is a successful pass**:
  nothing derives success from the `error` column.
- **Task rows are not a quarantine site** (#350). A failure of one note's
  `note_tasks` write (a poison SQLSTATE, or the task extractor raising) is
  isolated to that note's task rows — a savepoint, one retry, then
  `notes_metadata.tasks_failed` — and never raises `PoisonNote`. The four
  sites above are the whole set; see "Task extraction (#350)" below.

### Excluded sync-conflict copies (#392)

`INDEX_EXCLUDE_CONFLICT_FILES` (default `false`, deployment-wide) adds a
**third not-indexable reason**, `EXCLUDED_CONFLICT_COPY`, beside D7's and the
quarantine's. The full contract is in
`openspec/changes/archive/2026-11-12-index-exclude-conflict-files/design.md` (D1–D10, L1–L15).

- **One matcher, by basename.** `src/services/conflict_copies.py` holds six
  source-cited patterns (Syncthing, Nextcloud current and legacy, Dropbox,
  Obsidian Sync, and the unidentified `(conflict YYYY-MM-DD-HH-MM-SS)` form).
  They are `fullmatch`, case-sensitive, `[0-9]` digits only, with a literal
  marker plus a full timestamp right before `.md`. A miss leaves a copy
  indexed, which is the behaviour without the setting. A title that exactly
  matches is excluded by design (L1). Folder names are never matched.
  **Not a glob list** (D1): a glob cannot state "marker + full timestamp",
  and a loose one hides real notes.
- **Decided at the scan, by name, before any stat or read.** `_scan_vault`
  gets the setting as `exclude_conflicts`, read once per invocation (so
  quarantine restarts see one value), and checks it right after the
  path-encodability test. The path goes into `not_indexable`, so everything
  D7 says holds: it stays in `seen` (never vanished, never a move source),
  it is never in `files` (never upserted, never a move destination), its row
  is deleted after move detection with cascades (inbound links dangle), and
  it is **not a skip**. That means no withheld re-derive stamp, no blocked
  backstop clock, no `walk_incomplete`, no `indexer_health` counter.
- **Unlike D7's name reasons, it can have a row** (from before the setting
  was turned on). C4 never re-reads it (it is not in `files`), and its
  locked row is deleted whatever it now holds. A vanished row at a
  conflict-shaped path is an ordinary vanished row: it is paired with a
  same-hash new path or pruned `removed`. That is true, because the file is
  gone. An indexed note renamed *onto* a conflict name loses its pairing and
  is pruned `removed` (L3).
- **Excluding at the walk was rejected.** "Not seen" would prune the row as
  `removed` (false), and could pair it as a move source with an unrelated
  same-hash file, which is #309's failure.
- **Change feed.** A removed row records `deleted reason=not_indexable`. The
  reason set is CHECK-constrained (033), and `get_changes` already defines
  that reason as "still on disk but cannot be indexed". A row-less excluded
  path records nothing (`created reason=not_indexable` stays reserved for
  undecodable content). Toggling off yields ordinary `created`, a `reset`
  over an empty scope, or nothing when an agent's same-hash MCP event is the
  latest at the path (L9, pinned by a test).
- **#309 interplay.** A conflict-copy row beneath an unlisted directory is
  protected like any other (L6). The empty-root predicate is unchanged:
  excluded files are discovered, so a root holding only conflict copies is
  determinate (D8).
- **Reporting.** One INFO line at startup, one per pass with a non-zero
  count, and one INFO removal line naming the paths through `_format_skips` (up to 20, then `, and N more`). These rows are
  kept out of the D7 WARNING. `IndexPassResult.excluded` carries the count,
  and `not_indexable` excludes it. `indexer.excluded_conflict_copies[scope]`
  (process memory) feeds the dashboard. **Never `indexer_runs.error`**:
  `run_outcome` would label the run failed. `/health` is unchanged.
- **Tools.** Exact-path tools are unchanged. `create_note`, and a fully
  successful `move_note` onto a conflict name, append one notice line
  (`tools.CONFLICT_EXCLUSION_NOTICE`). Their output is byte-identical with
  the setting off or a non-matching name. `move_note` does not remove the
  row it re-keys; the next pass does (L10). Byte-transport writers give no
  notice (L11). Task scopes are defined over indexed notes (L12). A
  `move_note(rewrite_links=True)` out of an excluded name cannot discover
  backlinks (they are keyed on the removed row), so it succeeds and appends
  `tools.CONFLICT_REWRITE_NOTICE` (L14). It is just as silent today for any
  source the index does not hold, and that case is unchanged.

## A pass does not prune what it could not see (#309)

The prune set used to be `existing − seen`, and "not seen" was read as "gone
from disk". Two ordinary host problems make the walk see less than is there:
a subdirectory it cannot list (another uid's restrictive mode, EACCES/EIO on
`scandir`) and an empty-but-openable root (a mount that did not mount, a
Docker-created empty bind source, a misbound volume). The first deleted every
row under the folder — or **move-paired** one to an unrelated same-hash file
and rewrote it in place — and the second deleted the owner's whole index; both
runs were recorded clean.

- **The walk records structured failed prefixes** (D1).
  `discover_markdown_files_at(…, failed_prefixes=)` appends the vault-relative
  path of every directory it could not open or list — the same errnos already
  recorded as skips, `""` for the root's own listing — and of every entry whose
  type lookup (`DirEntry.is_dir()`) raised, because that entry may be a
  directory. `ScanResult.walk_failed_prefixes`; `walk_failures` keeps the
  human-readable strings. ELOOP/ENOTDIR (a directory symlink, a non-directory)
  and ENOENT (a directory that vanished between listing and open — its rows
  really are gone) are unchanged non-skips.
- **Rows at or beneath a failed prefix are protected** (D2). In
  `_index_vault_attempt`, against the **locked** rows: a path `p` is protected
  if `p == pref` or `p.startswith(pref + "/")` for a non-root prefix — so `sub`
  protects `sub/a.md` and `sub/x/b.md` but not `subway.md` (`_walk_protected`).
  Protected paths leave the prune set **before** `deleted_by_hash` is built, so
  they are neither deleted nor a move source. The quarantine sweep does not
  clear an entry beneath a failed prefix for being unseen — decided by prefix
  over the entries, since a quarantined note's row was already pruned and is
  never among the protected rows. Everything else commits. One WARNING
  names the directories (at most five, then `(+N more)`) and the rows kept; the
  run record gains `walk incomplete: N dir(s) not listed: <dir>, … (+N more)` (`backslash
  replace`, line breaks escaped, like the quarantine line), which `run_outcome`
  labels **failed** — part of the vault was not indexed. `IndexPassResult`
  carries `walk_failed` and `walk_protected`. A folder that stays unreadable
  keeps its last-known rows indefinitely: by design, reported as degraded.
- **An unlistable root, or an empty root over an existing index, is
  indeterminate** (D3). `_index_vault_pinned` raises `IndexIndeterminate` (a
  `RuntimeError`) before the generation lock, with nothing written, when `""`
  is a failed prefix, or when the walk discovered **no** `.md` file while the
  pre-lock snapshot has rows and no valid empty-prune permission is held. The
  same predicate (`_check_determinate`) is re-evaluated against the locked rows
  before any mutation — a note can be written into an empty scope between the
  snapshot and the lock. The message states the condition and the row count and
  where to confirm, never a path. It is an ordinary failed pass to #308's
  accounting: run row failed, `index_consecutive_failures`, CRITICAL at the
  threshold, `/health` degraded. "No `.md` files" rather than "no entries":
  a root holding only attachments would still delete every row. A scope with
  no rows is never refused. **The provenance discard is the stated exception**:
  `_reconcile_provenance` deleting a scope whose assignment demonstrably
  changed is an administrator's reassignment, not a mount accident, and is
  untouched; afterwards the scope has no rows, so the next empty walk is not
  refused.
- **The empty-prune permission** (D5, `src/services/empty_prune.py`). An
  in-process registry, one entry per scope: `grant(scope, assignment, *,
  ttl_seconds=900, granted_by=None)`, `take(scope)` (atomic remove → frozen
  `Authorisation(scope, expires_at, assignment)` or None), `pending(scope)`,
  `reset()` for tests. Expiry is on the monotonic clock. A pass **takes** the
  permission at its first evaluation of the predicate (pre-lock) **whether or
  not the root is empty** — a permission left for later would authorise an
  emptying nobody confirmed — and carries it as an invocation-local value: the
  locked re-check uses it (never the registry), it survives #308's quarantine
  restarts within the invocation, and it is never returned after failure,
  cancellation or restart. A permission authorises only if unexpired and
  granted for the pass's canonical assignment; immediately before the prune
  DELETE an authorised empty-root pass re-checks expiry and the **current**
  assignment (`settings.vault_path`, or a plain non-locking read of the `users`
  row — the transaction already holds `notes_metadata` row locks, see
  `_assert_still_assigned`). Grant, take and the authorised prune (with its row
  count) each log a WARNING. A permission never overrides an unlistable root and
  never authorises a prune beneath a failed prefix. A restart drops an untaken
  permission (L2): re-confirm.
- **The scope-targeted pass.** `index_scope_now(user_id, *, trigger="manual")
  -> bool` runs overlap detection (before `index_pass_lock`), warms that user's
  vault cache, and then `_index_pass_once(user_id, trigger, full_hash=True)`
  under the lock — index, then embed, each stage isolated and recorded — for
  exactly one scope. It is what the panel's confirmation starts; the existing
  `_reindex_background` callers keep their all-user behaviour. The panel's
  manual single-user reindex now isolates its stages like the loop (#308 D9):
  an index stage that raised (an indeterminate root) no longer stops the embed
  stage.
- **Accounting** (D4). `indexer_health.record_walk(scope, incomplete)`, called
  from `record_index_outcome` for every committed pass at every entrypoint:
  `walk_incomplete` increments on a pass with any non-root failed prefix and
  resets on one with none; it counts toward degraded, `max_consecutive_failures`
  and the once-per-episode CRITICAL. `failing_scopes` is the number of
  **distinct** scopes with any of the index, incomplete-re-derive or
  incomplete-walk counters at the threshold.
- **L1: a wrong but non-empty mount is not detected.** A different, smaller
  directory mounted in place of the vault still prunes the difference; catching
  it would need a share-of-index threshold, a heuristic the owner did not want.

## Re-derive progress (#311)

A re-derive used to be stateless: every re-deriving pass forced every file
into `to_upsert` (no hash check, no stat shortcut), with a keyword-vector
UPDATE and a link delete-and-re-extract, and only the scope-wide stamp
recorded success. So one **row-backed** unreadable file — whose row may be the
previous root's, which is why it rightly withholds the stamp — made every
tick a full-scope rewrite until the file was readable again: #308's write
amplification by a rarer route. #308's accounting made it visible
(`rederive_incomplete`, `/health` `degraded`); it did not bound it.

- **The marker** (migration 030). `notes_metadata.derived_under varchar(64)
  NULL` holds `sha256(json(["derived-under-v1", assignment, realpath_hex,
  handle, file_path, content_hash, extraction_version]))` —
  `derived_under_digest`. The three facts are the provenance stamp's own
  triple for the pinned root, compared **exactly** (a NULL handle is a value;
  unlike `classify_provenance`'s handle tolerance, because a marker is only
  consulted inside a re-derive and a handle-mismatch re-derive must not trust
  the replaced directory's rows). A row is **current** — derived under the
  current root — iff its marker equals the digest the pass computes for it.
  NULL means "not derived".
- **The binding.** Path, hash and extraction version are in the digest, so any
  writer that changes what a row was derived *from* invalidates its marker
  without knowing the column exists — a previous build during deploy overlap
  or an image rollback included.
- **Who writes it.** Only `_index_vault_attempt`'s tail writes it non-NULL, on
  a re-derive, for the *fully derived* set — `to_upsert ∪ moved_new_paths`
  minus every path with a keyword-vector or link-rebuild skip — after the link
  rebuild, by an UPDATE predicated on the path, hash and version it hashed.
  Every upsert and id-preserving move sets it NULL first, so a keep pass, a
  single-user pass or a partial derivation leaves NULL. A test pins that no
  other non-NULL write exists.
- **Who clears it** (Codex spec review r1, MAJOR). A writer that changes a
  row's link rows' *extracted* state without changing its path, hash or
  version escapes the binding, so it clears explicitly: `move_note` (the moved
  row, every source whose `note_links.target_path` it rewrites, every planned
  backlink-rewrite source), the pass's own move branch (`move_clear_sql`, the
  sources of the `target_path` rewrite) and the link backfill (every note it
  writes links for — clearing was simpler than hash-certifying its input).
  Without it: S marked under A, reassigned to B, `move_note(T.md, U.md)`
  rewrites S's link to `U.md`, reassigned back to A — S's A marker still
  matches and provenance A would be stamped over B-era graph state.
  `target_note_id`-only writes (the dangling re-resolution) need no clear: the
  recording pass re-resolves every target. The keyword-vector rebuild and the
  embed pass write functions of hash-verified bytes plus configuration.
- **Per-row force.** Under a re-derive, a current row gets the ordinary rules:
  the stat shortcut (when not a full-hash pass) and hash comparison. Only
  rows that are not current, new paths and changed files are read with their
  body, parsed and upserted. `SnapshotRow` carries the marker, so C4
  re-processes a row whose marker moved between the snapshot and the lock;
  every decision uses the locked row.
- **Withholding, narrowed to its rationale.** A skip withholds the stamp only
  if it could leave a row **not derived under the current root**: a read, C4
  re-read, raw-body or parse skip on a locked row that is not current; a
  non-root unlisted directory with such a row at or beneath it (owner
  decision 2026-10-10: a directory over current rows does not withhold, and
  #309's `walk_incomplete` still reports it); a C5 deferral of such a row; and,
  as before, every keyword-vector and link-rebuild skip.
- **The invariant gates the stamp.** After its last write — the completion
  re-resolution below included — and as the last statement before the stamp,
  the pass re-reads the scope's rows *in its own transaction* and counts those
  not current. When it is about to record, that read takes `FOR SHARE NOWAIT`
  in a savepoint, so no writer (a `move_note` clearing a marker or rewriting a
  source's links) can change a row between the check and the stamp; NOWAIT
  for the tail stamp's reason — the pass holds row locks of its own, and
  waiting could deadlock — so a row held elsewhere withholds the stamp as
  `REDERIVE_UNRECORDED` (Codex implementation review r1);
  it records only if `withholding` is empty **and** that count is zero. A row
  left unmarked with no named skip (a writer not foreseen, a concurrent insert
  seen under READ COMMITTED) still makes the pass incomplete, and the first
  `SKIP_REPORT_LIMIT` such paths are named. The count is
  `IndexPassResult.rederive_pending` and is in the incomplete WARNING; `/health`
  is unchanged (owner decision: no pending-count field).
- **Completion re-resolution** (`_reresolve_scope_links`, run before the
  invariant re-read). A carried-forward
  note's links were resolved in an earlier pass against a row set that may
  have held rows since pruned (a protected row beneath a directory that became
  listable). Before stamping, the pass re-resolves every link row's
  `target_note_id` from its stored `target_path` and source path against the
  final rows, reading no file — exactly what one complete re-derive would have
  produced. A `target_path` at the 1,024-character storage cap may be
  truncated and is left as is (L3).
- **The exclusion sweep** is forgotten after a committed re-derive only if it
  upserted, moved or deleted a row.
- **Restart.** Markers persist; the first pass after a start is a full-hash
  pass, so it reads everything and rewrites only what is unresolved or
  changed.
- **What a stuck scope costs per tick now**: the unresolved rows' re-read, the
  invariant re-read, and — unchanged and pre-existing — a full-hash read of
  the scope, because a persistently unreadable file keeps it due for the
  backstop (D12). Reads, not writes. It stays `degraded`, as it should: a
  possibly foreign row is still served.
- **Accepted limitations.** L1 filesystem substitution behind identical facts
  (the record's own non-goal). L2 a previous build writing from a *different*
  root during deploy overlap (the binding covers path or content changes; a
  previous build's `target_path` rewrite on a move is not covered). L3 link
  targets at the storage cap are not re-resolved. L4 a handle that flickers
  between unobtainable and obtainable costs one full re-derive. L5 a
  permanently unreadable row-backed file keeps the scope incomplete and
  `degraded`, and due for the backstop. L6 a reassignment A→B→A completed inside
  one pass's final window, with a `move_note` confirmed under B whose metadata
  transaction commits only after the A stamp, is not detected (one committing
  before the final re-read NULLs a marker and withholds the stamp) — the stamp matches A, so no re-derive follows (triaged
  implausible; no cross-writer lock protocol).

## Task extraction (#350)

`note_tasks` holds one row per checkbox list item of a note body, so
`list_tasks` can answer "what is open" from the index in one bounded call.
The 2026-10-23 morning-briefing incident (≈ 400 `read_note` calls in ≈ 100 s
against a task index made of Tasks-plugin query blocks) is what it replaces.

### The table is keyed by note id, with no path and no owner (D1)

`note_tasks.note_id` → `notes_metadata.id` `ON DELETE CASCADE`; the path and
the owner come from the join. Duplicating either would need a writer on every
move path (the pass's id-preserving branch and `move_note`'s UPDATE), and one
that forgot would list a task under a path that no longer exists or under
another tenant. Keyed by id, a task cannot outlive its note (prune, quarantine
removal, provenance discard and user delete all cascade), cannot precede it
(the FK), and follows an id-preserving move without a write. No content hash
is stored: every task write is in the transaction that wrote the row's hash,
from the same buffered body.

### The grammar (D2, D3)

`src/services/tasks.py`, one pure function, `extract_tasks_bounded`, run off
the loop. It masks the body with the shared fence grammar (`BODY` context),
splits lines under the universal-newline rule, and recognises a checkbox on
the **masked** line with a possessive, line-anchored pattern (blockquote
prefixes, any indentation, `-`/`*`/`+` or 1–9 digits with `.`/`)`, a
one-code-point marker that is U+0020 or non-whitespace other than `[`/`]`).
The #218 rule applies: the original and masked text must be equal through the
closing `]`, so `` `- [ ]` `` in inline code is not a task. `x`/`X` are done,
`-` is cancelled, every other marker (`/`, `>`, `!`, …) is open, and the raw
marker is stored. Fields come from the masked slice — last occurrence of each
family wins, an invalid date is NULL and never an error — and tags from the
shared inline-tag rule (`vault.INLINE_TAG_RE`), longer than 128 dropped, the
first 64 distinct kept in document order, `tags_cut` on either drop. The
heading path is the stack of column-zero ATX headings above the task. Caps:
`MAX_TASKS_PER_NOTE` (5,000; `tasks_truncated`, not a skip),
`TASK_TEXT_MAX_CHARS` (1,000; `text_cut`), 200 per heading and 512 for the
path. **Any change to the grammar or to these caps is an extraction-version
bump.** Accepted divergences from the Tasks plugin: checkboxes inside HTML or
`%% %%` comments and fences nested in callouts are listed (the flat fence
grammar, L1); signifiers count anywhere on the line, not only trailing (L2);
custom statuses and dependencies are not modelled (L6); nesting is visible
only through line order (L7). Version 5 (#428, below) adds the task id, the
recurrence rule text, the created and cancelled dates and a capped context
run to each row; the grammar above is unchanged. Every checkbox is still a
row: which rows count as tasks is the caller's task rule (#434), decided at
query time and never stored here (see "The task rule (#434)" in
[vault tools](vault-tools.md)), which is why the `text_cut` and `tags_cut`
flags above matter to it.

### The seam: a second per-note derivation beside the link rebuild (D4)

`_update_tasks_for_changed` runs immediately after `_update_links_for_changed`
(after its poison check), for the same changed list (upserted plus moved
paths), in the pass's transaction and before the re-derive marks. The link
rebuild returns its `paths_to_id`, which the task stage reuses. Per note, in
its own savepoint: delete the note's rows, insert the extracted ones in batches
of 1,000, clear `tasks_failed` and set or clear `tasks_truncated` (one UPDATE,
predicated on a value changing). A changed path with no buffered body (or line
offset) or no id is appended to the shared `skips` / `skipped_paths`, which
withholds a re-derive's record (#311), as the link rebuild does. It reads no
file. The scan buffers each body's frontmatter line count beside the body, so
a task's line counts from the file's first line.

**Failure isolation, and why it is not the quarantine.** A derivation
failure — the extractor raised, or one of the note's statements failed with a
poison SQLSTATE (class 22 or 54000) — rolls the savepoint back and is retried
once in a fresh one. If the retry also fails, a third savepoint deletes the
note's task rows and sets `tasks_failed`, with one ERROR line (path, exception
class, SQLSTATE; never content or the driver's message). The note's row,
keyword vector, links, embeddings and the pass are untouched; nothing goes to
`poisoned`, no `PoisonNote` is raised, and it is not a skip, so a permanently
failing note cannot hold its owner in re-derive mode (#311). The quarantine
exists for writes that *are* the note; task rows are a view of it, and
quarantining on their account would drop an otherwise searchable note from
every tool — and from `list_tasks`'s own counts, silently. Any other database
error propagates and fails the pass with nothing committed. The bit is cleared
only by a later successful derivation, which every content change, version
bump or re-derive runs. All three entry points (startup, periodic, panel
Reindex) reach the same code through `_index_vault_attempt`.
`tests/test_note_tasks_isolation.py` pins that the stage never names
`PoisonCandidate` / `PoisonNote`.

**The composition rule, for the next derivation (#351).** A per-note
derivation (1) is keyed by `notes_metadata.id` with `ON DELETE CASCADE`, (2) is
a pure function of the buffered body and the extraction version, (3) runs after
the link rebuild in the same transaction for the same changed list, (4) records
a missing body or id in the shared skip lists, (5) never reads a file, and (6)
isolates its own failure (savepoint, one retry, an owner-visible bit — never the
quarantine, never a pass failure). A third derivation is one more call after
`_update_tasks_for_changed`. A change feed must key on a content-hash change,
not on membership in the changed set: the version-4 bump makes every row
"changed" for one pass.

### What `list_tasks` can and cannot see

It reads only the index, so it is one pass behind an edit (L5,
`INDEX_INTERVAL_SECONDS`), except a write whose refresh ran: the task tools
(#428, the next section), and since #432 `edit_note`, `set_frontmatter`, a
`write_file` to a note path, and `delete_note` (a clear). A refresh that
cannot run, a new note (`create_note`, a `write_file` creation — its refresh
finds no index row — an import or an upload) and `move_note`'s link rewrites
wait for the next pass. Rows stamped below version 4 have not been scanned
for tasks; the tool counts them in every header (`not yet scanned for tasks`)
rather than reporting "no tasks", alongside `tasks could not be indexed`
(`tasks_failed`) and `over the task cap` (`tasks_truncated`). The rendering and
cursor rules are in [vault tools](vault-tools.md#list_tasks-rendering-and-the-cursor-350).

## The write-time task refresh (#428)

**`move_task` refreshes twice (#430).** A two-note move refreshes each note it
published, after that note's publication and before its event: the
destination after the insert, then (once the source removal is published)
the source. Each refresh is its own transaction holding at most one
`notes_metadata` row lock, committed or rolled back before the next begins —
**never two row locks at once**, so two opposite moves (`A → B`, `B → A`)
cannot deadlock. A destination refresh that lags does not stop the source
removal (owner decision Q10): the response says `index (destination): may
lag (<code>)`, and `list_tasks` can then show the task in neither note until
the next pass (L13). A `resume=true` call publishes no destination bytes and
refreshes only the source; a same-note move refreshes once. No
`may_hold_tasks` gate: both notes' bytes hold the moved checkbox.

`complete_task`, `update_task`, `add_task` and `move_task` (#430) promise
read-your-writes: a `list_tasks` right after the write sees it. #350's D9 declined re-deriving
inside `edit_note`, because a derivation writer outside the pass would break
"task rows are written only with the row" (task rows always describe the
row's committed `content_hash`). #428 keeps that invariant in a weaker,
checkable form. A task tool **does not index the note**: the row's hash,
stat, keyword vector, links, embeddings, `derived_under` and
`extraction_version` stay the pass's alone. It refreshes **only that note's
`note_tasks` rows** and records which bytes they describe. A full single-note
index from the tool was rejected as a second writer of the hottest,
most-audited code in the server; leaving freshness to the pass was rejected
because the tools promise read-your-writes.

**Columns (migration 039).** `notes_metadata.tasks_source_hash` is the
canonical note hash of the bytes the task rows were derived from;
`tasks_refreshed_at` is set only by the tool refresh. **Invariant:** the task
rows describe the bytes whose hash is `tasks_source_hash`. Either it equals
`content_hash` (pass-derived, the #350 state), or a task tool published those
bytes after the row's scan and the row is **task-dirty**. A NULL
`tasks_source_hash`, which every row has until its first version-5
derivation, is task-dirty too.

**R1, the refresh** (`task_index.refresh_note_tasks`), after a confirmed
publication. It derives the tasks from **the bytes this call published**, off
the loop and **before** opening its transaction, so neither the row lock nor a
pooled connection is held during the derivation; the result, or its failure,
is applied only after step 3a. Then, in its own transaction:

1. `SET LOCAL lock_timeout` to `TASK_REFRESH_LOCK_WAIT_MS` (2 s, a constant).
2. Check that the caller is still bound to the root the tool ran under (the
   check `change_feed.record_tool_events` makes).
3. `SELECT id … FOR UPDATE` on the owner-scoped row at the path.
4. **Still current?** (step 3a in the design.) Under that lock, re-read the
   file through the call's anchored target and compare it byte for byte with
   the published bytes. A difference, or a failed read, means another writer
   published since: write nothing (`superseded`).
5. Delete and re-insert the note's task rows with `tasks.note_task_row`, the
   pass's own mapping, so the two writers agree column for column.
6. Set `tasks_source_hash = canonical_note_hash(published)`,
   `tasks_refreshed_at = clock_timestamp()`, and `tasks_truncated` /
   `tasks_failed` from the result. **No other column is written.**

Rows are never derived from the re-read, so a refresh cannot launder a
concurrent writer's edit into "tool-refreshed" state. Any later edit changes
the stat, and R3/R4 catch it.

**No generation lock, ever** (an AST guard in
`tests/test_note_tasks_extractor.py` pins it). Tasks do not depend on the
index fingerprint, and the pass takes the generation lock *before* any row
lock, so a writer that takes a single row lock with a bounded wait cannot form
a cycle with it; at worst it waits 2 s and lags. The pass already holds the
row lock of every note whose tasks it rewrites (its upsert or move took it),
so the two writers of a note's `note_tasks` are serialised by that lock and no
`(note_id, line)` unique-key race is possible.

**R2.** The pass reads `scan_started_at` from the database clock (the
snapshot statement's `statement_timestamp()`) **once per pass invocation**,
before the walk's first file read, not once per attempt. An earlier instant is
safe: it can only make R4 keep more, and a kept row stays task-dirty.

**R3.** A task-dirty row is **never stat-shortcut**: the scan reads it, and
its task derivation joins the changed list for the task stage only. It is not
upserted when its hash is unchanged. Task-dirtiness is part of the C4
comparison, so a row a refresh dirtied between the snapshot and the lock is
re-read under the lock.

**R4.** In `_update_tasks_for_changed`, per note, under the note's row lock
(one `SELECT … FOR UPDATE` per derived note re-reads the two columns; the row
is already locked by the pass's upsert or move, so this costs a round trip,
not a wait): if `tasks_refreshed_at >= scan_started_at` and
`tasks_source_hash` differs from the pass's buffered hash, **keep the task
rows**. A tool wrote them from bytes published after this pass began reading,
so they may be newer. This is not a skip and not a failure; it is logged at
DEBUG. Otherwise the pass derives as before, sets `tasks_source_hash` to the
buffered hash and clears `tasks_refreshed_at`.

**Convergence, and why no state is stuck.** After the last write to a note at
time W, the first pass whose `scan_started_at` is later than both W and the
last refresh reads the note, through the stat change or R3. R4 cannot keep
the rows then, because `tasks_refreshed_at < scan_started_at`, so that pass
derives from current disk and `tasks_source_hash = content_hash` again. While
a row is task-dirty, R3 forces a read on every pass, so no row stays stale.

A superseded refresh writes nothing and leaves the rows as they were. The
newer bytes came from a later publication P2: if P2 was a task tool, its own
refresh queues on the same row lock; if it was a generic writer, it changed
the stat, or the row is already task-dirty and R3 reads it regardless — and
since #432 a generic writer (`edit_note`, `set_frontmatter`, `write_file`,
`delete_note`) may have refreshed the rows itself, through the same lock and
re-check, which leaves the same two cases. A
refresh that passes the still-current check and is then followed, before its
commit, by another publication leaves the ordinary task-dirty state, which the
same two rules cover. Integration tests interleave a pass's scan, a tool
write, a refresh and a later edit in every order, and run two task writes
whose refreshes finish out of order (the earlier one reports `superseded`,
and the rows describe the later write).

Cost: when only task-dirty notes changed, the task stage reads every id in
the scope, and R4 adds one round trip per derived note, which matters only
during the one-time backfill.

**Failure mode: the write stands, the listing may lag.** Each of these leaves
the publication standing and writes no task row (except where noted):

| Code | When |
| --- | --- |
| `lock_timeout` | the row lock was not granted within 2 s |
| `root_changed` | the account is no longer bound to the root the tool ran under |
| `not_indexed` | no index row at the path for this owner (never indexed, or quarantined) |
| `superseded` | the file no longer holds the published bytes |
| `not_utf8` | the published bytes are not UTF-8 (the index would not index them either) |
| `derivation_failed` | the extractor raised: the note's task rows are removed and `tasks_failed` is set, the pass's own failure mark |
| `error` | anything else, such as a database error |

The response says `index: may lag (<code>)`, the usage row records
`task_refresh = lagged:<code>`, and the next pass converges regardless (L9).
A success says `index: refreshed`. The refresh never changes the call's
outcome classification. The order is publish → refresh → change-feed event,
so a consumer reacting to the event sees the new state in `list_tasks`; the
event is recorded whatever the refresh did.

**Generic writers (#432, task-refresh-on-write).** #428's L5 ("generic
writers do not refresh") is narrowed:

- **Refresh:** `edit_note`, `set_frontmatter` (a block that changes size
  moves every task's line number) and every `write_file` publication to a
  note path (`change_feed.is_note_path`). `write_file` never keys this on
  its pre-publication existence sample: a note moved onto the path between
  the sample and the publication would be overwritten without a refresh
  (impl review r1); a genuine creation finds no index row and the refresh
  is a no-op (`not_indexed`). Each calls
  the same `refresh_note_tasks`, at most once, **after** its change-feed
  event — today's publish → event order is untouched, and a call cancelled
  during the refresh has already recorded its attributed event (the task
  tools keep publish → refresh → event). The refresh runs only when the
  bytes the call published, or the bytes it replaced, may hold a task:
  `tasks.may_hold_tasks`, the extractor's checkbox prefix (`_CHECKBOX_RE`
  without its trailing lookahead) at any line start of the canonical text.
  It is a **superset** of the extractor — the original line equals the
  masked one through `]` (the #218 rule) — and the lookahead is left out
  because the extractor evaluates it on masked text, where a code span right
  after `]` reads as spaces (a property test pins the superset). Bytes not
  UTF-8 count as "may hold"; replaced bytes the call never held (every
  `write_file` but a guarded overwrite) are assumed to; a call that knows the replaced bytes and
  published the same ones does nothing. No second read, no database read.
- **Clear:** `delete_note`, after **every** confirmed delete, ungated (the
  incumbent is read before the delete, which removes whatever stands at the
  leaf by then), through the absence form `published=ABSENT`: under the row
  lock it confirms nothing is at the path (else `superseded`, so a recreated
  note is never cleared), deletes the task rows and stamps
  `tasks_source_hash` with the empty note's canonical hash. The pass prunes
  the row; R4 keeps the cleared set against a pass that read the note first.
- **Silent and best effort.** The writers' responses are byte-identical; a
  refresh that cannot run (`lock_timeout`, `superseded`, …) leaves the rows
  to the next pass, exactly as before, and only the usage row's
  `task_refresh` says so (present only when a refresh was attempted).
- **Excluded:** `create_note` (no index row yet), `move_note` (a plain move re-keys the row and the tasks follow it;
  link rewrites wait for the pass — a stale id there only makes a task write
  refuse with `task_not_found`), `import_from_url` and uploads (they never
  hold the bytes, and a re-read would break R1), `delete_file` (refuses
  `.md`).

The pass is unchanged: R3/R4 cover every refreshing writer exactly as a task
tool's. Two residuals are accepted: the
refresh's root re-check is not under a lock, so a reassignment between the
check and the write stores rows under the old scope's row, which the
provenance discard then purges (L21); and a clean row may keep a non-NULL
`tasks_refreshed_at` when a pass read some bytes and then their refresh landed
(L23, harmless).

## Non-finite frontmatter numbers, and the one title rule (#154)

`x: .nan` is valid YAML. `NaN`, `Infinity` and `-Infinity` are not valid JSON,
and PostgreSQL's `jsonb` parser rejects all three. Between those two facts sits
this boundary.

**The failure it closes was total, not per-note.** SQLAlchemy sets no
`json_serializer` on the engine, so a `float('nan')` reaching
`notes_metadata.frontmatter` is serialized by stock `json.dumps`, which emits
the bare token. The batch upsert has no per-note retreat (unlike the keyword
vector's halving): the insert raises, the pass's single transaction aborts,
**nothing** commits, no `content_hash` advances, and every subsequent tick
retries the same fatal batch. One note takes indexing down for the whole owner
— #126's failure mode reached by a new route. Pinned against a real column, in
both halves (the column's own rejection, and the whole-pass outage reproduced
with the pre-fix sanitiser restored), in
`tests/integration/test_issue_154_non_finite_frontmatter_pg.py`.

**The scrub is deliberately not where this is fixed.** `_scrub_frontmatter`'s
predicate is "nothing can render this" — see [the representability
boundary](vault-tools.md#the-representability-boundary-scrub-once-at-the-parse-149),
which this section does not restate — and both YAML and Python render a
non-finite float perfectly well. More decisively, the parsed mapping the scrub
produces is what `set_frontmatter` re-serialises: a coerced `".nan"` string in
it would rewrite `x: .nan` to `x: '.nan'` in the note's own bytes as a side
effect of setting an unrelated key, which is the destructive-write class this
project ranks first. Recording it as `lossy` instead would make
`set_frontmatter` refuse outright on a note whose only defect is a NaN. So the
float stays in the mapping, and **each JSON boundary converts** instead.

**One token helper, four boundaries.** `vault.non_finite_token` renders the
canonical YAML spelling — `.nan`, `.inf`, `-.inf` — and is the only place that
decides it. Its consumers: this module's `_jsonb_value` (the JSONB column),
this module's `_note_title`, `vault.read_file`'s title (which `read_note` and
the control panel both inherit), and `read_note`'s frontmatter view
(`read_result._view_leaf` / `_view_key`). **The token is canonical whatever the
note spelled**: YAML 1.1 accepts `.nan`, `.NaN`, `.NAN`, `.inf`, `.Inf`,
`.INF`, `+.inf` and their negatives, and the parse preserves none of it — by
the time any consumer sees the value it is a Python float. `frontmatter_yaml`
still carries the note's own spelling (LF-normalized), which is where a caller
goes to see it.

**Mapping keys take the token too, and the collision rules differ by
boundary.** A YAML mapping may be *keyed* by a non-finite number (`.nan: 1`),
and both key paths stringify. Coercion can then make two distinct YAML keys
land on one string (`.nan: 1` beside `".nan": 2`):

- **The JSONB sanitiser takes the first key in document order**, stated rather
  than inherited — the dict comprehension it replaced silently kept the *last*,
  an accident of iteration order. The index has no channel through which to
  report a loss and must never fail the pass, so a deterministic, documented
  winner is the whole available remedy.
- **The read view omits the whole view** with a duplicate-key omission whose
  reason code (`duplicate_json_key_after_coercion`) distinguishes it from a
  native `1:` / `"1":` collision. First-wins there would emit a partial mapping,
  and a caller cannot tell a pruned view from a complete one. The two
  boundaries differ because one can report a loss and the other cannot.

The view also records the *value* coercion — reason code `non_finite_float`,
in `metadata_coercions`, a list that is a sibling to `metadata_omissions` and
never a substitute for it: an omission names a field dropped whole, and a
retained-but-altered value is a different fact about a field that is still
there.

**`_sanitize_value` is split, and that is the point of the change, not a
tidy-up.** It served two consumers — the JSONB column *and* `_note_title` — so
one return value silently answered two different questions and a change made
for the column re-keyed titles. It is now `_jsonb_value` ("what may this become
inside a JSON document?") and `_note_title` ("what is this note called?"), each
over the shared token helper.

**One title rule, and it is this module's.** `vault.note_title` is the single
implementation of the indexer's present behaviour — the sanitised value,
falling back to the filename stem when falsy, rendered with `str()` and bounded
to 512 characters, with non-string mapping keys and non-JSON scalars
stringified *inside* a container first — **plus the one exception that a
non-finite number renders as its YAML token.** `read_note` and the control
panel adopt it; `indexer._note_title` is this module's name for it. The
indexer's is the rule to standardise on because it is already the value
`keyword_search`, `list_notes`, `get_recent` and the panel's listings show, it
is bounded to the column's width, and it is the one of the three that a titling
incident (#126) has already hardened.

Adopting it changes what `read_note` and the panel show in three non-NaN cases,
listed rather than discovered — a date inside a container (`['2026-08-25']`,
not a Python `repr` of a date object), a non-string mapping key (`{'1': 'a'}`),
and a title over 512 characters (its first 512). A top-level date, a list of
strings, a numeric title and every falsy title (which falls back to the stem)
are unchanged. The indexed title is unchanged except for the non-finite case.

**Nothing here ever reaches a note's bytes.** The only thing that rewrites a
block is `set_frontmatter`, which serialises the mapping the parse produced —
still a float, which PyYAML dumps back as `.nan` — so setting an unrelated key
on such a note leaves `x: .nan` byte-identical. That is asserted, not assumed.

*Rejected:* `json_serializer=partial(json.dumps, allow_nan=False)` on the
engine. It converts an invalid-JSON write into a `ValueError` instead of a
driver error — still a fatal pass — and spreads the boundary from one function
into the engine configuration, which is the per-consumer screening the #149
boundary doctrine exists to avoid.

## Every pass entry point publishes a vault-root snapshot first (#199)

Two active users whose `vault_path` values overlap make the indexer file one
tenant's notes under the other's `user_id`, which is a silently wrong search
result for as long as the rows survive. The checks themselves, the snapshot's
lifecycle and the limitations live in
[vault-roots-and-tenancy.md](vault-roots-and-tenancy.md); what belongs here is
where the pass calls them and what it records.

- **One `detect_and_publish()`, called from every entry point that can begin a
  pass — and the loop alone was not enough.** `run_indexer_loop` is two of the
  five: the startup block (`detect_root_overlaps("startup")`) and each periodic
  tick (`detect_root_overlaps("periodic")`). The other three reach
  `index_vault` / `embed_vault` / `_rebuild_tsvectors_single_scope_for_tests` without going through it
  at all — `src/main.py::lifespan` (`_publish_first_root_snapshot`, run
  **synchronously before the app serves**), the panel's `_reindex_background`
  (Reindex Now, re-embed and reset embeddings, which mirrors the loop and
  shares `index_pass_lock` and *nothing else*), and
  `scripts/rebuild_tsvectors.py`, which is a **separate process**
  (`docker compose run --rm`) with its own `_active_user_ids()` loop, no
  lifespan and no indexer loop. A detection installed in the loop would have
  been bypassed by the last two, one of them from outside this process
  entirely.
- **Detection runs before `index_pass_lock`, at every one of them.** The check
  must not queue behind the pass it exists to gate. That the entry points
  therefore overlap is expected, not a race: `detect_and_publish` serializes
  observation, the checks and the publication under one process-global lock and
  its publication is monotonic in a sequence taken under that lock, so an older
  detection cannot overwrite a newer quarantine with its own empty result.
- **On the periodic tick it runs *before* `_is_paused()`.** A pause suppresses
  index and embed work; it must not suppress detection, because a pause is
  entered precisely when an operator is doing something destructive and
  watching the panel, which is the worst moment for a quarantine to become
  invisible.
- **A paused iteration still records.** It publishes, and then
  `record_quarantined_runs("scheduled")` logs at ERROR and writes one
  `indexer_runs` row per quarantined user before returning. Only the work is
  suppressed. The row cadence is unchanged — a running deployment already
  writes one row per user per tick.
- **The skip lives in the shared pass helpers, not in each loop.**
  `index_vault`, `link_backfill_pass`, `embed_vault` and `_rebuild_tsvectors_single_scope_for_tests`
  each call `_refuse_quarantined_pass(user_id, stage)` **ahead of resolving the
  root**, so every caller inherits it and a sixth entry point added later gets
  it by routing through the same helper. A skip re-implemented per loop is a
  skip one loop will be missing. It also refuses when *nothing* has been
  published — no pass may begin over a root nothing has checked — and it never
  applies to `user_id is None`, so single-user mode is untouched.
- **Nothing is deleted, pruned or provenance-stamped for a skipped user.** The
  refusal precedes `_vault_root` and the pinned root, so the pass never reaches
  the prune or `classify_provenance`. Preserving the rows is what makes a
  corrected assignment cheap; they are unreachable meanwhile, because the
  admission gate refuses every tool for the same user.
- **Both records, and the ring buffer's lifetime is the reason for both.**
  `VaultRootQuarantined` is a `RuntimeError` carrying the **operator**-facing
  wording — both accounts, both roots, the relation or the cause — so the
  existing per-stage handlers write it into `indexer_runs.error` and log at
  ERROR, and `_index_pass_once` returns False: a skipped user's pass is not
  recorded as a clean run. The log line alone would not do. It reaches the
  in-process error ring buffer, which is 100 entries and process-lifetime,
  while the misconfiguration survives restarts — the same argument that made
  `notes_metadata.links_truncated` a column rather than a log line (#203). The
  run row is what an operator reads *after* a restart, and a pass that quietly
  did no work for a user is otherwise indistinguishable from a pass that found
  nothing to do.
- **Unrelated tenants are indexed exactly as before**, in the same pass — the
  same isolation `_index_pass_once` already gives a user with a broken vault.
- **A detection failure does not abort the caller.** `detect_root_overlaps`
  logs and swallows: it is not a per-root failure (an unopenable root is a
  per-user verdict), so the only way it raises is that the user enumeration
  failed, which means the database is unavailable and the pass would fail
  anyway. Swallowing it opens nothing — either a previous snapshot still stands
  (retained, never cleared) or nothing has been published and
  `_refuse_quarantined_pass` refuses every multi-user stage until a later entry
  point publishes one.
- **The standalone rebuild is the one exception, deliberately: a detection
  failure there is fatal.** `scripts/rebuild_tsvectors.py` calls
  `detect_and_publish()` directly rather than through `detect_root_overlaps`,
  and lets it propagate to the script's `sys.exit(1)`. The caller is an
  operator at a terminal who can read the error and re-run, and rewriting every
  keyword vector in the vault against roots nothing has checked is exactly the
  pass this guard exists to stop — where the long-running server's answer is to
  keep the panel up and retry at the next entry point.

## The pass record (#160, migration 019)

The heartbeat above and `indexer_runs` answer different questions and neither
replaces the other. The heartbeat is in-process and resets on restart, which is
exactly right for "is this process's loop alive" and says nothing at all about
"how long has an embed pass been taking lately". `indexer_runs` is the second
question, and it has to survive a redeploy to be worth asking — which is why
parsing container logs was rejected in the design: logs rotate with the
container.

- **One row per pass, written in a `finally`.** `record_indexer_run(trigger,
  user_id)` wraps a pass and yields the `PassStats` its stages fill in; the row
  goes in on the way out, **including when the pass raised**, with its
  `finished_at` and the exception in `error`. A scheme that recorded only
  successes would have nothing to say about the case an operator actually comes
  looking for. `CancelledError` is the one exception: that is lifespan shutdown,
  not a failed pass, and it is treated exactly as `_record_index_run` treats it.
- **A raising pass is never a skipped one.** `PassStats.skipped` suppresses the
  write, and the link backfill sets it **up-front**, clearing it only once every
  guard has passed. So a guard phase that *raised* — an unreadable root, a
  failed provenance probe, a database blip in the "does this scope already have
  links" query — left the flag standing and the row was suppressed: the one pass
  worth reading recorded nothing. The `except BaseException` arm clears the flag
  before re-raising. An exception is evidence the pass ran, so nothing that
  raised can be filed as "did no work".
- **A swallowed stage failure still reaches the row.** `_index_pass_once`
  deliberately swallows per-stage exceptions so one user's broken vault cannot
  stop every other user's pass; those exceptions are written into `error`
  anyway. A row that came out clean because the loop swallowed the failure
  would reproduce the "reports fine, is not" defect (#78) one layer down — the
  log line scrolls away, the row is what survives.
- **The trigger says who asked.** `startup` (the initial pass), `scheduled` (a
  periodic tick), `manual` (the panel's Reindex Now and re-embed, threaded from
  `_reindex_background`), `backfill` (the one-shot link backfill, which records
  its own row because it is a different kind of pass with different timings —
  folding it into the startup row it usually runs beside would hide a slow
  rebuild inside a slow-looking startup). A pass that decided there was nothing
  to do — the backfill's "this scope already has link rows" probe, which fires
  on every startup after the first — sets `PassStats.skipped` and records
  nothing. Noise in a 500-row history evicts what an operator came for.
- **The multi-user startup pass is one per-user sequence, not three loops.** It
  was three: index every user, then backfill every user, then embed every user.
  A run row spanning two of those loops would have to be held open across them,
  and a pass's start and finish would then describe the whole startup rather
  than that user's pass. Per-user ordering (index → backfill → embed) is
  unchanged and is the ordering that matters. One consequence is deliberate: a
  user's failed backfill no longer aborts the backfill of every user after
  them, which is the isolation the index and embed stages already had.
- **Pruning to the newest 500 rides in the same transaction as the insert**, so
  the table is never briefly over the cap and a rollback loses both. It orders
  by `started_at DESC`, not by `id`: a pass is inserted at its *finish*, so two
  passes that started minutes apart can land in the other order, and the
  history is read by start time.
- **Session discipline.** The recorder is only ever called by the *holder* of
  `index_pass_lock`, never by something waiting for it, and it opens and closes
  its own short-lived session inside that call — after the wrapped body's
  session has closed, so one task never holds two pooled connections. That is
  the same rule the panel's destructive actions follow from the other side
  (`_pass_lock_without_a_connection`, see
  [control panel](control-panel.md)): a waiter that keeps a pooled connection
  while blocking on the lock deadlocks against a holder that needs one to
  finish.
- **Recording never fails a pass.** The write is wrapped and logged; it runs in
  a `finally`, where a raise would also replace the exception the operator needs
  to see. Instrumentation that can fail the thing it measures is worse than no
  instrumentation.
- **A user deleted mid-pass costs the owner label, not the row.** `user_id` is
  captured when the pass starts and inserted when it finishes, and a pass over a
  large vault runs for minutes. An administrator deleting that user in between
  makes the FK reject the INSERT — `ON DELETE SET NULL` cannot help, because it
  fires on rows that already exist and this one never got in. Left to the
  handler above, the whole pass would have vanished: the longest passes are the
  likeliest to lose the race, and "the operator just deleted a user" is exactly
  when they open the page. An FK violation (SQLSTATE `23503`, read off the
  driver rather than matched in a localised message) is therefore retried once
  with a NULL owner in a **fresh session** — the first one's transaction is
  aborted. Nothing else is retried: a connection failure retried with a NULL
  owner is one more failed write and a lost owner label for nothing.
- `index_vault` returns `(notes_scanned, notes_indexed)` and `embed_vault` an
  `EmbedPassResult`, purely so the recorder has something to record. Both
  accumulators tolerate `None`, and `record_embedded` still takes a bare int:
  those two functions are replaced by bare no-op coroutines throughout the test
  suite, and instrumentation that insisted on a shape would turn every one of
  those into a failure about recording rather than about indexing.
- **A provider outage is not a clean pass.** `embed_vault` catches every
  per-note exception, logs a warning and carries on — the right behaviour, since
  one poisoned note must not stop the backlog, and it used to be the pass's
  *only* record of it. A total Ollama or OpenAI outage therefore embedded
  nothing, raised nothing, and wrote `notes_embedded = 0, error = NULL`: byte
  for byte the row a pass with nothing to embed writes. An operator watching the
  history through an afternoon of a downed provider would have seen a wall of
  healthy passes. So the failures ride back with the count in `EmbedPassResult`
  and `record_embedded` folds a summary — `embed failures: N of M — first:
  <msg>` — into the row's `error` beside a `notes_embedded` that stays truthful.
  Only genuine failures count: a note skipped by an exclude pattern, skipped
  because its bytes no longer hash to its row, or left behind by a pause is a
  deliberate decision, not something that went wrong. Deliberate asymmetry:
  these swallowed per-note failures do NOT flip `_record_index_run(ok)` — the
  dashboard's "Last run" heartbeat (#78) stays green through a total provider
  outage while the Performance page's run row says `failed`. The heartbeat
  answers "is the loop alive", the run row answers "did the work succeed";
  collapsing them would change #78's semantics, so don't.

The table is display only. Nothing reads it for a decision, which is why
dropping it in `downgrade()` costs an operator a view and nothing else. The
panel surface that reads it is
[usage attribution](usage-attribution.md#the-read-only-consumer-160) and
`/admin/performance`.

## The embed pass reports what it did (#201, #202)

The section above ends at the point #160 could reach: a provider outage folds
a summary into `indexer_runs.error`. It could not reach further, because the
thing it was summarising still lied. `embed_note` returned an **int**, and `0`
meant three unrelated things — a note that cleaned to zero chunks *and was
certified*, a provider exception the function swallowed, and a vector/chunk
cardinality mismatch — while `_embed_vault_pinned` ran `outcome.embedded += 1`
after all three. A total Ollama or OpenAI outage therefore wrote
`notes_embedded = N, error = NULL`: byte for byte the row a healthy pass
writes, with a **positive** count, which is more misleading than the zero #160
was designed against (#201).

### The outcome is typed, and the failure detail rides on it

`embed_note` returns a frozen `EmbedNoteResult` over a five-member
`NoteEmbedOutcome` (`src/services/embeddings.py`). Each outcome answers every
question the pass asks about a note, so no caller has to infer one from a
number:

| outcome | certifies | counts into `notes_embedded` | a failure | an attempt |
| --- | --- | --- | --- | --- |
| `EMBEDDED` | yes | yes | no | yes |
| `CERTIFIED_EMPTY` — cleaned to zero chunks | yes | yes | no | **no** — no provider call |
| `PROVIDER_FAILED` — the swallowed exception | no | **no** | yes | yes |
| `PROVIDER_CARDINALITY_MISMATCH` | no | **no** | yes | yes |
| `GENERATION_MISMATCH` — the configuration moved under the call | no | **no** | **no** | yes |

- **Two chunk counts, not one.** `chunks_submitted` is what went to the
  provider; `chunks_embedded` is what was stored. A single field would have to
  mean one or the other, and the two consumers want different ones: the pass's
  `total_chunks` metric wants what was stored, and the per-tenant budget below
  must debit what was *sent*. A budget debited by stored chunks is not debited
  at all by a failing provider, so a tenant whose every note fails would burn
  the whole pass, every pass, and never reach its own bound — the starvation
  #202 is about, surviving inside the fix for it.
- **The failure detail is on the result, because the caller has nothing left
  to build it from.** `embed_note` swallows the provider exception, so by the
  time `_embed_vault_pinned` sees a failure there is no exception to inspect
  and `EmbedPassResult.first_error` would have read `embed failures: 412 of
  412 — first: None` — an operator's only view of a total outage, saying
  nothing. `EmbedNoteFailure` carries the exception class, the message, and
  the requested/received chunk counts, and
  `EmbedPassResult.record_failure_detail` builds the summary from it.
  `record_failure(exc)` stays for the exceptions that genuinely escape *around*
  the call (a database error, a failed rollback), so the two entry points
  converge on one counter and one `failure_summary`.
- **The message is truncated at capture** (`MAX_EMBED_FAILURE_MESSAGE_CHARS`,
  200), not where the run row is written. `MAX_RUN_ERROR_CHARS` (4,000) bounds
  the *whole* `error` text, and one untruncated provider traceback can exceed
  that on its own and evict the stage labels beside it.
- **A failing outcome without a failure raises**, in `__post_init__`. It is an
  invariant rather than a convention precisely because `record_failure_detail`
  is driven entirely off that field.

**Why a return value and not a raise.** Re-raising from `embed_note` and
letting the caller's existing `except Exception` fire is smaller, and it is
wrong in two places. `_reconcile_exclusions` also calls `embed_note`, and its
declared convergence exception is that a row whose provider call fails is left
unstamped and retried on a later pass — a raise there would have to be
re-caught to preserve that, so nothing is saved. And a raise makes the *type*
of a provider blip indistinguishable from a database error at the call site,
which is the conflation the typed outcome exists to remove.

**There is deliberately no `__int__` and no `__radd__` on `EmbedNoteResult`.**
A first draft of the design claimed an `__int__` would keep
`total_chunks += result` working. It does not: `int.__iadd__` falls back to
`int.__add__(result)`, which returns `NotImplemented`, and with no `__radd__`
the statement raises `TypeError`. The shim was dropped rather than completed,
and explicit is the outcome we want — a caller that must name the field it
means cannot silently go on treating five outcomes as one number.
(`EmbedPassResult.__int__` is a different thing and stays: it is the *pass*'s
embedded count, which the recorder still reads as a number.)

### `attempted` is one sentence, and its exceptions are consequences

> **`attempted` is incremented exactly once per note for which an embedding
> provider call is issued** — at the `embed_note` call sites, and nowhere else.

`EmbedPassResult.record_attempt()` is the only writer. Three things follow, and
they are stated because they change what the run row used to say:

- **It is no longer initialised from the backlog's size.** `attempted` counted
  work *contemplated*; it now counts work done.
- **A zero-chunk note is not an attempt.** It certifies and counts into
  `notes_embedded`, and it makes no provider call, so a pass over 400 notes of
  which 50 clean to nothing reports `… of 350`.
- **A sweep row decided without a provider call is not an attempt.** The
  exclusion sweep scans every certification-current row in the scope (~16,700
  on the production vault) and decides about almost all of them without calling
  anything; counting those would render three failures out of three calls as
  `3 of 16,700`.

Everything else follows from the same rule rather than needing its own clause:
an excluded note, a hash-mismatched note and a note left behind by a pause or a
budget stop all issue no provider call, so none of them moves the denominator.
One sentence with derived consequences is what lets the design, the
requirement, the tasks and the tests agree.

**"At the call site" means at issuance, not at the return** — and that is the
half the first implementation got wrong. Both loops read
`EmbedNoteResult.chunks_submitted` *after* `embed_note` returned, which is
correct for every path that returns and counts nothing at all for every path
that **raises after the provider call**. `certify_embedded` raises
`StaleCertification` when the row moved under the call, and a database error
can escape anywhere between the two: the call had been made, the provider's
time was spent, and neither `attempted` nor the tenant's chunk budget knew. A
tenant losing that race on every note issued provider calls for the whole
stage, every stage, and never became budget-exhaustible — #202's starvation
surviving inside the fix for it, and an `indexer_runs` row reading `2 of 0`.

So `embed_note` takes an `on_provider_call` callback and invokes it
immediately **before** the await, and `_ProviderCallAccounting` is what both
loops hand it: `issued()` records the attempt and debits the budget, exactly
once per note, on every subsequent path including the ones that never produce a
result. `reconcile()` is the backstop in the other direction — a return whose
call nothing announced is still counted — so a future provider-calling path
that forgets the callback under-reports nothing; `_counted` makes the pair
idempotent per note. And `budget.note_finished()` moved into a `finally`, so a
note that reached `embed_note` and then raised still counts as having reached a
note boundary; without that, `exhausted()`'s "at least one note completed"
guard could never be satisfied by exactly the notes burning the provider time.

A certification that matched no row is therefore an **attempt** (its call was
made) and still not a failure and not embedded — the same disposition it always
had, now with a truthful denominator.

**And the denominator is only rendered as a ratio when it is one.**
`record_failure` also catches what escapes *around* the call — a database error
loading the row, a rollback that itself failed, a byte read that raised after
the backlog selected the note — and those move `failures` without moving
`attempted`. Rendered as `N of M`, one such error on a pass that never reached
the provider reads `1 of 0`, and `of 0` says the pass made no calls: the
natural reading is that the counter is broken, and an operator who concludes
that stops trusting the number that would have told them about a real outage.
So `failure_summary` states the two as separate facts when the failures
outnumber the calls — `embed failures: 1 (0 provider call(s) issued)` — and
keeps the ratio otherwise, because that is the shape an outage produces and the
one the existing history is full of. The pass's own ERROR line is built from
the same property, so the log and the `error` column cannot disagree.

**The reconciliation sweep feeds the same accumulator.** It re-embeds
re-included notes and used to swallow their failures into its own
`except Exception` with nothing riding back to the pass — so a provider outage
during a pass whose *backlog was empty*, which is the steady state of a
fully-indexed vault where the sweep is the only thing making provider calls,
still wrote a clean run row. That is #201 surviving in the one code path a
narrower fix would not have touched. The sweep now takes the same
`EmbedPassResult` and calls the same `record_attempt` /
`record_failure_detail`.

**And it increments `embedded`, which it did not at first.** The sweep commits
its vectors through the same `certify_embedded` predicate the backlog uses, so
a note it re-embedded is a note the pass embedded. Leaving the counter alone
made `notes_embedded` under-report exactly the pass whose whole output was the
sweep's — the fully-indexed steady state again, from the other side: an
operator watching a healthy vault repair itself saw `notes_embedded = 0`. Like
the backlog's, the increment is after the per-note commit, so a certification
that rolled back is not reported as embedded.

The **#160 asymmetry is unchanged**: none of this flips the in-process
`_record_index_run` heartbeat. "Is the loop alive" and "did the work succeed"
are still different questions.

### The chunk cap is a declared degradation, and a capped note certifies

`chunk_text` had no bound. `MAX_NOTE_BYTES` is 10 MiB and `CHUNK_SIZE` is 512
tokens (~4 characters each), so one *legal* note is ~5,120 chunks — each of
them one sequential, 30 s-bounded provider call under `index_pass_lock`, with
no `LIMIT` on the backlog behind it. Re-editing one such note kept every later
tenant's new and edited notes out of `notes_metadata`, out of the tsvector
index and out of the embeddings indefinitely, visible only as missing
`indexer_runs` rows (#202).

`MAX_CHUNKS_PER_NOTE` (1,000, a module constant in `src/config.py` beside
`MAX_LINKS_PER_NOTE` — the same call the link cap made) bounds it, through
`chunk_text_bounded(content, *, chunk_size, overlap, max_chunks)` in the shape
#203 gave `extract_links_bounded`. `chunk_text` delegates to it, so "this note
produces no chunks" means the same thing at the embed path and at the exclusion
sweep's zero-chunk probe — and the probe now stops at the first chunk instead
of chunking a 10 MiB note to find out it is non-empty.

The cap is **declared in the same four places** #203 established for links:

- **first N in document order** — the head, so a capped note keeps the part a
  reader would call the note;
- **`notes_metadata.chunks_truncated`** (migration 023), written in the
  certifying transaction so the marker and the vectors it describes land or
  roll back together, and cleared by a later embed that fits under the cap, by
  the exclusion branch, and by a `CERTIFIED_EMPTY` — the last two because both
  leave the note with no vectors at all;
- **one ERROR line naming the path and the cap**;
- **`embedding_truncated: true` on every vector-search row for that note**,
  because the tail of the note is not semantically searchable at all and a
  result from its head reads as a result from the whole note.

Three clauses are load-bearing and a future reader will otherwise undo them:

- **A capped note is CERTIFIED, never held.** An uncertified note is
  re-selected by the backlog on every tick for ever — #127's permanent burn
  arriving by a new route. This narrows what "full coverage" means (it is now
  full coverage of the *bounded requested set*) and the requirement was
  modified to say so rather than quietly contradicted. Like a link-capped note,
  a chunk-capped note is **not a skip**: A.7a's claim is structural, and a
  deterministic truncation whose rows are exactly the rows derived does not
  falsify it.
- **The ERROR follows the commit.** Logging before it would leave a permanent
  ERROR in a bounded, process-lifetime buffer for a truncation that then rolled
  back on a `StaleCertification`, sending an operator after a note that was
  never stored that way.
- **The line can never name the note's true chunk count.** Obtaining it means
  the unbounded chunking the cap exists to prevent. `chunk_text_bounded`
  settles *whether* it capped by generating exactly one window past the cap and
  discarding it — which is also why a note landing on exactly `max_chunks` is
  complete and is not marked.

**Why a cap at all, given #127 removed the aggregate deadline.** #127 removed a
*time* budget that fired on healthy chunks; this is a *count* bound that
changes what is embedded, deterministically, and says so. A note the deadline
killed never certified and burned the same 300 s every tick for ever; a capped
note certifies once and is never re-selected while it is unchanged.

**`CHUNK_OVERLAP` must stay strictly below `CHUNK_SIZE`, and `Settings`
refuses otherwise.** The chunker steps by `max(char_size - char_overlap, 1)` —
#10's infinite-loop guard. At `CHUNK_OVERLAP == CHUNK_SIZE` that step collapses
to **one character**, so ~3 KB of prose produces ~3,000 chunks and every
ordinary note in the vault hits the cap: a configuration typo silently
truncating the embedding of the whole vault, with the cap's ERROR line firing
thousands of times. The guard turned a hang into a quiet catastrophe; it did
not make the configuration sane, so the model validator in `src/config.py`
rejects it at startup naming both values. The cap is a bound on a *note*, and
it only behaves like one while the step is a meaningful fraction of the chunk.

### The rotation cursor is persisted, and it fails open

`_active_user_ids()` had no `ORDER BY`, so its order was the planner's opinion
— stable enough in practice that the same tenant went first every cycle, and
unspecified enough that nothing could be asserted about it. It now orders by
`users.id`, which alone makes the order a fact; a rotation over an unspecified
order is not a rotation.

`_rotated_user_ids()` rotates that list to begin at the smallest id **strictly
greater** than the value stored under `indexer_state['embed_rotation_cursor']`,
wrapping. `_advance_rotation_cursor(uid)` writes it after each user's per-user
sequence finishes, success or failure, in its own short session opened by the
holder of `index_pass_lock` after the wrapped body's session has closed —
`_write_indexer_run`'s discipline, so one task never holds two pooled
connections.

- **It is used by `run_indexer_loop` only** — the startup pass and the periodic
  tick. `_reindex_background` and the keyword rebuild keep the unrotated list:
  an operator-triggered reindex is not the starvation vector, and letting a
  panel click move the periodic pass's rotation would make the schedule a
  function of who clicked what.
- **The cursor stores a user id, never a positional offset.** The active list
  changes when a user is added, deactivated or deleted, so an offset points
  somewhere else on the next cycle. "Resume after id 7" is well defined whether
  or not user 7 still exists, because "the smallest id strictly greater than 7"
  does not require it to — and an out-of-range value needs no special case
  either: it selects nothing and wraps to the first, which is the same outcome
  by the ordinary rule.
- **In-memory would have been a no-op.** In-process state resets on every
  restart and every deploy, and a deploy recreates the container — so the
  tenants at the tail of the order are exactly the ones a restart-truncated
  pass never reaches, and an in-memory cursor would reset precisely when it was
  about to pay off. It is persisted, and it is persisted beside the
  fingerprints because all three are single facts about the index as a whole.
- **A cursor the pass cannot use is logged once at WARNING and ignored, never
  fatal**, and this is the **opposite disposition** from the fingerprints'
  below. The value is text in a key/value table, so drift, a hand-edited row or
  a downgrade can make it non-numeric, negative or wider than the column it is
  compared against; `parse_rotation_cursor` returns `None` for every unusable
  spelling and never raises, and the pass starts at the first tenant in id
  order — a complete, correct pass, and precisely today's behaviour. A cursor
  is scheduling state whose worst consequence is an *order*; a fingerprint is a
  claim about what the stored rows **are**, and its worst consequence is a
  permanently wrong answer. Fail-closed belongs to the second and would be
  absurd on the first: a stray character in a bookkeeping row must not stop
  every tenant's indexing to protect nothing.

### The per-tenant budget is checked at a note boundary and nowhere else

`EmbedBudget` gives each tenant's **embed stage** a chunk allowance
(`EMBED_CHUNK_BUDGET_PER_USER` / `settings.embed_chunk_budget_per_user`, 5,000)
and a wall-clock allowance (`EMBED_TIME_BUDGET_SECONDS_PER_USER` /
`settings.embed_time_budget_seconds_per_user`, 300 — one
`INDEX_INTERVAL_SECONDS`); `0` disables either, and both at `0` disables the
machinery entirely. It is
consumed by the backlog loop and by the reconciliation sweep, since both call
the provider, and it is checked at exactly the two places `_is_paused()`
already sits.

- **It debits chunks *submitted*.** Every provider call debits what it sent,
  whatever it returned: a raise and a cardinality mismatch debit exactly as a
  success does. This is the same argument as the two chunk counts above, and
  the wall clock does not rescue the other choice, because an operator may set
  the time budget to `0` and keep only the chunk budget.
- **Never mid-note.** `embed_note` refuses partial certification, so a note
  abandoned between chunks is uncertified, re-selected next tick, and
  re-performs every provider call it already made — #127, exactly. Checking at
  the boundary means the overrun is at most one note, which the chunk cap has
  already bounded.
- **At least one note, always.** The check runs only after a note of that
  user's pass has completed, so a tenant whose very first note exceeds the
  whole budget still advances by one note per pass instead of zero for ever.
  Without this clause a small budget is a livelock.
- **Only when the pass serves more than one scope** (`_active_scope_count`, and
  `enforced` is `scopes > 1`). In single-user mode, and in a multi-user
  deployment with one active user, there is no other tenant to be fair to; a
  budget there would spread a first index of 2,577 notes over several
  five-minute-spaced passes for no benefit and would look like a stall. This
  clause is what keeps the default deployment's behaviour identical to today's.
  A *failed* scope count returns 1 and leaves the pass unbudgeted, which is the
  safe direction: a bookkeeping query that fails must not start stopping
  tenants short.
- **A stop is not a failure and writes nothing to `error`.** It is a deliberate
  decision, the same class of event as a pause, and writing it into
  `indexer_runs.error` would fire #201's own outage signal on a healthy server.
  It logs once at WARNING per user per pass, whichever stage reached it. The
  operator-visible signal for a tenant that is permanently over budget is the
  **dashboard's pending count**, which stays high across passes — a persistent
  backlog is a property of the index rather than of one pass, which is exactly
  what an operator needs to see.
- **The bound this buys, stated exactly.** Because the budget is evaluated only
  between notes, the delay one tenant can impose on the next is *the budget
  plus one note's embedding time*, and one note's embedding time is bounded by
  `MAX_CHUNKS_PER_NOTE` × the provider's per-call bound — 1,000 × 30 s ≈ **8.3
  hours** on a provider answering every call at the very edge of its timeout.
  That is a pathological-provider figure, not a steady-state one, and it is
  accepted (L4) rather than closed by an aggregate deadline, which is precisely
  the construct #127 removed and which would recreate the never-finishing note
  one size class up.
- **The fairness claim covers the embed stage only.** `index_vault` and
  `link_backfill_pass` run before `embed_vault` in each user's sequence and
  stay unbudgeted (L3). Each is a single transaction over a walk of the vault
  whose cost is bounded by the vault's size and the write-side caps rather than
  by an external provider's latency, and stopping one part-way means either
  committing a partial derive — which A.7a exists to forbid — or discarding the
  whole pass's work. The starvation #202 measured was the embed stage's; the
  scoping is recorded rather than implied.

## The settings fingerprints (#206, migration 023)

`note_embeddings` recorded nothing about the provider, model, chunk size or
overlap that produced it, and `content_tsvector` recorded nothing about
`FTS_CONFIGS`. The dimension guard reads the live column width from
`pg_attribute` — a **physical** fact about the table — so it catches a dump
restored into a differently configured deployment and cannot catch a
**same-dimension model swap**. bge-m3 for another 1024-dim model mixes two
vector spaces in one column permanently, makes cosine distance meaningless, and
every startup after it is clean. Both guards stay: they answer different
questions, and the fingerprint is the logical one.

`indexer_state` (migration 023) is a three-key `key`/`value` table holding
`embedding_fingerprint`, `fts_fingerprint` and `embed_rotation_cursor`, with a
`CHECK` closing the key set. **The CHECK is not tidiness**: a key that does not
exist reads as *absent*, and absent is the state that makes the startup guard
adopt rather than refuse — so one mistyped key would silently disable the guard
whose entire purpose is to prevent a permanent, undetectable corruption. Adding
a key is therefore a migration, which is correct, because every key here has a
startup or a scheduling consequence. **023 backfills nothing**: a fingerprint
derived at migration time would assert that the stored rows were produced by
the configuration the `.env` carries *now*, which is exactly the claim the
fingerprint exists to test.

Both values are canonical JSON — `json.dumps(obj, sort_keys=True,
separators=(",", ":"))` — built in `src/services/index_state.py`, a separate
module so `embeddings.py` and `indexer.py` can both import it without a cycle:

```
embedding_fingerprint() -> {"chunk_overlap":0,"chunk_size":512,"dimensions":1024,
                            "max_chunks_per_note":1000,"model":"bge-m3",
                            "provider":"ollama","v":1}
fts_fingerprint()       -> {"configs":["english"],"v":1}
```

- **`model` is the ACTIVE provider's**, resolved by `active_embedding_model()`
  through the same branch `get_provider()` takes. Reading the inactive
  provider's model while the provider is chosen somewhere else is the exact
  defect this guard exists to catch, so the selection lives in one function.
- **`max_chunks_per_note` is in it.** It changes what a note's stored vector
  set *is*: at cap N a long note holds N chunks and its tail is absent, and the
  same note at cap 2N would hold a different set. Lowering the cap leaves rows
  beyond the new bound; raising it leaves rows silently incomplete against the
  new policy that **nothing will ever re-select**, because their
  `embedded_content_hash` still matches. Including it makes a cap change a
  declared reset instead of a permanent, invisible under-embedding (L7).
- **`configs` is sorted**, so membership is compared and order is not.
  Index-time tsvectors are `||`-concatenated and query-time tsqueries are OR'd,
  and both operators are order-insensitive over lexeme sets, so
  `["english","norwegian"]` and `["norwegian","english"]` produce identical
  stored vectors; comparing them as ordered lists would refuse startup over a
  reordering that changed nothing.
- **Canonical JSON rather than a delimited string.** A model name may contain
  any character, so a delimiter would need an escaping rule that would then
  have to be specified, versioned and tested. JSON has one already, it parses
  on both sides so a mismatch can name **which field changed** rather than
  printing two opaque strings, and `sort_keys` with compact separators admits
  exactly one spelling per configuration — the property byte equality needs.
- **`v` (`FINGERPRINT_VERSION`) makes adding a field a deliberate act.** It
  changes every fingerprint, so the change that adds one must ship either a
  rewrite of the stored value or an instruction to reset.

**What is deliberately not in the embedding fingerprint (#355, #367).**
`EMBEDDING_QUERY_INSTRUCTION` — every stored vector is a document vector
embedded without it, so changing it invalidates nothing and must not refuse or
re-embed — and `CHUNKING_VERSION`, which is per note (see "Heading-aware
chunks"). Both are in the **retrieval fingerprint**, `retrieval_fingerprint()`:
the embedding fingerprint's fields plus `chunking_version` and
`query_instruction_sha256` (16 hex digits, null when empty). It is never
stored and never compared; startup logs it once (`Embedding retrieval: …`,
the digest, never the text) and the search-evaluation harness records it per
semantic arm, so two deployments that differ only in the instruction share a
stored fingerprint and are labelled apart. A model switch still changes the
stored fingerprint and takes the refuse-then-reset runbook.

### Comparison at startup: both fail closed

`_check_embedding_fingerprint()` and `_check_fts_fingerprint()` in
`src/main.py` share one body (`_check_settings_fingerprint`), which is what
makes "identical disposition" structural rather than a coincidence two
functions happen to preserve. They run immediately after
`_validate_fts_configs()` — deliberately, so a *misspelled* config name still
fails with that check's own message listing the configurations the database
has, rather than as an opaque fingerprint diff — and inside the sandbox-mode
short-circuit, so `MCP_SANDBOX_MODE` skips them like every other guard.

| stored | disposition |
| --- | --- |
| table absent | return, deferring to alembic — `state_table_exists` asks with `to_regclass`, because a `SELECT` against a missing relation aborts the transaction and the guard could then not go on to defer |
| `ABSENT` | **adopt**: write the current fingerprint, commit, WARNING that it was *assumed, not verified* |
| `MATCH` | proceed silently |
| `DIFFERS` | CRITICAL naming both fingerprints and the differing fields, pointing at `make reset-embeddings` / `make rebuild-tsvectors`, then `sys.exit(1)` |
| `UNREADABLE` — not JSON, JSON that is not an object, or a `v` this build does not know | the same refusal, saying the stored value could not be interpreted, and **writing nothing** |

- **Absence is adopted, not refused.** Refusing there would take every existing
  deployment down on upgrade over a configuration nobody changed. The cost is
  L8: the first startup after this change blesses whatever it finds, which is
  why the change had to be deployed with the embedding and FTS configuration
  unchanged.
- **Keyword vectors fail closed exactly as embeddings do.** A first draft let
  an FTS mismatch warn and serve, on the reasoning that a stale stemmer is
  *incomplete* rather than wrong. That reasoning does not survive contact with
  the failure: under `["english"]` the token `running` is stored as the lexeme
  `run`, and a query under `["simple"]` for `run` then **matches a note that
  does not contain the word `run`** — a false positive, indistinguishable from
  a real hit, handed to an agent that acts on it without a human ever seeing
  the query. That is this product's second-named expensive failure, not a
  recall shortfall. (Symmetrically, a query for `running` under `simple` misses
  the note entirely.) Changing `FTS_CONFIGS` is a rare operator action, the
  refusal names the one command that repairs it, and there is always a second
  exit — putting `FTS_CONFIGS` back clears the refusal immediately with no
  rebuild at all. That second exit is what distinguishes this from an outage.
- **An unreadable value refuses and is never rewritten.** A value this build
  cannot compare is one it cannot certify the rows against, and overwriting it
  with the current fingerprint would convert an unreadable claim into a
  confident false one. It is `clean_at_version`'s rule — an unknown stamped
  version counts as *differs* — in a new place.
- **Startup never rewrites a fingerprint it has just refused on.** Only the
  maintenance workflows write one after the initial adoption; a guard that can
  clear its own refusal is not a guard.
- **Endpoint URLs are excluded, deliberately, and that is L1.** `OLLAMA_URL`
  and `OPENAI_BASE_URL` are infrastructure: moving between `api.openai.com`, an
  Azure deployment and a compatible proxy usually serves the identical
  artifact, and including them would demand a full vault re-embed for a move
  that changed nothing about the vectors. The consequence is that the
  fingerprint records the **configuration, not the artifact**: `bge-m3` is a
  mutable Ollama tag (as is `qwen3-embedding:0.6b`), so `ollama pull` can replace the weights behind it and a
  second host can serve different weights under the same name. No value
  available to this process distinguishes those cases, and a probe would have
  to trust the endpoint it is checking. **The operator rule that stands in its
  place**, documented beside the model keys in `.env.example` and `README.md`:
  *a change of model artifact — re-pulling a tag, or repointing at a host
  serving different weights — requires `make reset-embeddings`, and nothing
  will detect it if you skip that.*

### A fingerprint write is not instrumentation

"Recording never fails a pass" governs the run history and the rotation cursor,
where a lost write costs an operator a view. A fingerprint is the claim a later
startup **refuses** on, so `set_state` has no internal `try`/`except` and every
fingerprint write lives inside its maintenance operation's own transaction. A
reset that wiped the column and then swallowed a failed record would leave the
stored value naming the **previous** configuration over rows about to be built
under the new one; a rebuild that rebuilt everything and lost its write would
refuse at every subsequent startup over a database that is actually correct.
Swallow-on-failure stays exactly where it was — `_write_indexer_run` and
`_advance_rotation_cursor`.

### The keyword fingerprint is written by a rebuild that proved coverage

`_rebuild_tsvectors_pinned` is **per owner**. Writing the global fingerprint
inside it would claim something a per-owner rebuild cannot establish — that
*every retained row* in `notes_metadata` was rebuilt. Two ordinary shapes
falsify it: user B's rebuild raising after user A's already wrote the
fingerprint, and a scope holding rows the driver never visits at all. Either
way the stored value certifies rows still on the previous configuration, and a
startup that now fails closed would pass while keyword search was exactly as
wrong as before.

So `rebuild_tsvectors_all_scopes(session)` — what `make rebuild-tsvectors`
runs, and beside startup's adoption the **only** writer of `fts_fingerprint`:

1. takes the generation lock **before it reads its first row**, so nothing can
   commit a keyword vector between its snapshot and its record;
2. enumerates the scopes as `SELECT DISTINCT user_id FROM notes_metadata` —
   every scope that **retains rows**, not `_active_user_ids()`;
3. rebuilds each scope through the existing per-owner rebuild, which already
   certifies every row it writes against owner, path and hash;
4. writes the fingerprint in **one transaction with all of them**.

**The per-owner rebuild returns a typed outcome, because `0` already meant two
things.** `RebuildOutcome` is `completed` with a row count, or carries a
`RebuildSkip` — `PROVENANCE_UNSETTLED`, `ROOT_UNPINNABLE`, `ROOT_QUARANTINED`.
A row count of `0` is both "this scope had nothing to do" and "this scope was
**skipped**", and a driver reading `0` as success would record a fingerprint
certifying a scope the rebuild deliberately declined to touch — the exact class
of false claim the coverage proof exists to remove, and invisible from the
outside. **Any retained scope whose outcome is not completed aborts the
driver** (`RebuildCoverageAborted`), names the scope and its reason, rolls every
scope rebuilt so far back, and records nothing.

- **An inactive owner with an assigned vault is rebuilt, not skipped.**
  `_active_user_ids()` and the vault-path cache are keyed to *active* users
  because that is whom the periodic pass serves; the coverage proof asks a
  different question — which rows **exist** — and an inactive user's rows are
  as retained, and as returnable by `keyword_search`, as anyone's.
  `_scope_vault_path` therefore reads `users.vault_path` directly, read-only,
  inside the driver, and pins it the way every other file-reading pass pins a
  root. Nothing about the active-user machinery is widened to do it. Only a
  scope with **no** assigned path, or one whose path cannot be pinned, is
  `ROOT_UNPINNABLE`.
- **NULL-owned retained rows abort under `MULTI_USER_MODE`** (L6). They cannot
  be rebuilt — `_vault_root(None)` refuses in that mode by design, and
  substituting `settings.vault_path` would read one tenant's notes under an
  unowned scope, a tenancy violation performed to satisfy a bookkeeping row.
  Nor may they be silently excluded from the coverage proof: they are retained
  rows `keyword_search` can still return. So the driver names them and their
  count and stops. In single-user mode the ownerless scope is the *only* scope
  and rebuilds normally.
- **All-or-nothing across scopes is a narrow, deliberate carve-out.** The
  standing rule is that the ancillary passes' provenance skip is *per user*, so
  one tenant's unsettled provenance does not block another's indexing. That
  rule is **modified**, not overridden: the carve-out applies only to the
  operator-invoked rebuild that records the fingerprint, it does not weaken the
  per-user gate (a skipped user still gets nothing written), and its reason is
  structural — a fingerprint is one row asserting something about *every*
  retained row, so "all scopes rebuilt" is not a fact that can be established
  one user at a time. The rule's purpose, one tenant not blocking another's
  **ongoing** indexing, is untouched, because this is a one-shot an operator
  ran rather than the loop that keeps the index fresh. The cost is L5, and the
  rebuild is already the cheap path — keyword index only, no provider calls,
  seconds for a few thousand notes.
- `_rebuild_tsvectors_single_scope_for_tests(session, user_id)` stays as the
  single-scope entry point and records **no** fingerprint, for the reason this
  whole subsection exists. It is private, and the name says who it is for —
  see the generation-lock section below.

## The index generation lock (#206)

A startup check is not enough, and the interleaving that defeats it is ordinary
rather than exotic. `make reset-embeddings` runs `docker compose run --rm` on
purpose (#142) so that it reads the edited `.env` and works whether the service
is up or down — and that last property is the hole:

```
old process: read fingerprint A == A, proceed
old process: get_embeddings_batch(note)          <- seconds to minutes
reset:       wipe the column, write fingerprint B, commit
old process: certify_embedded + insert vectors   <- old-model vectors, under B
```

The check and the act are separated by a network call, so the vectors that
interleaving stores are permanently wrong and every later startup is silent,
because the stored fingerprint already matches. The enforcement is therefore a
**transaction-scoped PostgreSQL advisory lock** on one fixed key,
`INDEX_GENERATION_LOCK_KEY` — `8029183045093649969`, the ASCII bytes
`omcpgen1`, **written out literally** in `src/services/index_state.py` and
deliberately never derived at runtime from a hash of a string, a version or a
table name. A key computed at runtime can differ between builds, and two
processes holding different keys are two processes holding no lock at all, with
a failure mode that is silent and permanent.

- **`pg_advisory_xact_lock`, never a session lock.** It releases at commit or
  rollback, so a crashed pass cannot strand it; a session lock leaked into a
  pooled connection would be held by whatever ran next.
- **Every maintenance operation that mutates the generation takes it first** —
  before its wipe, its rebuild or its fingerprint write:
  `scripts/reset_embeddings.py`, the panel's Danger-zone reset paths, and the
  rebuild driver.
- **Every transaction that writes a configuration-dependent derived row takes
  it too**, re-reads the relevant fingerprint under it, and refuses to write on
  a mismatch — certifying nothing, inserting nothing, deleting nothing, and
  leaving the row for a later pass, which is `StaleCertification`'s existing
  disposition. **Acquiring the lock without re-reading buys nothing**: the
  value may have changed while the caller waited for it.
- **`ABSENT` is not a mismatch** on any of these paths, and none of them writes
  a fingerprint. Nothing has been claimed about the stored rows, so there is
  nothing to contradict — and only the maintenance workflows and the startup
  adoption write, which is what stops a refusal from clearing itself.

### The ordering rule is a property of the transaction

> **A transaction that will write any configuration-dependent derived row
> acquires the generation lock and re-validates the fingerprint before its
> first row-locking mutation.**

Stated that way, not as "before the statement that needs the fingerprint",
because the second spelling produces a real deadlock. The incremental index
pass is **one transaction**, and it mutates `notes_metadata` long before it
reaches its tsvector write: the upsert of each changed note, the id-preserving
move UPDATE, the prune DELETE, the `note_links` delete-and-insert, and the
grammar-invalidation `UPDATE … SET embedded_content_hash = NULL` all take row
locks first. Taking the advisory lock at the tsvector write would give:

```
pass:    upsert notes_metadata rows          (holds row locks)
rebuild: pg_advisory_xact_lock               (holds advisory)
rebuild: rebuild those rows                  -> waits on the pass's row locks
pass:    pg_advisory_xact_lock at the write  -> waits on the rebuild's advisory
```

— a cycle the database resolves by killing one side. So the pass calls
`acquire_generation_lock_unbounded(session)` and `_assert_fts_generation_current(session)`
at the **head of `_index_vault_attempt`'s transaction** (one per attempt, #308 D3) — ahead of every lock it
takes, with only that helper's own `SET LOCAL statement_timeout` before it — and
anyone adding a mutation to that function must keep it below that line: the
requirement is to audit what the transaction touches, not to reason backwards
from the write that consumes the fingerprint. A mismatch raises
`GenerationMismatch` and the pass commits nothing, exactly as a non-poison floor
tsvector failure does, and retries next tick under whichever configuration is
then current. The abort is deliberately fatal to the pass rather than a skip: a
keyword vector is only ever rewritten when a note's `content_hash` changes, so
a row written under the previous `FTS_CONFIGS` would keep that vector for ever
behind a fingerprint claiming otherwise.

**Lock ordering is one direction everywhere** — the advisory lock before any
row or table lock, in every transaction that takes it — so it cannot close a
cycle with the row locks the pass and the panel already contend for. **Every
writer of `content_tsvector` takes it**, because the same check-then-act gap
exists one step removed on the keyword side: a rebuild can rebuild every
retained row under the new `FTS_CONFIGS` and record the fingerprint while an
old container's *incremental* pass writes `content_tsvector` for a changed note
under the previous one — and a keyword vector is only ever rewritten when a
note's `content_hash` changes, so that row would stay on the old configuration
for ever behind a fingerprint claiming otherwise. In the tree that is the
incremental pass (at the head of its transaction) and the per-owner rebuild
(through its driver, which takes the lock before its first read);
the single-scope entry point is **private and named for its only caller**,
`_rebuild_tsvectors_single_scope_for_tests`. It was `rebuild_tsvectors`, a
public export that commits keyword vectors without taking the lock and without
re-reading the fingerprint under it. It had no production caller, so nothing in
the tree was wrong — but "no caller today" is a fact about today, and a
plausible-looking public function that writes outside the interlock is an
invitation to add one. It survives at all because the tests hold its `int`
contract over a single scope (atomicity, the certified UPDATE predicate, the
provenance gate), and `tests/test_issue_206_verifier_gaps.py` fails if anything
under `src/` or `scripts/` calls it. Anything that does give it a caller must
take the lock at the head of that transaction — and should call the driver
instead.

### On the embed path the window exists only inside `embed_note`

`get_embeddings_batch` and `certify_embedded` are twenty lines apart in the
*same* function, and the caller in `indexer.py` sees only the result: there is
no point between them the indexer can reach. So the acquisition and the
re-read live in `embed_note` itself (`_generation_matches`), **after the
provider call and before the certification** — which is precisely the window
the spec already reserves, so no lock of any kind is ever held across a network
round trip. It is also before the first row lock that per-note transaction
takes (the certification *is* that lock), so here the head-of-transaction rule
and the after-the-provider-call rule agree rather than conflict. Both callers —
the backlog loop and the reconciliation sweep — inherit it, and a mismatch
returns `GENERATION_MISMATCH`: nothing certified, nothing written, not counted
as embedded and **not counted as a failure** (nothing went wrong with the
provider), logged at ERROR. It is an *attempt*, because a provider call was
issued — the `attempted` rule applying unchanged rather than gaining an
exception.

**Discovery SELECTs end their transaction before provider work.** A plain
SELECT takes a table lock even though it takes no row lock. The reconciliation
query's `EXISTS` reads `note_embeddings` and holds `AccessShareLock`; a reset
then takes the generation advisory lock and waits for `AccessExclusiveLock`
while dropping the HNSW index. If the provider returns while that discovery
transaction remains open, certification waits for the reset's advisory lock,
closing a cycle that PostgreSQL breaks by aborting one operation.

The backlog enumeration, reconciliation enumeration, and both per-note ORM
lookups therefore commit their read-only transactions before provider I/O.
The immutable SQL rows retain the verified hash/path snapshots; the session's
`expire_on_commit=False` keeps the loaded note attached and writable for the
later chunk-truncation update. These commits certify nothing. After the
provider returns, `embed_note` opens the certification transaction by taking
the generation lock and re-reading the fingerprint, then uses the same
conditional hash/path certification. A reset can complete during provider
work, and old output is refused without deadlocking or overwriting that reset.
The regression runs the actual reset driver's DROP INDEX, ALTER TABLE and index
recreation, rather than substituting a fingerprint UPDATE that takes no
conflicting table lock.

**An absent `indexer_state` table is checked separately from an absent row.**
`_generation_matches` probes with `state_table_exists` (`to_regclass`) before
reading the fingerprint, so a missing-relation SELECT cannot abort the
transaction after the provider call. Absence proceeds, matching the startup
guard's `ABSENT` disposition. This only handles the missing state table;
it does not certify an unmigrated schema as operational. For example, a
complete revision-022 schema lacks `notes_metadata.chunks_truncated`, which
the backlog query still requires. The tests use an otherwise usable session
double with the state table absent.

**The exclusion branch is exempt, and the exemption is argued rather than
assumed.** It makes no provider call, writes no vector, and stamps a row to
record that an *excluded* note has been dealt with — a claim that is true under
any model, because the correct vector set for an excluded note is the empty
one. It has nothing a generation change can invalidate, so it keeps its
existing `certify_embedded` predicate and its existing per-note commit. Both
branches carry a comment saying so.

**The per-stage fingerprint re-read is a cheap early exit, not the guarantee.**
`_embed_vault_pinned` reads the embedding fingerprint once per user stage
(`_embedding_generation_current`) and, on a mismatch, returns an empty
`EmbedPassResult` — nothing attempted, nothing recorded, no failure — so an old
container abandons the stage within one tick instead of grinding through a
backlog whose every certification the lock will refuse. `ABSENT` proceeds here
too, since a database with no recorded fingerprint makes no claim the stage
could contradict. The lock is what makes the guarantee; the re-read is what
makes it cheap.

### Maintenance waits for an in-flight pass, and that is correct (L5b)

The pass holds the generation lock for the duration of its transaction — the
mutation phase since #278 moved the walk ahead of it (D9), minutes on a large
vault before that — so `make reset-embeddings` and
`make rebuild-tsvectors` **wait** for an in-flight pass instead of interleaving
with it. That is the behaviour we want: a reset must not land mid-pass. The
maintenance paths therefore deliberately do **not** set a short `lock_timeout`
to defeat it.

**And `lock_timeout` was never the only way to defeat it.** `src/database.py`
sets `statement_timeout` to 60 s in the engine's `server_settings`, and
`pg_advisory_xact_lock` is a statement like any other: a wait longer than a
minute is cancelled with a `QueryCanceledError`. Since the pass holds the lock
for minutes, the plain acquisition did not *wait* for it at all — it aborted,
and the operator saw a query-cancelled error that reads as a broken command
rather than as a busy index. An earlier revision of this note argued that the
raise had to come *after* the acquisition, "because a `SET LOCAL` ahead of it
would put a statement before the lock and break the ordering rule". That was
wrong, and it is the reasoning the fix corrects: **the ordering rule is about
row and table locks**, and a `SET LOCAL` takes neither — it is a
session-variable assignment the lock graph cannot see. So every path whose
contract is "it waits" calls `acquire_generation_lock_unbounded`
(`index_state.py`), which lifts `statement_timeout` for the acquisition alone
and puts it back the moment the lock is held — `SET LOCAL statement_timeout =
DEFAULT`, which resets to the *session* default, i.e. the value the engine
delivered in the connection's startup packet, so nothing has to know what that
value is in order to restore the right one. The callers are the two
maintenance commands, both panel Danger-zone resets, and the incremental pass
itself. `scripts/reset_embeddings.py` then raises `statement_timeout` to `5min`
over its destructive DDL, which is the bound those statements were always meant
to run under.

The pass is on that list for the symmetric reason. Its failure direction was
safe — a cancelled acquisition aborts the pass, which commits nothing and
retries next tick — but "waits" is the documented contract on both sides of
this lock, and a pass that abandons every tick for the duration of a long
rebuild writes an `indexer_runs` error row per tick about a database that is
merely busy. `embed_note`'s per-note acquisition keeps the plain, capped form
deliberately: that transaction must not sit on a lock for minutes, and its
`GENERATION_MISMATCH`/retry disposition is already the right answer there.

**The runbook, and why it inverts the old advice.** For any change to the
embedding provider, model, dimensions, chunk size, chunk overlap or the chunk
cap: edit `.env` → `make deploy` (the new image refuses at the fingerprint or
dimension guard and stays down, embedding nothing) → `make reset-embeddings`
while it is down → restart. The pre-fingerprint advice told operators to reset
*before* recreating; that ordering was safe only because nothing then depended
on a stored claim. For `FTS_CONFIGS`: edit `.env` → `make deploy` → the new
container refuses at the keyword fingerprint guard → `make rebuild-tsvectors`,
which rebuilds every scope holding rows and writes the fingerprint only if
every one of them completed → restart. **The lock is what makes an operator who
ignores the runbook lose time rather than correctness.**

*One key, not two.* The two subsystems guard one fact — which configuration the
derived rows were built under — and a single key makes the ordering rule
trivially total. The cost is that an embed certification and a tsvector write
serialise against each other across processes; within a process
`index_pass_lock` already did, and across processes serialising them is the
point.

*Rejected — have the rebuild refuse while an old writer could run.* There is no
way to ask that question: "an old writer" is another container the database
cannot enumerate, and a heuristic over `pg_stat_activity` would be a guess
whose failure direction is silent, permanent staleness.

## What this change does not do (#200, #201, #202, #206)

Every residual is listed here, so none of them is discovered later as a defect.

- **L1 — a model artifact can change under an unchanged name.** Endpoint
  identity is excluded from the fingerprint, so re-pulling a mutable tag or
  repointing at a host serving different weights mixes vector spaces
  undetected. **This is the one an operator can trip with no warning of any
  kind**, because nothing available to the process can see it: the recourse is
  the documented operator rule at the model keys — a change of model artifact
  requires `make reset-embeddings`.
- **L2 — an edit the scan has not yet committed is served as fresh.** The
  staleness signal is derived from `notes_metadata`, so it reports what the
  index knows. Bounded by `INDEX_INTERVAL_SECONDS` plus the pass in flight; see
  [search.md](search.md).
- **L3 — the scan and the one-shot link backfill are unbudgeted.** A tenant
  with an enormous vault still delays the next tenant through those stages.
  Each is a single transaction over a vault walk, so budgeting one means
  committing a partial derive (A.7a forbids it) or discarding the pass's work.
- **L4 — the cross-tenant delay is the budget plus one note's embedding time**,
  ~8.3 h arithmetic worst case on a provider answering at its timeout. The only
  tighter bound is an aggregate deadline, which is what #127 removed.
- **L5 — a multi-tenant keyword rebuild is all-or-nothing**, and a scope that
  cannot be rebuilt blocks the fingerprint and therefore, with FTS failing
  closed, blocks startup after an `FTS_CONFIGS` change. Reachable by an
  *unassigned* user's leftover rows, a tenant still in re-derive mode, a
  quarantined root, or ownerless rows under multi-user mode — **not** by an
  inactive-but-assigned user, whose scope the driver resolves and rebuilds.
  Recourses: settle the scope, delete or reassign the rows, or revert
  `FTS_CONFIGS`.
- **L5b — the incremental pass holds the generation lock for its whole
  transaction**, so the maintenance commands wait for it. Waiting is the
  correct behaviour and the maintenance paths do not defeat it. Since #278
  the walk runs *before* that transaction (D9), so the wait is the mutation
  phase — seconds — rather than minutes on a large vault.
- **L6 — NULL-owned `notes_metadata` rows abort the rebuild** while
  `MULTI_USER_MODE` is on. Delete or reassign them.
- **L7 — raising `MAX_CHUNKS_PER_NOTE` forces a full re-embed**, although it
  only widens coverage. A comparison rule that knew which direction was safe
  would have to reason about every field jointly: a larger cap with a smaller
  chunk size is not a widening.
- **L8 — the first startup after this change adopts whatever is configured.**
  There is no prior evidence to compare against, and refusing would take every
  existing deployment down on upgrade. It shipped with the embedding and FTS
  configuration unchanged, for that reason.
- **L9 — a capped note's tail is not semantically searchable at all.** That is
  what the cap is; the note stays fully keyword-searchable, and the truncation
  is marked on the row, in every vector result and on the dashboard.
- ~~**L10 — `semantic_search` still hydrates every candidate's full vector** to
  recompute a similarity the query already returned as `distance`. Pre-existing
  and unrelated to these four findings; filed as a follow-up rather than
  widened into a change that already touches both read paths.~~ **Resolved by
  #280** (performance-2026-09, D7): `semantic_search` projects its columns and
  reports `similarity = 1 − distance`; no stored vector is fetched. See "Read
  paths project what they render" in [search](search.md).

## Re-deriving after a grammar change (#150)

`clean_for_embedding` no longer carries its own fence regexes. It consumes the
shared recognizer in `src/services/links.py` — the `code-masking` capability,
grammar written out in
[vault tools](vault-tools.md#the-fence-grammar-every-consumer-shares-150) — in
`BODY` context, because what it is handed is a note's post-frontmatter body.
Its private pair (LF-only, column-zero, exact-length closer) disagreed with the
masker heading resolution uses, so an indented or longer-closed block was
embedded as prose while the same block was invisible to `read_note(section=…)`.

**A grammar change moves no bytes, so `content_hash` cannot see it.** Links,
tags and vectors are all derived through that recognizer, and re-derivation is
gated on the hash of the note's bytes — which is unchanged. Ship a widened
grammar with nothing else and every unchanged note keeps answering from link
rows and vectors built under the old one, permanently: the scan skips it, the
embed backlog's `embedded_content_hash != content_hash` predicate is false, and
nothing else ever revisits it.

`notes_metadata.extraction_version` (SMALLINT NOT NULL DEFAULT 0, migration
018) is the marker, and `CURRENT_EXTRACTION_VERSION` in
`src/services/indexer.py` is what it is compared against. **Bump that constant
in the same commit as any change to the fence grammar.** A grammar change
without a bump is the silent-staleness bug above; a bump without a grammar
change costs one no-op pass.

- **A stale marker makes a note changed for the whole pass** — parsed,
  re-tagged, re-linked, re-tsvectored, upserted, and stamped. The stamp goes in
  the same statement as the state it certifies, inside the pass's one
  transaction, so a pass that dies part way through commits neither: a stale
  marker never survives beside re-derived rows, and a current marker never
  survives beside stale ones. Retry is simply the next tick.
- **Embedding invalidation is scoped, not blanket.** Re-embedding 2,577 notes
  to fix a grammar that affects a handful is the failure mode the marker exists
  to avoid. The pass compares what the row's **stamped** version would have
  embedded for that note's body against what the **current** one embeds, and
  clears `embedded_content_hash` only when the two differ. It only ever clears,
  so it can never suppress an invalidation another rule mandates — a content
  change, a `file_path` change, a provider change, the exclusion reconciliation
  sweep above.
- **The comparison is over cleaned OUTPUT, never over recognised spans**, and
  that is not a stylistic preference. v0's cleaner applied its two regexes
  **sequentially**, so the first substitution changed the text the second
  matched against and the two patterns' `$`-anchored spans could overlap. Span
  equality is therefore neither necessary nor sufficient for embedded-text
  equality, in both directions, with real inputs:
  `"~~~\ncode\n~~~\n` ``` `\n# H\ncode\n` ``` `\n[[X]]\n"` has identical spans
  and different cleaned text (span comparison would certify a stale vector),
  and ``` "```\n~~~\ncode\n~~~\n```" ``` has different spans and identical
  cleaned text (span comparison would re-embed for nothing). Both are pinned in
  `tests/test_clean_for_embedding.py`.
- **Per-version frozen cleaners**, `_EXTRACTION_CLEANERS` in
  `src/services/embeddings.py`, reached through `clean_at_version`. Version 0
  is `_v0_clean` — the two pre-#150 regexes, in the order the old cleaner
  applied them, copied verbatim; do not "simplify" it into one pass. Each entry
  stays while any row is stamped with it and is removable once none is. Only
  the *embedding* cleaner needs a frozen history, because links and tags are
  re-derived unconditionally on a stale marker. An unknown stamped version (a
  build downgraded past a bump) counts as *differs*: a row whose grammar this
  build cannot reproduce must be re-embedded rather than certified against a
  comparison that was never made.
- **`content_hash` is never nulled and never sentinelled.** It is `NOT NULL`,
  and it is the move detector's key: a sentinel would make an external rename
  landing between the migration and the pass look like delete-plus-insert,
  which destroys the row and cascade-deletes its `note_embeddings`. A re-embed
  of the whole note, to fix a marker. So the marker lives beside the hash, and
  move detection keeps working throughout the remediation window.
- **The id-preserving move branch re-derives and stamps in its own
  transaction.** It is the one writer that touches a note during the
  remediation window, so deferring to "the ordinary branch will pick it up next
  tick" left a moved note carrying old-grammar tags for a whole pass — the
  next-pass refresh promise, broken by a rename. It therefore binds `tags` from
  the entry the scan already parsed under the current grammar (links come free:
  `moved_new_paths` feeds `_update_links_for_changed`) and stamps
  `extraction_version` in the same UPDATE. The marker never outruns the
  derivation, because both are one statement. `embedded_content_hash = NULL`
  there is unconditional and unrelated: it is #127's path-change invalidation.

### The transition window: two controls (#150)

Between "018 has run" and "the re-derivation pass has finished", derived state
is a mix of the two grammars. Reads degrade gracefully — a stale link row or
tag is wrong in the way it was wrong yesterday — but one **write** path reads
derived state and mutates notes from it, and that one is closed:

**`move_note(rewrite_links=True)` refuses while any row in the caller's owner
scope carries a stale marker.** Its rewrite-source inventory is `note_links`,
so it is only as good as the grammar that built it. Under v0 a note like
`` ```code```\n[[Target]]\n``` `` had its `[[Target]]` masked as code and
produced no row at all; v1 reads the same bytes as prose. Move `Target.md` with
`rewrite_links=True` before the pass reaches that note and the move succeeds,
reports success, and silently strands the link — the exact class of failure the
rest of this tool's preflight exists to prevent. So the preflight adds one
`LIMIT 1` query (`_stale_extraction_error` in `src/mcp_server/tools.py`) before
the rename. It is **owner-scoped**: another user's unfinished pass says nothing
about this caller's rows, and refusing on it would wedge every account behind
one idle vault. The refusal names the first pending note and clears itself when
the pass completes; `rewrite_links=False` is untouched and is the way through.

`edit_note(section=…)` needs no such control: it resolves headings from the
note's own bytes, never from `note_links`.

### Version 2 is a LINK-grammar bump (#203), and it re-embeds nothing

The rule above generalises, and version 2 is the case that showed it: **bump
the constant in the same commit as any change to the fence grammar *or the link
grammar*.** Both are invisible to `content_hash` for exactly the same reason —
the bytes on disk do not move — and both leave derived state stale in exactly
the same way. The marker is the mechanism the index already has for this; there
is no second one, and there should not be.

Version 2 ships the linear, bounded wikilink and markdown-link grammars, so
every note's `note_links` rows have to be re-derived once. The **fence** grammar
did not change, so version 2's entry in `_EXTRACTION_CLEANERS` is version 1's
function under a new key. That is not redundancy: it is what makes
`_grammar_changed_the_embedding_text` compare equal for every v1-stamped row, so
the pass that re-extracts links and tags for the whole vault makes **no embedding
call on account of the bump**. The cost is one long link-and-tag pass, not a
re-embed of 2,577 notes. `move_note(rewrite_links=True)` is refused for that
user until the pass completes, per the existing requirement — which is the
correct disposition for a grammar change, since the rewrite planner and the
extractor must agree about what a link is.

### Version 3 rejects targets invented by code masking (#218)

Masking inline code can manufacture a target: `` [[`x`Old]] `` used to become a
link to `Old` after its masked prefix was stripped. Extraction now compares
each raw wikilink target capture or markdown href span against the same
code-point offsets in the original body, before stripping, decoding or cap
accounting. A changed deciding span is omitted. Code confined to a label,
alias or anchor does not change the target and remains extractable; the
existing `link_text` representation and scanner grammar are unchanged.

Rejected candidates neither consume `MAX_LINKS_PER_NOTE` nor set truncation.
Version 3 shares version 2's embedding cleaner, so the existing atomic stale
version pass repairs unchanged notes' links and stamps version 3 while
preserving their content hashes and embedding certification. No migration or
embedding reset is needed. Deployment costs one re-derivation pass; the
existing owner-scoped `move_note(rewrite_links=True)` refusal lasts until that
scope's markers are current. The version-2 row repair and unchanged vectors
are pinned against PostgreSQL in
`tests/integration/test_issue_150_extraction_version_pg.py`.

### Version 4 adds task extraction (#350)

Task rows are new derived state, so every existing note has to be parsed once
to gain them; `content_hash` cannot see that, so the marker moves. The fence
and link grammars did not change, and version 4's cleaner is version 3's
(`_EXTRACTION_CLEANERS[4] = clean_for_embedding`), so
`_grammar_changed_the_embedding_text` is False for every v3 row and **nothing
is re-embedded**: the cost is one re-derive pass (tags, links, keyword vector,
tasks), the same as the v2 and v3 bumps. `TASKS_SINCE_EXTRACTION_VERSION = 4`
in `src/services/tasks.py` is what `list_tasks` compares against for its
not-yet-scanned count. During the window `move_note(rewrite_links=True)`
refuses with `index_not_ready`, as after every bump. A bare redeploy of the
v3 image (L8) re-extracts every note, and — having no version-4 cleaner —
clears every note's embedding certification; its embed pass then re-chunks
every note with full vector reuse (#281) and no provider calls. It never
reads or writes `note_tasks`, and the cascade still holds. Rolling forward
again is one more re-derive.

### Version 5 adds task ids (#428)

The task tools need more per task than version 4 stored, and `content_hash`
cannot see that, so the marker moves again. Version 5 derives, per task:

- the id key over the uncut text, with its ordinal and count (`task_key`,
  `key_ordinal`, `key_count`);
- the duplicate-detection key (`description_key`) and the casefolded text
  (`text_fold`);
- the hierarchical tag prefixes (`tag_prefixes`);
- the plugin-parsed recurrence rule (`recurrence`, cut at 256 characters with
  `recurrence_cut`);
- the created and cancelled dates (`➕`, `❌`);
- the context run: at most 8 lines of at most 160 characters each, 600 in
  total (`context`, `context_cut`).

Migration 039 adds those columns nullable, so existing rows read NULL until
re-derived. The pass and the refresh always write all of them, and
`ck_note_tasks_key_shape` keeps the key triple all NULL, or all set with
`1 ≤ key_ordinal ≤ key_count`. The checkbox grammar and the #350 caps did not
change.

`_EXTRACTION_CLEANERS[5] = clean_for_embedding`, so **nothing is
re-embedded**: the cost is one re-derive pass, the same as the version 2–4
bumps. Every row's NULL `tasks_source_hash` also makes it task-dirty until
then (R3 above), so the stat shortcut cannot skip it either.

- **Ids render from the row, not the note's version.** A row whose `task_key`
  is populated renders its id even in a note still stamped 4 (a write-time
  refresh wrote it). A row with a NULL key renders `id pending`, and the header
  counts such rows as `task ids pending: N tasks`, even at 0.
  `TASK_IDS_SINCE_EXTRACTION_VERSION = 5` in `src/services/tasks.py` is kept
  only for the operator's backfill progress; no listing decision reads it.
  The write tools work on any task meanwhile, because resolution re-derives
  from the bytes.
- During the window, `move_note(rewrite_links=True)` refuses with
  `index_not_ready`, as after every bump, and `list_tasks`' `text` and
  `recurring` filters fall back on rows not yet derived and say so.
- **Rollback is roll-forward** (#350 L8's mechanism). A version-4 image
  re-extracts every note (`5 != 4`) and never reads or writes the new columns;
  its inserts leave them NULL, which the CHECK admits. Having no version-5
  cleaner, it also clears every note's embedding certification, and its embed
  pass then re-chunks every note with full vector reuse (#281) and no provider
  calls. Rolling forward again is one more re-derive.

### The frozen v0 cleaner is a line scanner with the regexes as its oracle

`_v0_clean` must keep producing byte-identical output forever — the
`extraction_version` comparison above and the rollback recipe below both depend
on it — and it was quadratic in the number of unclosed fence openers, because
each `.*?` walked to end of input before the attempt failed and `^` retried at
the next line. A note of ```` ```x\n ```` repeated is ordinary, in-cap input,
and this ran on the event loop inside the indexer.

It is now a line scanner (`_v0_sub_fences`), and the **original regexes live in
`tests/test_asvs_v0_cleaner.py` as the differential test's oracle** — the test
is the proof of equivalence, not the comment. Two clauses are worth repeating
here because they are the opposite of the v1 fence grammar and a future reader
will otherwise "fix" them:

- **Split on `\n` only.** Never `str.splitlines()` (which breaks on `\v`,
  `\f`, `\x1c`, ` `, …) and never the shared recognizer's `_LINE_BREAK_RE`
  (which treats a lone `\r` as a terminator). Under `re.MULTILINE` a lone `\r`
  is an ordinary character, so it must stay one here.
- **A closer's trailing run is `\s` under Unicode semantics.** ```` ```\xa0 ````
  and ```` ```\x0b ```` *do* close a v0 block — where the v1 grammar admits
  only U+0020 and U+0009.

### Rollback is roll-forward, and the plan says so

**A bare redeploy of the previous image does NOT restore derived state.** Old
code ignores `extraction_version` and skips unchanged notes by `content_hash`,
so links, tags and vectors stay derived under the new grammar indefinitely —
the same silent staleness, pointing the other way.

The rollback procedure is:

1. revert the grammar commits on a branch;
2. **bump `CURRENT_EXTRACTION_VERSION`** in that build (to the next unused
   number — 2 and 3 are taken by the link-grammar bumps above) and
   keep the versioned mechanism and the frozen per-version registry — the
   registry is what lets the pass compare each row's stamped grammar against
   the restored one;
3. deploy.

The owner-scoped re-derivation pass then rebuilds every note's links and tags,
and (span-diff-scoped, direction-aware) its embeddings, under the restored
grammar, without touching `content_hash`. Comparing legacy-to-legacy instead —
which is what a registry without the frozen v1 entry would do — would certify
the stale vectors for ever.

## Change feed (#351)

`get_changes` reads `note_events`, the durable record of what changed in a
scope. The index pass is one of its two writers; the full contract is in
`openspec/changes/archive/2026-10-30-change-feed/design.md` and
`src/services/change_feed.py`.

**`content_changed_at` is stamped in exactly one statement.** The batch
upsert's `ON CONFLICT … SET content_changed_at = CASE WHEN
notes_metadata.content_hash IS DISTINCT FROM excluded.content_hash THEN now()
ELSE notes_metadata.content_changed_at END`; an inserted row takes the file's
mtime. The comparison sits in the statement that overwrites the hash, so the
stamp cannot drift from it, and a touch, a stat refresh, a stale-marker or
re-derive re-upsert with the same hash, either move path, the keyword-vector
writers and the link backfill never name the column (a guard test pins it).
`now()` and not the new mtime, because a sync client that preserves mtime
would otherwise stamp a real edit in the past. The cost is a lag of one tick
(and up to `INDEX_FULL_HASH_INTERVAL_HOURS` for an edit that kept all four
stat fields, perf-L3).

**Events are collected from the pass's own classification** —
`existing`, `to_upsert`, the committed moves and the final `deleted_paths`,
none of which a derivation stage mutates — and appended as the attempt's
**final statement before `session.commit()`**, after the keyword vectors,
links, tasks and the re-derive tail with its stamp. Any later stage goes
above that block, so a `PoisonNote` it raises restarts the attempt before an
event exists; a rolled-back attempt leaves none. `created` is "first seen at
this path"; `modified` is exactly the rows whose stamp moved; `deleted`
covers every row the pass removes, with `reason=removed`, `not_indexable`
(present but undecodable) or `quarantined`; a present-but-undecodable path
with no row is one `created reason=not_indexable`, once. Protected (#309)
and C5-deferred rows get nothing — this pass does not change them. A path not
indexable by its *name* (not UTF-8, over the cap) cannot be stored in a feed
row and has no event.

**Suppression is read under the feed lock.** The pass drops its own line when
the latest event at the path (by `path` or `from_path`, highest seq) is an
MCP event describing the same state: the same canonical hash for a content
event (or both NULL with `not_indexable`), the same reason for a deletion,
and for a move the same pair **and** that MCP move latest at both endpoints.
`read_note_at` reads bytes and derives its text through
`note_hash.canonical_note_text_strict`, so the stored `content_hash` *is*
`canonical_note_hash(file bytes)`, the function every tool event uses — a
CRLF or NUL note hashes the same on both sides (parity test:
`tests/test_note_hash.py`).

**Baseline, discard, overflow.** A scope with no rows at the attempt's start
records one `reset` (only when the pass writes rows, so an empty vault's
ticks record nothing), never a creation per note. A provenance discard
deletes the scope's events in the discard's transaction, raises
`note_event_scopes.pruned_through_seq` to `last_seq` (an old cursor reads
`history_truncated`) and appends `reset`. A pass itemises at most
`CHANGE_FEED_MAX_EVENTS_PER_PASS` events per scope — moves, deletions,
creations, modifications, path order within each — and the rest is one
`gap pass_overflow` line.

**The feed never fails a pass.** The append runs in a savepoint under
`lock_timeout = CHANGE_FEED_LOCK_TIMEOUT_MS`. On any failure the savepoint
rolls back and the pass inserts one `note_event_gaps` row in its own
transaction — a plain INSERT of a new row, which waits on nothing — so the
row changes and the record of what was not itemised commit together; the
scope's next successful append turns the gap rows into one `gap
write_failed` line ahead of its own. No in-process state is the only record
of a lost event, and no `indexer_health` counter moves.

**The lock-order exception.** The feed lock (`pg_advisory_xact_lock(
NOTE_EVENTS_LOCK_NS, user_id or 0)`, held to commit) is the **last** lock a
pass or tool transaction takes; after it come only rows nobody else can hold
(the scope row, new event rows, this scope's gap rows). That inverts
`embeddings.py`'s "advisory before any row lock" on purpose: it is what makes
seq order commit order, and the tables carry no foreign key, so nothing after
it waits on `users`. Retention (`change_feed.prune`) runs in the tick's
`finally` after `cleanup_expired_tokens`, separately guarded, never inside a
pass. Its age cut is the **prefix** ending just before the oldest unexpired
event — `occurred_at` is a transaction's start and not monotone in seq, so
"every event older than the cutoff" could hit an unexpired one with a lower
seq — which keeps `pruned_through_seq` a true watermark. A discard also
drops the scope's gap rows, so a previous root's `write_failed` gap never
reaches the new root's feed.
