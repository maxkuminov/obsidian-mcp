"""Grant families: the unit an operator actually consents to and revokes.

A `/authorize` approval produces **one grant**. The token endpoint then mints
an access/refresh pair from it, and every later rotation mints another pair.
Before issue #64 nothing tied those rows together, so the panel could only
offer per-row controls -- and a per-row Revoke was close to a no-op, because
the sibling refresh token minted a fresh, identically-scoped access token on
the client's next ordinary 401 retry. A per-row scope *downgrade* was worse: it
silently restored itself within the hour.

`oauth_tokens.grant_id` (migration 014) is that missing identifier. Every row
minted from one consent shares it, rotation inherits it, and revocation and
downgrade act on the whole family. There is exactly one way to find a family --
`grant_id == g` -- because the decision in #64 was explicit that two code paths
for "find the family" is how this bug comes back.

**Invariant: one `grant_id` belongs to exactly one `(client_id, user_id)`.**
It is established at every write site (`_handle_auth_code` stamps one id on one
user's pair; `_handle_refresh` copies both `grant_id` and `user_id` from the
row it rotates) and by 014's backfill, which groups by exactly those two
columns. Family operations therefore do *not* re-filter by `user_id`: an
incomplete revocation is the failure this module exists to prevent, and a
`user_id` predicate would reintroduce a way for one to happen.

This module is dependency-light on purpose -- the control panel and the OAuth
routes both use it, and #67 warned against the panel reaching into
`src/oauth/routes.py`.
"""
import datetime
import hashlib
import secrets
from dataclasses import dataclass

from sqlalchemy import select, text, update

from src.config import settings
from src.models.db import OAuthToken

# 32 URL-safe characters. Opaque: nothing may parse it, and it is never shown
# to a client -- it exists only to join rows minted from one consent.
GRANT_ID_BYTES = 24

# Postgres advisory locks are keyed by bigint, so the opaque id is folded to
# one. A separate namespace key keeps us from colliding with any other advisory
# lock this application might take later.
_ADVISORY_NAMESPACE = 0x0A17  # "oauth grant"

# The single-user -> multi-user bootstrap claims every ownerless row for the
# first admin with `UPDATE ... WHERE user_id IS NULL` (`register_submit` in
# `src/auth/routes.py`), and it already holds this key for that transaction.
# The token endpoint takes it too, because that UPDATE's snapshot is taken when
# the statement starts: a mint committing afterwards inserts a *new* NULL-owner
# token the claim can no longer see, and it survives as a token belonging to
# nobody. Sharing one key makes the two mutually exclusive.
#
# **The value is a wire constant, not an implementation detail.** During a
# rolling deploy an old process holds it under the literal below while a new
# one imports it from here; changing it would silently un-serialize exactly the
# window this exists to close.
USER_BOOTSTRAP_LOCK_KEY = 7283910429

# The "who may be an admin, and what may happen to an account" critical
# section. Every handler that can change a `users.is_admin` / `users.is_active`
# flag takes it before it counts the remaining active admins: the count and the
# write are otherwise two statements with nothing between them, so two admins
# demoting each other at the same moment both read "1 other active admin
# remains", both pass the guard, and the panel ends up with zero admins and no
# way back in through the UI.
#
# **It lives here rather than in `src/control_panel/users.py`, where it began,
# because three unrelated callers now need it and two of them cannot import
# each other.** `users.py` already imports `src/control_panel/routes.py`, so
# `routes.py` — which owns the self-service password change (#197) — cannot
# import back; and `src/auth/session.py`'s session mint needs it too. This
# module is already the codebase's home for advisory-lock primitives
# (`USER_BOOTSTRAP_LOCK_KEY`, `lock_user_bootstrap`, `lock_grant`) and is
# dependency-light on purpose, so both sides can reach it.
#
# **The value is unchanged from the literal `users.py` carried.** It is a wire
# constant, not an implementation detail: during a rolling deploy an old
# process holds it under the old literal while a new one imports it from here,
# and two different constants would not exclude each other — which is to say
# the guard would silently stop guarding for exactly the window it exists to
# cover. Two keys do not exclude each other; that is the whole reason the
# password change takes *this* key rather than one of its own.
ACCOUNT_GUARD_LOCK_KEY = 7_842_119_530_461_007

# The change feed's per-scope append lock (#351, design D4), taken with the
# **two-key** form `pg_advisory_xact_lock(NOTE_EVENTS_LOCK_NS, <scope key>)`,
# whose lock space is disjoint from the single-bigint keys above. The scope
# key is the `user_id`, or 0 for single-user mode. Held to commit by every
# insert into `note_events` (`change_feed.append_events`), by retention and
# by both purges, so a scope's `seq` order is its commit order. A wire
# constant for the same rolling-deploy reason as `USER_BOOTSTRAP_LOCK_KEY`: an
# old and a new process must take the same lock or seqs stop being exact.
NOTE_EVENTS_LOCK_NS = 3_510_351


def new_grant_id() -> str:
    """A fresh grant identifier for one consent event."""
    return secrets.token_urlsafe(GRANT_ID_BYTES)


def grant_lock_key(grant_id: str) -> int:
    """Signed 64-bit advisory-lock key for a grant id.

    Derived in Python rather than with Postgres' `hashtext()`, which is
    undocumented and whose algorithm has changed between majors.
    """
    digest = hashlib.sha256(
        _ADVISORY_NAMESPACE.to_bytes(2, "big") + grant_id.encode()
    ).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


async def lock_user_bootstrap(session) -> None:
    """Hold off the ownerless-row claim for this transaction, and vice versa.

    Taken by both token-minting handlers and by `register_submit`'s claim, so
    a token cannot be inserted with `user_id IS NULL` in the window between the
    claim's UPDATE and its COMMIT. Without it the bootstrap reports success,
    the claim covers every row it could see, and the pair a client rotated into
    a moment later belongs to no user at all.

    **Lock order is this lock first, then any per-grant lock.** `_handle_refresh`
    takes both; the panel's family operations take only the grant lock and
    never this one; the bootstrap takes only this one. So no path holds a grant
    lock while asking for this, and there is no cycle.

    Taken unconditionally rather than only under `multi_user_mode`: the flag can
    change between processes during a deploy, and a global lock on a path that
    runs once per consent and once per hourly refresh costs nothing.
    """
    await session.execute(
        text("SELECT pg_advisory_xact_lock(:key)"),
        {"key": USER_BOOTSTRAP_LOCK_KEY},
    )


async def lock_account_guard(session) -> None:
    """Enter the account critical section for this transaction.

    Taken by the administrative user-management handlers (`_lock_admin_guard`
    delegates here with the value unchanged), by the self-service password
    change, and by every session mint. Must be taken *before* reading anything
    the guard decides on — the admin count, the acting user's own flags, the
    target's `is_active` — and released only by the transaction that writes
    them: **nothing may commit between this and the protected write**, or the
    check-then-act stops being atomic and the guard serializes the writes
    correctly while letting the wrong one through.

    The mint takes it for a reason that is not belt-and-braces. A mint running
    after its caller's guard has been released can be overtaken by an
    administrator's deactivation and will then insert a **live row for a
    just-disabled account**. Validation refuses that row while the account is
    inactive, which hides it — and on reactivation it becomes a working
    credential nobody granted and nobody saw. Serializing the mint against the
    deactivating handlers is what removes the window.

    **Lock order.** On the request paths this lock is taken alone: the password
    change takes it and nothing else, the admin handlers take it and nothing
    else, the mint takes it and nothing else. `register_submit` takes
    `USER_BOOTSTRAP_LOCK_KEY` for its bootstrap transaction and this one for
    its mint **sequentially, never nested**, so no path holds one while asking
    for the other and there is no cycle.

    **One path holds this together with another lock, and it is the head of the
    order:** `indexer.rebuild_tsvectors_all_scopes` (`make rebuild-tsvectors`)
    takes this first and `index_state.acquire_generation_lock` second, then row
    locks. It has to hold this one because its vault-root survey accepts a
    layout on the strength of a peer being *inactive*, and an administrator
    reactivating or reassigning that peer mid-run would turn the accepted
    layout into a cross-tenant read — a check-then-act across processes that
    only serializing against these very handlers can close (#199). Nothing
    takes the two in the opposite order, so there is still no cycle; if you add
    a path that needs both, take **this one first**.

    The visible cost is that a running `make rebuild-tsvectors` blocks account
    edits and session mints until it commits. Accepted: it is an operator-run
    one-off, the alternative is the cross-tenant read, and this lock is
    transaction-scoped so a crashed rebuild releases it.

    Transaction-scoped (`pg_advisory_xact_lock`), so it is released by the
    commit or the rollback — there is no unlock path to forget and a crashed
    backend cannot strand it.
    """
    await session.execute(
        text("SELECT pg_advisory_xact_lock(:key)"),
        {"key": ACCOUNT_GUARD_LOCK_KEY},
    )


async def lock_grant(session, grant_id: str) -> None:
    """Serialize everything that touches one grant family, for this transaction.

    Without this, revocation loses a race it looks like it wins. Under READ
    COMMITTED an `UPDATE ... WHERE grant_id = :g` takes its snapshot when the
    statement starts, so rows a concurrent refresh *inserts* afterwards are
    invisible to it: the panel reports "revoked", every row it saw is revoked,
    and the brand-new access/refresh pair the client just rotated into survives.
    Row locks cannot close that -- the offending rows do not exist yet when the
    lock would be taken. A lock on the *family* does.

    Both sides take this before touching any family row, and nothing else, so
    the acquisition order is total and there is no cycle to deadlock on. It is
    a transaction-scoped lock: it releases on COMMIT or ROLLBACK, never leaks,
    and needs no explicit unlock.

    The caller must issue this as its own statement *before* the statement that
    reads or writes the family -- that later statement then takes a fresh
    snapshot, which is precisely what makes a concurrently-inserted row visible.
    """
    await session.execute(
        text("SELECT pg_advisory_xact_lock(:key)"),
        {"key": grant_lock_key(grant_id)},
    )


async def revoke_grant_family(session, grant_id: str) -> int:
    """Revoke every still-live token in one grant family. Does not commit.

    Access tokens are included, and that is the point: rotation is allowed to
    let an old access token run to its natural expiry, but revocation is not.
    An hour of surviving write access after the operator clicked Revoke is
    exactly the failure this replaced.

    Returns the number of rows actually flipped, so a caller can tell "already
    fully revoked" from "revoked N tokens" without a second query.
    """
    await lock_grant(session, grant_id)
    result = await session.execute(
        update(OAuthToken)
        .where(OAuthToken.grant_id == grant_id, OAuthToken.revoked == False)  # noqa: E712
        .values(revoked=True)
    )
    return result.rowcount or 0


async def unrevoked_family_tokens(session, grant_id: str) -> list[OAuthToken]:
    """Every token of a family that is not revoked, expired ones included.

    A family is normally uniform, but 014's backfill can merge two pre-014
    sessions of the same client and user — one `read`, one `readwrite`, or one
    carrying `offline_access` and one not. Deciding anything from a single row
    of such a family gets it wrong for the others, so the callers that write a
    *uniform* scope read the whole set first.
    """
    result = await session.execute(
        select(OAuthToken).where(
            OAuthToken.grant_id == grant_id,
            OAuthToken.revoked == False,  # noqa: E712
        )
    )
    return list(result.scalars().all())


async def set_grant_family_scope(session, grant_id: str, scope: str) -> int:
    """Write one scope onto every still-live token in a family. Does not commit.

    Revoked rows are left alone so the panel's history keeps showing what each
    one carried when it died; rewriting them would forge the record.

    The caller is responsible for having clamped `scope` to the client's
    registration first -- this function is the *write*, not the policy.
    """
    await lock_grant(session, grant_id)
    result = await session.execute(
        update(OAuthToken)
        .where(OAuthToken.grant_id == grant_id, OAuthToken.revoked == False)  # noqa: E712
        .values(scope=scope)
    )
    return result.rowcount or 0


# ── Absolute grant lifetime (#326) ──────────────────────────────────────────
#
# A grant family's deadline is `grant_issued_at + OAUTH_GRANT_ABSOLUTE_
# LIFETIME_DAYS`, **derived at use from the current setting** rather than
# stored: storing it would freeze each family to the policy in force when it
# was minted, so shortening the setting after an incident would touch nothing.
# Every enforcement point — both mint sites, the MCP middleware, the panel's
# status and the transfer subsystem's credential re-validation — reads the
# deadline from `grant_deadline` and nowhere else.

#: Per-token lifetimes. Unchanged by #326; both are clamped to the deadline.
ACCESS_TOKEN_LIFETIME = datetime.timedelta(hours=1)
REFRESH_TOKEN_LIFETIME = datetime.timedelta(days=30)

#: A refresh with less than this left before the deadline is refused rather
#: than answered with an `expires_in` of zero.
MIN_GRANT_REMAINING = datetime.timedelta(seconds=1)

_EPOCH = datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)


def _aware(value: datetime.datetime) -> datetime.datetime:
    """UTC-aware copy; asyncpg returns aware `timestamptz`, a test row may not."""
    if value.tzinfo is None:
        return value.replace(tzinfo=datetime.timezone.utc)
    return value


def grant_lifetime() -> datetime.timedelta:
    """The configured absolute lifetime, read at call time."""
    return datetime.timedelta(days=settings.oauth_grant_absolute_lifetime_days)


def grant_deadline(grant_issued_at: datetime.datetime | None) -> datetime.datetime:
    """The instant a grant family dies: issuance plus the *current* setting.

    A missing issuance time fails closed — it reads as a family that is
    already past its deadline. The column is NOT NULL, so this is only a row
    built in memory and never flushed; treating it as immortal would be the
    defect this exists to close.
    """
    if grant_issued_at is None:
        return _EPOCH
    return _aware(grant_issued_at) + grant_lifetime()


def grant_expired(
    grant_issued_at: datetime.datetime | None, now: datetime.datetime
) -> bool:
    """Dead **at** the deadline (`now >= deadline`), not just after it."""
    return _aware(now) >= grant_deadline(grant_issued_at)


@dataclass(frozen=True)
class ClampedExpiry:
    """What one mint may promise: both expiries and the `expires_in` to report."""

    access_expires_at: datetime.datetime
    refresh_expires_at: datetime.datetime
    expires_in: int


def clamp_token_expiry(
    now: datetime.datetime, deadline: datetime.datetime
) -> ClampedExpiry | None:
    """Clamp a new access/refresh pair to the family's deadline.

    `None` when less than `MIN_GRANT_REMAINING` is left — the caller refuses
    rather than minting a token that is dead on arrival. Otherwise
    `access = min(now + 1h, deadline)`, `refresh = min(now + 30d, deadline)`
    and `expires_in = floor(access - now)`, which is at least 1 by the refusal
    rule. One `now`, captured once by the caller, for all three values.
    """
    now = _aware(now)
    deadline = _aware(deadline)
    if deadline - now < MIN_GRANT_REMAINING:
        return None
    access = min(now + ACCESS_TOKEN_LIFETIME, deadline)
    refresh = min(now + REFRESH_TOKEN_LIFETIME, deadline)
    return ClampedExpiry(
        access_expires_at=access,
        refresh_expires_at=refresh,
        expires_in=int((access - now).total_seconds()),
    )


def _humanize(delta: datetime.timedelta) -> str:
    """'1 hour', '30 days', '7 days' — whole units, rounded down."""
    seconds = int(delta.total_seconds())
    if seconds >= 86_400 and seconds % 86_400 == 0:
        n, unit = seconds // 86_400, "day"
    elif seconds >= 3_600:
        n, unit = seconds // 3_600, "hour"
    else:
        n, unit = max(seconds // 60, 1), "minute"
    return f"{n} {unit}" + ("" if n == 1 else "s")


def consent_lifetimes() -> dict[str, str]:
    """The three periods the consent page states, derived from policy alone.

    Each is the lesser of the per-token lifetime and the absolute cap, so the
    page can never promise more than the server enforces. The absolute period
    runs from the family's `grant_issued_at` — the code exchange that follows
    approval, not the approval click.
    """
    cap = grant_lifetime()
    return {
        "access": _humanize(min(ACCESS_TOKEN_LIFETIME, cap)),
        "refresh": _humanize(min(REFRESH_TOKEN_LIFETIME, cap)),
        "absolute": _humanize(cap),
    }
