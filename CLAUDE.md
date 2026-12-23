# Obsidian MCP Server

A self-hosted MCP server that gives agents search, read and write access to an Obsidian vault. Python 3.12, FastAPI,
SQLAlchemy async, PostgreSQL 16 with pgvector, a Jinja2 control panel. Users' documentation is `README.md`, operators'
is `DEPLOYMENT.md`, formal requirements are in `openspec/specs/`.

**The consumer is an agent, and the vault is Max's single source of truth.** The expensive failures are destructive
writes (an edit that clobbers a note has happened) and silently wrong search results, which an agent acts on without a
person seeing the query. Say this when you brief a reviewer.

## Hard limits

- **This repo is public.** No host paths, secrets, hostnames, vault content or usage data in tracked files, commits or
  PRs. Host-specific values live in the git-ignored `Makefile.local` and the deploy directory. `.search-eval/` holds
  tenant data: attach a `report.json` to a PR only when it says `attachable: true` (a `USER_ID=` export on a multi-user
  server).
- **Merging to `main` deploys production** when an image input changed: CI → `image` workflow → Flux on the homelab k3s.
  Docs-only merges build nothing. A `v*` tag publishes the image and `server.json` to the public MCP Registry; it is not
  a deploy.
- **Never run the Compose targets on the production host** (`make deploy`, `up`, `restart`, `db-migrate`,
  `reset-embeddings`, `rebuild-tsvectors` and the like): they would start the old container beside the live pod. The guard
  is in `Makefile.local`, which exists only in the main checkout, not in worktrees. They are for other people's Compose
  hosts, so keep them working.
- **`make db-restore` replaces a live database** (from the main checkout, production's): only with Max's go.
- **Never set `MCP_SANDBOX_MODE=true` in production:** it bypasses authentication on `/mcp`.
- **One uvicorn worker.** Rate limits, budgets and admission state live in the process; `--workers 2` doubles every limit.
- **Never mount one tenant's directory inside another tenant's vault root.** The overlap guard cannot see a bind mount,
  and the result is cross-tenant read, overwrite and delete.
- Never turn `/health` into a non-200 for indexer trouble: it is the liveness probe.

## Workflow

The standard flow is in `~/.claude/rules/engineering-workflow.md`. Specific to this repo:

- **Always run the adversarial review** for a change to the write tools, section addressing, or the chunking and
  embedding path.
- MCP-side changes get no `user-representative` pass. Call the affected tools end to end against the live server and
  name the tools you called. Changes to panel, auth or consent templates or `panel.js` get a browser pass by Max (the
  panel is behind SSO), with devtools open and zero CSP violations.
- Read the area's note below **before** changing it, and update it in the same change.

## Checks

| When | Command |
| --- | --- |
| Always | `pytest tests` (the offline part) and `make test-integration` (a throwaway Postgres) |
| Dependencies | `make audit` |
| A migration | `make test-schema`; after it is deployed, `alembic check` in the app container must say "No new upgrade operations detected" |
| Any search-path or rerank change | `make search-eval`, then the evaluation on a restored `BACKUP_FULL=1` copy: `make search-eval-snapshot` before the change, `make search-eval SEARCH_EVAL_DATA=.search-eval SEARCH_EVAL_DATABASE_URL=<copy>` with the incumbent as `BASELINE`. `CORPUS_LOSS` invalidates a run. A change with a mechanical bar also runs `python -m scripts.search_eval gate`, and its table goes in the PR. |

- **`pytest tests` alone looks green without running `tests/integration/`**, which skips itself when
  `PGVECTOR_TEST_ADMIN_URL` is unset. Don't claim the suite passes unless `make test-integration` ran.
  `test_transfer_pg.py` is a security gate and errors instead of skipping; `OMCP_ALLOW_SKIP_TRANSFER_INTEGRATION=1` opts
  out for a local offline run.
- `make test-integration` and `make test-schema` share a container and port: never run them at the same time.
- `make help` lists the rest.

## Looks wrong, is deliberate

- bcrypt input is cut at 72 bytes, so existing hashes stay valid.
- uvicorn runs with `--no-proxy-headers`, and `TRUSTED_PROXY_IPS` is the only control of forwarded headers. Don't
  re-enable uvicorn's own or set `FORWARDED_ALLOW_IPS`.
- The Traefik router with `ipAllowList` on `192.0.2.0/32` is how plaintext HTTP is refused, not a placeholder.
- htmx is absent on purpose (its attributes get around the CSP nonce). No inline handlers or styles in the panel.
- Only bookkeeping writes use `synchronous_commit = off`; credential writes never do.
- `tests/fixtures/tools_list_full_*.json` are records of the published tool list. Regenerate v3 only on purpose.

## Read before you touch

Each note opens with "In short: decisions not to undo". Read at least that part, then the sections it names.

| Note in `docs/architecture/` | Area |
| --- | --- |
| `vault-tools.md` | any note, file or task tool: frontmatter, symlinks, anchored writes, file permissions, section addressing, size caps, tool metadata and the tool list |
| `vault-roots-and-tenancy.md` | `APIKeyMiddleware`, `_vault_root`, owner predicates, publication confirmation, the overlap guard |
| `file-transfer.md` | `src/transfer/`, `src/services/vault_fs.py`, uploads and downloads, SSRF policy |
| `search.md` | the search tools and every `SET LOCAL` they issue, reranking, `scripts/search_eval/` |
| `indexing-and-embeddings.md` | the indexer, chunking, embedding providers, link and task derivation, the change feed |
| `schema-and-migrations.md` | any migration (`alembic check` does not see everything), database roles and TLS |
| `oauth-and-grants.md` | `src/oauth/`, the consent page, API keys, anything that mints, rotates or revokes a token |
| `rate-limits.md` | rate limits, concurrency, memory budget, quotas, key creation, proxy trust, the gate order in `_tracked`, and their settings |
| `security-event-logging.md` | logging setup and any call site that logs a refusal |
| `usage-attribution.md` | `usage_logs`, `_log_usage`, tool outcomes, actor columns |
| `control-panel.md` | panel templates, CSP, admin guards, login budget, native OIDC (with `docs/native-oidc.md`) |

New rules for one of these areas go in its note, not here.
