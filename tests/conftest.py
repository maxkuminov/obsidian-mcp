"""Pytest configuration.

Forces an in-process default config so importing `src.config` succeeds even
when `.env` is missing on the test host. Individual tests can monkeypatch
specific settings as needed.
"""
import os
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Every `Settings` field, upper-cased — i.e. every environment variable that can
# change how the app is wired. Kept as a static list because it has to be known
# *before* `src.config` is imported. `tests/test_conftest_env_hermeticity.py`
# asserts it still matches `Settings.model_fields`, so adding a setting without
# adding it here is a test failure rather than a silent hole.
SETTINGS_ENV_KEYS = (
    "OIDC_ENABLED", "OIDC_ISSUER", "OIDC_CLIENT_ID", "OIDC_CLIENT_SECRET",
    "OIDC_REQUIRED_GROUP", "OIDC_SUBJECT_USER_IDS", "LOCAL_LOGIN_ENABLED",
    # OIDC provider profile (#416).
    "OIDC_TOKEN_AUTH_METHOD", "OIDC_EXTRA_SCOPES", "OIDC_DISPLAY_NAME", "OIDC_CA_FILE",
    "DATABASE_URL",
    # Superuser opt-out (#324).
    "DATABASE_ALLOW_SUPERUSER",
    # Database transport (#184).
    "DATABASE_SSL_MODE",
    "DATABASE_SSL_CA_FILE",
    "DATABASE_SSL_CERT_FILE",
    "DATABASE_SSL_KEY_FILE",
    "OLLAMA_URL",
    "OLLAMA_KEEP_ALIVE",
    # Ollama request batching (#281).
    "OLLAMA_EMBED_BATCH_SIZE",
    "VAULT_PATH",
    "SECRET_KEY",
    "INDEX_INTERVAL_SECONDS",
    "INDEXER_DEGRADED_AFTER_FAILURES",
    "INDEXER_QUARANTINE_RETRIES_PER_TICK",
    # The scan's stat shortcut and its backstop (#282).
    "INDEX_STAT_SHORTCUT",
    "INDEX_FULL_HASH_INTERVAL_HOURS",
    # The opt-in sync-conflict exclusion (#392).
    "INDEX_EXCLUDE_CONFLICT_FILES",
    # The change feed (#351).
    "CHANGE_FEED_RETENTION_DAYS",
    "CHANGE_FEED_MAX_EVENTS_PER_SCOPE",
    "CHANGE_FEED_MAX_EVENTS_PER_PASS",
    "CHANGE_FEED_LOCK_TIMEOUT_MS",
    "EMBEDDING_MODEL",
    "EMBEDDING_DIMENSIONS",
    # Query-only instruction (#367, heading-chunks D7).
    "EMBEDDING_QUERY_INSTRUCTION",
    "CHUNK_SIZE",
    "CHUNK_OVERLAP",
    "EMBED_CHUNK_BUDGET_PER_USER",
    "EMBED_TIME_BUDGET_SECONDS_PER_USER",
    "VAULT_ROOT_OBSERVE_TIMEOUT_SECONDS",
    "EMBEDDING_EXCLUDE_PATTERNS",
    "MCP_HOSTNAME",
    "BASE_URL",
    "ALLOWED_ORIGINS",
    "ALLOWED_HOSTS",
    "FTS_CONFIGS",
    "RANK_WEIGHTS",
    "KEYWORD_EXCERPT_CHARS",
    "KEYWORD_SNIPPET_ROWS",
    "HYBRID_RRF_K",
    # Search confidence (#389).
    "SEARCH_LOW_CONFIDENCE_SIMILARITY",
    "EMBEDDING_PROVIDER",
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "OPENAI_EMBEDDING_MODEL",
    # Hugging Face TEI native provider.
    "TEI_URL",
    "TEI_EMBEDDING_MODEL",
    "TEI_EMBED_BATCH_SIZE",
    "TEI_API_KEY",
    # Embedding transport (#185).
    "EMBEDDING_ALLOW_PLAINTEXT",
    "EMBEDDING_CA_FILE",
    # The optional reranker (#367).
    "RERANK_URL",
    "RERANK_MODEL",
    "RERANK_TIMEOUT_MS",
    "RERANK_MAX_DOCUMENTS",
    "RERANK_ALLOW_PLAINTEXT",
    "MAX_FILE_READ_BYTES",
    "MAX_FILE_WRITE_BYTES",
    "MAX_READ_RESPONSE_CHARS",
    "WRITE_PRECONDITION_REQUIRED",
    # Task tools defaults (#428).
    "TASKS_DEFAULT_TIMEZONE", "TASKS_SET_DONE_DATE", "TASKS_SET_CANCELLED_DATE",
    "TASKS_SET_CREATED_DATE", "TASKS_NEXT_RECURRENCE_BELOW",
    # The task rule (#434).
    "TASKS_RULE", "TASKS_RULE_TAGS", "TASKS_GLOBAL_FILTER",
    "TRANSFER_TOKEN_TTL_SECONDS",
    "TRANSFER_MAX_UPLOAD_SECONDS",
    "TRANSFER_MAX_CONCURRENT_UPLOADS",
    "IMPORT_ALLOW_HTTP",
    "VAULT_ALLOW_NAMED_STAGING_FALLBACK",
    "MULTI_USER_MODE",
    "SESSION_MAX_AGE",
    "SESSION_COOKIE_NAME",
    "SESSION_TOUCH_INTERVAL_SECONDS",
    "SESSION_PURGE_RETAIN_DAYS",
    "OAUTH_KNOWN_REDIRECT_HOSTS",
    "OAUTH_CLIENT_UNUSED_EXPIRY_DAYS",
    "OAUTH_GRANT_ABSOLUTE_LIFETIME_DAYS",
    "OAUTH_CIMD_ENABLED",
    "OAUTH_CIMD_CACHE_MAX_SECONDS",
    "OAUTH_CIMD_FETCHES_PER_ADDRESS_PER_MINUTE",
    "MCP_CONCURRENCY_MODE",
    "MCP_CONCURRENCY_WAIT_SECONDS",
    "MCP_CONCURRENCY_TRANSPORT_WAIT_SECONDS",
    "MCP_CONCURRENCY_REQUESTS",
    "MCP_CONCURRENCY_FINGERPRINT",
    "MCP_CONCURRENCY_REQUEST_WAITERS",
    "MCP_CONCURRENCY_FINGERPRINT_WAITERS",
    "MCP_CONCURRENCY_AUTH",
    "MCP_CONCURRENCY_AUTH_WAITERS",
    "MCP_CONCURRENCY_TOOLS",
    "MCP_CONCURRENCY_TENANT",
    "MCP_CONCURRENCY_PRINCIPAL",
    "MCP_CONCURRENCY_EMBEDDING",
    "MCP_CONCURRENCY_VECTOR",
    "MCP_CONCURRENCY_WRITE",
    "MCP_CONCURRENCY_SCAN",
    "MCP_CONCURRENCY_LIGHT",
    "MCP_CONCURRENCY_OTHER",
    "MCP_CONCURRENCY_WAITERS",
    "MCP_CONCURRENCY_TENANT_WAITERS",
    "MCP_CONCURRENCY_PRINCIPAL_WAITERS",
    "MCP_CONCURRENCY_REGISTRY_SIZE",
    "MCP_CONCURRENCY_WRITERS",
    "MCP_CONCURRENCY_WRITER_WAITERS",
    "MCP_CONCURRENCY_WRITER_WAIT_SECONDS",
    "MCP_CONCURRENCY_REPLAY_BUDGET_BYTES",
    # The /mcp body-memory budget (#322).
    "MCP_BODY_MEMORY_BUDGET_BYTES",
    "MCP_BODY_MEMORY_FRACTION",
    "MCP_BODY_MEMORY_MULTIPLIER",
    "MCP_BODY_BUDGET_WAIT_SECONDS",
    "MCP_BODY_BUDGET_WAITERS",
    "MCP_SANDBOX_MODE",
    # Unknown-argument refusal on MCP tools (#295).
    "MCP_REJECT_UNKNOWN_ARGUMENTS",
    # The /mcp rate controls (#188, #194). Every one is a `Settings` field, so
    # a developer with any of them exported would otherwise change what the
    # suite measures — which for a *limiter* means a green run on a machine
    # whose buckets are off.
    "MCP_AUTH_FAILURE_LIMIT",
    "MCP_AUTH_FAILURE_WINDOW_SECONDS",
    "MCP_AUTH_FAILURE_TABLE_SIZE",
    "TRUSTED_PROXY_IPS",
    "PANEL_LOGIN_FAILURE_LIMIT",
    "PANEL_LOGIN_FAILURE_WINDOW_SECONDS",
    "MCP_RATE_LIMIT_PER_MINUTE",
    "MCP_RATE_LIMIT_BURST",
    "MCP_WRITE_RATE_LIMIT_PER_MINUTE",
    "MCP_WRITE_RATE_LIMIT_BURST",
    "MCP_LIMITER_MAX_TRACKED_PRINCIPALS",
    "MCP_REFUSAL_LOG_INTERVAL_SECONDS",
    "DEFAULT_DAILY_REQUEST_LIMIT",
    # The key-creation budget and active-key cap (#323).
    "KEY_CREATION_ACCOUNT_LIMIT",
    "KEY_CREATION_ADDRESS_LIMIT",
    "KEY_CREATION_WINDOW_SECONDS",
    "KEY_MAX_ACTIVE_PER_ACCOUNT",
    "LOG_LEVEL",
    "LOG_FORMAT",
    "PANEL_CSP",
)

# The values the singleton is built from. Everything else in SETTINGS_ENV_KEYS
# is *removed* for the duration of the import so the model defaults apply.
CONTROLLED_TEST_ENV = {
    "DATABASE_URL": "postgresql+asyncpg://test:test@localhost/test",
    "SECRET_KEY": "test",
    "VAULT_PATH": "/tmp/test-vault",
    # The default `OLLAMA_URL` (`http://ollama:11434`) is plaintext to a
    # non-loopback host, which the embedding scheme policy refuses unless the
    # operator acknowledges it (#185). Every construction in the suite gets it
    # through `_embedding_plaintext_override` below; this covers the singleton.
    "EMBEDDING_ALLOW_PLAINTEXT": "true",
}

# Driver and HTTP-client variables that change the database or embedding hop
# without being `Settings` fields (#184, #185). Scrubbed from the test process
# for the whole session, so a developer's shell can neither fail the suite (a
# `PGSSLMODE` is a boot refusal now) nor mask a regression (an ambient proxy or
# CA bundle is exactly what the embedding client factory must ignore).
TRANSPORT_AMBIENT_ENV_KEYS = frozenset(
    k.casefold()
    for k in (
        "PGHOST",
        "PGHOSTADDR",
        "PGSERVICE",
        "PGSERVICEFILE",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
    )
)


def _scrub_transport_ambient_env() -> None:
    for key in list(os.environ):
        folded = key.casefold()
        if folded in TRANSPORT_AMBIENT_ENV_KEYS or folded.startswith("pgssl"):
            os.environ.pop(key, None)


_scrub_transport_ambient_env()

# Escape hatch for the import-isolated subprocess suites
# (`tests/_transport_body_limit_cases.py`), which deliberately choose
# import-time settings — MAX_FILE_WRITE_BYTES, MCP_SANDBOX_MODE, VAULT_PATH —
# and pass them in a *scrubbed* environment of their own construction. Only
# those spawners set it; a developer shell must not.
TRUST_ENV_VAR = "OMCP_TEST_TRUST_ENV"


# pydantic-settings matches environment variables **case-insensitively**, so
# `base_url=…` feeds the singleton exactly like `BASE_URL=…`. Scrubbing only the
# canonical upper-case spellings therefore left the hole open for any other
# casing, which is why the scrub below walks the real environment and compares
# folded names instead of popping a fixed list of keys.
SETTINGS_ENV_KEYS_FOLDED = frozenset(k.casefold() for k in SETTINGS_ENV_KEYS)


@contextmanager
def _hermetic_settings_env():
    """Replace every `Settings`-shaped variable with controlled values.

    `os.environ.setdefault` was not enough: a developer with `BASE_URL` or
    `MCP_HOSTNAME` exported (both are real deployment variables, and `.env` is
    routinely sourced) still fed them into the singleton, so what the app's
    CORS/TrustedHost middleware allowed — and therefore what the suite asserted
    — depended on the machine. Env vars outrank dotenv in pydantic-settings, so
    suppressing the `.env` file alone does not close this.

    Every entry whose *casefolded* name matches a `Settings` field is removed,
    whatever its spelling, and the exact original entries (original casing and
    value) are put back afterwards.
    """
    saved = {
        key: value
        for key, value in os.environ.items()
        if key.casefold() in SETTINGS_ENV_KEYS_FOLDED
    }
    try:
        for key in saved:
            os.environ.pop(key, None)
        os.environ.update(CONTROLLED_TEST_ENV)
        yield
    finally:
        # Drop the controlled values we introduced (a differently-cased
        # original is restored below under its own name), then put back exactly
        # what was there.
        for key in CONTROLLED_TEST_ENV:
            if key not in saved:
                os.environ.pop(key, None)
        os.environ.update(saved)


# Build the `src.config.settings` singleton *without* the repo-root `.env` and
# without the host's environment. A developer checkout has a real `.env` (it
# doubles as the compose env file), and its BASE_URL / MCP_HOSTNAME would
# otherwise decide what the app's CORS and TrustedHost middleware allow —
# making test results depend on the machine. Doing it here, before any test
# module is imported, means the first import of `src.config` is always the
# hermetic one; individual test modules no longer have to win the
# collection-order race to get a clean config.
import pydantic_settings  # noqa: E402

_orig_settings_init = pydantic_settings.BaseSettings.__init__


def _init_without_env_file(self, *args, **kwargs):
    kwargs.setdefault("_env_file", None)
    _orig_settings_init(self, *args, **kwargs)


if os.environ.get(TRUST_ENV_VAR) == "1":
    # The spawner owns this process's environment; leave it alone.
    for _key, _value in CONTROLLED_TEST_ENV.items():
        os.environ.setdefault(_key, _value)
    pydantic_settings.BaseSettings.__init__ = _init_without_env_file
    try:
        import src.config  # noqa: F401,E402
    finally:
        pydantic_settings.BaseSettings.__init__ = _orig_settings_init
else:
    with _hermetic_settings_env():
        pydantic_settings.BaseSettings.__init__ = _init_without_env_file
        try:
            import src.config  # noqa: F401,E402
        finally:
            pydantic_settings.BaseSettings.__init__ = _orig_settings_init


@pytest.fixture(autouse=True)
def published_vault_root_snapshot():
    """Publish an **empty** vault-root overlap snapshot around every test.

    `vault._vault_root` refuses every multi-user caller until a snapshot has
    been published in the process — that readiness state is what keeps the
    server closed rather than permissive between accepting connections and the
    first detection. Without this fixture it would also turn every existing
    multi-user test into a vault-unavailable failure, for a reason that has
    nothing to do with what those tests assert.

    Empty, not synthetic: the default is "everything was checked and nothing
    overlaps", which is the state the production deployment is expected to be
    in. Tests that need a quarantined caller publish their own entries with
    `vault_overlap.publish_synthetic_snapshot`, and the handful that exercise
    the *detector entry points* opt in to the never-published state with the
    `unpublished_vault_root_snapshot` fixture below rather than relying on
    import or collection order.
    """
    from src.services import vault_overlap

    vault_overlap.reset_snapshot_state()
    vault_overlap.publish_synthetic_snapshot()
    yield
    vault_overlap.reset_snapshot_state()


@pytest.fixture(scope="session", autouse=True)
def _route_templates_registered():
    """Register the real app's route templates once per run (#456).

    The `route` field renders as the template of the route a path matched, and
    the table is registered by `src.main` at import. A full run imports
    `src.main` during collection anyway (31 test modules do), so without this a
    single-file run and a full run would disagree about every `route` value.
    """
    import src.main  # noqa: F401 - registers at module end
    from fastapi import FastAPI

    from src import logging_setup
    from src.auth.routes import router as auth_router

    # The suite's app is built in single-user mode, which leaves out the
    # login/logout/OIDC routes; production runs multi-user. Register the
    # multi-user route set so a panel-auth record renders as it would there.
    superset = FastAPI()
    superset.router.routes.extend(src.main.app.routes)
    if not any(
        getattr(route, "path", None) == "/admin/auth/login"
        for route in superset.router.routes
    ):
        superset.include_router(auth_router)
    logging_setup.register_route_templates(superset)
    yield


@pytest.fixture(autouse=True)
def _restore_route_templates():
    """A test that registers its own route table gets the real one back."""
    from src import logging_setup

    table, templates = logging_setup._route_table, logging_setup._route_templates
    yield
    logging_setup._route_table, logging_setup._route_templates = table, templates


@pytest.fixture
def unpublished_vault_root_snapshot():
    """Opt in to the never-published state for one test.

    Requested by name, so a test that depends on the readiness refusal says so.
    It runs after the autouse fixture above and undoes it for the duration.
    """
    from src.services import vault_overlap

    vault_overlap.reset_snapshot_state()
    yield
    vault_overlap.reset_snapshot_state()


@pytest.fixture(autouse=True)
def _reset_indexer_health():
    """Start every test with clean indexer failure accounting (#308, D4).

    The registry is process state, like the indexer loop it describes; a test
    that drives a failing tick must not leave `/health` degraded for the next.
    """
    from src.services import indexer_health

    indexer_health.reset()
    yield
    indexer_health.reset()


@pytest.fixture(autouse=True)
def _reset_note_quarantine():
    """Start every test with an empty poison-note quarantine (#308, D3).

    In-process state keyed by `(owner, path)`; two tests that both use
    `Bad.md` must not see each other's entry.
    """
    from src.services import indexer

    indexer.clear_quarantine()
    yield
    indexer.clear_quarantine()


@pytest.fixture(autouse=True)
def _reset_empty_prune():
    """Start every test with no empty-prune permission held (#309, D5)."""
    from src.services import empty_prune

    empty_prune.reset()
    yield
    empty_prune.reset()


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "transport_defaults: run without the suite-wide "
        "EMBEDDING_ALLOW_PLAINTEXT=true, so the real unset default applies",
    )


@pytest.fixture(autouse=True)
def _embedding_plaintext_override(request):
    """Acknowledge the default plaintext `OLLAMA_URL` for every test (#185).

    `CONTROLLED_TEST_ENV` applies only while the singleton is imported; every
    later `Settings(...)` a test builds would otherwise meet the embedding
    scheme policy's refusal of `http://ollama:11434`. A process variable wins
    over a dotenv value in pydantic-settings, so a test that means the override
    to be **false** must carry the `transport_defaults` marker, which removes
    it instead.
    """
    # By hand rather than through `monkeypatch`: requesting that fixture from
    # an autouse fixture would set it up before every other autouse fixture
    # and so tear a test's own patches down *after* theirs.
    key = "EMBEDDING_ALLOW_PLAINTEXT"
    previous = os.environ.get(key)
    if request.node.get_closest_marker("transport_defaults"):
        os.environ.pop(key, None)
    else:
        os.environ[key] = "true"
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = previous


@pytest.fixture(autouse=True)
def _reset_provider_cache():
    """Clear the cached provider singleton between tests so changes to
    `settings.embedding_provider` propagate."""
    from src.services import embeddings

    embeddings.get_provider.cache_clear()
    yield
    embeddings.get_provider.cache_clear()


@pytest.fixture(autouse=True)
def _reset_concurrency_controller():
    """Give each test its own explicit process-controller boundary (#261).

    Lifespan tests intentionally close admissions and writers. That shutdown
    must persist for the rest of that test, but must not turn unrelated later
    middleware calls into 429s or suppress their usage inserts. Production
    requests never reset the controller; tests and lifespan own that boundary.
    Captured leases still release their original controller after replacement.
    """
    from src.services import concurrency

    concurrency.reset_controller()
    yield
    concurrency.get_controller().shutdown(close_writers=True)


@pytest.fixture(autouse=True)
def _reset_body_budget():
    """Give each test a fresh, host-independent /mcp body budget (#322).

    Derived from the default settings with *no* readable cgroup limit (the
    1 GiB fallback: 128 MiB capacity), so a developer's or a CI runner's own
    memory limit never changes what the suite measures, and a reservation a
    test left behind never leaks into the next one. The module's default
    reader is pointed at "no limit" too, so a lifespan a test runs derives the
    same plan instead of reading the host's cgroup; the reader's own tests
    call it with a fake root explicitly.
    """
    from src.config import settings
    from src.services import body_budget

    real_reader = body_budget.read_cgroup_memory_limit
    body_budget.read_cgroup_memory_limit = lambda *a, **k: None
    body_budget.configure(settings, log_line=False)
    try:
        yield
    finally:
        body_budget.read_cgroup_memory_limit = real_reader
        body_budget.reset_body_budget(None)


@pytest.fixture(autouse=True)
def _reset_rate_limiter_state():
    """Start every test with full buckets and an empty failure table (#194).

    The /mcp rate controls are deliberately in-process and deliberately not
    persisted, which makes them the one kind of state a test suite can leak
    through: one test that drives a credential past its burst would refuse the
    next test's first call, and one that produces authentication failures
    charges the same address slot every other middleware test uses — a request
    with no client address is charged to the *shared reserved* slot, on
    purpose, so "no address" cannot be a bypass. Across a few hundred
    middleware tests that slot would eventually cross the budget and turn an
    unrelated 401 assertion into a 429, in an order-dependent way.

    Resetting between tests is therefore hermeticity, not convenience.
    """
    from src.services import rate_limits

    rate_limits.reset_state_for_tests()
    yield
    rate_limits.reset_state_for_tests()


@pytest.fixture(autouse=True)
def _reset_indexer_scan_state():
    """Start every test with no backstop clock and no clean-sweep record (#282).

    Both are deliberately in-process memory: a restart forgets them, which is
    what makes the first pass after a start a full-hash pass and the first
    embed pass a sweeping one. A test suite is one long process, so without
    this a test that completed a clean sweep would silently switch the next
    test's sweep off, in an order-dependent way. Only touched when the indexer
    is already imported, so this fixture imports nothing on its own.
    """
    indexer = sys.modules.get("src.services.indexer")
    if indexer is not None:
        indexer._last_full_hash.clear()
        indexer.clear_sweep_state()
    yield
    indexer = sys.modules.get("src.services.indexer")
    if indexer is not None:
        indexer._last_full_hash.clear()
        indexer.clear_sweep_state()


#: Offline modules that exercise the change feed's own behaviour and must see
#: the real helpers (they open no database session).
_CHANGE_FEED_REAL = {"test_change_feed_offline.py", "test_note_hash.py"}


@pytest.fixture(autouse=True)
def _offline_change_feed(request):
    """Stub the change feed's database writers in the offline suite (#351).

    The offline suite's fake sessions model the database only as far as each
    module's own contract needs; the feed's statements (the advisory lock, the
    event INSERT, the purges) would fail against them and turn every
    `move_note` into a "DB update failed" partial outcome. Those statements are
    pinned against real PostgreSQL in `tests/integration/test_change_feed_pg.py`,
    which this fixture leaves untouched.

    Patched by hand rather than through `monkeypatch`: requesting that fixture
    here would set it up ahead of every other autouse fixture and so undo the
    test's own patches only after their teardowns had run.
    """
    path = Path(str(request.node.fspath))
    if "integration" in path.parts or path.name in _CHANGE_FEED_REAL:
        yield
        return
    from src.services import change_feed

    async def _append(*_a, **_k):
        return 0

    async def _none(*_a, **_k):
        return None

    stubs = {"append_events": _append, "discard_scope": _none,
             "purge_scope": _none, "record_tool_events": _none, "prune": _none}
    saved = {name: getattr(change_feed, name) for name in stubs}
    for name, stub in stubs.items():
        setattr(change_feed, name, stub)
    try:
        yield
    finally:
        for name, real in saved.items():
            setattr(change_feed, name, real)
