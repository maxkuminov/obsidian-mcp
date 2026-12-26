"""Auth routes — login, logout, bootstrap admin registration.

The router is mounted at the FastAPI app level in `src/main.py` ONLY when
`settings.multi_user_mode` is true. In single-user mode the router is not
mounted at all, so these paths 404.

`/admin/auth/*` and `/admin/register` retain the legacy `/admin` prefix.
Legacy deployments protect bootstrap with an external login gate; the app also
serializes the empty-users-table check with a PostgreSQL advisory lock.
Native OIDC closes bootstrap entirely, so its operator can retire that gate
after verifying native authentication without exposing first-admin creation.
"""
import logging
import os
import re
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth import oidc
from src.auth.passwords import (
    MIN_PASSWORD_LENGTH,
    hash_password,
    validate_new_password,
    verify_password,
)
from src.auth.session import (
    SESSION_ID_KEY,
    get_active_session_user,
    hash_session_id,
    revoke_session,
    start_session,
)
from src.config import settings
from src.csrf import generate_csrf_token, verify_csrf
from src.database import get_session
from src.limiter import limiter
from src.models.db import APIKey, NoteMetadata, OAuthClient, OAuthCode, OAuthToken, UsageLog, User
from src.oauth.grants import USER_BOOTSTRAP_LOCK_KEY
from src.services import oidc_links, panel_csp, rate_limits, security_events
from src.services.vault import validate_vault_root_path, warm_user_vault_cache

router = APIRouter(tags=["auth"], dependencies=[Depends(verify_csrf)])

# Templates resolved from the panel directory so all auth templates can
# extend `auth_base.html` co-located with the existing panel templates.
templates = Jinja2Templates(
    directory=os.path.join(os.path.dirname(__file__), "..", "control_panel", "templates"),
    # The panel CSP (#195): `csp_nonce` for the templates, and the marker that
    # puts this response under the policy — including the 401/400 re-renders.
    context_processors=[panel_csp.template_context],
)

# Advisory-lock key for the bootstrap-registration critical section. Any
# distinct 32-bit int works; this is just a constant the lock function
# expects. Two concurrent /admin/register POSTs will serialize on this key.
# Shared with the OAuth token-minting handlers, which take the same key so a
# mint cannot insert a new ownerless token in the window between this
# transaction's `WHERE user_id IS NULL` claim and its COMMIT. The value is
# unchanged; only its definition moved, so a rolling deploy still serializes.
_BOOTSTRAP_LOCK_KEY = USER_BOOTSTRAP_LOCK_KEY


# --- Helpers --------------------------------------------------------------


_USERNAME_RE = re.compile(r"^[a-z0-9_]{1,64}$")


def _safe_next(next_url: str | None) -> str:
    """Return `next_url` if it's a safe in-app redirect, else `/admin/`.

    Prevents an open-redirect via `?next=https://evil.example/...`. Only
    same-origin paths are allowed: one leading `/`, no scheme, no authority.

    Two refusals beyond "starts with a single slash", both about what a
    *browser* does with the value rather than what a parser says about it:

    * a leading `/` followed by a backslash, where the second slash of `//`
      would be. Browsers normalise that to `//`, so it navigates off-site
      exactly as `//evil.example` would.
    * control characters, including the tab, CR and LF that some clients strip
      *before* resolving the URL, which lets a value reassemble into an
      authority after this check has looked at it.

    The producing side (`require_user_panel` in the panel router) now
    percent-encodes what it puts in `?next=`, so a legitimate path with its own
    query string arrives here intact instead of half of it landing in the login
    URL's own query.
    """
    if not next_url:
        return "/admin/"
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in next_url):
        return "/admin/"
    if not next_url.startswith("/"):
        return "/admin/"
    if next_url[1:2] in ("/", "\\"):
        return "/admin/"
    return next_url


def _bootstrap_refused(request: Request, reason: str) -> None:
    """One `panel_bootstrap_refused` record. The rendered form is unchanged.

    Bootstrap is reachable by anyone Traefik's OAuth chain lets through, and
    every branch below is a form field away, so the record is bounded on the
    client address like every other unauthenticated refusal.
    """
    security_events.emit(
        "panel_bootstrap_refused",
        subject=security_events.subject_for(request=request),
        reason=reason,
        client_ip=security_events.client_ip(request),
    )


def _bootstrap_password_reason(new: str, confirm: str) -> str:
    """The `panel_bootstrap_refused` reason behind a `validate_new_password` message.

    Called **only** once the validator has already refused, and it mirrors that
    function's order of checks — mismatch, then NUL, then length — so the
    record and the message rendered back into the form can never name
    different rules. The message is always the validator's own; this is only
    the log's word for it, which is why the two pre-existing reason strings
    are kept verbatim rather than renamed to match the panel's own catalogue.
    """
    if new != confirm:
        return "password_mismatch"
    if "\x00" in new:
        return "password_nul_byte"
    return "weak_password"


async def _users_table_empty(session: AsyncSession) -> bool:
    count = (await session.execute(select(func.count(User.id)))).scalar() or 0
    return count == 0


def _render_login(
    request: Request,
    *,
    error: str | None = None,
    next_url: str = "/admin/",
    username: str = "",
    status_code: int = 200,
) -> HTMLResponse:
    # A raw API key left in the session by an unfollowed `/admin/keys` redirect
    # must not outlive the hop it was minted for. The panel's own dependency
    # (`_forget_new_key_flash`) covers every `/admin` and `/api` route; this
    # router is mounted at the app level and shares none of them, so the login
    # form — reachable while a stale session cookie is still being replayed —
    # clears it here. Logout and a successful login already do, through
    # `request.session.clear()`.
    try:
        request.session.pop("flash_new_key", None)
    except (AssertionError, AttributeError):
        pass
    return templates.TemplateResponse(
        request,
        "login.html",
        {"error": error, "next": next_url, "username": username, "csrf_token": generate_csrf_token(request),
         "oidc_enabled": settings.oidc_enabled, "oidc_display_name": settings.oidc_display_name,
         "local_login_enabled": settings.local_login_enabled},
        status_code=status_code,
    )


def _render_register(
    request: Request,
    *,
    error: str | None = None,
    username: str | None = None,
    vault_path: str | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    default_username = os.environ.get("BOOTSTRAP_ADMIN_USERNAME", "max")
    return templates.TemplateResponse(
        request,
        "register.html",
        {
            "error": error,
            "username": username if username is not None else default_username,
            "vault_path": vault_path if vault_path is not None else settings.vault_path,
            "csrf_token": generate_csrf_token(request),
            # `minlength` and the hint read the server's constant rather than
            # restating a number that has already drifted once.
            "min_password_length": MIN_PASSWORD_LENGTH,
        },
        status_code=status_code,
    )


# --- Login / logout -------------------------------------------------------


@router.get("/admin/auth/login", response_class=HTMLResponse)
async def login_form(
    request: Request,
    next: str = "/admin/",
    session: AsyncSession = Depends(get_session),
):
    # The already-signed-in short-circuit resolves through the **same**
    # validation every other entry point uses. Reading `request.session["user_id"]`
    # raw here is what made a revoked cookie bounce forever between this page
    # (which saw a user id and redirected to the panel) and `require_user_panel`
    # (which refused the session and redirected back) — a login page nobody
    # holding a dead cookie could reach.
    if await get_active_session_user(request, session) is not None:
        return RedirectResponse(_safe_next(next), status_code=status.HTTP_302_FOUND)
    return _render_login(request, next_url=_safe_next(next))


@router.post("/admin/auth/login")
@limiter.limit("5/minute")
async def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    next: str = Form("/admin/"),
    session: AsyncSession = Depends(get_session),
):
    if not settings.local_login_enabled:
        raise HTTPException(403, "Password sign-in is disabled")
    target = _safe_next(next)
    normalized = (username or "").strip().lower()

    # Constant error message: don't leak whether the username exists.
    invalid_msg = "Invalid credentials"

    # PostgreSQL text holds neither a NUL nor a lone surrogate, and the driver
    # raises on both. No account has such a name, so the lookup runs with none
    # in its place, and the page and the record show a replacement character.
    submitted = normalized
    normalized = re.sub("[\\x00\\ud800-\\udfff]", "\ufffd", submitted)
    lookup = submitted if normalized == submitted else None

    result = await session.execute(select(User).where(User.username == lookup))
    user = result.scalar_one_or_none()

    # The per-account budget, additive to the 5/min per-address limit above and
    # replacing neither (#189): an address-keyed limit hands an attacker a
    # fresh allowance for every address they rotate through, and an
    # account-keyed one alone lets one address walk many accounts.
    #
    # Here, and nowhere else: **after** the lookup, because the key is the row
    # id, and **before** `verify_password`, because a budget consulted after
    # the comparison bounds nothing. Only a username that resolved is charged —
    # there is no credential behind a name that matches no account, so there is
    # nothing to bound, and giving it a counter is what would make the map grow
    # with the attacker's imagination instead of with the users table. The
    # check precedes the `is_active` branch deliberately: keying by row rather
    # than by the flag keeps budget behaviour from becoming a side channel for
    # account state.
    #
    # The response is the same `_render_login(..., 401)` the three credential
    # branches return, with the same arguments and the same message, so no
    # response *content* distinguishes a throttle from an ordinary failure;
    # only this record does. Timing does differ (bcrypt is skipped), which is
    # inherent to checking a budget before the expensive comparison and is
    # recorded as an accepted limitation rather than dressed up.
    if user is not None:
        throttled = rate_limits.check_login_failures(user.id)
        if throttled is not None:
            security_events.emit(
                "panel_login_account_throttled",
                subject=security_events.subject_for(request=request),
                username_submitted=normalized,
                limit_count=throttled.limit,
                window_seconds=throttled.window_seconds,
                client_ip=security_events.client_ip(request),
                route=request.url.path,
            )
            return _render_login(
                request,
                error=invalid_msg,
                next_url=target,
                username=normalized,
                status_code=status.HTTP_401_UNAUTHORIZED,
            )

    # The merged condition is split **for the reason code only**. All three
    # branches fall into one `_render_login(..., status_code=401)`, so the
    # response is byte-identical across them and the log is the only place the
    # cause exists (#191). The order also preserves the original
    # short-circuit: `verify_password` still runs only for an active row.
    reason: str | None = None
    if user is None:
        reason = "unknown_user"
    elif not user.is_active:
        reason = "inactive_user"
    elif not verify_password(password, user.password_hash, user_id=user.id):
        reason = "bad_password"

    if reason is not None:
        # The suppression subject is the client address, never the resolved
        # row: a failed login resolved no credential, and keying on the user
        # would hand an attacker one fresh allowance per valid username they
        # guess.
        security_events.emit(
            "panel_login_failed",
            subject=security_events.subject_for(request=request),
            reason=reason,
            username_submitted=normalized,
            # Present only where a row actually resolved; `unknown_user` has
            # none, and the unsuffixed name may hold nothing else (D15).
            user_id=None if user is None else user.id,
            client_ip=security_events.client_ip(request),
            route=request.url.path,
        )
        # Only the two branches that evaluated a password against a real row
        # charge the budget. `unknown_user` has no row to charge, and charging
        # it would need a key the submitted text supplies — the thing the exact
        # keying exists to avoid.
        if reason in ("inactive_user", "bad_password"):
            rate_limits.record_login_failure(user.id)
        return _render_login(
            request,
            error=invalid_msg,
            next_url=target,
            username=normalized,
            status_code=status.HTTP_401_UNAUTHORIZED,
        )

    # Update last_login_at in the same session.
    await session.execute(
        update(User).where(User.id == user.id).values(last_login_at=datetime.now(timezone.utc))
    )
    await session.commit()

    # Warm the per-user vault-path cache so any subsequent panel route /
    # vault tool call in this process can resolve `_vault_root(user.id)`
    # without a sync DB miss. Skips users with no vault_path assigned
    # (warm_user_vault_cache filters them out).
    await warm_user_vault_cache(session, user.id)

    # The mint, **after** the `last_login_at` commit above: `start_session`
    # owns its own guarded transaction, and it commits the row before the
    # cookie carrying its identifier leaves. `expected_session_version` is the
    # generation `verify_password` just ran against, so a reset that commits in
    # the window between that check and the guard refuses this mint instead of
    # handing the superseded password a fresh session. A refusal here means
    # exactly one of those two races was lost — a deactivation or a reset — and
    # either way nobody is signed in and no row exists to come back to life.
    if (
        await start_session(
            request,
            session,
            user.id,
            expected_session_version=user.session_version,
        )
        is None
    ):
        request.session.clear()
        # The credential was correct and the sign-in still did not happen, so
        # the attempt cannot go unrecorded — and it is not a success. The
        # subject is the client address, like every other `panel_login_failed`.
        security_events.emit(
            "panel_login_failed",
            subject=security_events.subject_for(request=request),
            reason="session_mint_refused",
            username_submitted=normalized,
            user_id=user.id,
            client_ip=security_events.client_ip(request),
            route=request.url.path,
        )
        return _render_login(
            request,
            error=invalid_msg,
            next_url=target,
            username=normalized,
            status_code=status.HTTP_401_UNAUTHORIZED,
        )

    # **After the mint**, never before it (D17, sharpened): the record must
    # assert something durable, and until `start_session` has committed a row
    # and returned its identifier there is no session to have succeeded. The
    # `last_login_at` commit alone was never enough — a mint refused by the
    # reset race above would otherwise have left a `panel_login_succeeded`
    # behind it.
    security_events.emit(
        "panel_login_succeeded",
        level=logging.INFO,
        subject=security_events.subject_for(user_id=user.id, request=request),
        user_id=user.id,
        username=user.username,
        client_ip=security_events.client_ip(request),
        route=request.url.path,
    )

    return RedirectResponse(target, status_code=status.HTTP_302_FOUND)


def _oidc_refused(request: Request, reason: str):
    # The closed set (#416 D14): anything else is recorded as `provider`
    # rather than letting an unlisted value reach the log.
    if reason not in security_events.OIDC_REFUSAL_REASONS:
        reason = "provider"
    security_events.emit(
        "panel_oidc_refused", subject=security_events.subject_for(request=request),
        reason=reason, client_ip=security_events.client_ip(request), route=request.url.path,
    )
    response = _render_login(request, error="Single sign-on could not be completed. Please try again.",
                             status_code=503 if reason == "capacity" else 401)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    if reason == "capacity":
        response.headers["Retry-After"] = "60"
    return response


@router.get("/admin/auth/oidc/start")
@limiter.limit("5/minute")
async def oidc_start(request: Request, next: str = "/admin/"):
    if not settings.oidc_enabled:
        raise HTTPException(404)
    state = None
    try:
        target = _safe_next(next) if len(next) <= 4096 else "/admin/"
        state, tx = oidc.begin(request.session, target)
        url = await oidc.authorization_url(state, tx)
    except Exception as exc:
        if state is not None:
            oidc._transactions.pop(state, None)
            request.session.pop(oidc.STATE_KEY, None)
        reason = exc.reason if isinstance(exc, oidc.LoginRefused) else "provider"
        return _oidc_refused(request, reason)
    security_events.emit(
        "panel_oidc_started", level=logging.INFO,
        subject=security_events.subject_for(request=request),
        client_ip=security_events.client_ip(request), route=request.url.path,
    )
    return RedirectResponse(url, status_code=302,
                            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


@router.get(oidc.CALLBACK_PATH)
@limiter.limit("10/minute")
async def oidc_callback(request: Request, session: AsyncSession = Depends(get_session)):
    """The OIDC callback (#416 design D4, task 3.1). In this order:

    1. consume the browser-bound state, then (inside `exchange`) fetch
       discovery;
    2. check the RFC 9207 `iss` parameter (`oidc.check_iss_parameter`, which
       needs discovery to know whether `iss` is mandatory);
    3. fetch the token and the JWKS and validate the ID token;
    4. only then touch the database: `resolve` (unlocked), `prepare_login`
       (account guard, `FOR UPDATE` re-read, the first-login bind and
       `last_login_at`, no commit), then `start_session`, which commits the
       bind, the stamp and the session row together — a refused mint rolls
       all three back;
    5. warm the vault cache, then the events.

    Every refusal goes through `_oidc_refused`, the one response builder, so
    the body is identical whatever the reason (D14). The per-account
    password-failure budget is neither consulted nor charged here (D10).
    Nothing logs the subject, the issuer claim or an email.
    """
    if not settings.oidc_enabled:
        raise HTTPException(404)
    try:
        params = request.query_params
        if any(len(params.getlist(k)) > 1 for k in ("state", "code", "error", "iss")):
            raise oidc.LoginRefused("state")
        tx = oidc.consume(request.session, params.get("state", ""))
        if "error" in params:
            raise oidc.LoginRefused("provider")
        # get_session has not checked out a connection: all network I/O
        # precedes DB access. `exchange` checks `iss` after discovery and
        # before the token request.
        identity = await oidc.exchange(params.get("code", ""), tx, iss=params.get("iss"))
    except Exception as exc:
        reason = exc.reason if isinstance(exc, oidc.LoginRefused) else "provider"
        return _oidc_refused(request, reason)

    # The database phase: `(iss, sub)` first; email only on the pending branch.
    resolution = await oidc_links.resolve(
        session, identity.iss, identity.sub, identity.email, identity.email_verified
    )
    prepared = await oidc_links.prepare_login(session, resolution)
    if not prepared.ok:
        # `prepare_login` has rolled back: nothing was written.
        return _oidc_refused(request, prepared.reason)
    user_id = prepared.user_id
    # Reuse the one guarded mint. No provider identity or role enters the cookie.
    if await start_session(
        request, session, user_id, expected_session_version=prepared.session_version
    ) is None:
        # `start_session` rolls back on its refusal paths; this is the route's
        # own guarantee that a refused mint leaves no binding and no
        # `last_login_at` (D4 step 4), whatever that helper does.
        await session.rollback()
        return _oidc_refused(request, "session_mint")
    username = (
        await session.execute(select(User.username).where(User.id == user_id))
    ).scalar_one_or_none()
    await warm_user_vault_cache(session, user_id)
    if prepared.linked:
        security_events.emit(
            "panel_oidc_linked", level=logging.INFO,
            subject=security_events.subject_for(user_id=user_id, request=request),
            user_id=user_id, username=username,
            client_ip=security_events.client_ip(request), route=request.url.path,
        )
    security_events.emit(
        "panel_login_succeeded", level=logging.INFO,
        subject=security_events.subject_for(user_id=user_id, request=request),
        user_id=user_id, username=username, client_ip=security_events.client_ip(request),
        route=request.url.path,
    )
    return RedirectResponse(_safe_next(tx.next_url), status_code=302,
                            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


@router.post("/admin/auth/logout")
async def logout(request: Request, session: AsyncSession = Depends(get_session)):
    """Revoke this session server-side, then clear the cookie. Always redirects.

    Clearing the cookie was the whole of logout before #198, and it logs
    nobody out: Starlette answers `request.session.clear()` with an expiring
    `Set-Cookie`, while the copy an attacker already holds stays correctly
    signed until its itsdangerous timestamp ages out. The row is what makes
    "signed out" true for every other holder of that cookie.

    Only the presenting session is revoked — a logout on one device is not an
    account event.
    """
    # Read the session **before** it is cleared, and read nothing else: the
    # `_session` suffix is the provenance (D15). Both values are copied from
    # the session cookie without a database lookup, so they may name an account
    # that has since been renamed or deleted — which is exactly what a logout
    # can honestly say, and a logout must not pay for a query to say it.
    try:
        user_id_session = request.session.get("user_id")
        username_session = request.session.get("username")
        sid = request.session.get(SESSION_ID_KEY)
    except (AssertionError, AttributeError):
        user_id_session = None
        username_session = None
        sid = None

    revoked = 0
    failure: str | None = None
    if sid:
        try:
            revoked = await revoke_session(session, hash_session_id(sid))
            await session.commit()
        except Exception as exc:  # noqa: BLE001 - a logout may not 500
            # Failing closed here would leave the user signed in *and* the
            # cookie alive, which is worse than the state we are leaving:
            # clearing it removes this browser's copy — the common case, a
            # person walking away from a shared machine. The replay window
            # survives only for a copy already taken, which is what this
            # record is for.
            failure = type(exc).__name__
            try:
                await session.rollback()
            except Exception as rollback_exc:  # noqa: BLE001 - nor may this
                # A failing rollback must not escape either, or the sign-out
                # becomes the 500 the branch above exists to avoid.
                failure = f"{failure}/{type(rollback_exc).__name__}"

    security_events.emit(
        "panel_logout",
        level=logging.INFO,
        subject=security_events.subject_for(user_id=user_id_session, request=request),
        user_id_session=user_id_session,
        username_session=username_session,
        client_ip=security_events.client_ip(request),
    )
    if failure is not None:
        # The exception's **class name only** — never `str(exc)`, never
        # `exc_info`. SQLAlchemy renders the failing statement *and its bound
        # parameters* into the message, and one of those parameters here is
        # the stored session hash, i.e. the name of a specific live session.
        security_events.emit(
            "panel_session_revocation_failed",
            level=logging.ERROR,
            subject=security_events.subject_for(
                user_id=user_id_session, request=request
            ),
            reason="logout",
            # `_session`, not the unsuffixed name: the id was copied from the
            # cookie and no row was read (the provenance rule).
            user_id_session=user_id_session,
            error_type=failure,
            route=request.url.path,
            client_ip=security_events.client_ip(request),
        )
    elif sid:
        security_events.emit(
            "panel_sessions_revoked",
            level=logging.INFO,
            subject=security_events.subject_for(
                user_id=user_id_session, request=request
            ),
            reason="logout",
            user_id_session=user_id_session,
            count=revoked,
        )

    request.session.clear()
    return RedirectResponse("/admin/auth/login", status_code=status.HTTP_302_FOUND)


# --- Bootstrap registration ----------------------------------------------


@router.get("/admin/register", response_class=HTMLResponse)
async def register_form(
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    if settings.oidc_enabled:
        raise HTTPException(404)
    # Bootstrap is closed once any user exists.
    if not await _users_table_empty(session):
        return RedirectResponse("/admin/auth/login", status_code=status.HTTP_302_FOUND)
    return _render_register(request)


@router.post("/admin/register")
async def register_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    password_confirm: str = Form(...),
    vault_path: str = Form(...),
    session: AsyncSession = Depends(get_session),
):
    if settings.oidc_enabled:
        raise HTTPException(404)
    # Early UX-friendly validation (no DB roundtrip).
    normalized = (username or "").strip().lower()
    if not _USERNAME_RE.match(normalized):
        _bootstrap_refused(request, "invalid_username")
        return _render_register(
            request,
            error="Username must be 1–64 chars, lowercase letters / digits / underscores only.",
            username=normalized,
            vault_path=vault_path,
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    # The shared password policy (#197, D10). Bootstrap is the **fourth**
    # setter, and it used to carry its own eight-character rule, its own
    # confirmation compare, and no NUL check at all — so the most privileged
    # account on the server sat under the weakest minimum, and a NUL byte in
    # the field went straight into `hash_password`, which raises `ValueError`,
    # and came back as a 500. One validator, one minimum, and it runs here,
    # before the advisory-lock section: a refusal must not have taken the
    # bootstrap lock.
    message = validate_new_password(password, password_confirm)
    if message is not None:
        _bootstrap_refused(request, _bootstrap_password_reason(password, password_confirm))
        return _render_register(
            request,
            error=message,
            username=normalized,
            vault_path=vault_path,
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    vault_path = (vault_path or "").strip()
    if not vault_path:
        _bootstrap_refused(request, "vault_path_missing")
        return _render_register(
            request,
            error="Vault path is required.",
            username=normalized,
            vault_path=vault_path,
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    # Awaited: the existence check is a syscall against a bind mount, and
    # `validate_vault_root_path` runs it off the loop under a deadline.
    normalized_vp, vp_err = await validate_vault_root_path(vault_path)
    if vp_err:
        _bootstrap_refused(request, "vault_path_invalid")
        return _render_register(
            request,
            error=vp_err,
            username=normalized,
            vault_path=vault_path,
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    vault_path = normalized_vp or vault_path

    # **No vault-root overlap check here, deliberately (#199).** The panel's
    # user-edit handler refuses an assignment that is identical to, contains,
    # or is contained by another active user's root; this path does not, and a
    # future reader should not read that as an omission. Bootstrap runs only
    # while `_users_table_empty` holds — zero rows — and the check's peer set is
    # "every *other* active user holding an assignment", which is empty by that
    # same invariant. A check that can never fire would invite the belief that
    # this path is covered by code, when what covers it is the invariant.
    # Anything assigned here is checked at the next detection entry point
    # anyway, like any root that changes underneath an assignment.

    # Critical section: take a transaction-scoped advisory lock so two
    # concurrent first-visits serialize. Inside the lock we re-check that
    # `users` is empty before inserting. The lock auto-releases on commit
    # or rollback.
    try:
        await session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _BOOTSTRAP_LOCK_KEY})

        if not await _users_table_empty(session):
            # Someone else won the race. Don't reveal that to the form
            # (just send them to login).
            await session.rollback()
            _bootstrap_refused(request, "already_bootstrapped")
            return RedirectResponse(
                "/admin/auth/login", status_code=status.HTTP_302_FOUND
            )

        new_user = User(
            username=normalized,
            password_hash=hash_password(password),
            is_admin=True,
            is_active=True,
            vault_path=vault_path,
        )
        session.add(new_user)
        await session.flush()  # populate new_user.id

        # Backfill — bind every pre-flag-flip orphaned row to the new admin.
        # All inside the same transaction so a failure rolls everything back.
        uid = new_user.id
        await session.execute(
            update(APIKey).where(APIKey.user_id.is_(None)).values(user_id=uid)
        )
        await session.execute(
            update(OAuthClient).where(OAuthClient.user_id.is_(None)).values(user_id=uid)
        )
        await session.execute(
            update(OAuthToken).where(OAuthToken.user_id.is_(None)).values(user_id=uid)
        )
        await session.execute(
            update(OAuthCode).where(OAuthCode.user_id.is_(None)).values(user_id=uid)
        )
        await session.execute(
            update(NoteMetadata).where(NoteMetadata.user_id.is_(None)).values(user_id=uid)
        )
        await session.execute(
            update(UsageLog).where(UsageLog.user_id.is_(None)).values(user_id=uid)
        )

        # Stamp last_login_at since we're logging the new admin in immediately.
        new_user.last_login_at = datetime.now(timezone.utc)

        await session.commit()
    except Exception:
        await session.rollback()
        raise

    # After the commit, never after the insert (D17): a commit that then raises
    # would otherwise leave a record asserting an administrator exists who does
    # not — which is the one claim an operator reading this line must be able
    # to trust.
    security_events.emit(
        "panel_bootstrap_admin_created",
        level=logging.INFO,
        subject=security_events.subject_for(user_id=uid, request=request),
        user_id=uid,
        username=normalized,
        client_ip=security_events.client_ip(request),
    )

    # Warm the freshly-created admin's vault-path cache before any vault
    # tool call. The bootstrap flow flips us straight into /admin/ which
    # in phase 4 will load the dashboard for `uid`.
    await warm_user_vault_cache(session, uid)

    # The mint runs **after** the bootstrap transaction has committed, never
    # inside it: that transaction holds `USER_BOOTSTRAP_LOCK_KEY` and must not
    # be lengthened, and `start_session` takes the account guard for its own
    # transaction. The two keys are therefore taken **sequentially, never
    # nested**, so no path holds one while asking for the other and no cycle is
    # introduced.
    if (
        await start_session(
            request,
            session,
            uid,
            expected_session_version=new_user.session_version,
        )
        is None
    ):
        # The account it just created is gone or disabled — only reachable if
        # another administrator acted in that window. Nobody is signed in.
        request.session.clear()
        return RedirectResponse(
            "/admin/auth/login", status_code=status.HTTP_302_FOUND
        )

    return RedirectResponse("/admin/", status_code=status.HTTP_302_FOUND)
