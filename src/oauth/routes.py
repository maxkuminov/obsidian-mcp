import contextvars
import hashlib
import logging
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, quote, urlencode, urlparse, urlunparse

from fastapi import APIRouter, Form, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy import and_, case, func, not_, select
from sqlalchemy import null as sa_null
from sqlalchemy import update as sa_update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from starlette.datastructures import FormData

from src.auth.session import get_active_session_user
from src.config import settings
from src.database import async_session
from src.limiter import limiter
from src.logging_setup import submitted_tag
from src.models.db import OAuthClient, OAuthCode, OAuthToken
from src.oauth import cimd, client_assertion
from src.oauth import resource as oauth_resource
from src.oauth.grants import (
    clamp_token_expiry,
    consent_lifetimes,
    grant_deadline,
    lock_grant,
    lock_user_bootstrap,
    new_grant_id,
    revoke_grant_family,
)
from src.oauth.scope import VALID_SCOPES, clamp_scope, has_vault_scope
# Aliased on import so `authorize_get` can keep its long-standing local name
# `client_can_write` (the consent template reads that key) without shadowing
# the helper.
from src.oauth.scope import client_can_write as _client_can_write
from src.oauth.trust import (
    known_redirect_host,
    normalize_redirect_uri,
    redirect_display_host,
)
from src.services import panel_csp, security_events

# The caller's submitted client_id for the /token request in progress
# (#357). `_token_refused` falls back to it when a call site passes none,
# so no /token record can drop `cimd_host` / `cimd_ref`.
_SUBMITTED_CLIENT_ID: contextvars.ContextVar = contextvars.ContextVar(
    "oauth_submitted_client_id", default=None
)

# No module logger, deliberately. Everything this module records is an
# authentication outcome a caller can drive on demand, so it goes through
# `security_events.emit` and its allowance check; a bare logger sitting here
# would be an unbounded flood channel beside the bounded one, and the next
# person to add a refusal would reach for it. `logging` stays imported for the
# level constants the emitter takes.

router = APIRouter(tags=["oauth"])
templates = Jinja2Templates(
    directory=os.path.join(os.path.dirname(__file__), "..", "control_panel", "templates"),
    # The panel CSP (#195): `csp_nonce` for the consent template, and the
    # marker that puts the response under the policy.
    context_processors=[panel_csp.template_context],
)

# Valid OAuth scopes live in `src/oauth/scope.py` alongside the helpers that
# interpret them, so the panel and the ASGI auth middleware can import them
# without reaching into this module (issue #67). ChatGPT requests
# ``offline_access`` when the provider advertises refresh-token support; it does
# not change vault permissions, it only makes the already-issued refresh token
# explicit in the grant.
DEFAULT_CLIENT_SCOPE = "read readwrite offline_access"
TOKEN_ENDPOINT_AUTH_METHODS = {"none", "client_secret_post"}
_PKCE_RE = re.compile(r"^[A-Za-z0-9._~-]{43,128}$")
_PKCE_CHALLENGE_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")


def _now() -> datetime:
    """The token endpoint's clock — one seam, so tests can inject time.

    Each handler captures it **once** and uses that value for every expiry
    comparison, the grant-issuance stamp and the clamp, so `expires_in` and
    the stored `expires_at` can never disagree by the time between calls.
    """
    return datetime.now(timezone.utc)


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


# --- Security-event helpers ------------------------------------------------
#
# This module is the primary authentication surface for third-party AI clients,
# and until #191 it contained no logger at all: an issuance, a refusal and a
# revocation left the same trace, which is none. Every outcome below now emits
# exactly one record through `src/services/security_events.py` — one allowance
# check, an allow-listed field set, and never a secret.
#
# Three rules the helpers exist to keep in one place rather than at forty call
# sites:
#
# * **Provenance is in the name.** `client_id` may hold only a value read from
#   an `oauth_clients` row; the caller's form field goes in
#   `client_id_submitted` and nowhere else (D15), and only as its keyed
#   `submitted_tag()`, never verbatim (#456). Each helper takes both and
#   drops the submitted one the moment a row has resolved.
# * **The subject is the trusted client address** for every refusal, because a
#   refusal resolved no credential. Only the records about an authenticated
#   principal (an issuance, a consent, a revocation) key on `user_id`.
# * **Nothing secret has a field to ride in.** No `code`, no `code_verifier`,
#   no `client_secret`, no `access_token`, no `refresh_token`, no token hash —
#   not in a field, not in a message. `client_id` is a public identifier and is
#   logged deliberately.
#
# `request` is optional throughout: `_handle_auth_code` and `_handle_refresh`
# are called directly by a large body of tests with the form alone, and a
# missing request means an absent `client_ip`, never a raise.


def _route(request) -> str | None:
    """`request.url.path`, or `None` when there is no request to ask.

    Defensive for the same reason the helpers take an optional request: these
    handlers are called directly, with a form and a stand-in, by a large body of
    tests, and a logging helper may never be the thing that raises.
    """
    try:
        return request.url.path
    except Exception:  # noqa: BLE001 - a logging helper may not raise
        return None


def _token_refused(
    request,
    reason: str,
    *,
    client_id: str | None = None,
    submitted_client_id=None,
    user_id: int | None = None,
    grant_id: str | None = None,
) -> None:
    """One `oauth_token_refused`, reason `<rfc_code>.<sub_reason>`.

    `user_id` and `grant_id` are absent on the early failures that have
    resolved neither — a missing field means the path did not have it, which is
    the honest answer.
    """
    if submitted_client_id is None:
        submitted_client_id = _SUBMITTED_CLIENT_ID.get()
    submitted = cimd.submitted_fields(submitted_client_id, resolved=bool(client_id))
    security_events.emit(
        "oauth_token_refused",
        subject=security_events.subject_for(request=request),
        reason=reason,
        client_id=client_id,
        client_id_submitted=submitted.client_id_submitted,
        cimd_host=submitted.cimd_host,
        cimd_ref=submitted.cimd_ref,
        user_id=user_id,
        grant_id=grant_id,
        client_ip=security_events.client_ip(request),
        resource_class=oauth_resource.resource_class(request),
        resource_host=oauth_resource.resource_host(request),
    )


def _submitted_now():
    """The CIMD log fields of the caller's client_id for this /token request."""
    return cimd.submitted_fields(_SUBMITTED_CLIENT_ID.get(), resolved=True)


def _authorize_refused(
    request,
    reason: str,
    *,
    client_id: str | None = None,
    submitted_client_id=None,
    user_id: int | None = None,
    cimd_host: str | None = None,
) -> None:
    """One `oauth_authorize_refused`. The rendered refusal is unchanged.

    An `https://` client_id is never logged (#357): `cimd_host` and the 16-hex
    `cimd_ref` stand in for it.
    """
    submitted = cimd.submitted_fields(submitted_client_id, resolved=bool(client_id))
    security_events.emit(
        "oauth_authorize_refused",
        subject=security_events.subject_for(request=request),
        reason=reason,
        client_id=client_id,
        client_id_submitted=submitted.client_id_submitted,
        cimd_host=cimd_host or submitted.cimd_host,
        cimd_ref=submitted.cimd_ref,
        user_id=user_id,
        client_ip=security_events.client_ip(request),
        resource_class=oauth_resource.resource_class(request),
        resource_host=oauth_resource.resource_host(request),
    )


def _cimd_refused(request, refusal, submitted_client_id, user_id=None) -> JSONResponse:
    """A CIMD refusal at /authorize: one record, the constant response (D12)."""
    _authorize_refused(
        request,
        f"client_metadata.{refusal.reason}",
        submitted_client_id=submitted_client_id,
        user_id=user_id,
        cimd_host=refusal.host,
    )
    return _CIMD_REFUSAL()


def _CIMD_REFUSAL() -> JSONResponse:
    return JSONResponse({"error": "invalid_client"}, status_code=400)


def _caller_matches_row(row_client_id: str, row_metadata_url, submitted) -> bool:
    """Does a caller-supplied client_id name this row? One definition (D8).

    A CIMD row matches only its URL; the internal `cimd_` id never matches.
    """
    if row_metadata_url is not None:
        return submitted == row_metadata_url
    return submitted == row_client_id


async def _caller_matches(session, row_client_id: str, submitted) -> bool:
    if not row_client_id.startswith(cimd.INTERNAL_PREFIX):
        return submitted == row_client_id
    url = (
        await session.execute(
            select(OAuthClient.client_id_metadata_url).where(
                OAuthClient.client_id == row_client_id
            )
        )
    ).scalar_one_or_none()
    return _caller_matches_row(row_client_id, url, submitted)


def _dcr_client_query(client_id):
    """A lookup by a caller-submitted, non-URL id: never reaches a CIMD row."""
    return select(OAuthClient).where(
        # An id the database cannot store (a NUL) matches no client.
        OAuthClient.client_id == (client_id if _storable_text(client_id) else None),
        OAuthClient.client_id_metadata_url.is_(None),
    )


def _registration_refused(request, reason: str) -> None:
    """One `oauth_client_registration_refused`.

    `/register` is unauthenticated (RFC 7591), so the record carries no
    identity at all and is bounded on the address.
    """
    security_events.emit(
        "oauth_client_registration_refused",
        subject=security_events.subject_for(request=request),
        reason=reason,
        client_ip=security_events.client_ip(request),
    )


def _revoke_noop(request, reason: str, submitted_client_id=None) -> None:
    """One `oauth_revoke_noop`. RFC 7009 §2.2 forbids the *response* saying it.

    The endpoint answers the existing constant 200 `{}` response whether the token was unknown,
    foreign or already dead, so the log is the only place the distinction
    exists.
    """
    submitted = cimd.submitted_fields(submitted_client_id)
    security_events.emit(
        "oauth_revoke_noop",
        level=logging.INFO,
        subject=security_events.subject_for(request=request),
        reason=reason,
        client_id_submitted=submitted.client_id_submitted,
        cimd_host=submitted.cimd_host,
        cimd_ref=submitted.cimd_ref,
        client_ip=security_events.client_ip(request),
    )


def _base64url_sha256(verifier: str) -> str:
    """Compute S256 PKCE challenge from verifier."""
    import base64

    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _normalized_redirect_uri(uri: str) -> str | None:
    """The form registration stores, or `None` if the URI is unacceptable.

    HTTPS, no fragment — and, since #183, a **non-empty host that converts to
    an ASCII A-label**, stored in that converted form.

    The host requirement is not decoration. The old check was
    `p.scheme == "https" and bool(p.netloc) and not p.fragment`, and
    `urlparse("https://@/cb").netloc` is `"@"` — truthy, while its `hostname`
    is empty. Such a row registered happily and would then render a consent
    card with **no destination at all**, defeating the identification the
    screen exists for at registration time rather than at display time.

    Normalising here rather than at display time is the other half: a host
    stored once as Unicode and once as its A-label renders alike and compares
    differently, so only one of the two spellings could ever match the
    operator's allow-list while both look identical to the user reading them.
    """
    try:
        p = urlparse(uri)
    except Exception:  # noqa: BLE001 - any parse failure is a refusal
        return None
    if p.scheme != "https" or not p.netloc or p.fragment:
        return None
    return normalize_redirect_uri(uri)


def _valid_redirect_uri(uri: str) -> bool:
    return _normalized_redirect_uri(uri) is not None


def _append_query(uri: str, **params: str) -> str:
    """Append OAuth response parameters without allowing parameter injection."""
    parsed = urlparse(uri)
    query = parse_qsl(parsed.query, keep_blank_values=True)
    query.extend((key, value) for key, value in params.items() if value != "")
    return urlunparse(parsed._replace(query=urlencode(query)))


def _valid_pkce_challenge(challenge: str, method: str) -> bool:
    return method == "S256" and bool(_PKCE_CHALLENGE_RE.fullmatch(challenge))


def _oauth_json(content: dict, status_code: int = 200) -> JSONResponse:
    """OAuth responses containing credentials must never be cached."""
    return JSONResponse(
        content,
        status_code=status_code,
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


def _validate_scope(scope: str) -> str:
    parts = set(scope.split())
    invalid = parts - VALID_SCOPES
    if invalid:
        raise ValueError(f"Invalid scopes: {invalid}")
    return " ".join(parts & VALID_SCOPES) or "read"


# The clamp now lives in `src/oauth/scope.py` so the control panel can apply
# the same cap without importing this module. Kept under its historical private
# name because it is referenced throughout this file and by the #21 regression
# tests; there is exactly one implementation behind both names.
_clamp_scope = clamp_scope


def _client_authenticated(client, client_secret) -> bool:
    """Does `client_secret` satisfy this client's registered auth method?

    One definition for all three endpoints that authenticate a client
    (`/token` for both grant types, and `/revoke`). A public PKCE client
    registers `token_endpoint_auth_method = "none"` and carries no secret, so
    it authenticates trivially — for those, possession of the token *is* the
    credential, which is the model RFC 6749 §2.1 describes and the reason the
    revocation endpoint can still act on a public client's request.

    Any method other than the two we register is a refusal, not a fallback.
    """
    auth_method = getattr(client, "token_endpoint_auth_method", "client_secret_post")
    if auth_method == "client_secret_post":
        return bool(
            client_secret
            and client.client_secret_hash
            and secrets.compare_digest(client.client_secret_hash, _hash(client_secret))
        )
    return auth_method == "none"


#: The sub a DCR client's failed authentication has always carried.
_DCR_AUTH_FAILED = "authentication_failed"


def _client_auth_failure(client, form, *, endpoint: str, now) -> str | None:
    """The D6 dispatcher (#420): `None` when the client authenticated, else
    the closed sub that becomes the refusal's reason.

    One definition for the three call sites (`/token` both grants, `/revoke`),
    each of which calls it at the position `_client_authenticated` held, on the
    row the **credential** resolved inside the main transaction:

    * a `private_key_jwt` row → `client_assertion.authenticate` against that
      row's URL, snapshot and pinned alg (it checks `assertion_missing`, then
      `secret_presented`, then D6 1–9); the sub is one of
      `client_assertion.SUBS`;
    * a `none` CIMD row → `assertion_unexpected` when either assertion
      parameter is present, otherwise authenticated, as before;
    * every DCR row → `_client_authenticated`, byte for byte; assertion
      parameters are ignored (L6), and a failure is `authentication_failed`.
    """
    auth_method = getattr(client, "token_endpoint_auth_method", "client_secret_post")
    metadata_url = getattr(client, "client_id_metadata_url", None)
    if auth_method == cimd.AUTH_METHOD_PRIVATE_KEY_JWT:
        try:
            client_assertion.authenticate(
                form,
                metadata_url=metadata_url,
                snapshot=getattr(client, "jwks_snapshot", None),
                pinned_alg=getattr(client, "token_endpoint_auth_signing_alg", None),
                endpoint=endpoint,
                now=now,
            )
        except client_assertion.AssertionRefusal as refusal:
            return refusal.sub
        return None
    if metadata_url is not None and auth_method == cimd.AUTH_METHOD_NONE:
        if (
            form.get("client_assertion") is not None
            or form.get("client_assertion_type") is not None
        ):
            return "assertion_unexpected"
        return None
    if _client_authenticated(client, form.get("client_secret")):
        return None
    return _DCR_AUTH_FAILED


async def _assertion_prephase(form, request, *, credential_kind: str, credential) -> None:
    """D7: the JWKS refetch pre-phase, run **before** the handler's main
    session is opened. Advisory: it never decides a response and never
    raises (`client_assertion.prephase`'s contract); a request without an
    assertion returns before any I/O."""
    await client_assertion.prephase(
        form,
        credential_kind=credential_kind,
        credential=credential,
        route=_route(request),
        client_ip=security_events.client_ip(request),
    )


def _cross_user_client_error(
    request=None,
    *,
    client_id: str | None = None,
    actor_user_id: int | None = None,
    owner_user_id: int | None = None,
) -> JSONResponse:
    """The refusal both consent paths give for someone else's client.

    The record is emitted **here**, at the one helper both `:approve` sites
    return, so neither can grow a refusal that logs nothing. It is the clearest
    case for D19's pair: `actor_user_id` is the session user who asked, and
    `user_id` is the account that owns the client they asked about — one
    `user_id` would have left an operator unable to tell which was which.
    """
    security_events.emit(
        "oauth_cross_user_client_refused",
        subject=security_events.subject_for(user_id=actor_user_id, request=request),
        client_id=client_id,
        actor_user_id=actor_user_id,
        user_id=owner_user_id,
        route=_route(request),
        client_ip=security_events.client_ip(request),
        resource_class=oauth_resource.resource_class(request),
        resource_host=oauth_resource.resource_host(request),
    )
    return JSONResponse(
        {
            "error": "access_denied",
            "error_description": (
                "This OAuth client is registered to a different user. "
                "Register the connector again from your own account "
                "instead of reusing an existing client_id."
            ),
        },
        status_code=403,
    )


def _client_vanished_error() -> JSONResponse:
    """The refusal for a registration that is no longer there (#194).

    Two branches of the consent path reach this and they must answer
    identically, because they are the same event: the expiry sweep won the race
    for the client row. One is the stamp's `False` return; the other is the
    ownership claim finding **no row at all** when it re-reads. Treating the
    second as a cross-user conflict would return `access_denied` naming an
    owner that does not exist, and would write an
    `oauth_cross_user_client_refused` record about a user who did nothing —
    a misleading security record for the sweep's ordinary work.
    """
    return _oauth_json(
        {
            "error": "invalid_client",
            "error_description": (
                "This client registration no longer exists. Register "
                "again and re-authorize."
            ),
        },
        status_code=400,
    )


def _client_belongs_to_another_user(client_row, session_user_id: int | None) -> bool:
    """Is this client owned by a *different* user than the one consenting?

    Both `None` cases mean "no conflict", and they mean it for different
    reasons: an unbound client (`user_id IS NULL`) is about to be claimed by
    its first authorizer, and a `None` session identity only happens in
    single-user mode, where there are no other users to conflict with.
    """
    return (
        session_user_id is not None
        and client_row.user_id is not None
        and client_row.user_id != session_user_id
    )


async def _stamp_client_use(session, client_id: str) -> bool:
    """Record that `client_id` issued a credential. True when the row was there.

    The marker the expiry sweep reads (#194). It is stamped **in the same
    transaction** that inserts the code or the tokens, never afterwards and
    never best-effort: a grant that commits without the stamp is a live
    credential whose client still reads as never used.

    The `UPDATE ... RETURNING` is also the race control, and that is the half
    worth not simplifying away. Inserting an `oauth_codes` row takes a
    `FOR KEY SHARE` lock on the parent through the foreign key, while the
    sweep takes `FOR UPDATE` — they conflict, so the two serialise. But under
    READ COMMITTED a plain `DELETE ... WHERE NOT EXISTS (...)` that unblocks
    re-evaluates only the *target row's* own predicate and not the subquery,
    so it would proceed and cascade away the code that was just issued. This
    `UPDATE` puts the authorization on the same row lock and makes the
    stamped marker visible to the sweep's in-lock re-read, so one of the two
    wins cleanly. The sweep's side of the contract is in
    `src/services/indexer.py`.

    A `False` return means the sweep won: the row is gone, so there is nothing
    to hang a grant on. The caller answers `invalid_client` — an ordinary
    OAuth error — rather than letting the foreign key raise into a 500 and
    rather than writing half a grant.
    """
    stamped = (
        await session.execute(
            sa_update(OAuthClient)
            .where(OAuthClient.client_id == client_id)
            .values(last_used_at=func.now())
            .returning(OAuthClient.client_id)
        )
    ).scalar_one_or_none()
    return stamped is not None


def _state_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(settings.secret_key, salt="oauth-state")


# --- OAuth Metadata ---


@router.get("/.well-known/oauth-authorization-server")
async def oauth_metadata():
    base = settings.base_url
    metadata = {
        "issuer": base,
        "authorization_endpoint": f"{base}/authorize",
        "token_endpoint": f"{base}/token",
        # DCR stays the fallback for clients that send no URL (#357).
        "registration_endpoint": f"{base}/register",
        "revocation_endpoint": f"{base}/revoke",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        # `none` is one of the two values Claude requires before it uses CIMD.
        "token_endpoint_auth_methods_supported": ["none", "client_secret_post"],
        "scopes_supported": ["read", "readwrite", "offline_access"],
        # RFC 9207: every authorization response carries `iss`.
        "authorization_response_iss_parameter_supported": True,
    }
    if settings.oauth_cimd_enabled:
        metadata["client_id_metadata_document_supported"] = True
        # #420 D9: `private_key_jwt` for CIMD clients only (`/register` still
        # refuses it, L6). Disabled, the document is byte-identical to before.
        metadata["token_endpoint_auth_methods_supported"] = [
            "none", "client_secret_post", cimd.AUTH_METHOD_PRIVATE_KEY_JWT,
        ]
        metadata["token_endpoint_auth_signing_alg_values_supported"] = list(
            cimd.SIGNING_ALGS
        )
    return JSONResponse(metadata)


# RFC 9728 protected-resource metadata. MCP clients probe both the bare path
# and the resource-suffixed variant when discovering auth for /mcp.
def _protected_resource_metadata() -> dict:
    base = settings.base_url
    return {
        "resource": f"{base}/mcp",
        "authorization_servers": [base],
        "scopes_supported": ["read", "readwrite", "offline_access"],
        "bearer_methods_supported": ["header"],
    }


@router.get("/.well-known/oauth-protected-resource")
async def oauth_protected_resource():
    return JSONResponse(_protected_resource_metadata())


@router.get("/.well-known/oauth-protected-resource/mcp")
async def oauth_protected_resource_mcp():
    return JSONResponse(_protected_resource_metadata())


# --- Dynamic Client Registration ---


def _storable_text(value: str) -> bool:
    """True when the database can store `value`: strict UTF-8 (no lone
    surrogates) and no NUL, which PostgreSQL text refuses."""
    if "\x00" in value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


@router.post("/register")
@limiter.limit("3/minute")
async def register_client(request: Request):
    try:
        body = await request.json()
    except Exception:
        _registration_refused(request, "invalid_client_metadata")
        return JSONResponse({"error": "invalid_client_metadata"}, status_code=400)
    if not isinstance(body, dict):
        _registration_refused(request, "invalid_client_metadata")
        return JSONResponse({"error": "invalid_client_metadata"}, status_code=400)
    client_name = body.get("client_name", "Unknown Client")
    redirect_uris = body.get("redirect_uris", [])

    if not isinstance(client_name, str) or not client_name.strip() or len(client_name) > 255:
        _registration_refused(request, "invalid_client_metadata")
        return JSONResponse({"error": "invalid_client_metadata"}, status_code=400)
    # A JSON body can carry an unpaired surrogate (`"\ud800"`), which the
    # database driver refuses with an error whose text quotes the start of the
    # argument — a channel into the log that no field policy covers (#456 D5).
    # A NUL quotes nothing, but PostgreSQL refuses it and the request would
    # end as a 500. Both are refused here, with the field's existing refusal,
    # before any statement.
    if not _storable_text(client_name):
        _registration_refused(request, "invalid_client_metadata")
        return JSONResponse({"error": "invalid_client_metadata"}, status_code=400)
    if (
        not isinstance(redirect_uris, list)
        or not redirect_uris
        or len(redirect_uris) > 10
        or any(not isinstance(uri, str) or len(uri) > 2048 for uri in redirect_uris)
    ):
        _registration_refused(request, "invalid_redirect_uri")
        return JSONResponse({"error": "redirect_uris required"}, status_code=400)
    if len(set(redirect_uris)) != len(redirect_uris):
        _registration_refused(request, "invalid_redirect_uri")
        return JSONResponse({"error": "invalid_redirect_uri"}, status_code=400)
    # #456 D5, as for `client_name`. `scope` needs no such check: the closed
    # set `_validate_scope` accepts already refuses it before the database.
    if not all(_storable_text(uri) for uri in redirect_uris):
        _registration_refused(request, "invalid_redirect_uri")
        return JSONResponse({"error": "invalid_redirect_uri"}, status_code=400)

    # Validate all redirect URIs, and register the **normalised** form of each
    # (#183). Everything downstream — the stored row, the event's count, the
    # RFC 7591 response echo — reads the normalised list, so the URI the
    # client is told it registered is the URI `authorize_post` will compare
    # against and the one the consent screen derives its destination from.
    normalized_uris = []
    for uri in redirect_uris:
        normalized = _normalized_redirect_uri(uri)
        if normalized is None:
            _registration_refused(request, "invalid_redirect_uri")
            return JSONResponse(
                {
                    "error": "invalid_redirect_uri",
                    "error_description": (
                        "Redirect URI must use https, contain no fragment, and "
                        f"carry a host that converts to ASCII: {uri}"
                    ),
                },
                status_code=400,
            )
        normalized_uris.append(normalized)

    # Two spellings that normalise to one URI are a duplicate registration the
    # earlier literal check could not see. Refused rather than deduped, for
    # the same reason the literal duplicate is: the client asked for something
    # incoherent and should be told so while its developer is still in the
    # loop.
    if len(set(normalized_uris)) != len(normalized_uris):
        _registration_refused(request, "invalid_redirect_uri")
        return JSONResponse({"error": "invalid_redirect_uri"}, status_code=400)

    redirect_uris = normalized_uris

    # DCR clients commonly omit ``scope`` and ask for the desired subset at
    # /authorize. Register the full supported set in that case so consent can
    # offer both read-only and read/write access. The user still chooses the
    # actual grant on the consent screen.
    raw_scope = body.get("scope", DEFAULT_CLIENT_SCOPE)
    if not isinstance(raw_scope, str):
        _registration_refused(request, "invalid_scope")
        return JSONResponse({"error": "invalid_scope"}, status_code=400)
    try:
        scope = _validate_scope(raw_scope)
    except ValueError as exc:
        _registration_refused(request, "invalid_scope")
        return JSONResponse({"error": "invalid_scope", "error_description": str(exc)}, status_code=400)

    # A registration naming neither `read` nor `readwrite` grants nothing --
    # `offline_access` says the grant may carry a refresh token, not that it
    # may read a note. Such a client could be registered and could reach the
    # consent screen, and every downstream clamp now (correctly) resolves it
    # to an empty grant, so the whole flow would dead-end at the token
    # endpoint. Refusing here says so at the only point where the developer
    # registering the client is still in the loop.
    if not has_vault_scope(scope):
        _registration_refused(request, "invalid_scope")
        return JSONResponse(
            {
                "error": "invalid_scope",
                "error_description": (
                    "scope must include 'read' or 'readwrite'; "
                    "'offline_access' alone grants no access"
                ),
            },
            status_code=400,
        )

    token_endpoint_auth_method = body.get(
        "token_endpoint_auth_method", "client_secret_post"
    )
    if token_endpoint_auth_method not in TOKEN_ENDPOINT_AUTH_METHODS:
        _registration_refused(request, "unsupported_auth_method")
        return JSONResponse(
            {
                "error": "invalid_client_metadata",
                "error_description": "Unsupported token_endpoint_auth_method",
            },
            status_code=400,
        )

    client_id = secrets.token_hex(16)
    client_secret = (
        secrets.token_hex(32)
        if token_endpoint_auth_method == "client_secret_post"
        else None
    )

    async with async_session() as session:
        client = OAuthClient(
            client_id=client_id,
            client_secret_hash=_hash(client_secret) if client_secret else None,
            token_endpoint_auth_method=token_endpoint_auth_method,
            client_name=client_name,
            redirect_uris=redirect_uris,
            scope=scope,
        )
        session.add(client)
        await session.commit()

    # After the commit (D17). `client_id` is server-generated and public; the
    # name is the client's own text and is logged only as its tag (#456).
    # The `client_secret` this route just minted appears in **no** field and in no message — the
    # canary test captures the value the response carries and asserts its
    # absence from every record.
    security_events.emit(
        "oauth_client_registered",
        level=logging.INFO,
        subject=security_events.subject_for(request=request),
        client_id=client_id,
        client_name_submitted=submitted_tag(client_name),
        scope=scope,
        count=len(redirect_uris),
        client_ip=security_events.client_ip(request),
        registration_kind="dcr",
    )

    registration = {
        "client_id": client_id,
        "client_name": client_name,
        "redirect_uris": redirect_uris,
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": token_endpoint_auth_method,
        "scope": scope,
    }
    if client_secret:
        registration["client_secret"] = client_secret
    return JSONResponse(registration, status_code=201)


# --- Authorization Endpoint ---


def _getlist(form, key: str) -> list:
    """`form.getlist(key)`, tolerating the plain dicts tests pass as forms."""
    try:
        return list(form.getlist(key))
    except AttributeError:
        value = form.get(key) if hasattr(form, "get") else None
        return [] if value is None else [value]


def _query_resources(request) -> list:
    try:
        return request.query_params.getlist("resource")
    except Exception:  # noqa: BLE001 - handlers are called with stand-ins
        return []


async def _text_form(request):
    """The submitted form without the fields that are not text.

    A multipart caller can send any field as a file part, or in a charset that
    decodes to lone surrogates. Neither can be a credential or an identifier,
    and hashing one raises, so each counts as a field that was not sent.
    """
    form = await request.form()
    if not isinstance(form, FormData):  # handlers are called with stand-ins
        return form
    return FormData(
        [
            (key, value)
            for key, value in form.multi_items()
            if isinstance(value, str) and not _LONE_SURROGATE.search(value)
        ]
    )


_LONE_SURROGATE = re.compile("[\\ud800-\\udfff]")


async def _form_resources(request) -> list:
    try:
        return _getlist(await _text_form(request), "resource")
    except Exception:  # noqa: BLE001 - handlers are called with stand-ins
        return []


@router.get("/authorize", response_class=HTMLResponse)
async def authorize_get(
    request: Request,
    response_type: str = Query(...),
    client_id: str = Query(...),
    redirect_uri: str = Query(...),
    code_challenge: str = Query(...),
    code_challenge_method: str = Query("S256"),
    scope: str = Query("read"),
    state: str = Query(""),
):
    # RFC 8707 classification (#357, D11): once at entry; the `finally`
    # emits the classification-only record iff no record carried it.
    oauth_resource.begin(request, _query_resources(request))
    try:
        return await _authorize_get(
            request,
            response_type=response_type,
            client_id=client_id,
            redirect_uri=redirect_uri,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
            scope=scope,
            state=state,
        )
    finally:
        oauth_resource.finish(request)


async def _authorize_get(
    request,
    *,
    response_type,
    client_id,
    redirect_uri,
    code_challenge,
    code_challenge_method,
    scope,
    state,
):
    session_user_id: int | None = None
    # Multi-user mode: an end-user identity must exist on the request
    # session before we can stamp it onto the issued code/token. If there's
    # no session, bounce through login first and come back here. Single-
    # user mode is unchanged — the consent screen renders without any
    # session requirement.
    if settings.multi_user_mode:
        async with async_session() as session:
            current_user = await get_active_session_user(request, session)
        if current_user is not None:
            session_user_id = current_user.id
        if current_user is None:
            # Preserve the entire /authorize URL (path + query) so the
            # client doesn't have to re-issue the request after login.
            target = request.url.path
            if request.url.query:
                target = f"{target}?{request.url.query}"
            return RedirectResponse(
                f"/admin/auth/login?next={quote(target, safe='')}",
                status_code=302,
            )

    if response_type != "code":
        _authorize_refused(
            request, "unsupported_response_type", submitted_client_id=client_id
        )
        return JSONResponse({"error": "unsupported_response_type"}, status_code=400)

    if not _valid_pkce_challenge(code_challenge, code_challenge_method):
        # The challenge is a public value, but the record carries neither it nor
        # the verifier that will answer it — only that the check refused.
        _authorize_refused(request, "pkce_invalid", submitted_client_id=client_id)
        return JSONResponse({"error": "invalid_request", "error_description": "A valid S256 PKCE challenge is required"}, status_code=400)

    # Validate scope
    try:
        scope = _validate_scope(scope)
    except ValueError as exc:
        _authorize_refused(request, "invalid_scope", submitted_client_id=client_id)
        return JSONResponse({"error": "invalid_scope", "error_description": str(exc)}, status_code=400)

    # The synthetic CIMD id is never caller input (#357, D6): refused before
    # any lookup, so the answer says nothing about which rows exist.
    if cimd.is_internal_id(client_id):
        return _cimd_refused(
            request, cimd.CimdRefusal("internal_id_submitted"), client_id,
            user_id=session_user_id,
        )
    if cimd.is_cimd_client_id(client_id) and settings.oauth_cimd_enabled:
        return await _authorize_get_cimd(
            request,
            client_id=client_id,
            redirect_uri=redirect_uri,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
            scope=scope,
            state=state,
            session_user_id=session_user_id,
        )

    async with async_session() as session:
        result = await session.execute(_dcr_client_query(client_id))
        client = result.scalar_one_or_none()

    if client is None:
        # No row resolved, so the caller's value may appear only under the
        # `_submitted` name (D15).
        _authorize_refused(request, "unknown_client", submitted_client_id=client_id)
        return JSONResponse({"error": "invalid_client"}, status_code=400)

    if not cimd.redirect_uri_allowed(client.redirect_uris, redirect_uri, cimd=False):
        _authorize_refused(
            request, "invalid_redirect_uri", client_id=client.client_id
        )
        return JSONResponse({"error": "invalid_redirect_uri"}, status_code=400)

    # Generate server-side CSRF state and bind it to a signed cookie
    server_state = secrets.token_urlsafe(16)
    signed_state = _state_serializer().dumps(server_state)

    # The registered scope caps what the user can grant; surface it so the
    # consent screen only offers access levels the client can actually hold.
    client_can_write = _client_can_write(client.scope)

    scope_parts = scope.split()
    offline_access_requested = "offline_access" in scope_parts
    # What the client asked for, straight from the (validated) query param —
    # *display only*. It is deliberately NOT gated on `client_can_write`: the
    # consent screen tells the user what was requested, and a client asking
    # for more than it is registered for is exactly the mismatch worth
    # showing. `write_unavailable` is that case.
    #
    # It must never drive the preselected radio. The checked radio is the
    # value the form submits, so binding it to a client-controlled query
    # param would let one unchanged Approve click grant readwrite to any
    # self-registered client (`/register` is unauthenticated) — see #63.
    # "Read only" stays preselected unconditionally in the template; write
    # requires a deliberate click.
    requested_write = "readwrite" in scope_parts
    write_unavailable = requested_write and not client_can_write

    # --- Who is asking, and where the code would go (#183) -----------------
    #
    # `redirect_uri` has already been checked against `client.redirect_uris`
    # above, and `authorize_post` re-validates the *submitted* value against
    # that same list before minting anything, so the destination shown here is
    # the destination the authorization code is delivered to.
    #
    # The host comes from `src/oauth/trust.py` and nowhere else: it is the URI's
    # `hostname`, lower-cased and in its ASCII form, so userinfo cannot
    # disguise it and a homograph cannot be rendered decoded. `None` — a row
    # registered before `_valid_redirect_uri` required a host — is passed
    # through as `None` and the template says so, taking the warning branch.
    redirect_host = redirect_display_host(redirect_uri)
    client_trust = "known" if known_redirect_host(redirect_uri) else "unverified"
    # Date only, the UTC date, and the template says so ("… UTC"): this page
    # extends neither panel base, so the panel's `data-localize` script that
    # renders instants in the viewer's zone is not on it. `getattr` because
    # `created_at` is server-defaulted and a row constructed but not yet
    # flushed carries `None` there. A naive value is taken as UTC.
    registered_at = getattr(client, "created_at", None)
    if registered_at is not None and registered_at.tzinfo is None:
        registered_at = registered_at.replace(tzinfo=timezone.utc)
    client_registered_at = (
        registered_at.astimezone(timezone.utc).date().isoformat()
        if registered_at is not None
        else None
    )

    # The consent form posts to `/authorize`, which redirects to the registered
    # `redirect_uri`, and browsers check `form-action` on every hop — so this
    # page, and only this page, gets `form-action 'self' https:` (#195). A
    # constant, not the redirect origin: nothing from the request reaches the
    # header, and the registration rule plus `authorize_post`'s exact match
    # still decide where a code can go.
    panel_csp.mark_consent(request)
    response = templates.TemplateResponse(request, "authorize.html", {
        "client_kind": "dcr",
        "resources": _query_resources(request),
        "client_name": client.client_name,
        "redirect_host": redirect_host,
        "client_trust": client_trust,
        "client_registered_at": client_registered_at,
        "scope": scope,
        "client_can_write": client_can_write,
        "requested_write": requested_write,
        "write_unavailable": write_unavailable,
        "read_scope": "read offline_access" if offline_access_requested else "read",
        "readwrite_scope": "readwrite offline_access" if offline_access_requested else "readwrite",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "code_challenge": code_challenge,
        "code_challenge_method": code_challenge_method,
        # server_state is for CSRF verification; client_state is echoed back to the client
        "state": server_state,
        "client_state": state,
        # The effective credential lifetimes, from policy alone (#326).
        "lifetimes": consent_lifetimes(),
    })
    response.set_cookie(
        "oauth_state",
        signed_state,
        httponly=True,
        secure=settings.base_url.startswith("https://"),
        samesite="lax",
        max_age=600,  # 10 minutes, matching auth code lifetime
    )
    return response


async def _authorize_get_cimd(
    request,
    *,
    client_id,
    redirect_uri,
    code_challenge,
    code_challenge_method,
    scope,
    state,
    session_user_id,
):
    """The consent page for a Client ID Metadata Document client (#357).

    The application identity is the **host of the client identifier URL**,
    the one thing this server can vouch for (it fetched the document from
    it); the document's self-declared `client_name` is not rendered (D10).
    The authorization hash of the projection shown goes into the signed
    state, and the POST refuses anything else (D7).
    """
    try:
        projection = await cimd.resolve(client_id, security_events.client_ip(request))
    except cimd.CimdRefusal as refusal:
        return _cimd_refused(request, refusal, client_id, user_id=session_user_id)
    client_host = cimd.host_for_log(client_id)
    if not cimd.redirect_uri_allowed(projection.redirect_uris, redirect_uri, cimd=True):
        return _cimd_refused(
            request, cimd.CimdRefusal("redirect_uri_mismatch", client_host), client_id,
            user_id=session_user_id,
        )
    # #420 D2: a `private_key_jwt` client's JWKS is resolved here too, so the
    # user is never shown a consent that cannot complete. Its own cache and a
    # second per-address charge on a miss; every refusal is the constant one.
    if projection.auth_method == cimd.AUTH_METHOD_PRIVATE_KEY_JWT:
        try:
            await cimd.resolve_jwks(projection, security_events.client_ip(request))
        except cimd.CimdRefusal as refusal:
            return _cimd_refused(request, refusal, client_id, user_id=session_user_id)

    # Prior approval comes only from (URL, authenticated user) (Codex R2-1).
    row_id = cimd.cimd_row_id(client_id, session_user_id)
    async with async_session() as session:
        first_approved = (
            await session.execute(
                select(OAuthClient.created_at).where(OAuthClient.client_id == row_id)
            )
        ).scalar_one_or_none()
    if first_approved is not None and first_approved.tzinfo is None:
        first_approved = first_approved.replace(tzinfo=timezone.utc)

    server_state = secrets.token_urlsafe(16)
    signed_state = _state_serializer().dumps(
        {"s": server_state, "m": projection.authorization_hash}
    )
    client_can_write = _client_can_write(projection.scope)
    scope_parts = scope.split()
    offline_access_requested = "offline_access" in scope_parts
    requested_write = "readwrite" in scope_parts

    panel_csp.mark_consent(request)
    response = templates.TemplateResponse(request, "authorize.html", {
        "client_kind": "cimd",
        "resources": _query_resources(request),
        "client_name": None,
        "client_host": client_host,
        "client_id_url": client_id,
        "first_approved_at": (
            first_approved.astimezone(timezone.utc).date().isoformat()
            if first_approved is not None
            else None
        ),
        "loopback_only": projection.loopback_only,
        "redirect_host": redirect_display_host(redirect_uri),
        "client_trust": "known" if known_redirect_host(redirect_uri) else "unverified",
        "client_registered_at": None,
        "scope": scope,
        "client_can_write": client_can_write,
        "requested_write": requested_write,
        "write_unavailable": requested_write and not client_can_write,
        "read_scope": "read offline_access" if offline_access_requested else "read",
        "readwrite_scope": "readwrite offline_access" if offline_access_requested else "readwrite",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "code_challenge": code_challenge,
        "code_challenge_method": code_challenge_method,
        "state": server_state,
        "client_state": state,
        "lifetimes": consent_lifetimes(),
    })
    response.set_cookie(
        "oauth_state",
        signed_state,
        httponly=True,
        secure=settings.base_url.startswith("https://"),
        samesite="lax",
        max_age=600,
    )
    return response


@router.post("/authorize")
async def authorize_post(
    request: Request,
    action: str = Form(...),
    client_id: str = Form(...),
    redirect_uri: str = Form(...),
    code_challenge: str = Form(...),
    code_challenge_method: str = Form("S256"),
    scope: str = Form("read"),
    state: str = Form(""),
    client_state: str = Form(""),
):
    oauth_resource.begin(request, await _form_resources(request))
    try:
        return await _authorize_post(
            request,
            action=action,
            client_id=client_id,
            redirect_uri=redirect_uri,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
            scope=scope,
            state=state,
            client_state=client_state,
        )
    finally:
        oauth_resource.finish(request)


async def _authorize_post(
    request,
    *,
    action,
    client_id,
    redirect_uri,
    code_challenge,
    code_challenge_method,
    scope,
    state,
    client_state,
):
    # Verify CSRF state against the signed cookie
    signed_cookie = request.cookies.get("oauth_state", "")
    state_valid = False
    bound_hash = None
    if signed_cookie and state:
        try:
            expected = _state_serializer().loads(signed_cookie, max_age=600)
            # A CIMD consent binds the authorization hash beside the state
            # (#357, D7); a DCR consent carries the plain state string.
            if isinstance(expected, dict):
                expected_state = expected.get("s")
                bound_hash = expected.get("m")
            else:
                expected_state = expected
            state_valid = isinstance(expected_state, str) and secrets.compare_digest(
                # Bytes: on text it raises for anything but ASCII.
                expected_state.encode(), state.encode()
            )
        except (BadSignature, SignatureExpired):
            state_valid = False

    if not state_valid:
        _authorize_refused(request, "state_mismatch", submitted_client_id=client_id)
        return JSONResponse({"error": "invalid_state", "error_description": "CSRF state mismatch or missing"}, status_code=400)

    if not _valid_pkce_challenge(code_challenge, code_challenge_method):
        _authorize_refused(request, "pkce_invalid", submitted_client_id=client_id)
        return JSONResponse({"error": "invalid_request", "error_description": "A valid S256 PKCE challenge is required"}, status_code=400)

    # Validate scope
    try:
        scope = _validate_scope(scope)
    except ValueError as exc:
        _authorize_refused(request, "invalid_scope", submitted_client_id=client_id)
        return JSONResponse({"error": "invalid_scope", "error_description": str(exc)}, status_code=400)

    if cimd.is_internal_id(client_id):
        return _cimd_refused(request, cimd.CimdRefusal("internal_id_submitted"), client_id)
    if cimd.is_cimd_client_id(client_id) and settings.oauth_cimd_enabled:
        return await _authorize_post_cimd(
            request,
            action=action,
            client_id=client_id,
            redirect_uri=redirect_uri,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
            scope=scope,
            client_state=client_state,
            bound_hash=bound_hash,
        )

    async with async_session() as session:
        # GET already validates this identity, but the consent form can remain
        # open across a password reset, logout, or account deactivation.
        session_user_id: int | None = None
        if action == "approve" and settings.multi_user_mode:
            current_user = await get_active_session_user(request, session)
            if current_user is None:
                _authorize_refused(
                    request, "session_required", submitted_client_id=client_id
                )
                return JSONResponse(
                    {"error": "login_required", "error_description": "Session required"},
                    status_code=401,
                )
            session_user_id = current_user.id

        # Re-validate redirect_uri against the client's registered list. The
        # GET handler does this, but redirect_uri arrives here as an
        # attacker-controllable form field, so a confused-deputy / open
        # redirect is possible unless we re-check before any redirect or code
        # minting. Load the client once and reuse it for the multi-user
        # first-authorizer binding below.
        result = await session.execute(_dcr_client_query(client_id))
        client_row = result.scalar_one_or_none()

        if client_row is None:
            _authorize_refused(
                request,
                "unknown_client",
                submitted_client_id=client_id,
                user_id=session_user_id,
            )
            return JSONResponse({"error": "invalid_client"}, status_code=400)

        if not cimd.redirect_uri_allowed(client_row.redirect_uris, redirect_uri, cimd=False):
            _authorize_refused(
                request,
                "invalid_redirect_uri",
                client_id=client_row.client_id,
                user_id=session_user_id,
            )
            return JSONResponse({"error": "invalid_redirect_uri"}, status_code=400)

        # The lookup above filtered on `client_id`, so this value is now a
        # value read from a row rather than the caller's form field — the
        # unsuffixed `client_id` field may hold nothing else (D15).
        resolved_client_id = client_row.client_id

        # Clamp the consent-form scope to what the client registered for.
        # `scope` arrives as an attacker-controllable form field (the radio
        # buttons are client-side and trivially bypassed), so a client
        # registered for read-only could otherwise mint a readwrite code.
        scope = _clamp_scope(scope, client_row.scope)

        if action != "approve":
            # A deny carried no identity at all before #191, so the session user
            # is resolved *for the record* — best-effort and guarded, because a
            # logging read must never turn a deny into a 500 and must never
            # change where the browser is sent.
            denied_user_id: int | None = None
            if settings.multi_user_mode:
                try:
                    denying_user = await get_active_session_user(request, session)
                    denied_user_id = None if denying_user is None else denying_user.id
                except Exception:  # noqa: BLE001 - the deny is decided already
                    denied_user_id = None
            security_events.emit(
                "oauth_consent_denied",
                level=logging.INFO,
                subject=security_events.subject_for(
                    user_id=denied_user_id, request=request
                ),
                client_id=resolved_client_id,
                user_id=denied_user_id,
                client_ip=security_events.client_ip(request),
                resource_class=oauth_resource.resource_class(request),
                resource_host=oauth_resource.resource_host(request),
            )
            # Denied — redirect with error (redirect_uri now verified). RFC
            # 9207 `iss` rides every authorization response (#357).
            url = _append_query(
                redirect_uri, error="access_denied", state=client_state,
                iss=settings.base_url,
            )
            return RedirectResponse(url, status_code=302)

        # Refuse cross-user reuse of a client somebody else already owns
        # (issue #68). A client binds to its *first* authorizing user below and
        # never rebinds, so without this a second user's approval mints live
        # tokens under a client they do not own: `oauth_page` filters clients by
        # `OAuthClient.user_id`, so their own grant is invisible and unrevokable
        # in their panel, while the owner's "Delete this client and revoke all
        # its tokens" cascades through it and silently kills their session.
        #
        # Fail closed at the source rather than unioning the panel listing: an
        # unlistable live grant and a delete button that reaches into another
        # user's grants are both consequences of letting the reuse happen.
        # Single-user mode never reaches this — `session_user_id` stays None and
        # `client_row.user_id` stays NULL.
        # An empty clamp means the registration grants no vault access at all
        # (e.g. `scope="offline_access"`), so there is nothing to consent to.
        # `clamp_scope` used to answer `read` here, handing such a client the
        # whole vault read-only — a permission its registration never named.
        # Refuse instead of minting a code for a grant that means nothing.
        if not scope:
            _authorize_refused(
                request,
                "scope_clamped_empty",
                client_id=client_row.client_id,
                user_id=session_user_id,
            )
            return JSONResponse(
                {
                    "error": "invalid_scope",
                    "error_description": (
                        "This client is not registered for any vault access. "
                        "Register it with 'read' or 'readwrite'."
                    ),
                },
                status_code=400,
            )

        if _client_belongs_to_another_user(client_row, session_user_id):
            return _cross_user_client_error(
                request,
                client_id=client_row.client_id,
                actor_user_id=session_user_id,
                owner_user_id=client_row.user_id,
            )

        code = secrets.token_hex(32)

        # Bind the OAuth client to its first-authorizing user. RFC 7591
        # dynamic registration is unauthenticated, so we can't bind at
        # registration time — first /authorize wins. Subsequent authorizes
        # for the same client leave `user_id` alone.
        #
        # Conditional, because `client_row.user_id is None` was read from this
        # transaction's snapshot: two users consenting to the same unbound
        # client at once both saw NULL, and an unconditional ORM assignment let
        # the second one overwrite the first one's claim. `WHERE user_id IS
        # NULL ... RETURNING` makes the database arbitrate — under READ
        # COMMITTED the loser blocks on the row lock, re-evaluates the
        # predicate against the winner's committed row, and matches nothing.
        if session_user_id is not None and client_row.user_id is None:
            claimed = (
                await session.execute(
                    sa_update(OAuthClient)
                    .where(
                        OAuthClient.client_id == client_id,
                        OAuthClient.user_id.is_(None),
                    )
                    .values(user_id=session_user_id)
                    .returning(OAuthClient.client_id)
                )
            ).scalar_one_or_none()
            if claimed is None:
                # Either somebody else got there first, or the row is gone.
                # Re-read in a fresh statement (a new snapshot, so the winner's
                # commit is visible).
                owner = (
                    await session.execute(
                        select(OAuthClient.user_id).where(
                            OAuthClient.client_id == client_id
                        )
                    )
                ).scalar_one_or_none()
                if owner is None:
                    # The registration is **gone**, not owned by a stranger
                    # (#194). A surviving row cannot read NULL here: the
                    # conditional `UPDATE ... WHERE user_id IS NULL` matched
                    # nothing, so at that instant the row either did not exist
                    # or already carried an owner — and an owner is never
                    # cleared, the client never rebinds. So NULL means the
                    # expiry sweep won the race for this row.
                    #
                    # Answering `access_denied` here would name an owner that
                    # does not exist and would write an
                    # `oauth_cross_user_client_refused` record about a user who
                    # did nothing. The sweep's win is not a conflict; it gets
                    # the same `invalid_client` the stamp below returns.
                    _authorize_refused(
                        request, "client_vanished", submitted_client_id=client_id,
                        user_id=session_user_id,
                    )
                    return _client_vanished_error()
                # Refuse unless the winner happens to be this same user, which
                # is the ordinary case of one person opening two tabs.
                if owner != session_user_id:
                    return _cross_user_client_error(
                        request,
                        client_id=client_row.client_id,
                        actor_user_id=session_user_id,
                        owner_user_id=owner,
                    )

        # Stamp the client's use marker in the transaction that mints the code
        # (#194), and before the insert rather than after it: the `UPDATE`
        # takes the row lock the sweep's `FOR UPDATE` contends for, so if the
        # sweep has already deleted this registration we learn it here, with
        # nothing written, instead of from a foreign-key violation on the
        # INSERT. Since #357 it is recorded as `oauth_authorize_refused`
        # (`client_vanished`), so every /authorize refusal carries a record and
        # its `resource_class`; the sweep still logs its own count.
        if not await _stamp_client_use(session, client_id):
            _authorize_refused(
                request, "client_vanished", submitted_client_id=client_id,
                user_id=session_user_id,
            )
            return _client_vanished_error()

        oauth_code = OAuthCode(
            code_hash=_hash(code),
            client_id=client_id,
            redirect_uri=redirect_uri,
            scope=scope,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
            user_id=session_user_id,
        )
        session.add(oauth_code)
        await session.commit()

    # After the code row commits (D17), and before the redirect is built. The
    # `code` this consent just minted is a bearer credential and appears in no
    # field and no message; the canary test captures it out of the `Location`
    # header and asserts its absence.
    security_events.emit(
        "oauth_consent_granted",
        level=logging.INFO,
        subject=security_events.subject_for(user_id=session_user_id, request=request),
        client_id=resolved_client_id,
        user_id=session_user_id,
        scope=scope,
        client_ip=security_events.client_ip(request),
        registration_kind="dcr",
        resource_class=oauth_resource.resource_class(request),
        resource_host=oauth_resource.resource_host(request),
    )

    url = _append_query(
        redirect_uri, code=code, state=client_state, iss=settings.base_url
    )
    return RedirectResponse(url, status_code=302)


async def _authorize_post_cimd(
    request,
    *,
    action,
    client_id,
    redirect_uri,
    code_challenge,
    code_challenge_method,
    scope,
    client_state,
    bound_hash,
):
    """The consent POST for a CIMD client (#357, D6/D7).

    Re-resolves the document under the cache and admission rules, refuses
    unless its authorization hash is the one the page showed, then — on
    approve, in the code's transaction — upserts the synthetic per-(URL,
    user) row and stamps its use marker in the same statement.
    """
    session_user_id: int | None = None
    if action == "approve" and settings.multi_user_mode:
        async with async_session() as session:
            current_user = await get_active_session_user(request, session)
        if current_user is None:
            _authorize_refused(request, "session_required", submitted_client_id=client_id)
            return JSONResponse(
                {"error": "login_required", "error_description": "Session required"},
                status_code=401,
            )
        session_user_id = current_user.id

    submitted = cimd.submitted_fields(client_id)
    client_host, client_ref = submitted.cimd_host, submitted.cimd_ref
    try:
        projection = await cimd.resolve(client_id, security_events.client_ip(request))
    except cimd.CimdRefusal as refusal:
        return _cimd_refused(request, refusal, client_id, user_id=session_user_id)
    if not isinstance(bound_hash, str) or not secrets.compare_digest(
        bound_hash, projection.authorization_hash
    ):
        return _cimd_refused(
            request, cimd.CimdRefusal("metadata_changed", client_host), client_id,
            user_id=session_user_id,
        )
    if not cimd.redirect_uri_allowed(projection.redirect_uris, redirect_uri, cimd=True):
        return _cimd_refused(
            request, cimd.CimdRefusal("redirect_uri_mismatch", client_host), client_id,
            user_id=session_user_id,
        )
    scope = _clamp_scope(scope, projection.scope)

    if action != "approve":
        denied_user_id: int | None = None
        if settings.multi_user_mode:
            try:
                async with async_session() as session:
                    denying_user = await get_active_session_user(request, session)
                denied_user_id = None if denying_user is None else denying_user.id
            except Exception:  # noqa: BLE001 - the deny is decided already
                denied_user_id = None
        security_events.emit(
            "oauth_consent_denied",
            level=logging.INFO,
            subject=security_events.subject_for(user_id=denied_user_id, request=request),
            user_id=denied_user_id,
            cimd_host=client_host,
            cimd_ref=client_ref,
            client_ip=security_events.client_ip(request),
            resource_class=oauth_resource.resource_class(request),
            resource_host=oauth_resource.resource_host(request),
        )
        url = _append_query(
            redirect_uri, error="access_denied", state=client_state,
            iss=settings.base_url,
        )
        return RedirectResponse(url, status_code=302)

    if not scope:
        _authorize_refused(
            request, "scope_clamped_empty", submitted_client_id=client_id,
            user_id=session_user_id,
        )
        return JSONResponse(
            {
                "error": "invalid_scope",
                "error_description": "This client is not registered for any vault access.",
            },
            status_code=400,
        )

    # #420 D2/D5: the POST writes the snapshot, so it resolves the JWKS too
    # (normally a cache hit from the GET). Before the transaction: no session
    # is open across a fetch.
    snapshot = None
    if projection.auth_method == cimd.AUTH_METHOD_PRIVATE_KEY_JWT:
        try:
            snapshot = await cimd.resolve_jwks(
                projection, security_events.client_ip(request)
            )
        except cimd.CimdRefusal as refusal:
            return _cimd_refused(request, refusal, client_id, user_id=session_user_id)

    row_id = cimd.cimd_row_id(client_id, session_user_id)
    code = secrets.token_hex(32)
    async with async_session() as session:
        existing = (
            await session.execute(
                select(OAuthClient).where(OAuthClient.client_id == row_id).with_for_update()
            )
        ).scalar_one_or_none()
        # #420 D5: a key-holding row never becomes `none`. Refused under the
        # row lock, before anything is written (L10: the way out is the
        # panel's Delete, then a fresh consent).
        if (
            existing is not None
            and getattr(existing, "token_endpoint_auth_method", None)
            == cimd.AUTH_METHOD_PRIVATE_KEY_JWT
            and projection.auth_method != cimd.AUTH_METHOD_PRIVATE_KEY_JWT
        ):
            await session.rollback()
            return _cimd_refused(
                request, cimd.CimdRefusal("auth_method_downgrade", client_host),
                client_id, user_id=session_user_id,
            )
        if snapshot is not None:
            key_source = {
                "token_endpoint_auth_method": cimd.AUTH_METHOD_PRIVATE_KEY_JWT,
                "jwks_uri": projection.jwks_uri,
                "token_endpoint_auth_signing_alg": projection.signing_alg,
                "jwks_snapshot": snapshot.as_json(),
                # The origin fetch time, carried through a cache hit — never
                # now(), or a 23 h-old cache entry would restart the clock.
                "jwks_fetched_at": snapshot.fetched_at,
            }
            stored_at = getattr(existing, "jwks_fetched_at", None)
            if stored_at is not None and stored_at.tzinfo is None:
                stored_at = stored_at.replace(tzinfo=timezone.utc)
            if (
                existing is not None
                and getattr(existing, "jwks_uri", None) == projection.jwks_uri
                and getattr(existing, "jwks_snapshot", None) is not None
                and stored_at is not None
                and stored_at > snapshot.fetched_at
            ):
                # A refetch already stored a newer set of the same URI: a
                # snapshot never moves backwards (the D7 CAS rule).
                key_source["jwks_snapshot"] = existing.jwks_snapshot
                key_source["jwks_fetched_at"] = stored_at
        else:
            key_source = {
                "token_endpoint_auth_method": cimd.AUTH_METHOD_NONE,
                "jwks_uri": None,
                "token_endpoint_auth_signing_alg": None,
                # SQL NULL, not JSON `null`: a JSONB column binds None as the
                # JSON value, which the 038 shape CHECK (rightly) refuses.
                "jwks_snapshot": sa_null(),
                "jwks_fetched_at": None,
            }
        if existing is None:
            outcome = "created"
        elif (
            existing.client_name == projection.client_name
            and list(existing.redirect_uris or []) == list(projection.redirect_uris)
            and existing.scope == projection.scope
            and getattr(existing, "token_endpoint_auth_method", None)
            == key_source["token_endpoint_auth_method"]
            and getattr(existing, "jwks_uri", None) == key_source["jwks_uri"]
            and getattr(existing, "token_endpoint_auth_signing_alg", None)
            == key_source["token_endpoint_auth_signing_alg"]
        ):
            outcome = "unchanged"
        else:
            outcome = "refreshed"
        # Create or refresh the row and stamp the #194 marker in one
        # statement; a row the sweep just removed is simply re-created.
        upsert = pg_insert(OAuthClient).values(
            client_id=row_id,
            client_secret_hash=None,
            client_name=projection.client_name,
            redirect_uris=list(projection.redirect_uris),
            scope=projection.scope,
            user_id=session_user_id,
            client_id_metadata_url=client_id,
            last_used_at=func.now(),
            **key_source,
        )
        # The D7 compare-and-set, evaluated against the row as it stands at
        # the conflict (not as the earlier read saw it): a stored, newer
        # snapshot of the same jwks_uri is kept, so a racing approval cannot
        # move the snapshot backwards either.
        keep_stored_snapshot = and_(
            OAuthClient.jwks_uri == upsert.excluded.jwks_uri,
            OAuthClient.jwks_snapshot.is_not(None),
            OAuthClient.jwks_fetched_at.is_not(None),
            OAuthClient.jwks_fetched_at > upsert.excluded.jwks_fetched_at,
        )
        upsert = upsert.on_conflict_do_update(
            index_elements=[OAuthClient.client_id],
            set_={
                "client_name": upsert.excluded.client_name,
                "redirect_uris": upsert.excluded.redirect_uris,
                "scope": upsert.excluded.scope,
                "last_used_at": func.now(),
                # #420 D5: the key source is refreshed with the row; a
                # `none` → `private_key_jwt` upgrade takes effect here.
                "token_endpoint_auth_method": upsert.excluded.token_endpoint_auth_method,
                "jwks_uri": upsert.excluded.jwks_uri,
                "token_endpoint_auth_signing_alg":
                    upsert.excluded.token_endpoint_auth_signing_alg,
                "jwks_snapshot": case(
                    (keep_stored_snapshot, OAuthClient.jwks_snapshot),
                    else_=upsert.excluded.jwks_snapshot,
                ),
                "jwks_fetched_at": case(
                    (keep_stored_snapshot, OAuthClient.jwks_fetched_at),
                    else_=upsert.excluded.jwks_fetched_at,
                ),
            },
            # #420 D5 under concurrency: two first approvals for an absent row
            # both see no row to lock, so the FOR UPDATE check above cannot
            # serialise them. The conflict update itself refuses the
            # downgrade: a committed private_key_jwt row is never overwritten
            # by a `none` projection.
            where=not_(and_(
                OAuthClient.token_endpoint_auth_method
                == cimd.AUTH_METHOD_PRIVATE_KEY_JWT,
                upsert.excluded.token_endpoint_auth_method == cimd.AUTH_METHOD_NONE,
            )),
        ).returning(OAuthClient.client_id)
        if (await session.execute(upsert)).scalar_one_or_none() is None:
            # The guarded update affected no row: a concurrent approval
            # committed a key-holding row first. Same refusal as above.
            await session.rollback()
            return _cimd_refused(
                request, cimd.CimdRefusal("auth_method_downgrade", client_host),
                client_id, user_id=session_user_id,
            )
        session.add(OAuthCode(
            code_hash=_hash(code),
            client_id=row_id,
            redirect_uri=redirect_uri,
            scope=scope,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
            user_id=session_user_id,
        ))
        await session.commit()

    security_events.emit(
        "oauth_consent_granted",
        level=logging.INFO,
        subject=security_events.subject_for(user_id=session_user_id, request=request),
        client_id=row_id,
        user_id=session_user_id,
        scope=scope,
        client_ip=security_events.client_ip(request),
        registration_kind="cimd",
        cimd_host=client_host,
        cimd_ref=client_ref,
        outcome=outcome,
        resource_class=oauth_resource.resource_class(request),
        resource_host=oauth_resource.resource_host(request),
    )
    url = _append_query(redirect_uri, code=code, state=client_state, iss=settings.base_url)
    return RedirectResponse(url, status_code=302)


# --- Token Endpoint ---


@router.post("/token")
@limiter.limit("10/minute")
async def token_endpoint(request: Request):
    # A body that does not parse is classified without a re-read (#357).
    oauth_resource.set_fixed(request, oauth_resource.UNCLASSIFIED_MALFORMED)
    try:
        form = await _text_form(request)
    except Exception:
        oauth_resource.finish(request)
        raise
    grant_type = form.get("grant_type")
    oauth_resource.begin(request, _getlist(form, "resource"))
    token = _SUBMITTED_CLIENT_ID.set(form.get("client_id"))
    try:
        if grant_type == "authorization_code":
            return await _handle_auth_code(form, request)
        elif grant_type == "refresh_token":
            return await _handle_refresh(form, request)
        else:
            _token_refused(
                request,
                "unsupported_grant_type.grant_type_not_supported",
                submitted_client_id=form.get("client_id"),
            )
            return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)
    finally:
        _SUBMITTED_CLIENT_ID.reset(token)
        oauth_resource.finish(request)


def _unknown_code_response() -> JSONResponse:
    """The one response for a code that names no row.

    A spent code's failed revalidation and its replay branch answer with this
    too (#325), so status, headers and body cannot drift between them.
    """
    return JSONResponse({"error": "invalid_grant"}, status_code=400)


async def _handle_auth_code(form, request=None):
    code = form.get("code")
    client_id = form.get("client_id")
    code_verifier = form.get("code_verifier")
    redirect_uri = form.get("redirect_uri")

    # The caller's `client_id` until a row resolves. Every refusal below that
    # has not yet read `oauth_clients` reports it as `client_id_submitted`.
    submitted_client_id = client_id
    _SUBMITTED_CLIENT_ID.set(client_id)

    if not all([code, code_verifier]):
        _token_refused(
            request,
            "invalid_request.missing_parameter",
            submitted_client_id=submitted_client_id,
        )
        return JSONResponse({"error": "invalid_request"}, status_code=400)

    # #420 D7: the JWKS refetch pre-phase, before the main session exists, so
    # no lock is ever held across the hop. Advisory only: every check below
    # runs as before, and the assertion is verified at the client step.
    await _assertion_prephase(form, request, credential_kind="code", credential=code)

    async with async_session() as session:
        # Serialize against the single-user -> multi-user bootstrap before
        # anything is read or written. Its claim is
        # `UPDATE ... WHERE user_id IS NULL`, whose snapshot is taken when the
        # statement starts, so a mint committing afterwards would insert a pair
        # the claim can no longer see and those tokens would belong to nobody.
        # Taken before any per-grant lock, which is the fixed order both token
        # handlers use — see `src/oauth/grants.py`.
        await lock_user_bootstrap(session)

        # Resolve the authorization code first. Some ChatGPT connector builds
        # omit client_id at the public-client token exchange. PKCE still binds
        # the request to the initiating client, and the code tells us which
        # registered client and auth method must be enforced.
        #
        # Looked up by its hash **alone** (#325). Both predicates it used to
        # carry are gone, for #182's reasons applied to codes:
        #
        # * no `used == False` — a spent code must still resolve, because a
        #   second presentation of it is the one signal RFC 6749 §4.1.2 defines
        #   for a stolen code, and the family its first exchange issued is
        #   revoked below. The flag is *read* off the locked row, never
        #   inferred from an empty result;
        # * no caller `client_id` — a caller's claim must not make a row look
        #   unknown. It is compared against the row just below, and a mismatch
        #   refuses and revokes nothing.
        #
        # `populate_existing` because the replay decision reads `used` and
        # `grant_id` off this object in Python after the row lock: a stale
        # identity-map copy would be a pre-lock snapshot (#182's lesson).
        code_hash = _hash(code)
        code_query = (
            select(OAuthCode)
            .where(OAuthCode.code_hash == code_hash)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        result = await session.execute(code_query)
        oauth_code = result.scalar_one_or_none()

        if not oauth_code:
            # No code row, so no client and no owner resolved: only the
            # submitted identifier may appear, and `user_id`/`grant_id` are
            # absent because this path has neither.
            _token_refused(
                request,
                "invalid_grant.unknown_code",
                submitted_client_id=submitted_client_id,
            )
            return _unknown_code_response()

        # A **spent** code answers every failed revalidation below exactly as
        # an unknown code does (Codex review of #325). Spent codes are now
        # retained for seven days past expiry and resolved by hash alone, so a
        # distinct "PKCE verification failed" or `invalid_client` 401 for one
        # would tell a caller holding only the code that it exists and was
        # redeemed — something the pre-#325 lookup (`used == False`) never
        # disclosed. The specific reason survives only in the bounded
        # `oauth_token_refused` record, as `invalid_grant.spent_code_<check>`.
        # A **live** code keeps its specific responses unchanged: legitimate
        # connectors debug against them, and they were already the answer for
        # a live code before #325, so they disclose nothing new.
        spent = bool(oauth_code.used)

        def _refuse_spent(check: str) -> JSONResponse:
            _token_refused(
                request,
                f"invalid_grant.spent_code_{check}",
                client_id=oauth_code.client_id,
                user_id=oauth_code.user_id,
            )
            return _unknown_code_response()

        # The synthetic CIMD id is never caller input (#357, D6). At /token it
        # is refused only here — after the code row resolved and at the point
        # the caller's client_id is compared — so nothing about the code path
        # before this moves. On a spent code it is one more failed
        # revalidation, answered like an unknown code; nothing is revoked.
        if client_id and cimd.is_internal_id(client_id):
            if spent:
                return _refuse_spent("internal_id_submitted")
            _token_refused(
                request,
                "invalid_client.internal_id_submitted",
                client_id=oauth_code.client_id,
                user_id=oauth_code.user_id,
            )
            return JSONResponse({"error": "invalid_client"}, status_code=401)

        if client_id and not await _caller_matches(
            session, oauth_code.client_id, client_id
        ):
            # The caller named a client the code was not issued to. Refused
            # with the same constant body the unknown-code refusal uses (this
            # case *was* reported as unknown before the lookup stopped
            # filtering on it), and nothing is revoked: a caller guessing at a
            # `client_id` must never be able to end somebody's grant.
            if spent:
                return _refuse_spent("client_id_mismatch")
            _token_refused(
                request,
                "invalid_grant.client_id_mismatch",
                client_id=oauth_code.client_id,
                user_id=oauth_code.user_id,
            )
            return _unknown_code_response()

        result = await session.execute(
            select(OAuthClient).where(OAuthClient.client_id == oauth_code.client_id)
        )
        client = result.scalar_one_or_none()
        if not client:
            if spent:
                return _refuse_spent("unknown_client")
            _token_refused(
                request,
                "invalid_client.unknown_client",
                submitted_client_id=submitted_client_id,
                user_id=oauth_code.user_id,
            )
            return JSONResponse({"error": "invalid_client"}, status_code=401)

        # Client authentication (D6, #420): the dispatcher, on the row the
        # code resolved, at exactly the position it always held. A spent code
        # failing it — including any assertion failure — answers like an
        # unknown code and revokes nothing; only a spent code whose fresh
        # assertion verified can go on to the replay branch.
        auth_failure = _client_auth_failure(
            client, form, endpoint="token", now=_now()
        )
        if auth_failure is not None:
            # The presented `client_secret` / assertion is never recorded.
            if spent:
                return _refuse_spent(auth_failure)
            _token_refused(
                request,
                f"invalid_client.{auth_failure}",
                client_id=client.client_id,
                # A private_key_jwt caller may omit client_id (RFC 7523): the
                # row's URL stands in for it, as on /revoke.
                submitted_client_id=_SUBMITTED_CLIENT_ID.get()
                or getattr(client, "client_id_metadata_url", None),
                user_id=oauth_code.user_id,
            )
            return JSONResponse({"error": "invalid_client"}, status_code=401)

        client_id = oauth_code.client_id
        now = _now()

        # Check order (#325, design D7). A **live** code keeps the pre-#325
        # order exactly: client → code expiry → redirect_uri → PKCE, so an
        # expired live code answers "code expired" whatever else is wrong, as
        # it always did. A **spent** code skips the expiry check and goes
        # client → redirect_uri → PKCE → the replay branch. Everything up to
        # and including PKCE is what a party must prove to *redeem* the code,
        # so a replay that reaches the revocation is a second party able to
        # redeem it — the two-holder evidence §4.1.2 acts on. A caller holding
        # only the code (or only its hash) is refused by those checks, with the
        # unknown-code response, and changes nothing. Expiry is never checked
        # on the spent path: a late replay is necessarily near or past the
        # code's ten-minute life, and an expiry refusal would let the stolen
        # family live.
        if not spent and oauth_code.expires_at < now:
            _token_refused(
                request,
                "invalid_grant.code_expired",
                client_id=client_id,
                user_id=oauth_code.user_id,
            )
            return JSONResponse({"error": "invalid_grant", "error_description": "code expired"}, status_code=400)

        if not redirect_uri or oauth_code.redirect_uri != redirect_uri:
            # The URI itself is not recorded: the reason says which check
            # refused, and the allow-list has no field a URL could ride in.
            if spent:
                return _refuse_spent("redirect_uri_mismatch")
            _token_refused(
                request,
                "invalid_grant.redirect_uri_mismatch",
                client_id=client_id,
                user_id=oauth_code.user_id,
            )
            return JSONResponse({"error": "invalid_grant", "error_description": "redirect_uri mismatch"}, status_code=400)

        # Verify PKCE
        if not isinstance(code_verifier, str) or not _PKCE_RE.fullmatch(code_verifier):
            if spent:
                return _refuse_spent("pkce_verifier_invalid")
            _token_refused(
                request,
                "invalid_grant.pkce_verifier_invalid",
                client_id=client_id,
                user_id=oauth_code.user_id,
            )
            return JSONResponse({"error": "invalid_grant", "error_description": "Invalid PKCE verifier"}, status_code=400)
        expected_challenge = _base64url_sha256(code_verifier)
        if not secrets.compare_digest(expected_challenge, oauth_code.code_challenge):
            # Neither the verifier nor the challenge is recorded — the verifier
            # is a bearer secret, and a failed exchange is exactly when one
            # would be most tempting to log.
            if spent:
                return _refuse_spent("pkce_verification_failed")
            _token_refused(
                request,
                "invalid_grant.pkce_verification_failed",
                client_id=client_id,
                user_id=oauth_code.user_id,
            )
            return JSONResponse({"error": "invalid_grant", "error_description": "PKCE verification failed"}, status_code=400)

        if spent:
            # A fully revalidated replay of a spent code (#325, RFC 6749
            # §4.1.2): revoke what its first exchange issued.
            return await _replay_spent_code(session, oauth_code, request)

        # In multi-user mode every token must have an owner. A code stamped
        # with a NULL `user_id` predates the flag flip (or escaped the
        # bootstrap's claim), and minting from it produces a credential the
        # ownership checks cannot reason about — `_assert_oauth_token_owner`,
        # the panel's per-user filters and the vault-root lookup all key off
        # `user_id`. Refuse rather than create one.
        if settings.multi_user_mode and oauth_code.user_id is None:
            _token_refused(
                request, "invalid_grant.code_ownerless", client_id=client_id
            )
            return JSONResponse(
                {
                    "error": "invalid_grant",
                    "error_description": "Authorization code has no owner; re-authorize.",
                },
                status_code=400,
            )

        # The client must still belong to the user this code was minted for
        # (issue #68). `authorize_post` refuses a client another user owns, but
        # it claims an *unbound* client in the same transaction as the code —
        # so two users consenting to the same unbound client at the same moment
        # both get a code and only one claim wins. Re-checking here means the
        # loser's code cannot be exchanged for tokens under a client they do not
        # own. A code minted in single-user mode carries a NULL `user_id` and is
        # unaffected, including on a database whose clients were later claimed
        # by the multi-user bootstrap.
        if _client_belongs_to_another_user(client, oauth_code.user_id):
            _token_refused(
                request,
                "invalid_grant.cross_user_client",
                client_id=client_id,
                user_id=oauth_code.user_id,
            )
            return JSONResponse({"error": "invalid_grant"}, status_code=400)

        # Last clamp before anything is persisted (issue #67). `authorize_post`
        # already clamped what it wrote onto the code, so this is normally a
        # no-op — but it is the only thing standing between a code minted under
        # one registration and a token minted under a narrower one, and the
        # cost is nothing next to a write grant nobody registered for.
        #
        # It runs *before* the code is marked used: an empty clamp means the
        # registration grants no vault access, which is not something a retry
        # can fix, and burning the code would only make the failure harder to
        # read. `clamp_scope` answering `read` here is exactly the hole this
        # closes — a client registered `offline_access` alone would have been
        # handed a read token over the entire vault.
        granted_scope = _clamp_scope(oauth_code.scope, client.scope)
        if not granted_scope:
            _token_refused(
                request,
                "invalid_scope.no_vault_scope",
                client_id=client_id,
                user_id=oauth_code.user_id,
            )
            return JSONResponse(
                {
                    "error": "invalid_scope",
                    "error_description": (
                        "This client is not registered for any vault access."
                    ),
                },
                status_code=400,
            )

        # Mint tokens. In multi-user mode the issued tokens inherit the
        # `user_id` stamped on the auth code at /authorize time; in single-
        # user mode that value is NULL and tokens stay NULL too.
        access_token = secrets.token_hex(32)
        refresh_token = secrets.token_hex(32)

        # One consent event, one grant family (issue #64). The authorization
        # code is consumed into exactly one grant — it is single-use and this
        # transaction just marked it used — so minting the id here, rather than
        # at /authorize, keeps `oauth_codes` unchanged and still gives both
        # tokens the same family. Every later rotation inherits it, which is
        # what lets the panel revoke or downgrade the pair as one unit instead
        # of a row whose sibling immediately undoes the change.
        grant_id = new_grant_id()

        # The second issuance path that stamps the client's use marker (#194),
        # in the same transaction as the tokens it mints. The code row this
        # exchange is consuming holds a foreign key on the client, so the row
        # is here and the sweep could not have reached it — the return value
        # is checked anyway rather than assumed, because "the FK guarantees
        # it" is exactly the kind of invariant a later refactor breaks
        # quietly.
        if not await _stamp_client_use(session, client_id):
            _token_refused(
                request, "invalid_client.client_vanished", client_id=client_id
            )
            return JSONResponse(
                {
                    "error": "invalid_client",
                    "error_description": (
                        "This client registration no longer exists. Register "
                        "again and re-authorize."
                    ),
                },
                status_code=400,
            )

        # The family's absolute clock starts here, at the exchange (#326) —
        # not at the approval, which is what the consent page says. Both rows
        # carry the one captured `now`; every rotation copies it verbatim.
        # The clamp is a no-op at issuance (the full lifetime, at least a day,
        # remains), but the same helper runs at both mint sites so the two can
        # never disagree about what a token may promise.
        clamped = clamp_token_expiry(now, grant_deadline(now))
        if clamped is None:  # pragma: no cover - the setting is ≥ 1 day
            raise RuntimeError("a fresh grant cannot be past its own deadline")

        # Mark the code used and record its lineage in the same transaction as
        # the tokens (#325): a later replay of this code revokes exactly the
        # family minted here.
        oauth_code.used = True
        oauth_code.grant_id = grant_id

        session.add(OAuthToken(
            token_hash=_hash(access_token),
            token_type="access",
            client_id=client_id,
            scope=granted_scope,
            grant_id=grant_id,
            grant_issued_at=now,
            expires_at=clamped.access_expires_at,
            user_id=oauth_code.user_id,
        ))
        session.add(OAuthToken(
            token_hash=_hash(refresh_token),
            token_type="refresh",
            client_id=client_id,
            scope=granted_scope,
            grant_id=grant_id,
            grant_issued_at=now,
            expires_at=clamped.refresh_expires_at,
            user_id=oauth_code.user_id,
        ))
        await session.commit()
        issued_user_id = oauth_code.user_id

    # After the mint's commit (D17), so a commit that fails leaves no record
    # claiming a live token exists. Neither token value appears — only the
    # public `client_id`, the owner, the grant family and the granted scope.
    security_events.emit(
        "oauth_token_issued",
        cimd_host=_submitted_now().cimd_host,
        cimd_ref=_submitted_now().cimd_ref,
        level=logging.INFO,
        subject=security_events.subject_for(user_id=issued_user_id, request=request),
        reason="authorization_code",
        client_id=client_id,
        user_id=issued_user_id,
        grant_id=grant_id,
        scope=granted_scope,
        client_ip=security_events.client_ip(request),
        resource_class=oauth_resource.resource_class(request),
        resource_host=oauth_resource.resource_host(request),
    )

    return _oauth_json({
        "access_token": access_token,
        "token_type": "Bearer",
        "expires_in": clamped.expires_in,
        "refresh_token": refresh_token,
        "scope": granted_scope,
    })


async def _replay_spent_code(session, oauth_code, request):
    """A spent code presented again, after every check a first exchange makes.

    Modelled line for line on #182's refresh-reuse branch. The caller has
    already authenticated the client, matched the redirect URI and verified
    PKCE against this code, so reaching here means a second party able to
    redeem it exists — RFC 6749 §4.1.2 says revoke what the first exchange
    issued.

    * **No lineage** (a code spent before 029, or by a pre-029 process during
      the rollout): nothing can be named, so nothing is revoked or committed.
    * **Otherwise** the grant lock is taken before the family UPDATE, so no
      rotation can insert a pair between the decision and the write. Lock
      order: bootstrap → this code row → grant → token rows; no other path
      takes a code row lock while holding a grant key, so there is no cycle.
    * **The response is constant**: status, headers and body identical to the
      unknown-code refusal, and every database call here is guarded —
      rollbacks included — so a failure still answers that same 400 rather
      than a 500 on the replay path only. Timing is not covered (L6).
    * **One WARNING on the path that killed something**, after the commit; a
      failure records the exception's class name only — a SQLAlchemy error
      renders bound parameters, one of which here is the code hash.
    """
    lineage = oauth_code.grant_id
    replay_client_id = oauth_code.client_id
    replay_user_id = oauth_code.user_id
    response = _unknown_code_response()

    if lineage is None:
        try:
            await session.rollback()
        except Exception:
            pass
        _token_refused(
            request,
            "invalid_grant.code_reused",
            client_id=replay_client_id,
            user_id=replay_user_id,
        )
        return response

    revoked_count = 0
    failure: str | None = None
    try:
        await lock_grant(session, lineage)
        revoked_count = await revoke_grant_family(session, lineage)
        if revoked_count:
            await session.commit()
        else:
            await session.rollback()
    except Exception as exc:
        failure = type(exc).__name__
        revoked_count = 0
        try:
            await session.rollback()
        except Exception as rollback_exc:
            failure = f"{failure}+{type(rollback_exc).__name__}"

    if failure is not None:
        security_events.emit(
            "oauth_code_replay_revocation_failed",
            cimd_host=_submitted_now().cimd_host,
            cimd_ref=_submitted_now().cimd_ref,
            level=logging.ERROR,
            subject=security_events.subject_for(user_id=replay_user_id, request=request),
            client_id=replay_client_id,
            grant_id=lineage,
            user_id=replay_user_id,
            client_ip=security_events.client_ip(request),
            error_type=failure,
            resource_class=oauth_resource.resource_class(request),
            resource_host=oauth_resource.resource_host(request),
        )
    elif revoked_count:
        security_events.emit(
            "oauth_code_replay_detected",
            cimd_host=_submitted_now().cimd_host,
            cimd_ref=_submitted_now().cimd_ref,
            subject=security_events.subject_for(user_id=replay_user_id, request=request),
            client_id=replay_client_id,
            grant_id=lineage,
            user_id=replay_user_id,
            revoked_tokens=revoked_count,
            client_ip=security_events.client_ip(request),
            resource_class=oauth_resource.resource_class(request),
            resource_host=oauth_resource.resource_host(request),
        )
    else:
        # A family with nothing live left (an operator revocation, or a
        # second replay after the first closed it): one ordinary record.
        _token_refused(
            request,
            "invalid_grant.code_reused",
            client_id=replay_client_id,
            user_id=replay_user_id,
            grant_id=lineage,
        )
    return response


async def _handle_refresh(form, request=None):
    refresh_token = form.get("refresh_token")
    client_id = form.get("client_id")

    # Two provenances, kept apart deliberately (D15). `submitted_client_id` is
    # whatever the caller typed and may appear only under the `_submitted`
    # name; `resolved_client_id` and `resolved_grant_id` are set from rows and
    # are the only values the unsuffixed fields may carry — which matters most
    # in the rotation-failure handler below, where `client_id` may still hold
    # the caller's form value.
    submitted_client_id = client_id
    _SUBMITTED_CLIENT_ID.set(client_id)
    resolved_client_id: str | None = None
    resolved_grant_id: str | None = None
    resolved_user_id: int | None = None

    if not refresh_token:
        _token_refused(
            request,
            "invalid_request.missing_parameter",
            submitted_client_id=submitted_client_id,
        )
        return JSONResponse({"error": "invalid_request"}, status_code=400)

    # #420 D7: the JWKS refetch pre-phase, before the main session exists. A
    # rotated-away token is ineligible, so the #182 reuse branch below never
    # causes a fetch and never sees a verified assertion.
    await _assertion_prephase(
        form, request, credential_kind="refresh_token", credential=refresh_token
    )

    async with async_session() as session:
        try:
            # Resolve the token before authenticating the client so public
            # clients can refresh without a client secret (or, for ChatGPT
            # compatibility, a repeated client_id).
            token_hash = _hash(refresh_token)

            # Bootstrap lock before the grant lock — the fixed order both token
            # handlers use, and the reason there is no cycle with the panel
            # (which takes only the grant lock). See `src/oauth/grants.py`.
            await lock_user_bootstrap(session)

            # Take the grant-family lock *before* any row in the family
            # is read or written. Rotation inserts two brand-new rows, and a
            # concurrent panel revocation cannot see rows that did not exist
            # when its UPDATE took its snapshot — so without this the operator
            # revokes every row there is and the client keeps the pair it
            # rotated into a moment later. Locking the family, not the row,
            # is what closes that: see `src/oauth/grants.py`.
            #
            # The lookup that finds the family filters on the token hash and
            # type **alone**. Both of the predicates it does not carry are
            # load-bearing:
            #
            # * no `revoked` filter — a revoked row still names its family,
            #   and the locked re-read below is what decides whether this
            #   refresh is allowed;
            # * no caller-supplied `client_id` filter — folding the caller's
            #   claimed identity into the lookup makes a *replayed* token
            #   presented with somebody else's (or a garbage) `client_id` look
            #   unknown, so the live family would survive the very replay that
            #   proves the token leaked. Identity is checked against the row,
            #   on the rotation path below, where a mismatch is a refusal.
            #
            # Ordering matters more than precision here: both sides take this
            # one lock before any row lock, so the acquisition order is total
            # and cannot deadlock.
            grant_query = select(OAuthToken.grant_id).where(
                OAuthToken.token_hash == token_hash,
                OAuthToken.token_type == "refresh",
            )
            grant_ids = (await session.execute(grant_query)).scalars().all()
            if not grant_ids:
                # Nothing resolved at all: no client row, no grant, no owner.
                # The record says so by carrying none of them (D15) — the
                # presented token never appears in any form.
                _token_refused(
                    request,
                    "invalid_grant.unknown_token",
                    submitted_client_id=submitted_client_id,
                )
                return JSONResponse({"error": "invalid_grant"}, status_code=400)
            grant_id = grant_ids[0]
            resolved_grant_id = grant_id
            await lock_grant(session, grant_id)

            # Re-read under the lock. The statement takes a fresh snapshot, so
            # a rotation or revocation that committed while this transaction
            # waited for the lock is visible — this row, not anything read
            # before the lock, is authoritative for both decisions below.
            #
            # `populate_existing` is not decoration. A `SELECT ... FOR UPDATE`
            # whose row is already in the session's identity map returns the
            # *loaded* object with its old attribute values; SQLAlchemy will
            # not overwrite them without being told to. The reuse decision
            # reads `revoked` off this object in Python, so a stale attribute
            # would mean deciding on a pre-lock snapshot — precisely what the
            # lock exists to prevent. (The family lookup above deliberately
            # selects the `grant_id` column rather than the entity, so it does
            # not populate the identity map in the first place.)
            token_query = (
                select(OAuthToken)
                .where(
                    OAuthToken.token_hash == token_hash,
                    OAuthToken.token_type == "refresh",
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            locked = (await session.execute(token_query)).scalars().all()
            old_token = locked[0] if locked else None

            if old_token is None:
                # The row was deleted while we waited (`cleanup_expired_tokens`
                # retires long-dead rows). Nothing left says it was ever
                # rotated, so this is a not-found refusal, not reuse.
                _token_refused(
                    request,
                    "invalid_grant.token_vanished",
                    submitted_client_id=submitted_client_id,
                    grant_id=grant_id,
                )
                return JSONResponse({"error": "invalid_grant"}, status_code=400)

            if old_token.revoked:
                # Refresh-token reuse (issue #182, ASVS V10.4.5). The row
                # exists and is revoked: the caller is replaying a refresh
                # token that was already rotated away (or revoked outright).
                # The flag is read off the locked row itself rather than
                # inferred from an empty result, so no other predicate can
                # ever be mistaken for it.
                #
                # Rotation alone is only half the requirement. A replayed
                # refresh token is evidence the token leaked — the thief and
                # the legitimate client cannot both hold the current one — and
                # RFC 6819 §5.2.1.1 / OAuth 2.1 answer that by killing the
                # whole family. Without this, the thief who redeems first keeps
                # a live, identically-scoped pair (up to `readwrite` over the
                # vault) for the 30-day sliding window while the legitimate
                # client sees `invalid_grant` and quietly re-authorizes.
                #
                # Race-safe because the grant lock is already held: nothing can
                # rotate a new pair into this family between the select above
                # and this UPDATE, so "every live token" cannot be stale.
                # `revoke_grant_family` re-takes the same transaction-scoped
                # advisory lock, which is re-entrant.
                #
                # The refusal carries the same error code, status, headers and
                # body as the not-found refusal above, deliberately: the caller
                # must not learn whether it named a live family, whether
                # anything was revoked, or that reuse detection exists at all.
                # (Timing is not covered — this path does strictly more work
                # and is measurably slower. Accepted residual, recorded in
                # `docs/architecture/oauth-and-grants.md`.)
                #
                # Every database call below is therefore guarded, including the
                # rollbacks: the response is decided *here*, by this branch,
                # and must not depend on whether the session survived. An
                # unguarded failure would escape to the outer handler and
                # answer 500 on the reuse path only — which is the disclosure
                # the constant response exists to prevent.
                #
                # The identifiers are read before the write so the record does
                # not depend on the row surviving the commit.
                reused_client_id = old_token.client_id
                reused_user_id = old_token.user_id
                revoked_count = 0
                failure: str | None = None
                try:
                    revoked_count = await revoke_grant_family(session, grant_id)
                    if revoked_count:
                        await session.commit()
                    else:
                        # Already fully revoked: nothing was flipped, so there
                        # is nothing to commit.
                        await session.rollback()
                except Exception as exc:
                    # Only the exception's class name is ever recorded. A
                    # SQLAlchemy error renders the failing statement *and its
                    # bound parameters* in `str(exc)`, and one of those
                    # parameters is the token hash — so neither the text nor
                    # `exc_info` may reach the log.
                    failure = type(exc).__name__
                    revoked_count = 0
                    try:
                        await session.rollback()
                    except Exception as rollback_exc:
                        failure = f"{failure}+{type(rollback_exc).__name__}"

                # Through `security_events.emit` since #191, not a bare
                # `logger.warning`: a replayed refresh token is caller-driven
                # and repeatable, so the alarm has to pass the same allowance
                # check as every other caller-triggerable record. The
                # identifiers are structured fields now rather than message
                # text — #190 made `extra` actually reach the sink, which is
                # exactly what the old "put them in the message" workaround
                # existed to route around. None of them is a secret; no token
                # value or hash is ever among them.
                if failure is not None:
                    security_events.emit(
                        "oauth_refresh_reuse_revocation_failed",
                        cimd_host=_submitted_now().cimd_host,
                        cimd_ref=_submitted_now().cimd_ref,
                        level=logging.ERROR,
                        subject=security_events.subject_for(
                            user_id=reused_user_id, request=request
                        ),
                        client_id=reused_client_id,
                        grant_id=grant_id,
                        user_id=reused_user_id,
                        client_ip=security_events.client_ip(request),
                        # The class name only, never `str(exc)`: a SQLAlchemy
                        # error renders the failing statement *and its bound
                        # parameters*, one of which is the token hash. For the
                        # same reason there is no `exc_info` here.
                        error_type=failure,
                        resource_class=oauth_resource.resource_class(request),
                        resource_host=oauth_resource.resource_host(request),
                    )
                elif revoked_count:
                    # One record, on the path that actually killed live tokens.
                    # A family that was already fully revoked (an operator
                    # revocation the client has not noticed yet, or a second
                    # replay after the first one closed it) is a no-op with
                    # nothing new to report, and the not-found refusals are not
                    # reuse at all.
                    #
                    # The record is written after the commit, so a crash in
                    # between loses the alarm while keeping the revocation.
                    # Accepted: the safe half is the one that persists, and an
                    # outbox for one WARNING is not worth its own failure mode.
                    security_events.emit(
                        "oauth_refresh_reuse_detected",
                        cimd_host=_submitted_now().cimd_host,
                        cimd_ref=_submitted_now().cimd_ref,
                        subject=security_events.subject_for(
                            user_id=reused_user_id, request=request
                        ),
                        client_id=reused_client_id,
                        grant_id=grant_id,
                        user_id=reused_user_id,
                        revoked_tokens=revoked_count,
                        client_ip=security_events.client_ip(request),
                        resource_class=oauth_resource.resource_class(request),
                        resource_host=oauth_resource.resource_host(request),
                    )
                else:
                    # Revoked, but nothing live was left to kill: an operator
                    # revocation the client has not noticed, or a second replay
                    # after the first one closed the family. Not the reuse
                    # alarm — that one means *this* request killed something —
                    # but still exactly one record for exactly one outcome.
                    _token_refused(
                        request,
                        "invalid_grant.refresh_token_revoked",
                        client_id=reused_client_id,
                        user_id=reused_user_id,
                        grant_id=grant_id,
                    )
                return JSONResponse({"error": "invalid_grant"}, status_code=400)

            # The caller's claimed identity is checked against the row it
            # named, now that the row is known to be live. A mismatch is the
            # same refusal it has always been, and revokes nothing: a *live*
            # token presented with the wrong `client_id` is a misconfigured or
            # confused client, not evidence that the token leaked.
            # After the credential lookup and the reuse decision above, and at
            # the caller-client_id comparison (#357, D6): a replayed token
            # under a `cimd_` id has already revoked its family by now.
            if client_id and cimd.is_internal_id(client_id):
                _token_refused(
                    request,
                    "invalid_client.internal_id_submitted",
                    client_id=old_token.client_id,
                    user_id=old_token.user_id,
                    grant_id=grant_id,
                )
                return JSONResponse({"error": "invalid_client"}, status_code=401)
            if client_id and not await _caller_matches(
                session, old_token.client_id, client_id
            ):
                # The row's own identity resolved, so it is the one that may
                # appear; what the caller claimed does not.
                _token_refused(
                    request,
                    "invalid_grant.client_id_mismatch",
                    client_id=old_token.client_id,
                    user_id=old_token.user_id,
                    grant_id=grant_id,
                )
                return JSONResponse({"error": "invalid_grant"}, status_code=400)

            result = await session.execute(
                select(OAuthClient).where(OAuthClient.client_id == old_token.client_id)
            )
            client = result.scalar_one_or_none()
            if not client:
                _token_refused(
                    request,
                    "invalid_client.unknown_client",
                    submitted_client_id=submitted_client_id,
                    user_id=old_token.user_id,
                    grant_id=grant_id,
                )
                return JSONResponse({"error": "invalid_client"}, status_code=401)

            # Client authentication (D6, #420) at its unchanged position: after
            # the reuse branch and the identity checks, before #326 and the
            # rotation. A failed or replayed assertion revokes nothing.
            auth_failure = _client_auth_failure(
                client, form, endpoint="token", now=_now()
            )
            if auth_failure is not None:
                _token_refused(
                    request,
                    f"invalid_client.{auth_failure}",
                    client_id=client.client_id,
                    # A private_key_jwt caller may omit client_id (RFC 7523):
                    # the row's URL stands in for it, as on /revoke.
                    submitted_client_id=_SUBMITTED_CLIENT_ID.get()
                    or getattr(client, "client_id_metadata_url", None),
                    user_id=old_token.user_id,
                    grant_id=grant_id,
                )
                return JSONResponse({"error": "invalid_client"}, status_code=401)

            client_id = old_token.client_id
            resolved_client_id = old_token.client_id
            resolved_user_id = old_token.user_id

            # The family's absolute deadline (#326). After the reuse branch and
            # the client checks — a rotated-away token presented after the
            # deadline is still reuse, revokes the family and gets the generic
            # constant response; a patient thief gains nothing by waiting —
            # and before the per-token expiry, because once tokens are clamped
            # the two coincide and the operator should see the cause that
            # actually ended the grant. `grant_issued_at` is read off the row
            # re-read under the grant lock. Nothing is revoked and nothing is
            # committed: a grant reaching its end is not evidence of theft,
            # the same reasoning #182 applies to an expired, never-rotated
            # token. Less than a second left is treated as past it.
            now = _now()
            clamped = clamp_token_expiry(
                now, grant_deadline(old_token.grant_issued_at)
            )
            if clamped is None:
                _token_refused(
                    request,
                    "invalid_grant.grant_lifetime_exceeded",
                    client_id=client_id,
                    user_id=old_token.user_id,
                    grant_id=grant_id,
                )
                return JSONResponse(
                    {
                        "error": "invalid_grant",
                        "error_description": "grant lifetime exceeded; re-authorize",
                    },
                    status_code=400,
                )

            if old_token.expires_at < now:
                _token_refused(
                    request,
                    "invalid_grant.refresh_token_expired",
                    client_id=client_id,
                    user_id=old_token.user_id,
                    grant_id=grant_id,
                )
                return JSONResponse({"error": "invalid_grant", "error_description": "refresh token expired"}, status_code=400)

            # In multi-user mode a token with no owner cannot be rotated: the
            # replacement would inherit the NULL and stay outside every
            # ownership check. Such a row can only be a pre-flag-flip leftover
            # the bootstrap did not claim.
            if settings.multi_user_mode and old_token.user_id is None:
                _token_refused(
                    request,
                    "invalid_grant.token_ownerless",
                    client_id=client_id,
                    grant_id=grant_id,
                )
                return JSONResponse(
                    {
                        "error": "invalid_grant",
                        "error_description": "Token has no owner; re-authorize.",
                    },
                    status_code=400,
                )

            # The grant's owner must still be the client's owner (issue #68).
            # `authorize_post` and `_handle_auth_code` both refuse to create
            # such a pairing now, but a legacy row — or one created by the
            # first-claim race before it was closed — would otherwise rotate
            # forever, keeping a live cross-user grant alive indefinitely and
            # invisible in either user's panel.
            if _client_belongs_to_another_user(client, old_token.user_id):
                _token_refused(
                    request,
                    "invalid_grant.cross_user_client",
                    client_id=client_id,
                    user_id=old_token.user_id,
                    grant_id=grant_id,
                )
                return JSONResponse({"error": "invalid_grant"}, status_code=400)

            # Re-clamp against the client's *current* registration (issue #67).
            # Rotation used to copy `old_token.scope` verbatim, so any scope a
            # token had acquired above what its client was registered for
            # survived every rotation indefinitely — the panel could grant
            # `readwrite` to a client registered `read` and nothing ever took it
            # back. Clamping here also means narrowing a client's registration
            # takes effect on the next refresh instead of never.
            granted_scope = _clamp_scope(old_token.scope, client.scope)
            if not granted_scope:
                _token_refused(
                    request,
                    "invalid_scope.no_vault_scope",
                    client_id=client_id,
                    user_id=old_token.user_id,
                    grant_id=grant_id,
                )
                # The registration grants no vault access any more, so there is
                # nothing to rotate into. Nothing is committed, so the old
                # refresh token is left exactly as it was — the thing to fix is
                # the client's registration, not this token.
                return JSONResponse(
                    {
                        "error": "invalid_scope",
                        "error_description": (
                            "This client is not registered for any vault access."
                        ),
                    },
                    status_code=400,
                )

            # The third issuance path that stamps the client's use marker
            # (#194), in the same transaction as the rotation. A long-lived
            # connector may refresh for months without ever exchanging another
            # code, so a refresh that did not stamp would let a client in daily
            # use age towards the sweep's cutoff on paper — the child-row guard
            # would still save it, but a marker that lies is a marker nobody
            # can reason about. Nothing is committed on the refusal, so the old
            # refresh token is left exactly as it was.
            if not await _stamp_client_use(session, client_id):
                _token_refused(
                    request,
                    "invalid_client.client_vanished",
                    client_id=client_id,
                    user_id=old_token.user_id,
                    grant_id=grant_id,
                )
                return JSONResponse(
                    {
                        "error": "invalid_client",
                        "error_description": (
                            "This client registration no longer exists. "
                            "Register again and re-authorize."
                        ),
                    },
                    status_code=400,
                )

            # Mint new token pair FIRST, then revoke old token — all in one transaction
            new_access = secrets.token_hex(32)
            new_refresh = secrets.token_hex(32)

            session.add(OAuthToken(
                token_hash=_hash(new_access),
                token_type="access",
                client_id=client_id,
                scope=granted_scope,
                # Rotation stays inside the family it rotated (issue #64), so a
                # revocation or downgrade applied to the grant still covers the
                # pair the client is about to start using.
                grant_id=old_token.grant_id,
                # Inherited verbatim, exactly like `grant_id` (#326): rotation
                # must never restart the family's absolute clock. Read off the
                # row re-read under the grant lock.
                grant_issued_at=old_token.grant_issued_at,
                expires_at=clamped.access_expires_at,
                user_id=old_token.user_id,
            ))
            session.add(OAuthToken(
                token_hash=_hash(new_refresh),
                token_type="refresh",
                client_id=client_id,
                scope=granted_scope,
                grant_id=old_token.grant_id,
                grant_issued_at=old_token.grant_issued_at,
                expires_at=clamped.refresh_expires_at,
                user_id=old_token.user_id,
            ))

            # Revoke old refresh token in the same commit
            old_token.revoked = True

            await session.commit()
            rotated_user_id = old_token.user_id
            rotated_grant_id = old_token.grant_id
        except Exception as exc:
            # The traceback used to be discarded behind the 500, so a rotation
            # failing in production left an operator with a status code and
            # nothing else. Emitted **before** the rollback, which is the
            # cheapest step and the one that may not be skipped if the rollback
            # itself fails; only the identifiers that resolved from rows appear.
            security_events.emit(
                "oauth_token_rotation_failed",
                cimd_host=_submitted_now().cimd_host,
                cimd_ref=_submitted_now().cimd_ref,
                level=logging.ERROR,
                # **Class only, no `exc_info`** — the same rule as
                # `oauth_refresh_reuse_revocation_failed` two branches away,
                # and for the same reason. This transaction binds
                # `_hash(new_access)` and `_hash(new_refresh)` in its INSERTs
                # and the presented token's hash in its lookup, so a
                # `StatementError` here renders credential hashes into
                # `str(exc)` and into every frame of the traceback. The engine
                # now sets `hide_parameters=True` (`src/database.py`), which
                # closes it at the source; withholding the traceback on the one
                # catalogue event that sits on a credential-bound write is the
                # second layer, because a record's `stack` reaches a shared log
                # sink and the health page's ring buffer alike.
                error_type=type(exc).__name__,
                subject=security_events.subject_for(
                    user_id=resolved_user_id, request=request
                ),
                client_id=resolved_client_id,
                grant_id=resolved_grant_id,
                client_ip=security_events.client_ip(request),
                resource_class=oauth_resource.resource_class(request),
                resource_host=oauth_resource.resource_host(request),
            )
            await session.rollback()
            return JSONResponse({"error": "server_error", "error_description": "Token rotation failed"}, status_code=500)

    # After the rotation's commit (D17) and outside the guarded block, so a
    # record can never claim a rotation the transaction did not keep. The new
    # pair is in hand here and appears nowhere in the record.
    security_events.emit(
        "oauth_token_refreshed",
        cimd_host=_submitted_now().cimd_host,
        cimd_ref=_submitted_now().cimd_ref,
        level=logging.INFO,
        subject=security_events.subject_for(user_id=rotated_user_id, request=request),
        client_id=client_id,
        user_id=rotated_user_id,
        grant_id=rotated_grant_id,
        scope=granted_scope,
        client_ip=security_events.client_ip(request),
        resource_class=oauth_resource.resource_class(request),
        resource_host=oauth_resource.resource_host(request),
    )

    return _oauth_json({
        "access_token": new_access,
        "token_type": "Bearer",
        # The clamped lifetime: inside the last hour of the grant this is the
        # seconds remaining, not 3600 (#326).
        "expires_in": clamped.expires_in,
        "refresh_token": new_refresh,
        # The clamped scope, not the old token's — RFC 6749 §5.1 requires the
        # response to state the granted scope whenever it differs from what was
        # asked for, and a client told `readwrite` while holding `read` would
        # keep retrying writes that 403.
        "scope": granted_scope,
    })


# --- Revocation Endpoint ---


@router.post("/revoke")
@limiter.limit("20/minute")
async def revoke_token(request: Request):
    form = await _text_form(request)
    token = form.get("token")
    client_id = form.get("client_id")

    # The synthetic CIMD id is never caller input (#357, D6): before the token
    # lookup, and still RFC 7009's constant 200 — the reason is log-only.
    _SUBMITTED_CLIENT_ID.set(client_id)
    if cimd.is_internal_id(client_id):
        _revoke_noop(request, "internal_id_submitted", client_id)
        return JSONResponse({})

    if not token:
        _revoke_noop(request, "missing_token", client_id)

    if token:
        # #420 D7/D8: the JWKS refetch pre-phase, after the `cimd_` and
        # missing-token checks and before the session. Advisory only.
        await _assertion_prephase(form, request, credential_kind="token", credential=token)
        token_hash = _hash(token)
        async with async_session() as session:
            result = await session.execute(
                select(OAuthToken).where(OAuthToken.token_hash == token_hash)
            )
            oauth_token = result.scalar_one_or_none()
            if oauth_token is None:
                _revoke_noop(request, "unknown_token", client_id)
            if oauth_token:
                # RFC 7009 §2.1: the client authenticates. This endpoint used
                # to do neither authentication nor an ownership check, so any
                # holder of any token value — a leaked one, one belonging to a
                # different client — could revoke a whole grant. Widening
                # revocation to the family (below) made that worse, not better.
                result = await session.execute(
                    select(OAuthClient).where(
                        OAuthClient.client_id == oauth_token.client_id
                    )
                )
                client = result.scalar_one_or_none()

                # §2.2: "If the server responds with HTTP 200 for a token that
                # is not valid *for the requesting client*, that is not an
                # error" — an unknown, foreign or unauthenticated token is
                # indistinguishable from an already-revoked one. So a caller
                # who does not identify himself as this token's client is
                # answered 200 and nothing happens, rather than being told
                # whose token it is.
                #
                # `client_id` must be **present and exactly equal**. Treating
                # its absence as a match was a hole, not a tolerance: a public
                # client authenticates trivially (no secret to check), so
                # "omit client_id" was a universal bypass — anyone holding A's
                # token could end A's whole grant without naming a client at
                # all, and for a public client without proving anything. Unlike
                # `/token`, where PKCE still binds the request to the
                # initiating client and the code identifies it, nothing else
                # here identifies the caller. There is no ChatGPT-compatibility
                # cost either: revocation is optional for a client, and RFC
                # 7009 §2.1 requires it to authenticate when it does revoke.
                if client is None:
                    _revoke_noop(request, "unknown_client", client_id)
                    return JSONResponse({})
                row_url = getattr(client, "client_id_metadata_url", None)
                # #420 D8: a `private_key_jwt` caller may omit `client_id` —
                # the assertion, verified against this credential-resolved
                # row, identifies and authenticates it (its `iss`/`sub` must
                # be this row's URL). Every other row keeps the hole closed:
                # no `client_id` is the constant 200, as before.
                key_authenticated = (
                    not client_id
                    and getattr(client, "token_endpoint_auth_method", None)
                    == cimd.AUTH_METHOD_PRIVATE_KEY_JWT
                )
                if not key_authenticated and (
                    not client_id
                    or not _caller_matches_row(oauth_token.client_id, row_url, client_id)
                ):
                    # Deliberately does **not** name the token's real owner or
                    # client: §2.2 hides that from the response, and a log an
                    # operator shares is not a reason to hand it back.
                    _revoke_noop(request, "client_mismatch", client_id)
                    return JSONResponse({})
                auth_failure = _client_auth_failure(
                    client, form, endpoint="revoke", now=_now()
                )
                if auth_failure is not None:
                    # The one case that is a real error rather than a no-op:
                    # the right client was named (or, for a key-holding
                    # client, presented) and failed to authenticate. A secret
                    # client keeps `client_auth_failed`; an assertion failure
                    # is its sub (#420 D10). Nothing is revoked.
                    submitted = cimd.submitted_fields(client_id or row_url, resolved=True)
                    security_events.emit(
                        "oauth_revoke_refused",
                        subject=security_events.subject_for(request=request),
                        reason=(
                            "client_auth_failed"
                            if auth_failure == _DCR_AUTH_FAILED
                            else auth_failure
                        ),
                        client_id=oauth_token.client_id,
                        cimd_host=submitted.cimd_host,
                        cimd_ref=submitted.cimd_ref,
                        client_ip=security_events.client_ip(request),
                    )
                    return JSONResponse({"error": "invalid_client"}, status_code=401)

                # Revoke the whole grant family, not just the row presented.
                #
                # RFC 7009 §2.1 explicitly permits this ("the authorization
                # server ... MAY revoke the respective refresh token as well"),
                # and it is the only behaviour that means anything here: a
                # client presenting its access token and being told "revoked"
                # while its refresh token quietly mints a replacement pair is
                # the same near-no-op the panel had (issue #64). Presenting the
                # refresh token was already the working case; now both are.
                #
                # The family cannot span clients or users (see
                # `src/oauth/grants.py`), so an authenticated client revoking
                # its own token reaches nothing that is not its own.
                revoked_count = await revoke_grant_family(
                    session, oauth_token.grant_id
                )
                await session.commit()

                # Emitted **here**, by the HTTP caller, after its own commit —
                # never inside `revoke_grant_family`, which has no request, no
                # client address and no session user, and does not commit, so a
                # record written there would be a claim about a transaction
                # that may still roll back (D10).
                #
                # No `actor_user_id`: `/revoke` authenticates as the *client*,
                # not as a person, so there is no acting human to name. The
                # panel's revoke handler emits the same event *with* one.
                # A key-authenticated caller without `client_id` (#420 D8) is
                # named by its row's URL, the same fields a submitted one gets.
                revoked_by = cimd.submitted_fields(client_id or row_url, resolved=True)
                security_events.emit(
                    "oauth_grant_revoked",
                    level=logging.INFO,
                    cimd_host=revoked_by.cimd_host,
                    cimd_ref=revoked_by.cimd_ref,
                    subject=security_events.subject_for(
                        user_id=oauth_token.user_id, request=request
                    ),
                    client_id=oauth_token.client_id,
                    user_id=oauth_token.user_id,
                    grant_id=oauth_token.grant_id,
                    count=revoked_count,
                    client_ip=security_events.client_ip(request),
                    route=_route(request),
                )

    # RFC 7009: always return 200
    return JSONResponse({})
