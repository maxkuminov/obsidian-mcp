# Obsidian MCP Server

Self-hosted MCP server exposing an Obsidian vault (~2,577 markdown files) via semantic search, full-text search, and agentic exploration.

## Stack
- Python 3.12 / FastAPI / uvicorn
- SQLAlchemy async + asyncpg + pgvector
- MCP Python SDK (Streamable HTTP)
- PostgreSQL 16 with pgvector (shared instance — see `.env`)
- Embedding provider abstraction (`src/services/embeddings.py`):
  - `OllamaProvider` — bge-m3 by default, set `OLLAMA_URL` in `.env`
  - `OpenAIProvider` — `text-embedding-3-{small,large}` over httpx, supports
    Azure OpenAI / OpenAI-compatible base URLs
  - `TeiProvider` — Hugging Face Text Embeddings Inference native `/embed`
    API, set `TEI_URL` (use `openai` for TEI's `/v1/embeddings` route)
- Jinja2 control panel; Chart.js vendored under
  `src/control_panel/static/vendor/`, no CDN, hand-written CSS, **nonce-based
  CSP** (`PANEL_CSP`) — see [control panel](docs/architecture/control-panel.md).

## Project Layout
- `src/main.py` — FastAPI app, lifespan, MCP mount
- `src/config.py` — pydantic-settings
- `src/database.py` — async SQLAlchemy engine/session
- `src/models/db.py` — ORM models (api_keys, usage_logs, notes_metadata, note_embeddings, note_links, indexer_runs, transfer_tokens, oauth_clients/codes/tokens)
- `src/mcp_server/` — MCP server, tools, auth middleware
- `src/services/` — vault ops, search, embeddings, indexer, transfer, anchored FS
- `src/transfer/` — public `/transfer/*` capability-redemption routes
- `src/api/` — control panel REST endpoints
- `src/control_panel/` — Jinja2 templates + static assets
- `alembic/` — database migrations

## Infrastructure
- Container: `obsidian-mcp`, listens on `:8000`
- Traefik routes: hostname driven by `MCP_HOSTNAME` in `.env`
  - Panel routes: OAuth protected via `chain-oauth@file`
  - MCP routes (`/mcp/*`): API key auth at app level
  - Transfer routes (`/transfer/*`): same router as `/mcp` (no OAuth chain);
    capability-token auth at app level
- Registry: `localhost:5000` (or change in `Makefile`)
- Production deploy: merge to `main` → CI → `image` workflow (GHCR, tag
  `main-<sha>-<run_number>`) → Flux image automation on the homelab k3s
  (maxkuminov/infra `docs/homelab-image-automation.md`). Until the app is cut
  over there, a digest-bump PR in maxkuminov/infra. Docs-only merges build
  nothing.
- Release tag (`v*`, cut at a PR's merge commit) → `registry-publish`
  workflow: retags the `sha-` image CI proved as `ghcr.io/maxkuminov/obsidian-mcp:<tag>`
  (no rebuild) and publishes `server.json` to the official MCP Registry via
  GitHub OIDC. Not a deploy; the GHCR package must be public for the
  registry's OCI validation (owner setting).
- `make deploy` (build → scan → push → backup → migrate → recreate) is the
  compose path, not production.

## Public repo — host paths live outside the tree
This repo is published on GitHub. Anything host-specific (paths, secrets,
hostnames) must stay out of tracked files. The mechanism:
- `Makefile.local` (gitignored) overrides `DEPLOY_DIR` and `DATA_DIR`. On
  the production host both point at `/storage/docker/data/obsidian-mcp/`,
  which holds the real `docker-compose.yml`, `.env`, and `backups/`.
- The compose project that owns the running container is rooted at
  `$(DEPLOY_DIR)`, not the repo. Always invoke `make` from the repo so
  `Makefile.local` loads — `cd /storage/docker/data/obsidian-mcp && docker
  compose ...` works but skips the build/push pipeline.
- The repo's `docker-compose.yml` and the deploy-dir copy are kept
  identical; if you change one, copy it over.

## Commands
- `make init` — first-time setup
- `make deploy` — compose-host build, backup, migration, and deploy (production
  is merge to `main`, see Infrastructure)
- `make db-init` — create database + pgvector extension
- `make db-migrate` — run alembic migrations
- `make db-check` — `alembic check`: schema vs. ORM models (must be clean)
- `make test-schema` — schema gate: migrations vs. models on a throwaway
  pgvector container (run before any deploy that carries a migration)
- `make audit` — pip-audit dependency scan
- `make search-eval` — retrieval metrics on the synthetic fixture (no DB);
  with `SEARCH_EVAL_DATA` / `SEARCH_EVAL_DATABASE_URL`, on judgments mined from
  the usage log against a restored copy
- `make search-eval-export` — read-only export of search/read rows into
  `.search-eval/` (tenant data, git-ignored; `USER_ID=` for an attachable report)
- `make search-eval-snapshot` — pre-candidate corpus snapshot of the restored
  copy (see [search](docs/architecture/search.md#search-evaluation-harness-356))
- `make reindex` / `make reset-embeddings` / `make rebuild-tsvectors` — index
  maintenance (see [indexing and embeddings](docs/architecture/indexing-and-embeddings.md))
- `make db-backup` / `make db-restore` — database dump and restore
- `make logs` — tail container logs
- `make status` — check health

`make help` lists the rest. Deployment detail lives in `DEPLOYMENT.md`, the
user-facing documentation in `README.md`.

## Engineering workflow

The standard flow — supervisor main thread, **Opus** subagents, OpenSpec, the
two Codex audit gates, `openspec-verifier`, and the `user-representative`
browser pass — is defined once in `~/.claude/rules/engineering-workflow.md` and
applies here. Read it; don't restate it. This section records only what is
specific to this MCP server.

**Review budget (from the workflow file):** triage adversarial findings on plausible input and real impact, two full Codex rounds by default and verification-only after that, accepted limitations recorded in the spec rather than polished away, and say which findings were declined. Rigor on what matters; ship in a day what can ship in a day.

**Local gates**

| Gate | Command |
| --- | --- |
| Dependency audit | `make audit` (pip-audit) |
| Migrations | `make db-migrate` (alembic) |
| Schema drift | `make db-check` (`docker exec obsidian-mcp alembic check`) |
| Schema gate (any change carrying a migration) | `make test-schema` |
| Integration suite (real Postgres) | `make test-integration` |
| Search-quality fixture | `make search-eval` |
| Search eval (any search-path change) | `make search-eval-snapshot` then `make search-eval SEARCH_EVAL_DATA=.search-eval SEARCH_EVAL_DATABASE_URL=<restored BACKUP_FULL=1 copy>` — attach `report.json` only if `attachable: true` (`USER_ID=` export on multi-user), incumbent as `BASELINE`; `CORPUS_LOSS` invalidates; a change with a mechanical bar adds `python -m scripts.search_eval gate` (PASS/FAIL per metric × slice; exit 64 with no output on a non-attachable or multi-user report) and its table goes in the PR body |
| Deploy | merge to `main` → CI → `image` workflow → Flux (homelab k3s); `make deploy` for a compose host |

**`tests/integration/` skips itself without a database.** Those modules are
guarded on `PGVECTOR_TEST_ADMIN_URL`, so a local `pytest tests` reports green
having executed none of them. CI's `tests` job sets it against a
`pgvector/pgvector:pg16` service, so they do run on every push — but any local
claim that "the suite passes" is a claim about the offline subset unless
`make test-integration` ran, which stands up the throwaway container and sets
the URL. It shares `SCHEMA_TEST_CONTAINER` / `SCHEMA_TEST_PORT` with
`test-schema`, so do not run the two concurrently.
`tests/integration/test_transfer_pg.py` is the exception: it is a mandatory
security gate that errors rather than skips without a database; set
`OMCP_ALLOW_SKIP_TRANSFER_INTEGRATION=1` to opt out of it on a local offline
run.

**`alembic check` must be clean** — "No new upgrade operations detected." Run
it after any migration and after any deploy that ran one (`make db-check`, or
`docker exec obsidian-mcp alembic check` directly). A dirty check means the
database and the models disagree, which makes the next autogenerate emit noise
and, worse, hides a real missing constraint in it — see
[schema and migrations](docs/architecture/schema-and-migrations.md).

**Codex framing for this product.** The consumer here is an **agent**, not a
person, and the vault is Max's single source of truth for every project. The
expensive failures are **destructive writes** (an edit or append that clobbers
a note — this has actually happened) and **silently wrong search results**,
which an agent will act on without a human ever seeing the query. Treat any
change to the write tools, section addressing, or the chunking/embedding path
as a mandatory adversarial-pass trigger.

**No `user-representative` pass** for MCP-side changes — the consumer is an
agent. Substitute an end-to-end exercise of the affected MCP tools against the
live server, and say in the report which tools were actually called. Changes to
panel, auth or consent templates (or `panel.js`) do get a browser pass: the
panel sits behind SSO, so Max walks the affected controls by hand with devtools
open and zero CSP violations is part of the bar (see the `panel-csp` change,
tasks §6).

## Key decisions

The load-bearing rationale — the "this was a bug once, do not undo it"
material — lives in [`docs/architecture/`](docs/architecture/), indexed at the
bottom of this file. **Read the relevant note before changing that area, and
update it in the same change.** What stays here is the short list:

- API keys use `omcp_` prefix, stored as SHA-256 hashes
- Panel/OAuth passwords: direct `bcrypt` (`$2b$`, cost 12); both hash and verify truncate the UTF-8 encoding at 72 bytes and reject NUL bytes — passlib's historical semantics — so existing hashes stay valid; don't "fix" the truncation.
- Vault mounted read-write at /obsidian in container
- **A published file's permissions come from a rule, never a fixed mode**
  (#447; owner, in his words: "keep a note's existing permissions on edit").
  Every write publishes a new inode staged at 0600, so `vault_fs.apply_plan`
  writes the plan onto it before the one payload `fsync`. **Edit** (a
  regular file is replaced): its bits (`0o777`), POSIX access ACL and gid.
  **Create**: what `open(O_CREAT, 0o666)` gets in the destination folder
  (its default ACL, umask not applied; else `0o666 & ~umask`), computed for
  uploads although they stage in `.transfer-tmp`. A gid the server cannot
  set (`EPERM`/`EINVAL`) moves the owning group's permissions to a named
  group entry, never broader; any other failure is `PermissionsNotApplied`
  → `io_failure` / pre-publication 500, nothing published; no fallback to
  the other rule, no uid `fchown`. A named staged copy carries those
  permissions from then on, so its bytes are compared with the payload
  after the `fsync` (`_require_staged_bytes`; a difference is
  `concurrent_write`; a refused read-back skips that comparison only for a copy whose applied mode gives the owner no read, else refuses the write). The overwrite branch re-captures before
  the `expected=` comparison (a difference is `concurrent_write`), so the
  compare-to-rename window is unchanged. New folders get `mkdirat` 0o777
  only under a default ACL, else 0o755; `.transfer-tmp` stays 0700. See
  [vault tools](docs/architecture/vault-tools.md), "Published file
  permissions (#447)".
- Read responses are capped in characters (`MAX_READ_RESPONSE_CHARS`, default
  40,000) independently of the byte caps on disk I/O — see "Three kinds of size cap"
  in [vault tools](docs/architecture/vault-tools.md). Tool output is model
  input; the server must bound it.
- Two active users' vault roots may not overlap. `src/services/vault_overlap.py`
  compares each pair by inode identity `(st_dev, st_ino)` and by a
  **component-wise** canonical-containment test, at assignment time and before
  every pass (five entry points, `detect_and_publish`); an affected pair is
  refused by every MCP tool, pass stage and transfer redemption, and nothing is
  deleted. **Until a snapshot is published, `_vault_root` refuses every
  multi-user caller** — the lifespan publishes synchronously before serving.
  A bind-mount *graft* is undetected **by decision** (L1/L2, owner-accepted
  2026-09-21, #262: never mount one tenant's directory inside another's root)
  and the consequence is cross-tenant read/overwrite/delete — see
  [vault roots and tenancy](docs/architecture/vault-roots-and-tenancy.md).
- **`/mcp` rate control is in-process, and `--workers 1` is part of the
  contract.** Two per-principal token buckets in `_tracked` (general 600/min
  burst 120; write 120/min burst 30 on the twelve vault-mutating tools *and*
  `PUT /transfer/upload`, charged to the principal that **minted** the
  capability) plus a per-address budget on failed `/mcp` authentication. The
  principal is `("api_key", id)` or `("oauth", grant_id)` — the **grant**, so a
  refresh does not mint a fresh allowance. State is in the worker's memory and
  deliberately not persisted; a second uvicorn worker multiplies every rate by
  the worker count. See [rate limits](docs/architecture/rate-limits.md).
- **The buckets are the first gates; the daily quota stays the last pre-body
  gate.** Nothing durable is consumed by a call that does not run — a
  rate-refused call spends no `quota_counters` slot. Every refusal raised
  inside `_tracked` ends with one parseable line,
  `MCP-REFUSAL {"code":…,"retry_after_seconds":…}`, carried identically into a
  structured tool's error field, and **line-safe** (#442 part A: U+0085,
  U+2028/2029, DEL/C1 and surrogates written `\uXXXX`, ordinary payloads
  byte-identical; `read_note`'s JSON text block likewise, via
  `LineSafeJsonTextMetadata`; prose is not escaped); the transport 429s (failed-auth budget,
  transfer redemption) are deliberately outside that contract. `rate_limited` and enforced `slot_timeout`
  rows are coalesced — a row stands for `1 + suppressed` refusals.
- **New API keys get `DEFAULT_DAILY_REQUEST_LIMIT` (5,000); existing keys are
  grandfathered** — applied in application code, never as a column default.
  A blank panel field or an omitted JSON field gets the default; **only an
  administrator creates or restores an unlimited key**, by the panel's
  admin-only Unlimited box or an explicit JSON `null` (a non-admin's is a 403 /
  flash plus `panel_forbidden` `unlimited_requires_admin`); a blank edit is an
  error; and with the default null a create must name its limit (#323). OAuth
  grants (#327), pre-existing NULL-limit keys and admin-made unlimited keys
  therefore have **velocity bounds only**, owner-accepted.
- **Key creation is one budget across both routes, plus a stock cap** (#323).
  `POST /api/keys` and `POST /admin/keys/create` charge one in-process
  `try_charge_key_creation` with two counters that must both admit — exact
  account (10/h) and trusted address (20/h) — charged last, after validation,
  the unlimited rule and the cap, so a refused request spends nothing.
  slowapi cannot share a bucket across two routes, which is why it is not
  slowapi. A non-admin holds at most `KEY_MAX_ACTIVE_PER_ACCOUNT` (25) active
  keys, counted under `FOR UPDATE` on the `users` row; admins exempt, nothing
  revoked. Refusal event `key_creation_throttled`, subject = the exact
  account identity, never the address. The rules live in
  `src/services/api_keys.py` — see [rate limits](docs/architecture/rate-limits.md).
- **Concurrency admission has four modes — `off | shadow | queue | enforce` —
  and defaults to `shadow`** (#261, #188): observe, never wait or refuse.
  `queue` waits like `enforce` but admits with an `overrun` mark where enforce
  would refuse. Promotion is shadow → queue → enforce by a one-line `.env`
  edit, each step gated by `make concurrency-report TARGET=…` PASS over
  covered, single-epoch evidence (migration 028's counters and run
  watermark); never automatic. Transport admission (request envelope, auth
  permit) waits on one bounded deadline and is disconnect-aware — every body
  message it consumes is replayed intact, under a process-wide replay budget.
  Tool admission follows argument checks and precedes quota; leases remain
  held through telemetry (early release lost audit rows). A concurrency
  refusal consumes no quota, but the rate tokens already spent stay spent.
  The pool budget leaves four shared connections of headroom, not a
  reservation. See [rate limits](docs/architecture/rate-limits.md) before
  changing settings.
- **The `/mcp` body-memory budget is always on** (#322): no shadow mode, no
  off switch, every concurrency mode. Each authenticated POST (GET/DELETE
  bypass) reserves its declared `Content-Length` — the full 61 MiB
  per-request limit when unknown — after auth and before the app reads a
  byte, against the process's own cgroup limit × 0.5 ÷ 8 (128 MiB on 2 GiB:
  a 16 MiB small lane for ≤ 1 MiB requests, a strict-FIFO large lane). It
  waits up to 15 s, then answers a transport 429 `code: body_memory`
  outside `MCP-REFUSAL`. Overrides only go the safe way (multiplier ≥ 8,
  fraction ≤ 0.5, budget ≤ the limit's safe allocation), and the **lifespan**
  — never `Settings`, which the alembic init container imports — refuses to
  start when one maximum write cannot fit (≈ 1.1 GiB minimum). See
  [rate limits](docs/architecture/rate-limits.md).
- **`TRUSTED_PROXY_IPS` is the single control of forwarded-header trust**
  (#189). It is validated at boot, stored **canonicalised** (`192.168.0.10/24`
  → `192.168.0.0/24`, because uvicorn's middleware silently matches nothing on
  a host-bit CIDR), logged once at startup, and it drives the app's
  `ProxyHeadersMiddleware`. uvicorn's own layer is switched **off**
  (`--no-proxy-headers` in the Dockerfile and every compose `command:`
  override) — it rewrites the client address *before* the app's middleware
  runs, so a narrowed setting could not undo it. Do not re-enable it or set
  `FORWARDED_ALLOW_IPS`.
- **No caller text in OAuth security records or uvicorn targets** (#456).
  `client_id_submitted` / `client_name_submitted` hold only
  `logging_setup.submitted_tag()` (`tag:<8 hex HMAC-SHA256 under a
  SECRET_KEY-derived key>/<hex|b64url|text>/<len>`, `empty/0`); `emit` and the
  formatter drop anything else (strict raises), and the field-allowlist AST
  sweep checks provenance in both `emit` keywords and literal `extra=`. Keyed
  so a log reader cannot test a password guess offline (online comparison
  through a submitted guess is accepted, L8); a `SECRET_KEY` rotation breaks
  tag correlation (`python -m scripts.log_tag` computes one). `route` is the
  template of the effective route matched (`register_route_templates`, from
  FastAPI's `iter_route_contexts`, never a hand list) or `{unrouted}`.
  `AccessLogQueryFilter` cuts every uvicorn access and WebSocket-handshake
  target at its first `?`; the raw path stays (no route carries a secret in a
  path). DCR refuses a non-UTF-8 `client_name` / redirect URI before the
  database. `username_submitted` stays verbatim (64) pending a decision. See
  [security event logging](docs/architecture/security-event-logging.md).
- **The panel login has a per-account failed-login budget** (10 / 15 min,
  `PANEL_LOGIN_FAILURE_*`), additive to the 5/min address limit. It is an
  exact in-process map keyed by `users.id`, consulted *before*
  `verify_password`, counts only failures against an existing row (an unknown
  username gets no account budget), and refuses with a response that is
  content-identical to an ordinary failed login — not a 429, not a lockout;
  the window expires on its own. The new timing signal (attempt 11 skips
  bcrypt) is an accepted limitation.
- **Native OIDC is federated panel login onto existing accounts, linked by an
  admin and pinned to `(iss, sub)`** (#414, #415, #416, migration 037). Off by
  default; off, every page and `/authorize` is byte-identical
  (`tests/golden/oidc_off/`) and the link routes 404. The server stays the MCP
  OAuth server — OIDC only mints the panel session (via the one guarded
  `start_session`), which also covers consent. `oidc.exchange()` returns
  `VerifiedIdentity` claims, never a user id, and **never refuses on email**
  (non-string/> 254 → `None`; `email_verified` only the JSON `true`).
  `oidc_links.resolve`: a row bound to `(iss, sub)` wins and email is not
  read; only otherwise an exact normalized (ASCII-only lower-casing, no
  IDN folding) verified email matching a pending expectation under the same
  issuer, < 7 days old (`PENDING_DAYS`, a constant), binds — once.
  `prepare_login` (account guard, `FOR UPDATE` + `populate_existing`, every
  check re-run, no commit) then `start_session(expected_session_version=…)`
  commit bind + `last_login_at` + session together; a refused mint leaves no
  binding. No provisioning, no group→admin mapping, no SSO bootstrap
  (`/admin/register` 404 under OIDC), no provider tokens kept, one issuer;
  every refusal is one page (reason only in `panel_oidc_refused`, never a
  user id). Admin actions `POST /admin/users/{id}/oidc/{expect,bind,unlink}`:
  `_lock_admin_guard`, **immediately** `_actor_still_privileged`, then the
  target; a bound row is never re-pointed (unlink first); unlink revokes the
  user's sessions. **D15:** while `LOCAL_LOGIN_ENABLED=false`, unlink,
  demote, deactivate, soft and permanent delete refuse a result with zero
  active admins bound under the configured issuer (inside the guard, after
  the actor re-check; `tests/test_oidc_mutation_sites.py` pins the writer
  allow-list), self-unlink is refused, and the lifespan logs one CRITICAL
  (never a refusal) when none exists. Provider profile: same-host HTTPS
  endpoints, RS256/PS256/ES256 ∩ discovery, `client_secret_basic|post`,
  optional group, RFC 9207 `iss` required when advertised, zero clock leeway,
  per-login discovery/JWKS (no cache). `OIDC_SUBJECT_USER_IDS` is **retired**
  and refuses startup; its message names the docs heading "Upgrading from
  OIDC_SUBJECT_USER_IDS" — change both together. See
  [native OIDC](docs/native-oidc.md) and
  [control panel](docs/architecture/control-panel.md).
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
  never a mismatch, with a reason naming the setting. See
  [indexing and embeddings](docs/architecture/indexing-and-embeddings.md).
- **Unused dynamically registered OAuth clients expire** (#194).
  `oauth_clients.last_used_at` is stamped by consent approval, code exchange
  and refresh; migration 025 stamped every pre-existing row, so **NULL means
  "registered after 025 and never used"** and nothing registered before 025 is
  ever swept. The periodic cleanup deletes NULL-marked, unclaimed clients older
  than `OAUTH_CLIENT_UNUSED_EXPIRY_DAYS` (30; `null` disables, `0` is refused)
  with no child rows, via `FOR UPDATE SKIP LOCKED` and a re-check *inside* the
  lock — a single `DELETE … WHERE NOT EXISTS` cascades away a just-issued code
  under READ COMMITTED. See [oauth and grants](docs/architecture/oauth-and-grants.md).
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
  and the pre-#325 check order (expiry first). See [oauth and grants](docs/architecture/oauth-and-grants.md).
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
  age, whoever owns them. See [oauth and grants](docs/architecture/oauth-and-grants.md).
- **Machine-facing paths refuse plaintext HTTP** (#196): a priority-200
  Traefik router on the `http` entrypoint, in `docker-compose.yml`'s labels,
  answers 403 via `ipAllowList` on `192.0.2.0/32` for `/mcp`, `/transfer`,
  `/health`, `/token`, `/register`, `/revoke`, `/.well-known` (except the ACME
  challenge) and the Bearer-qualified root. Browser paths keep redirecting.
  The documentation range is the mechanism, not a placeholder — do not "fix" it.
- **The panel has a nonce-based CSP** (#195). No inline `on*=` handlers and no
  `javascript:` URLs — a control is a `data-*` attribute plus a delegated
  listener in `panel.js`; every `<script>`/`<style>` carries
  `nonce="{{ csp_nonce }}"`; confirm buttons are `type="button"` and fail
  closed. No inline `style=` anywhere (#289): `style-src-attr 'none'`, dynamic
  presentation through `el.style.*` or classes, SVG colours via classes, no
  `!important`; `_utilities.html` is generated. The consent page's
  `form-action` is `'self' https: http://localhost:* http://127.0.0.1:*` by
  owner decision (multi-hop OAuth callbacks; the two loopback sources since
  #357 for native RFC 8252 callbacks). Scope is a marker set by the context
  processor on the four panel/auth/consent template instances — not a path, so
  transfer pages and `/docs` are untouched. `PANEL_CSP=report-only|off` is the
  rollback (recreate, no rebuild). htmx is deliberately absent: its `hx-*`
  attributes are a nonce-bypass gadget. See [control panel](docs/architecture/control-panel.md).
- **Tool-body outcomes are typed internally.** Only the terminal `BodyOutcome`
  (or `ReadNoteResult` private outcome) drives usage classification; never
  infer failure from prose or a note's forged `MCP-REFUSAL` text. Partial writes
  retain publication uncertainty and cannot claim `nothing_written`. Body
  refusals remain executed work; shadow pressure cannot replace their actual
  outcome. See [usage attribution](docs/architecture/usage-attribution.md).
- **Internal hops have one transport policy each** (#184, #185). Database TLS
  is `DATABASE_SSL_MODE` only (default `prefer`; a TLS key in `DATABASE_URL`
  or any `PGSSL*` variable is refused); strict modes are an explicit
  `SSLContext` in both engines, refuse every Unix-socket route before
  connecting, and the lifespan exits on an unencrypted session. The active
  embedding URL must be `https` or loopback unless `EMBEDDING_ALLOW_PLAINTEXT`,
  and every embedding HTTP client comes from `embedding_http_client`
  (`trust_env=False`, no redirects). The optional reranker (#367) is a third
  hop under the same policy: `RERANK_URL` judged by the same parser with its
  own `RERANK_ALLOW_PLAINTEXT`, every client from `rerank_http_client`. See
  [schema and migrations](docs/architecture/schema-and-migrations.md) and
  [indexing and embeddings](docs/architecture/indexing-and-embeddings.md).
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
  (nothing automatic). See
  [schema and migrations](docs/architecture/schema-and-migrations.md).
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
- **The keyword vector is `A(title) || A(aliases) || B(tags) || D(body)`**
  (#344, #391, migrations 031/035), built by the one builder in
  `src/services/fts.py` for every writer — a required `tags_bind` that every
  `src/` writer passes (`fts.tags_text`: each tag plus its `/`-segments,
  2,048 chars on whole tags) and only 031 passes `None` (AST-pinned) — ranked with `ts_rank_cd(RANK_WEIGHTS, …)` (`{0.02,0.2,0.4,1.0}`, a
  bound `float4[]`) so one title cover outweighs fifty body covers.
  `keyword_search` runs the conjunction first (`match: all`) and, when it
  under-fills the page, a disjunction **derived per config from PostgreSQL's
  own `websearch_to_tsquery` text** (never the caller's string; an ineligible
  config keeps its AND form, so the union is a superset by construction)
  tagged `match: any`, never interleaved. Snippets come from
  `notes_metadata.body_excerpt` (the first `KEYWORD_EXCERPT_CHARS` of exactly
  the text the vector was built from, same UPDATE) via a statement over the
  first `KEYWORD_SNIPPET_ROWS` ids only, every statement of the call in one
  `REPEATABLE READ, READ ONLY` snapshot; a row whose body part did not match
  (or held no highlight) shows `head:`, both rendered on one line so a note
  cannot forge a result row; a pre-031 row has no excerpt until edited or
  `make rebuild-tsvectors`. 031 re-heads in SQL under the generation lock
  with the **stored fingerprint's** configs and skips rows already headed
  (`rehead` is not position-idempotent); its downgrade strips every `A`
  lexeme. 035 does the same for tags after a read-only size preflight
  (abort above 1,048,511 bytes, naming ids), all-or-nothing, skipping rows
  already carrying a `B` lexeme or whose tags yield none; downgrade keeps
  `{a,d}`. `matched_in` is six `ts_filter` flags → eleven values (`title`,
  `tags`, `body`, comma-joined, or the first `+` split). **Both move paths re-head under the generation lock with the
  fingerprint re-read** — the title is inside the vector — and `make deploy`
  stops the app before a pending migration. See
  [search](docs/architecture/search.md).
- **`semantic_search` / `hybrid_search` pages carry `confidence: ok | low`**
  (#389). One pure rule (`src/services/search_confidence.py`): `low` ⇔
  `SEARCH_LOW_CONFIDENCE_SIMILARITY > 0` ∧ `keyword_all == 0` (`match: any`
  is not evidence; semantic passes 0) ∧ the best similarity of the call's
  candidate set (semantic: first overfetched row; hybrid: max over its
  50-chunk arm, `HybridResult.top_similarity`; both before rerank and the
  cap) is none or strictly below it. **Ships at 0 = off** — set a value only
  after both tools' `confidence` tabulation lines PASS (DEPLOYMENT.md). The
  token is base budget like `arm_depth` (a displaced boundary row is
  disclosed by the cap footer, L14); the hint line is kept only when it
  leaves every row byte-identical. A refusal carries neither; usage rows
  always record `confidence`, `top_similarity`, `keyword_all`. Bounds:
  hybrid header 405 / 444 (`rerank=true`), semantic rerank header 199, floor
  995 (row structure 345 / 367 with #391's `title+tags+body`), last rung
  `explain omitted`. See [search](docs/architecture/search.md).
- **The vector index is a `halfvec` expression index** (#283, migration 027),
  defined once in `src/services/vector_index.py` and excluded from `alembic
  check` by `include_object`; queries cast to match it and re-rank by
  full-precision distance. Recall measured 1.00 → 1.00; ~146 MB → 45 MB.
  Embedding reuses a stored vector only on exact chunk text and a matching
  model fingerprint, re-verified under the generation lock (#281).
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
  change bumps `CHUNKING_VERSION`. See [indexing and embeddings](docs/architecture/indexing-and-embeddings.md).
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
  0. See [indexing and embeddings](docs/architecture/indexing-and-embeddings.md).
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
  [indexing and embeddings](docs/architecture/indexing-and-embeddings.md).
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
  [indexing and embeddings](docs/architecture/indexing-and-embeddings.md),
  "Excluded sync-conflict copies (#392)".
- **Every tool publishes a `title` and all four `ToolAnnotations` hints
  explicitly** (#343). Nineteen read tools are read-only/idempotent/closed;
  the destructive set is the write-bucket set minus `create_note` and
  `add_task` (#428: inserts one line, removes no byte) plus
  `request_upload` (its `overwrite=True` link overwrites on redemption);
  `import_from_url` alone is open-world. **Hints, not enforcement** — nothing
  server-side reads them; `_tracked` and `_require_write` enforce as before.
  `FastMCP(instructions=SERVER_INSTRUCTIONS)` is ≤ 2,000 characters with a
  ≤ 512-character lead that states the round trip *with its conditions* and
  `expected_hash` as optional. No description exceeds 4,000 characters on the
  wire (the raw docstring is what ships); the four long ones lead with their
  contract and the reasoning moved to the vault-tools note. See
  [vault tools](docs/architecture/vault-tools.md), "Tool metadata".
  **`tools/list` is scoped by the presented credential** (#358): an OAuth
  grant without `readwrite` lists 20 — the full list minus
  `tool_permissions.WRITE_REQUIRED_TOOLS` (thirteen names), the one literal that also drives
  `_tracked`'s body-boundary write gate (after quota, so spend is unchanged);
  API keys of either permission, `readwrite` grants, sandbox and in-process
  callers list 33, byte-identical to `tests/fixtures/tools_list_full_v3.json`
  (the oracle since #430 — regenerate only deliberately; `tools_list_full_v2.json`
  stays the 1.3 record, derived from v3 by a test, and `tools_list_full_v1.json`
  the 1.0 freeze record, derived from v2). The seam is the
  public `list_tools()` override (survives SDK 2.x); no setting, no
  `list_changed`, instructions unfiltered.
- **`hybrid_search` is a third search peer, not a primary** (#354). All three
  search descriptions carry one routing sentence (identifiers →
  `keyword_search`, paraphrase → `semantic_search`, unsure →
  `hybrid_search`), none ranks a tool above another, and the instructions'
  lead names all three. It fuses both arms by RRF over note paths, `score =
  Σ 1/(k + rank)` with `k = HYBRID_RRF_K` (60, 1–1000, no per-call
  argument), over **each arm's top 50 only** (`arm_depth:` says when an arm
  was full); ties by the better arm rank, then path. The query is embedded
  **before** any statement; both arms then run on one session in one
  `REPEATABLE READ, READ ONLY` snapshot (keyword arm first, `SET LOCAL
  enable_indexscan = on` restored after an exact re-run, before the
  snippets). The arm cores (`keyword_arm_rows`, `semantic_arm_rows`) are
  extracted from the unchanged `keyword_search` / `semantic_search`
  services, whose output is byte-identical. An embedding failure returns the
  keyword arm marked `arms: keyword-only (semantic unavailable: …)` on every
  return path — **never silently**, never an `error` marker, class name
  only in the log. Every note-controlled field is a `change_feed.quote`
  JSON literal before the `"} — ` separator; the bound is on rendered
  length. Concurrency class `embedding`, sharing the slot with
  `semantic_search` (`CLASS_MAPPING_VERSION` 5). A search-path change: the
  eval gate row applies, with the harness arms
  `scripts.search_eval_arms.hybrid:make_arm` / `make_arm_alt`
  (membership `keyword_or_semantic`). See [search](docs/architecture/search.md),
  "Hybrid search (#354)".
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
  digest, never an id. See [indexing and embeddings](docs/architecture/indexing-and-embeddings.md)
  and [vault tools](docs/architecture/vault-tools.md).
- **Task writes address a line by `path` + id, re-derived from the bytes
  being replaced** (#428, migration 039, extraction version 5). The id is
  `sha256("omcp-task-v1\0" + uncut text)[:12]` (status, indent, marker and
  quote prefix excluded), suffixed `.<i>of<n>` when identical lines share a
  key; `note_tasks.task_key` / `key_ordinal` / `key_count` store it. Every
  write re-reads the note, re-derives every id (`tasks_from_note_text`, the
  one definition the pass and refresh share), plans, **verifies** (every other
  line and task unchanged, no line changes owner by the **uncapped**
  continuation block, tags conserved) and publishes with
  `write_file_at(expected=existing_bytes)`; no index line number is ever
  trusted. **A suffixed id always needs `expected_hash`** (every mode); in
  required mode a bare id satisfies it and `add_task` is exempt. No hash →
  up to 3 attempts on an in-call conflict, then `concurrent_write`; it
  narrows nothing about the declared `expected=`→rename window. **Minimal
  edits**: only the changed field's characters move, never the plugin's
  whole-line rebuild; ambiguity (duplicated or stranded fields, inline code
  in the run) is `task_malformed`, never a pick. **Recurrence is a closed
  grammar** (`task_recurrence.py`, stdlib only, no rrule port); anything
  else is `recurrence_unsupported`, and nothing completes without its next
  occurrence. **The write-time refresh** (`task_index.refresh_note_tasks`)
  rewrites only that note's task rows from the *published* bytes, derived
  before its transaction, under the note's row lock with a 2 s
  `lock_timeout` and a byte re-check (`superseded`) — **no generation lock,
  ever**; `tasks_source_hash` / `tasks_refreshed_at` mark task-dirty rows,
  which the pass never stat-shortcuts (R3) and keeps only when refreshed at
  or after its `scan_started_at` (R4), so every row converges and none is
  stuck. A refresh that cannot run leaves the write standing:
  `index: may lag (<code>)`. Since #432 `edit_note`, `set_frontmatter`
  and every `write_file` to a note path also attempt the refresh, after
  their change-feed event, only when the replaced or published bytes may
  hold a checkbox (`tasks.may_hold_tasks`, a superset of the extractor),
  and silently: their output is unchanged, and a refresh that cannot run
  leaves the rows to the next pass. `delete_note` always clears the deleted
  note's task rows (absence form, never over a recreated file).
  `create_note`, imports, uploads and `move_note`'s link rewrites wait for
  the pass (task-refresh-on-write L1/L4). Settings
  are per owner scope in `task_settings` (durable, `UNIQUE NULLS NOT
  DISTINCT`, NULL fields → `TASKS_*` env defaults); an invalid
  `TASKS_DEFAULT_TIMEZONE` (or, since #434, `TASKS_RULE`,
  `TASKS_RULE_TAGS`, `TASKS_GLOBAL_FILTER`) refuses boot, init container
  included. 032 skips
  exactly 039's marked units by an allow-list a future `note_tasks` revision
  must extend on purpose. See [vault tools](docs/architecture/vault-tools.md),
  "Task tools (#428)", and [indexing and embeddings](docs/architecture/indexing-and-embeddings.md).
- **A checkbox is not a task; the task rule says which are** (#434,
  migration 040). Per owner scope: `all` (every checkbox — **the default,
  byte-identical to v1.3.0**, cursors included), `fields` (a date,
  priority or recurrence field, or a task tag matched like `tags=`) or
  `filter` (case-sensitive `strpos` of the stored text, the plugin's
  global filter; reverses #428 L12). Evaluated at query time from indexed
  columns in **one place**, `task_rule.rule_clause` composed into
  `task_query.scope_clause` (listing, counts, agenda, `duplicate_scan`);
  `scope="all"` lifts it. Rows cut at 1,000 text characters or 64 tags
  are **kept and counted** (`kept though unsure`), never hidden; an
  unevaluable stored rule is `all`, stated on the rule line (≤ 320) with
  `excluded by rule` and `pass scope="all"…`. Inherited from
  `TASKS_RULE` / `TASKS_RULE_TAGS` / `TASKS_GLOBAL_FILTER` as one unit;
  invalid values (or `filter` without text) refuse boot, init container
  included. The filter text is validated (no backtick, field emoji,
  comment marker, leading structure) because `add_task` **prepends** it,
  and the combined description is structure-checked again before any
  dry run or publish. The rule never blocks a write; `add_task` /
  `update_task` state a non-task. The cursor digest carries the rule only
  when one applies. 039 skips exactly 040's marked units (its own
  allow-list). See [vault tools](docs/architecture/vault-tools.md),
  "The task rule (#434)".
- **`move_task` writes the destination first and the source only after
  re-checking it** (#430, no migration). It moves one **top-level, unquoted**
  task with its whole continuation block, byte for byte (only line endings
  follow the destination); a nested or callout task, a block holding a
  quote, fence or heading line, or a quoted destination anchor is
  `task_malformed` (the smaller first version, Q0; re-framing is the
  documented next step in the change's design). The destination insert is
  published first; the source removal is one confirmed publication whose
  synchronous callback re-reads the destination and requires the moved
  lines at their position (`destination_still_holds`) with no `await`
  before the source write. Every stop after the destination publication is
  `task_move_incomplete` (partial, never `nothing_written`; sentinel
  `destination_path` / `source_id` / `destination_id` / `reason`) whose
  `destination:` / `source:` lines state **only what was verified** and whose
  `complete with:` names the exact call. An identical destination copy is
  `duplicate_task`, never proof of an earlier move; only an explicit
  `resume=true` (exactly one byte-identical copy, else `resume_unmatched`)
  removes the source copy — never automatic. Each note keeps its own
  permissions (#447 edit rule; `PermissionsNotApplied` is a nothing-written
  `io_failure` at the destination, `permissions_not_applied` at the source).
  Two refreshes per move, never two row locks at once; one write token.
  **L17**: an outside save of an older destination between the re-check and
  the source rename (or after the move) can still lose the task — stated,
  not solved. See [vault tools](docs/architecture/vault-tools.md), "Moving a
  task (#430)".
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
  none of them is byte-identical. See
  [indexing and embeddings](docs/architecture/indexing-and-embeddings.md).
- **The reranker is opt-in, all or nothing, and can never fail a search**
  (#367). `rerank: bool = false` is always in `semantic_search`'s and
  `hybrid_search`'s schemas; `rerank=false` is byte-identical to the render
  before it. With `RERANK_URL` empty, `rerank=true` answers
  `reranked: false (not_configured)` — never a refusal. Otherwise the call's
  already-fetched candidates (≤ 50 notes, `semantic_candidates` / the first
  50 fused rows; no second retrieval) go to one Jina-compatible `/v1/rerank`
  exchange under one `RERANK_TIMEOUT_MS` deadline, and the page is either
  fully reranked (`reranked: true (candidates: N)`, `rerank_score` after the
  `"} — ` separator) or the capped unreranked baseline with one closed reason
  code. `rerank=true` always renders hybrid's quoted-object encoding. A
  failed startup probe (both document orders) disables reranking with one
  CRITICAL and **never exits**; a background re-probe re-enables it.
  `/health` gains `rerank: enabled|disabled|absent` without touching
  `status` or the 200. The session closes before the hop (no connection held),
  the call stays in the `embedding` class (no version bump), the trust anchor
  is `EMBEDDING_CA_FILE`'s with a separate plaintext flag, and the CLAUDE.md
  eval-gate row applies to any rerank change. Since #402 the documents are
  the stored embedding input (`embed_prefix` + the stamped formatter; title
  only for an unknown stamp), every candidate's cosine-best chunk first and
  then further fetched chunks in distance order (≤ 4 per note, ≤
  `RERANK_MAX_DOCUMENTS`, default 100), scored per note by the max, and a
  chunk winner's preview and `§` are that chunk's. See
  [search](docs/architecture/search.md), "Reranking (#367)".
- `MCP_SANDBOX_MODE=true` is a registry-eval-only switch: lifespan skips `_check_embedding_dim` and the indexer, and `APIKeyMiddleware` bypasses auth on `/mcp/*`. Lets Glama's sandbox build the image and validate MCP introspection without external deps. Never enable in production — tools register but cannot run.

## MCP tools

33 tools, all registered in `src/mcp_server/server.py` and all wrapped by
`_tracked`, which resolves the caller's vault root *before* the tool body runs
— that decorator is the whole enforcement of "this user has no vault"
([vault roots and tenancy](docs/architecture/vault-roots-and-tenancy.md)).
Every registration carries `title=` and `annotations=` (one of four shared
`ToolAnnotations` shapes); `tests/test_issue_343_tool_metadata.py` fails on a
registration without them, on a description over 4,000 characters, and on a
destructive set that drifts from the write bucket.

A read-only OAuth grant **sees 20 of the 33** (#358): `tools/list` omits the
thirteen names in `src/mcp_server/tool_permissions.py`'s `WRITE_REQUIRED_TOOLS`
(the twelve-tool write bucket plus `request_upload`). That same literal drives the write
gate `_tracked` runs at the body boundary, so the list and enforcement cannot
drift; a hidden tool called by name is refused `permission_denied` as before.
API keys and `readwrite` grants see all 33. See
[vault tools](docs/architecture/vault-tools.md), "Who sees which tools (#358)".

**Search and read** — `keyword_search`, `semantic_search`, `hybrid_search`
(RRF of the two, for a query that is neither clearly an identifier nor a
paraphrase; it and `semantic_search` take the optional `rerank` argument,
#367), `read_note`, `list_notes`, `get_tags`, `get_recent`, `get_vault_guide`, `get_changes`
(the change feed, after an `ev:<seq>` cursor or a UTC date; `by` =
`any | me | agents | human`), and `list_tasks` / `task_agenda` (see **Tasks** below).

**Graph**
- `get_backlinks(path, limit)` — notes that link TO `path` (resolved links only).
- `get_links(path)` — outgoing links from `path`, both resolved and dangling.
- `get_neighborhood(path, depth=1, limit=50)` — undirected BFS over the resolved-link graph; capped at `depth ≤ 5` and `limit ≤ 200`.
- `find_related(path, limit=10)` — semantic neighbors via averaged chunk embeddings; pgvector cosine distance, deduped per note.
- `find_orphans(folder, limit)` — notes with no incoming or outgoing resolved links; vault-hygiene tool.

Link extraction lives in `src/services/links.py`. The extractor strips fenced/inline code before regex matching for `[[wikilink]]`, `![[embed]]`, and `[md](path.md)` forms. Targets are resolved at index time and stored in `note_links`. On startup, if `note_links` is empty the indexer runs a one-shot backfill across all notes (logged with progress and surfaced on the dashboard).

**Write** — `create_note`, `edit_note`, `move_note`, `delete_note`,
`set_frontmatter`. Markdown only, all publishing through
`vault._atomic_write_at` against a descriptor opened at validation. The
destructive-write surface: read
[vault tools](docs/architecture/vault-tools.md) first.

**Raw files (non-markdown)** — `read_file`, `write_file`, `list_files`,
`delete_file`. Pure byte transport, same traversal and dot-dir guards, no
indexing.

**Tasks** (optional; plain `- [ ]` checkboxes work, Tasks-plugin emoji
fields optional) — `list_tasks` and `task_agenda` read `note_tasks`, never a
file; `complete_task`, `update_task` (both `path` + task id) and `add_task`
write one line, and `move_task` (`path` + task id + `to_path`, #430) moves
one top-level task with its block to another note or section, destination
first (all four: write bucket, `write` class, `WRITE_REQUIRED_TOOLS`).
Default listings and `add_task`'s index-side duplicate check apply the
caller's task rule (#434: `all` | `fields` | `filter`, panel Tasks card or
`TASKS_RULE*` / `TASKS_GLOBAL_FILTER`); `scope="all"` lists every checkbox.
`list_tasks` is registered after the first 25 (then `get_changes`, then
`hybrid_search`), so those keep the 5a391ca fixture's order; the four #428
tools follow `hybrid_search` in the order `task_agenda`, `complete_task`,
`update_task`, `add_task`, so the first 28 keep theirs, and `move_task`
follows `add_task` (the rest are in
`tools_list_schema_additions.json`; the deliberately amended filter-tool
schemas are in `tools_list_schema_amendments.json`).

**Transfer** — `request_upload`, `check_upload`, `request_download`,
`import_from_url`, plus the public `/transfer/*` routes. A capability pins
everything it may do at mint time; see
[file transfer](docs/architecture/file-transfer.md).

## Architecture notes

One file per area, each holding the decisions that must not be silently
reversed. They are the extracted "why" of this codebase — verbatim, not
summaries.

| Note | Read it before you touch |
| --- | --- |
| [schema-and-migrations.md](docs/architecture/schema-and-migrations.md) | any alembic migration; `alembic check` is the cheap gate, not the whole gate |
| [oauth-and-grants.md](docs/architecture/oauth-and-grants.md) | `src/oauth/`, the consent page, anything minting/rotating/revoking a token |
| [vault-roots-and-tenancy.md](docs/architecture/vault-roots-and-tenancy.md) | `APIKeyMiddleware`, `_vault_root`, owner predicates, publication confirmation, the vault-root overlap guard (`src/services/vault_overlap.py`, the snapshot, the five pass entry points) |
| [vault-tools.md](docs/architecture/vault-tools.md) | any note or file tool: frontmatter, symlinks, anchored writes, section addressing, size caps; the task tools (`src/services/task_line.py`, `task_write.py`, `task_recurrence.py`, `task_dates.py`, `task_query.py`, `task_settings.py`, `src/mcp_server/task_render.py`) |
| [file-transfer.md](docs/architecture/file-transfer.md) | `src/transfer/`, `src/services/vault_fs.py`, the publish gate, SSRF policy, the write-bucket charge at redemption |
| [search.md](docs/architecture/search.md) | `semantic_search` / `keyword_search` / `find_related` and every `SET LOCAL` they issue; `scripts/search_eval/` (the search evaluation harness) |
| [indexing-and-embeddings.md](docs/architecture/indexing-and-embeddings.md) | the indexer loop, the embed pass, tsvector writers, provider abstraction, the task derivation (`src/services/tasks.py`) and the write-time task refresh (`src/services/task_index.py`) |
| [security-event-logging.md](docs/architecture/security-event-logging.md) | `src/logging_setup.py`, `src/services/security_events.py`, and any call site that logs a refusal: the field allow-list, the event catalogue, the suppressor |
| [rate-limits.md](docs/architecture/rate-limits.md) | `src/services/rate_limits.py`, `src/services/concurrency.py`, `src/services/pool_budget.py`, `src/services/concurrency_counters.py`, `src/services/concurrency_readiness.py`, `src/services/refusals.py`, the pool subclass in `src/database.py`, the failed-auth budget in `APIKeyMiddleware`, the gate order in `_tracked`, the worker count, the key-creation budget and active-key cap (`src/services/api_keys.py`), and every `MCP_RATE_LIMIT_*` / `MCP_AUTH_FAILURE_*` / `MCP_CONCURRENCY_*` / `KEY_CREATION_*` / `KEY_MAX_ACTIVE_PER_ACCOUNT` / `DEFAULT_DAILY_REQUEST_LIMIT` setting |
| [usage-attribution.md](docs/architecture/usage-attribution.md) | `usage_logs`, `_log_usage`, actor columns |
| [control-panel.md](docs/architecture/control-panel.md) | panel templates, flash messages, admin guards, the Danger zone |
| [native-oidc.md](docs/native-oidc.md) | `src/auth/oidc.py`, `src/services/oidc_links.py`, the OIDC callback and the `/admin/users/{id}/oidc/*` routes, `_warn_oidc_lockout`, any `OIDC_*` / `LOCAL_LOGIN_ENABLED` setting, migration 037's link columns (operator guide; the invariants are in control-panel.md) |

Formal requirements live in `openspec/specs/`; the change history and its
reasoning in `openspec/changes/archive/`.

