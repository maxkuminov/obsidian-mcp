import asyncio
import codecs
import logging
import os
import sys
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from sqlalchemy import text
from starlette.datastructures import Headers
from starlette.formparsers import parse_options_header
from starlette.requests import ClientDisconnect
from starlette.types import ASGIApp, Receive, Scope, Send
from starlette.middleware.trustedhost import TrustedHostMiddleware
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from src.api.routes import router as api_router
from src.config import settings
from src.control_panel.routes import router as panel_router
from src.database import async_session, engine
from src.limiter import limiter
from src.mcp_server.auth import APIKeyMiddleware
from src.mcp_server.server import mcp
from src.oauth import resource as oauth_resource
from src.oauth.routes import router as oauth_router
from src.services import error_log, panel_csp, security_events, vault, vault_overlap
from src.services.index_state import (
    KEY_EMBEDDING_FINGERPRINT,
    KEY_FTS_FINGERPRINT,
    FingerprintStatus,
    compare_fingerprint,
    embedding_fingerprint,
    fts_fingerprint,
    get_state,
    set_state,
    state_table_exists,
)
from src.services.embeddings import close_provider_client, verify_tei_server
from src.services import rerank as rerank_service
from src.services.indexer import run_indexer_loop
from src.services.transport_security import (
    check_database_transport,
    log_embedding_transport,
    log_rerank_transport,
)
from src.services.rate_limits import flush_all
from src.services import body_budget
from src.services.database_role import (
    check_database_role,
    warn_admin_password_in_environment,
)
from src.services import concurrency
from src.services import concurrency_counters
from src.services import vault_fs
from src.services import indexer_health
from src.logging_setup import configure_logging, register_route_templates
from src.transfer.routes import router as transfer_router

# **After** the import block, deliberately. `src.mcp_server.server` constructs
# `FastMCP` at import time, and the SDK's own `configure_logging()` installs a
# `RichHandler` on the root logger — after which `logging.basicConfig(...)`,
# which is what used to stand here, is a documented no-op. Every structured
# field this server passed was silently dropped for as long as that was true
# (#190). This call runs late and removes the SDK's handler explicitly; see
# `src/logging_setup.py` for why it is not `basicConfig(force=True)`.
configure_logging()

# Initialize the MCP app (creates session manager lazily)
_mcp_starlette = mcp.streamable_http_app()


async def _check_embedding_dim() -> None:
    """Compare the live `note_embeddings.embedding` column dim against
    `settings.embedding_dimensions`. Exit non-zero on mismatch.
    """
    configured = int(settings.embedding_dimensions)
    async with async_session() as session:
        result = await session.execute(
            text(
                "SELECT atttypmod FROM pg_attribute "
                "WHERE attrelid = 'note_embeddings'::regclass "
                "AND attname = 'embedding'"
            )
        )
        row = result.first()
    if row is None:
        # Table not yet migrated; let alembic handle it on first run.
        return
    column_dim = int(row[0])
    if column_dim != configured:
        logging.getLogger(__name__).critical(
            "Embedding dim mismatch: configured=%d, column=%d. "
            "Run `make reset-embeddings` to recreate the column at the "
            "configured dimension.",
            configured,
            column_dim,
        )
        sys.exit(1)


MIN_PGVECTOR_VERSION = (0, 8, 0)

#: Below this, the server starts but logs one WARNING (#348). pgvector 0.8.3
#: fixed possible HNSW index corruption during vacuum, and 0.8.4 fixed the
#: `hnsw graph not repaired` and insert errors during HNSW vacuum (pgvector
#: CHANGELOG). The vector index is an HNSW index rewritten continuously by
#: the indexer, so it is exposed. Advisory only: never an exit, never
#: `/health`.
PGVECTOR_HNSW_VACUUM_FIXED_VERSION = (0, 8, 4)


def _parse_pgvector_version(raw: str) -> tuple[int, ...] | None:
    """`'0.8.2'` → `(0, 8, 2)`. None when the string is not parseable.

    Only the leading numeric dot-separated components are read, so a suffixed
    build string (`0.8.0-rc1`) still compares as `0.8.0` rather than being
    treated as unknown.
    """
    parts: list[int] = []
    for chunk in raw.strip().split("."):
        digits = ""
        for ch in chunk:
            if not ch.isdigit():
                break
            digits += ch
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts) if parts else None


async def _check_pgvector_version() -> None:
    """Require pgvector >= 0.8.0, which is where `hnsw.iterative_scan` landed.

    This is not cosmetic. Postgres accepts `SET LOCAL hnsw.iterative_scan` on
    an older backend as an unrecognised *placeholder* GUC — no error, no
    warning — and the extension simply ignores it. Filtered semantic search
    would then keep silently dropping post-filter candidates while the code
    looks like it asked for the fix. Failing at startup makes that impossible.
    """
    async with async_session() as session:
        result = await session.execute(
            text("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
        )
        row = result.first()
    if row is None:
        # Extension not installed yet (fresh database before `make db-init` /
        # the first migration). Alembic creates it; the dim guard above takes
        # the same "defer to migrations" stance.
        return
    parsed = _parse_pgvector_version(str(row[0]))
    if parsed is None or parsed < MIN_PGVECTOR_VERSION:
        logging.getLogger(__name__).critical(
            "pgvector %s is too old: filtered semantic search needs "
            "hnsw.iterative_scan, which requires pgvector >= %s. Older "
            "versions accept the setting as an unknown placeholder GUC and "
            "silently run the non-iterative plan, which loses recall on every "
            "filtered search. Upgrade the pgvector extension "
            "(ALTER EXTENSION vector UPDATE) or the database image.",
            row[0],
            ".".join(str(p) for p in MIN_PGVECTOR_VERSION),
        )
        sys.exit(1)
    if parsed < PGVECTOR_HNSW_VACUUM_FIXED_VERSION:
        from src.services.vector_index import INDEX_NAME

        logging.getLogger(__name__).warning(
            "pgvector %s predates the HNSW vacuum fixes of 0.8.3 (possible "
            "index corruption) and %s; this server's vector index is HNSW and "
            "is vacuumed continuously. Upgrade the extension binaries (the "
            "database image), run ALTER EXTENSION vector UPDATE, then rebuild "
            "the vector index once: REINDEX INDEX CONCURRENTLY %s. Starting "
            "anyway.",
            row[0],
            ".".join(str(p) for p in PGVECTOR_HNSW_VACUUM_FIXED_VERSION),
            INDEX_NAME,
        )


def _configure_body_budget() -> None:
    """Derive, check and install the /mcp body-memory budget (#322 D2).

    Logs the resolved derivation once (WARNING when no cgroup limit was
    readable). Refuses to start — CRITICAL, exit 1, like the other startup
    guards — when the large lane cannot hold one maximum request body, the
    small lane one envelope, or a budget exceeds the safe allocation of the
    readable limit: a server whose documented write cap silently cannot work
    is worse than one that does not start.
    """
    try:
        body_budget.configure(settings)
    except body_budget.BodyBudgetConfigError as exc:
        logging.getLogger(__name__).critical("%s", exc)
        sys.exit(1)


def _check_openat2_support() -> None:
    """Refuse to start where a beneath-root lookup is impossible (#87).

    Every directory descriptor below a vault root is obtained with one
    `openat2(RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS | RESOLVE_NO_MAGICLINKS)`,
    and there is deliberately **no fallback** to the per-component walk it
    replaced. A server that cannot enforce containment should not accept its
    first write, so this runs before one can arrive — and the guarantee would
    otherwise degrade invisibly, since every test runs on a kernel that has
    the syscall.

    Two causes, both named in the message because they need different fixes:
    a kernel older than 5.6, or a container seccomp profile that blocks the
    syscall (an older Docker default does, returning `EPERM` or `ENOSYS`
    depending on the profile's default action).

    The probe is **read-only and creates nothing** — one `openat2` of `"."`
    relative to a descriptor of the process's own working directory — which is
    why it can be a startup guard rather than a per-root probe like
    `probe_publication` (D21). It is not redundant with the refusal at the call
    site: this answers for the process at startup, the call site is what a
    future caller cannot get around, and `MCP_SANDBOX_MODE` — which skips this
    guard as it skips the others — is the one configuration in which a call
    site can be reached with the syscall unavailable.
    """
    try:
        vault_fs.probe_beneath_root_lookup()
    except vault_fs.UnsupportedFilesystem as exc:
        logging.getLogger(__name__).critical(
            "Cannot perform a beneath-root path lookup: %s Every vault write "
            "anchors to a directory descriptor obtained this way, and there is "
            "no safe fallback to opening one path component at a time — an "
            "ancestor renamed out of the vault between two such opens yields a "
            "descriptor outside the root while the tool reports success. "
            "Upgrade the kernel to 5.6 or newer, or allow openat2 in the "
            "container's seccomp profile.",
            exc,
        )
        sys.exit(1)


def _check_mount_identity_support() -> None:
    """Warn — and keep serving — when `statx` cannot report a mount id.

    `STATX_MNT_ID` is Linux 5.8 and is what lets transfer publication refuse a
    destination on a mount beneath the vault root *before* a body streams. It is
    a **transfer-write minimum, not a whole-server floor**, and the difference
    decides what this does.

    Without it `mount_id_of` raises and `request_upload`, `import_from_url` and
    `PUT /transfer/upload` refuse — the safe direction, since the alternative is
    consuming a whole body and failing `EXDEV` at the publish. Everything else —
    reads, search, every note tool, the panel, OAuth, downloads — is correct and
    unaffected. Exiting here would trade a transfer-only capability for a
    whole-server outage, which is the false-positive direction this codebase
    treats as the expensive failure.

    So: one warning naming exactly what is degraded, the verdict recorded for
    `/health`, and the server starts. Read-only, and skipped under
    `MCP_SANDBOX_MODE` alongside the other startup guards.
    """
    try:
        vault_fs.probe_mount_identity()
    except vault_fs.UnsupportedFilesystem as exc:
        vault_fs.record_mount_identity_support(False)
        logging.getLogger(__name__).warning(
            "Transfer writes are unavailable on this kernel: %s "
            "statx(2)'s STATX_MNT_ID (Linux 5.8) is how publication refuses a "
            "destination on a mount beneath the vault root before a body is "
            "streamed, and there is no safe substitute — st_dev compares equal "
            "across a same-filesystem bind mount. request_upload, "
            "import_from_url and PUT /transfer/upload will refuse; every other "
            "path — reads, search, the note tools, downloads, the panel — is "
            "unaffected. This is a transfer-write minimum, not a server floor, "
            "so the server is starting. /health reports it as "
            "transfer_mount_check_available.",
            exc,
        )
        return
    vault_fs.record_mount_identity_support(True)


async def _validate_fts_configs() -> None:
    """Fail fast at startup if `FTS_CONFIGS` names a text-search config that
    isn't installed in this Postgres instance (e.g. a typo), so a bad config
    surfaces with a clear message instead of silent zero-result keyword
    searches. Delegates to `src.services.fts.validate_fts_configs`.
    """
    from src.services.fts import validate_fts_configs

    async with async_session() as session:
        await validate_fts_configs(session)


async def _check_settings_fingerprint(
    *, key: str, current: str, kind: str, repair: str
) -> None:
    """The one body both fingerprint guards run, so their dispositions cannot
    drift apart.

    Two fingerprints, one comparison rule, **one implementation**. The first
    draft of this change gave keyword vectors a warn-and-serve branch on the
    reasoning that a stale stemmer is merely *incomplete*; that reasoning does
    not survive the actual failure. Under `english` the token `running` is
    stored as the lexeme `run`, so a `simple` query for `run` matches a note
    that does not contain the word — a false positive, indistinguishable from a
    real hit, handed to an agent that acts on it without a human ever seeing
    the query. Both kinds therefore fail closed, and sharing the body is what
    makes "identical disposition" a structural fact rather than a coincidence
    two functions happen to preserve.

    The dispositions (design D7):

    - **table absent** — return, deferring to alembic, exactly as
      `_check_embedding_dim` defers when its column is not there yet.
      `state_table_exists` asks with `to_regclass` rather than selecting from
      the table, because a `SELECT` against a missing relation aborts the
      transaction and the guard could then not go on to defer.
    - **ABSENT** — adopt: record the current fingerprint and warn that it was
      *assumed, not verified*. Refusing here would take every existing
      deployment down on upgrade over a configuration nobody changed.
    - **MATCH** — silent.
    - **DIFFERS** — CRITICAL naming both fingerprints and the fields that
      differ, pointing at the workflow that repairs that kind of row, then
      `sys.exit(1)`.
    - **UNREADABLE** — the same refusal, saying the stored value could not be
      interpreted, and **writing nothing**. Overwriting a claim this build
      cannot read would convert it into a confident false one.

    Startup never rewrites a fingerprint it has just refused on: only the
    maintenance workflows write one after the initial adoption. A guard that
    can clear its own refusal is not a guard.
    """
    log = logging.getLogger(__name__)
    async with async_session() as session:
        if not await state_table_exists(session):
            # Not migrated yet (023). Alembic owns the table; deciding now
            # would mean adopting a fingerprint into a database that has
            # nowhere to keep it.
            return
        verdict = compare_fingerprint(await get_state(session, key), current)

        if verdict.status is FingerprintStatus.MATCH:
            return

        if verdict.status is FingerprintStatus.ABSENT:
            await set_state(session, key, current)
            await session.commit()
            log.warning(
                "No %s fingerprint was stored, so the current one was adopted: "
                "%s. It is assumed, not verified — nothing checked that the "
                "existing rows were produced under this configuration. If you "
                "changed it in this same deploy, run `%s` now.",
                kind,
                current,
                repair,
            )
            return

        if verdict.status is FingerprintStatus.DIFFERS:
            log.critical(
                "Stored %s fingerprint does not match this configuration. "
                "stored=%s current=%s differing_fields=%s. The stored rows "
                "were produced under the stored configuration and nothing "
                "will re-derive them on its own, so serving them under this "
                "one would answer wrongly with nothing to notice. Run `%s` to "
                "rebuild them under the new configuration, or restore the "
                "configuration the stored fingerprint names.",
                kind,
                verdict.stored,
                verdict.current,
                ", ".join(verdict.fields),
                repair,
            )
        else:  # FingerprintStatus.UNREADABLE
            log.critical(
                "Stored %s fingerprint could not be interpreted: %s "
                "stored=%s current=%s. It is left exactly as it is — a value "
                "this build cannot read must not be overwritten with a "
                "confident one. Run `%s` to rebuild the rows and record this "
                "configuration, or start a build that understands the stored "
                "value.",
                kind,
                verdict.reason,
                verdict.stored,
                verdict.current,
                repair,
            )
    sys.exit(1)


async def _check_embedding_fingerprint() -> None:
    """Refuse to start when the stored vectors were built under a different
    embedding configuration than this process is running (#206).

    The dimension guard above reads the live column width from `pg_attribute`
    — a *physical* fact about the table — so it catches a dump restored into a
    differently configured deployment and cannot catch a **same-dimension model
    swap**. bge-m3 for another 1024-dim model mixes two vector spaces in one
    column permanently and makes cosine distance meaningless, silently, with
    every startup after it clean. Both guards stay: they answer different
    questions.
    """
    await _check_settings_fingerprint(
        key=KEY_EMBEDDING_FINGERPRINT,
        current=embedding_fingerprint(),
        kind="embedding",
        repair="make reset-embeddings",
    )


async def _check_fts_fingerprint() -> None:
    """Refuse to start when the stored tsvectors were built under a different
    `FTS_CONFIGS` than this process is running (#206).

    Runs after `_validate_fts_configs()`, deliberately, so a *misspelled*
    config name still fails with that check's own message listing the
    configurations the database has, rather than as an opaque fingerprint
    diff. This refusal is only reached by a name that exists.

    There is always a second exit, which is what distinguishes this from an
    outage: putting `FTS_CONFIGS` back to the value the stored fingerprint
    names clears the refusal immediately, with no rebuild at all.
    """
    await _check_settings_fingerprint(
        key=KEY_FTS_FINGERPRINT,
        current=fts_fingerprint(),
        kind="keyword (FTS)",
        repair="make rebuild-tsvectors",
    )


async def _warn_missing_keyword_excerpts() -> None:
    """One WARNING naming how many keyword vectors have no stored excerpt
    (#344, design D5): every row written before migration 031, until its note
    is edited or `make rebuild-tsvectors` runs. Ranking is right regardless
    (031 re-headed every vector in SQL); only `keyword_search`'s snippet is
    missing for those rows, and the tool says so per call. Never a refusal,
    never `/health`: an absent snippet is an ergonomic gap, not a wrong answer.
    """
    from sqlalchemy import text as _text

    log = logging.getLogger(__name__)
    async with async_session() as session:
        if (await session.execute(
            _text("SELECT to_regclass('notes_metadata')")
        )).scalar() is None:
            return
        try:
            count = (await session.execute(_text(
                "SELECT count(*) FROM notes_metadata "
                "WHERE content_tsvector IS NOT NULL AND body_excerpt IS NULL"
            ))).scalar() or 0
        except Exception as exc:  # the column is 031's; defer to alembic
            log.debug("keyword excerpt count skipped: %s", exc)
            return
    if count:
        log.warning(
            "%d note(s) have a keyword vector but no stored excerpt (indexed before "
            "migration 031): keyword_search shows no snippet for them until they are "
            "edited or `make rebuild-tsvectors` (the Kubernetes rebuild Job) runs once. "
            "Ranking is unaffected.",
            count,
        )


OIDC_LOCKOUT_MESSAGE = (
    "LOCAL_LOGIN_ENABLED=false and no active admin is linked to single sign-on "
    "under OIDC_ISSUER: nobody can sign in to the panel as an administrator. "
    "Recovery: set LOCAL_LOGIN_ENABLED=true, restart, sign in with a local admin "
    "password and link an admin (user edit page, Single sign-on). The MCP "
    "endpoint is unaffected."
)


async def _warn_oidc_lockout() -> None:
    """#416 D13: with OIDC enabled and password sign-in disabled, count the
    active admins bound under the configured issuer; zero logs one CRITICAL
    naming the recovery step. **Never a refusal** — an outage of one login
    method must not become an outage of `/mcp` — and a failure of the query
    itself is a WARNING (class name only) and startup continues."""
    if not (settings.oidc_enabled and not settings.local_login_enabled):
        return
    from sqlalchemy import func as _func, select as _select

    from src.models.db import User

    log = logging.getLogger(__name__)
    try:
        async with async_session() as session:
            count = (await session.execute(
                _select(_func.count(User.id)).where(
                    User.is_admin.is_(True),
                    User.is_active.is_(True),
                    User.oidc_issuer == settings.oidc_issuer,
                    User.oidc_subject.is_not(None),
                )
            )).scalar_one()
    except Exception as exc:  # noqa: BLE001 - a warning, never a refusal
        log.warning(
            "OIDC lockout check skipped: the reachable-admin count failed (%s)",
            type(exc).__name__,
        )
        return
    if count == 0:
        log.critical(OIDC_LOCKOUT_MESSAGE)


def _log_index_exclusion() -> None:
    """#392: say once at startup, where the operator looks, that the index
    leaves sync-conflict copies out (the files themselves are untouched).
    Nothing is logged while `INDEX_EXCLUDE_CONFLICT_FILES` is off."""
    if settings.index_exclude_conflict_files:
        logging.getLogger(__name__).info(
            "Index exclusion: sync-conflict copies are not indexed "
            "(INDEX_EXCLUDE_CONFLICT_FILES=true)"
        )


def _log_retrieval_fingerprint() -> None:
    """One INFO line naming the non-stored retrieval fingerprint (heading-chunks
    D7): the embedding fingerprint's fields, the chunking version and the
    query instruction's digest — never the instruction text. Never compared,
    so it can never refuse startup."""
    from src.services.index_state import retrieval_fingerprint

    logging.getLogger(__name__).info("Embedding retrieval: %s", retrieval_fingerprint())


async def _warm_embedding_model() -> None:
    """Pre-load the embedding model so the first semantic_search after startup
    isn't a cold reload. Combined with OLLAMA_KEEP_ALIVE the model then stays
    resident. Best-effort: any failure is logged, never fatal. Ollama only —
    the OpenAI provider has no local warm state.
    """
    if settings.embedding_provider != "ollama":
        return
    try:
        from src.services.embeddings import get_embedding

        # Through the shared layer, as a query: it warms the path a search
        # takes, query instruction included (heading-chunks D7).
        await get_embedding("warmup", kind="query")
        logging.getLogger(__name__).info(
            "Embedding model warm-up complete (keep_alive=%s)",
            settings.ollama_keep_alive,
        )
    except Exception as e:  # noqa: BLE001 - warm-up must never block startup
        logging.getLogger(__name__).warning(
            "Embedding model warm-up failed (non-fatal): %s", e
        )


def _on_indexer_done(task: asyncio.Task) -> None:
    """Record the indexer task's end for `/health` (#308, D4).

    Cancellation is the lifespan shutting down and is not a failure. Anything
    else — an exception, or a return from a loop that should run forever — is
    recorded as "task not running", which `/health` reports as `degraded`:
    before this, a dead indexer left the server serving stale search with a
    `status: ok` health check and one CRITICAL log line as the only signal.
    """
    if task.cancelled():
        logging.getLogger(__name__).info("Indexer task cancelled (lifespan shutdown)")
        return
    indexer_health.mark_task_stopped()
    exc = task.exception()
    if exc is not None:
        logging.getLogger(__name__).critical(
            "Indexer task died with unhandled exception", exc_info=exc
        )
    else:
        logging.getLogger(__name__).warning("Indexer task exited without exception (should run forever)")


async def _publish_first_root_snapshot() -> None:
    """Run the vault-root overlap detection once, before this process serves.

    **It does not exit on failure, and it does not open the gate.** A detection
    failure is not a per-root failure — a root that cannot be opened is a
    per-user verdict the snapshot carries — so the only way this raises is that
    the user enumeration failed, which means the database is unavailable and the
    tools cannot serve regardless. The right posture is the one
    `_check_mount_identity_support` takes: log at ERROR, keep serving the panel
    so the operator can see what happened, and retry at the next entry point.

    What keeps that safe is the readiness state on the other side: until a
    snapshot is published, `vault._vault_root` refuses every multi-user caller
    with `VaultRootNotReady`. A failed first detection therefore leaves the
    process **closed**, not permissive.
    """
    try:
        await vault_overlap.detect_and_publish()
    except Exception as e:  # noqa: BLE001 - a failed detection must not exit
        logging.getLogger(__name__).error(
            "Vault-root overlap detection failed at startup; every multi-user "
            "tool call is refused until a later entry point publishes a "
            "snapshot: %s",
            e,
        )


def _log_panel_csp_mode() -> None:
    """Say once, at startup, which panel CSP mode is in force (#195).

    `PANEL_CSP` is the rollback lever: `report-only` and `off` exist so a
    policy that breaks a panel control can be backed out with one `.env` line
    and a recreate. A rollback nobody remembers to undo leaves the panel
    without an enforced policy indefinitely, so anything other than `enforce`
    is also logged at WARNING, where it is seen.
    """
    log = logging.getLogger(__name__)
    mode = settings.panel_csp
    log.info("Panel CSP: PANEL_CSP = %s", mode)
    if mode != "enforce":
        log.warning(
            "Panel CSP is not enforced (PANEL_CSP = %s): panel, login and "
            "consent pages are served without an enforcing "
            "Content-Security-Policy",
            mode,
        )


def _log_unknown_arguments_mode() -> None:
    """Warn once, at startup, when undeclared tool arguments are ignored (#295).

    `MCP_REJECT_UNKNOWN_ARGUMENTS=false` is the rollback for a client found to
    send extras. While it is in force a misspelled filter silently returns
    unfiltered results again, so — like a `PANEL_CSP` rollback — it is logged
    at WARNING, where a forgotten rollback is seen.
    """
    if not settings.mcp_reject_unknown_arguments:
        logging.getLogger(__name__).warning(
            "MCP tools accept unknown arguments "
            "(MCP_REJECT_UNKNOWN_ARGUMENTS = false): undeclared arguments are "
            "silently ignored and input schemas do not forbid them"
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    # First, before any guard can fail: the panel's health page reads this
    # buffer, and the records worth reading most are the ones a startup guard
    # writes on its way to `sys.exit(1)`. Attached to the **root** logger at
    # ERROR, so it sees every module's errors without any of them opting in;
    # process-lifetime only, no schema — see `src/services/error_log.py`.
    error_log.attach()
    # The `route` field's template table (#456). Already registered at module
    # end; again here, idempotently, so a route added after import is covered.
    register_route_templates(app)
    _log_panel_csp_mode()
    _log_unknown_arguments_mode()
    warn_admin_password_in_environment()
    concurrency_controller = concurrency.reset_controller(settings)
    # Wrapped so the suppressor's outstanding counts are flushed on **every**
    # exit path, the sandbox-mode early return included. A window still holding
    # a withheld count when the process stops takes the count with it, and the
    # log then under-reports for good.
    try:
        if settings.mcp_sandbox_mode:
            logging.getLogger(__name__).warning(
                "MCP_SANDBOX_MODE active — skipping DB check and indexer. "
                "Tools are registered but cannot run. Registry-eval only."
            )
            # No indexer runs here by design: `/health` says `disabled`, which
            # does not by itself make the top-level status `degraded`.
            indexer_health.mark_disabled()
            # #367: no probe and no transport line; `/health` reads
            # `disabled` when RERANK_URL is set, else `absent`.
            rerank_service.mark_sandbox()
            # Sandbox mode still has to be *ready*: the admission gate refuses
            # every multi-user caller until a snapshot is published, and a
            # sandbox that never publishes one would refuse every registered
            # tool for a reason the sandbox cannot fix. `detect_and_publish`
            # short-circuits here — it opens no root and no session.
            await _publish_first_root_snapshot()
            async with mcp.session_manager.run():
                yield
            return
        # #322: the /mcp body-memory budget, derived from this process's own
        # cgroup limit and checked here — the web application's startup —
        # never in `Settings`: the migration init container imports the
        # settings under a smaller limit and must not be refused for it.
        # First of the guards: it needs no database and no vault. Sandbox
        # mode bypasses `APIKeyMiddleware`, so it skips this like the rest.
        _configure_body_budget()
        _check_openat2_support()
        _check_mount_identity_support()
        # First database contact, deliberately: a strict `DATABASE_SSL_MODE`
        # whose session is not encrypted (or cannot be established) must fail
        # as itself, not as whatever the first query happened to be. Then the
        # embedding hop's line. Both below the sandbox short-circuit (#184/#185).
        await check_database_transport()
        # #324: the long-lived process must not be a PostgreSQL superuser.
        # After the transport assertion (so a strict-TLS failure reports as
        # itself) and below the sandbox short-circuit.
        await check_database_role()
        log_embedding_transport()
        _log_retrieval_fingerprint()
        _log_index_exclusion()
        await _check_embedding_dim()
        await _check_pgvector_version()
        await _validate_fts_configs()
        # After `_validate_fts_configs()`, deliberately: a misspelled config
        # name must fail with that check's own message listing what the
        # database has, not as an opaque fingerprint diff. Both sit below the
        # sandbox short-circuit, so `MCP_SANDBOX_MODE` skips them — it has no
        # database to read a fingerprint from and nothing it could verify.
        await _check_embedding_fingerprint()
        await _check_fts_fingerprint()
        # After the fingerprint guards, so their more specific "run the reset"
        # message wins. Exits only on a proven mismatch: an unreachable server
        # is logged and embedding stays withheld in the provider (#425 D1).
        if settings.embedding_provider == "tei":
            tei_check = await verify_tei_server()
            if tei_check.status == "mismatch":
                sys.exit(1)
        # #344: a count, a WARNING, nothing else — see the function.
        await _warn_missing_keyword_excerpts()
        # #416 D13: one CRITICAL when password sign-in is off and no admin can
        # sign in with SSO. Never exits.
        await _warn_oidc_lockout()
        # #367 (D8): the optional reranker. Its transport line, then one
        # two-order probe that needs no database. A failure disables reranking
        # with one CRITICAL and **never exits** — a reranker outage must not
        # take down the vault — and starts the bounded background re-probe.
        reprobe_task = None
        if settings.rerank_url:
            log_rerank_transport()
            if not await rerank_service.startup_probe():
                reprobe_task = asyncio.create_task(rerank_service.reprobe_loop())
        # E1 — **synchronously, before the app serves, and before the indexer
        # task exists.** An asynchronously-published snapshot is not startup
        # enforcement: a tool call between the first accepted connection and the
        # first published snapshot would be served against roots nothing had
        # checked, which is the whole window this guard exists to close,
        # reopened once per restart. Placed after the fingerprint guards so a
        # misconfigured deployment still fails with their own messages.
        await _publish_first_root_snapshot()
        # #188 (D8): this run's coverage row, then the 60 s flush that turns
        # the event-time counter accumulator into durable rows and advances the
        # run's watermark whatever the traffic. Registration never blocks
        # serving: a failed insert is retried by the next flush.
        await concurrency_counters.register_run(controller=concurrency_controller)
        counters_task = asyncio.create_task(concurrency_counters.run_flush_loop())
        # Fire-and-forget so a ~15s cold load doesn't block the app from serving.
        # The lifespan frame stays suspended at `yield`, keeping this referenced.
        warmup_task = asyncio.create_task(_warm_embedding_model())
        indexer_task = asyncio.create_task(run_indexer_loop())
        indexer_task.add_done_callback(_on_indexer_done)
        try:
            async with mcp.session_manager.run():
                yield
        finally:
            warmup_task.cancel()
            indexer_task.cancel()
            counters_task.cancel()
            try:
                await counters_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            try:
                await asyncio.wait_for(asyncio.shield(indexer_task), timeout=10.0)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass
            # The embedding provider's pooled client (#281, D14): after the
            # indexer has stopped issuing requests, before the engine goes.
            # Best-effort — a close that fails must not turn a clean shutdown
            # into a traceback.
            try:
                await close_provider_client()
            except Exception as e:  # noqa: BLE001 - shutdown, never fatal
                logging.getLogger(__name__).error(
                    f"Closing the embedding provider client failed: {e}"
                )
            # #367: the re-probe task first, then the rerank client.
            try:
                await rerank_service.stop_task(reprobe_task)
                await rerank_service.close_rerank_client()
            except Exception as e:  # noqa: BLE001 - shutdown, never fatal
                logging.getLogger(__name__).error(
                    f"Closing the rerank client failed: {type(e).__name__}"
                )
            # The refusal coalescer's last flush, **before `engine.dispose()`**:
            # every window still holding a pending count writes the row it owes
            # while a connection is still obtainable. After the dispose there
            # is nothing to write with, and the counts would simply be lost.
            #
            # `flush_all`, not `flush_expired`: the periodic one deliberately
            # leaves a window that is still *open* alone, because inside its
            # interval more refusals may arrive and coalescing them is the
            # point. At shutdown that reasoning inverts — there is no next tick
            # and no next refusal — so an open window's pending count is lost
            # unless it is retired now. Using the periodic flush here silently
            # dropped the current interval on every clean restart.
            #
            # Best-effort, like every other shutdown step: a database already
            # going away must not turn a clean shutdown into a traceback.
            try:
                concurrency_controller.shutdown()
                await flush_all()
            except Exception as e:  # noqa: BLE001 - shutdown, never fatal
                logging.getLogger(__name__).error(
                    f"Refusal flush at shutdown failed: {e}"
                )
            # #188 (D8): the shutdown flush — after the refusal coalescer's
            # `flush_all()` (whose own checkouts it then counts) and before
            # `engine.dispose()`. It sets `completed_through` to exactly now and
            # `clean_shutdown`, which is what makes the gap to the next run
            # covered. Without it (a hard kill) that gap reads uncovered.
            try:
                await concurrency_counters.flush(clean=True)
            except Exception as e:  # noqa: BLE001 - shutdown, never fatal
                logging.getLogger(__name__).error(
                    f"Concurrency counter flush at shutdown failed: {e}"
                )
            # Explicitly close pooled database connections during application
            # shutdown (important for reloads and test/application lifecycles).
            concurrency_controller.shutdown(close_writers=True)
            await engine.dispose()
    finally:
        concurrency_controller.shutdown(close_writers=True)
        security_events.flush_suppression_summaries()


app = FastAPI(title="Obsidian MCP", lifespan=lifespan)

def _rate_limit_handler(request: Request, exc: RateLimitExceeded):
    """Record the 429, then answer exactly as slowapi would have.

    This is the one hook every rate-limited route in the app passes through, so
    it is the only place a 429 has to be recorded — a per-route record would be
    N chances to forget one and would miss the next route somebody adds. The
    response is slowapi's own, returned unchanged: the record is a side effect
    and may not alter what the caller sees, and if the delegate's signature ever
    changes the app fails at startup rather than at the first 429.
    """
    limit_count = None
    window_seconds = None
    try:
        item = getattr(getattr(exc, "limit", None), "limit", None)
        limit_count = getattr(item, "amount", None)
        window_seconds = item.get_expiry() if item is not None else None
    except Exception:  # noqa: BLE001 - never let telemetry break a 429
        pass
    address = security_events.client_ip(request)
    # The /token 429 carries the RFC 8707 class without reading the body
    # (#357): a refused request spends nothing, so parsing its form here
    # would hand an attacker CPU at the moment the limiter says no.
    token_route = _route_path(request) == "/token"
    security_events.emit(
        "rate_limit_exceeded",
        subject=security_events.subject_for(ip=address),
        route=request.url.path,
        method=request.method,
        client_ip=address,
        limit_count=limit_count,
        window_seconds=window_seconds,
        resource_class=(
            oauth_resource.UNCLASSIFIED_RATE_LIMITED if token_route else None
        ),
    )
    return _rate_limit_exceeded_handler(request, exc)


def _route_path(request: Request) -> str | None:
    try:
        return request.url.path
    except Exception:  # noqa: BLE001 - telemetry may not raise
        return None


async def _validation_error_handler(request: Request, exc: RequestValidationError):
    """FastAPI's 422, plus the RFC 8707 class on the OAuth routes (#357).

    Route-aware: only `/authorize` and `/token` are touched. A `GET /authorize`
    is classified from its **query string only**; `POST /authorize` and
    `/token` are `unclassified_malformed` and their body is never read.
    """
    path = _route_path(request)
    if path in ("/authorize", "/token"):
        if path == "/authorize" and request.method == "GET":
            oauth_resource.begin(request, request.query_params.getlist("resource"))
        else:
            oauth_resource.set_fixed(request, oauth_resource.UNCLASSIFIED_MALFORMED)
        oauth_resource.finish(request)
    return await request_validation_exception_handler(request, exc)


app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_handler)
app.add_exception_handler(RequestValidationError, _validation_error_handler)

def _install_proxy_headers(target: FastAPI) -> list[str]:
    """Honour `X-Forwarded-Proto`/`-For` from the peers `TRUSTED_PROXY_IPS` names.

    Scheme-aware redirects (the trailing-slash one on `/mcp`) need the header
    to keep the `https://` scheme, and every limiter in the process keys on the
    address this middleware resolves — which is why the list is one setting and
    not a literal here (#189). The value is already canonical: `Settings`
    rewrites `192.168.0.10/24` to `192.168.0.0/24` at boot, because the
    un-canonicalised string is what uvicorn's own parse turns into a literal
    matching no peer.

    An empty setting installs **no** middleware rather than a middleware
    trusting nobody. The two behave identically, and not adding it says so in
    the middleware stack, which is where an operator looks.

    The effective list is logged once at import, i.e. at startup: a trust
    boundary nobody can read from the logs is a trust boundary nobody audits.
    """
    trusted = list(settings.trusted_proxy_ips)
    log = logging.getLogger(__name__)
    if not trusted:
        log.info(
            "Proxy header trust: TRUSTED_PROXY_IPS is empty — X-Forwarded-* "
            "ignored from every peer"
        )
        return trusted
    target.add_middleware(ProxyHeadersMiddleware, trusted_hosts=trusted)
    log.info("Proxy header trust: TRUSTED_PROXY_IPS = %s", ", ".join(trusted))
    return trusted


_trusted_proxy_ips = _install_proxy_headers(app)

# Reject forged Host headers at the application boundary. This complements
# FastMCP's DNS-rebinding checks and also protects OAuth/admin routes.
app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.allowed_hosts)

# GZip compression for responses >= 1000 bytes
app.add_middleware(GZipMiddleware, minimum_size=1000)

from starlette.middleware.sessions import SessionMiddleware
# Browsers refuse Secure cookies on plain HTTP, so only localhost dev uses
# insecure cookies. BASE_URL is authoritative for proxy deployments.
# SessionMiddleware is always required: verify_csrf runs on all /admin routes
# regardless of multi_user_mode, and it depends on request.session.
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.secret_key,
    max_age=settings.session_max_age,
    https_only=settings.base_url.startswith("https://"),
    same_site="lax",
    session_cookie=settings.session_cookie_name,
)

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["Authorization", "Content-Type", "X-CSRF-Token"],
)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    # The panel CSP (#195). Applied only to HTML rendered by the panel, auth
    # and consent template instances — their context processor marks the
    # request — so the transfer pages keep their own stricter policy and
    # FastAPI's /docs pages get none. An enforcing policy already on the
    # response is never overwritten. See `src/services/panel_csp.py`.
    panel_csp.apply_policy(request, response, settings.panel_csp)
    return response


# OAuth routes (public endpoints)
app.include_router(oauth_router)

# API routes (protected by Traefik OAuth)
app.include_router(api_router)

# Capability-token transfer routes. Public by design: no OAuth chain in
# Traefik and no `APIKeyMiddleware` in the app — `APIKeyMiddleware` wraps only
# the `/mcp` mount, and `RootMCPProxyMiddleware` only rewrites a bare `/`, so a
# `/transfer/*` request carrying a bearer transfer token reaches these routes
# untouched. `tests/test_transfer_routes.py` asserts that rather than trusting
# it. Each handler authenticates its own request from the token row.
app.include_router(transfer_router)

# Panel assets (Chart.js, panel.js) served from this app rather than a CDN — see
# the comment in `src/control_panel/templates/base.html`. Mounted under
# `/admin/` because that is the prefix Traefik already routes to this app for
# the panel; a top-level `/static` would match no router on the production
# deploy. `StaticFiles` serves GET/HEAD only and resolves nothing outside its
# own directory.
app.mount(
    "/admin/static",
    StaticFiles(directory=os.path.join(os.path.dirname(__file__), "control_panel", "static")),
    name="panel-static",
)

# Control panel routes at /admin (protected by Traefik OAuth)
app.include_router(panel_router)

# Admin user-management routes at /admin/users (admin-gated; in single-user
# mode the sentinel is admin so the routes work too, but the sidebar link
# is hidden when `multi_user_mode=False`).
from src.control_panel.users import router as users_router
app.include_router(users_router)

# Multi-user auth routes (login / logout / bootstrap registration).
# Mounted only in multi-user mode so single-user mode preserves the existing
# Traefik-OAuth-only path; the routes would 404 in that case anyway since
# `SessionMiddleware` isn't active.
if settings.multi_user_mode:
    from src.auth.routes import router as auth_router
    app.include_router(auth_router)


@app.get("/health")
async def health():
    """Liveness, plus whether the named-staging fallback is in use.

    `vault_named_staging_fallback_active` is process state — true once a call
    has *actually* staged under a name because this vault's filesystem cannot
    allocate an unnamed inode and `VAULT_ALLOW_NAMED_STAGING_FALLBACK` is set.
    One field for both write paths, because there is one flag for both (D27).

    It reports false while nothing has staged under a name, including where the
    flag is set and every root supports unnamed staging: the distinction between
    "an operator enabled this defensively" and "this mount is taking the
    fallback" is the whole point of reporting it.

    `transfer_mount_check_available` is the startup verdict on `statx`'s
    `STATX_MNT_ID` (Linux 5.8) — `false` means transfer *writes* refuse on this
    kernel while every other path is unaffected, and `null` means the probe
    never ran (`MCP_SANDBOX_MODE`, or a process that has no lifespan). It is
    reported as found rather than guessed.

    It **never probes.** A probe writes, and a health check must not create a
    file in the vault — nor may it be the thing that decides a root's staging
    mode. The mount-identity probe is read-only, but it belongs to startup: a
    health check must not be where a capability verdict is made either.

    `indexer` (#308, D4) is the indexer's failure accounting, read from
    in-process state (`src/services/indexer_health.py`): `status`
    (`ok` | `degraded` | `disabled`), `task_running`, `failing_scopes`,
    `embedding_failing_scopes`, `max_consecutive_failures`,
    `quarantined_notes` and `last_success_at`. When it is `degraded` — the
    indexer task is dead, any index / embedding / incomplete-re-derive /
    enumeration counter has reached `INDEXER_DEGRADED_AFTER_FAILURES`, or a
    note is quarantined — the top-level `status` is `degraded` too.
    `disabled` (`MCP_SANDBOX_MODE`) does not by itself degrade the top level.

    `rerank` (#367) is `enabled`, `disabled` (the probe failed or was skipped
    in sandbox mode) or `absent` (no `RERANK_URL`). It never names the URL,
    host, reason or a count, never probes, and `disabled` does **not** make
    the top-level `status` `degraded`: reranking is an opt-in quality layer
    and every `rerank=true` response states its absence.

    **The HTTP status is 200 in every case.** Kubernetes uses this endpoint
    for liveness, and a restart loop cannot repair vault content or an
    embedding-provider outage; monitors alert on the `status` field instead.
    **Counts only**: no path, error text, SQLSTATE or user id — the endpoint
    is unauthenticated and publicly routed.
    """
    indexer = indexer_health.snapshot()
    return JSONResponse(
        {
            "status": "degraded" if indexer["status"] == "degraded" else "ok",
            "indexer": indexer,
            "vault_named_staging_fallback_active": (
                vault_fs.named_staging_fallback_active()
            ),
            "transfer_mount_check_available": (
                vault_fs.mount_identity_available()
            ),
            "rerank": rerank_service.health_state(),
        }
    )


# MCP handler used by both /mcp mount and root proxy
async def mcp_handler(scope, receive, send):
    await mcp.session_manager.handle_request(scope, receive, send)


# Mount MCP at /mcp with API key auth
app.mount("/mcp", APIKeyMiddleware(mcp_handler))


class MCPSlashRewriteMiddleware:
    """Rewrite /mcp to /mcp/ so Starlette's Mount doesn't 307 redirect.

    Many MCP clients (including claude.ai) don't follow redirects on POST,
    which breaks the OAuth discovery flow.
    """

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] == "http" and scope["path"] == "/mcp":
            scope = dict(scope, path="/mcp/", raw_path=b"/mcp/")
        await self.app(scope, receive, send)


class BodyLimitMiddleware:
    """Refuse a body larger than a form or a small JSON document needs, with a 413.

    The panel, the sign-in, consent and OAuth routes read their body whole
    before they check anything, so without a bound an anonymous caller chose
    how much memory each request held. `/mcp` has its own body budget and
    `/transfer/` streams under its own limits, so both pass through.

    A declared length over the limit is refused at once. Otherwise the body is
    read, up to the limit, when the app first asks for it, and handed on whole:
    a 404 or a rate-limit 429 waits for no body. Past the limit the 413 is sent
    from here and the app is told the client left, the one ending every route
    already has to survive; whatever it still answers is dropped.

    A multipart body in a charset other than UTF-8 is refused here too, with a
    400. Starlette decodes the fields with whatever codec the caller names, and
    some raise while others yield lone surrogates that raise further on.
    """

    LIMIT = 1024 * 1024
    OAUTH_LIMIT = 64 * 1024
    _OAUTH_PATHS = frozenset({"/register", "/token", "/revoke"})

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if (
            scope["type"] != "http"
            or scope["method"] in ("GET", "HEAD", "OPTIONS")
            or scope["path"].startswith(("/mcp/", "/transfer/"))
        ):
            await self.app(scope, receive, send)
            return
        limit = self.OAUTH_LIMIT if scope["path"].rstrip("/") in self._OAUTH_PATHS else self.LIMIT
        declared = dict(scope.get("headers", [])).get(b"content-length", b"")
        if declared.isdigit() and int(declared[:20]) > limit:
            await self._refuse(scope, receive, send)
            return
        if self._foreign_charset(scope):
            await self._refuse(scope, receive, send, 400, "Multipart forms must be UTF-8")
            return
        body = bytearray()
        started = delivered = ended = refused = False

        async def bounded_receive():
            nonlocal delivered, ended, refused
            if ended:
                return {"type": "http.disconnect"}
            if delivered:
                return await receive()
            while True:
                message = await receive()
                if message["type"] != "http.request":
                    ended = True  # the client left before the body ended
                    return message
                body.extend(message.get("body", b""))
                if len(body) > limit:
                    ended = True
                    if not started:
                        refused = True
                        await self._refuse(scope, receive, send)
                    return {"type": "http.disconnect"}
                if not message.get("more_body", False):
                    delivered = True
                    return {"type": "http.request", "body": bytes(body), "more_body": False}

        async def guarded_send(message):
            nonlocal started
            if refused:
                return
            started = True
            await send(message)

        try:
            await self.app(scope, bounded_receive, guarded_send)
        except ClientDisconnect:
            if not ended:
                raise

    @staticmethod
    def _foreign_charset(scope: Scope) -> bool:
        """Whether Starlette would decode this multipart form as anything but UTF-8.

        The same header lookup, parser and codec lookup as `Request.form()`, so
        an odd header cannot mean one thing here and another there.
        """
        content_type, params = parse_options_header(Headers(scope=scope).get("Content-Type"))
        if content_type != b"multipart/form-data" or b"charset" not in params:
            return False
        try:
            return codecs.lookup(params[b"charset"].decode("latin-1")).name != "utf-8"
        except (LookupError, ValueError):
            return True

    @staticmethod
    async def _refuse(
        scope: Scope, receive: Receive, send: Send, status: int = 413, detail: str = "Request body too large"
    ) -> None:
        response = JSONResponse(
            {"detail": detail}, status_code=status, headers={"Connection": "close"}
        )
        await response(scope, receive, send)


class RootMCPProxyMiddleware:
    """Intercept POST/GET/DELETE to / with Bearer token and route to MCP.

    Some MCP clients (e.g. OpenWebUI) strip the path and send requests to root.
    Without this, those requests hit the OAuth-protected panel router and fail.
    Supports both omcp_ API keys and OAuth Bearer tokens.
    """

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] == "http" and scope["path"] in ("/", ""):
            headers = dict(scope.get("headers", []))
            # Bytes, as sent (they need not be UTF-8), and the scheme in any case.
            if headers.get(b"authorization", b"")[:7].lower() == b"bearer ":
                # Rewrite into the normal mounted MCP route. Calling the MCP
                # handler directly here would bypass every middleware already
                # wrapped by ``self.app`` (TrustedHost, CORS, proxy headers,
                # security headers, sessions, and gzip).
                scope = dict(scope, path="/mcp/", raw_path=b"/mcp/")
        await self.app(scope, receive, send)


# Inside the root proxy, so a call to `/` with a Bearer is seen as `/mcp/`.
app.add_middleware(BodyLimitMiddleware)
app.add_middleware(RootMCPProxyMiddleware)
app.add_middleware(MCPSlashRewriteMiddleware)

# Every route and mount is in place: register the effective route templates
# the `route` field of a security record is rendered as (#456). Never raises.
register_route_templates(app)
