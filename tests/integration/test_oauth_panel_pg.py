"""The panel's OAuth page after a rotation and under a flood of registrations, and a withdrawn signing key."""

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from joserfc import jws
from sqlalchemy import event, insert, select, update
from starlette.requests import Request

import test_oauth_cimd_pkjwt_pg as base
from test_oauth_cimd_pkjwt_pg import *  # noqa: F401,F403  fixtures and helpers
from src.control_panel import routes as panel

for _n in [n for n in dir(base) if n.startswith("test_")]:
    globals().pop(_n, None)
pytestmark = base.pytestmark


def sign_dup(key):
    now = int(datetime.now(timezone.utc).timestamp())
    c = {
        "iss": URL,
        "sub": URL,
        "aud": f"{oauth.settings.base_url}/token",
        "iat": now,
        "exp": now + 60,
        "jti": uuid.uuid4().hex,
    }
    raw = json.dumps(c)[:-1] + ', "x": 1, "x": 2}'
    return jws.serialize_compact(
        {"alg": "RS256", "kid": key.kid}, raw.encode(), key, algorithms=["RS256"]
    )


@pytest.mark.parametrize("dup", [False, True])
async def test_a_removed_key_dies_after_24h(db, origin, dup):
    tokens = await connect(origin)
    await age_row(db, hours=24 + 1 / 60)
    cimd.reset_state_for_tests()
    ca.reset_state_for_tests()
    origin.served[JWKS_URI] = [RSA_B]  # RSA_A was compromised and removed
    r = await refresh(tokens["refresh_token"], sign_dup(RSA_A) if dup else sign(RSA_A))
    assert r.status_code == 401, body(r)


async def seed_dcr(db, cid="c1"):
    async with db() as s:
        s.add(
            OAuthClient(
                client_id=cid,
                token_endpoint_auth_method="none",
                client_name="Claude",
                redirect_uris=[REDIRECT],
                scope="read readwrite offline_access",
                last_used_at=datetime.now(timezone.utc),
            )
        )
        await s.flush()
        s.add(
            OAuthCode(
                code_hash=oauth._hash("code"),
                client_id=cid,
                redirect_uri=REDIRECT,
                scope="offline_access readwrite",
                code_challenge=oauth._base64url_sha256(VERIFIER),
                code_challenge_method="S256",
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
            )
        )
        await s.commit()
    r = await exchange("code", client_id=cid)
    assert r.status_code == 200, body(r)
    return body(r)


async def shown_token_id(db):
    """The id the panel page puts in the grant's scope form."""
    async with db() as s:
        fam = (
            (
                await s.execute(
                    select(OAuthToken).order_by(
                        OAuthToken.created_at.desc(), OAuthToken.id.desc()
                    )
                )
            )
            .scalars()
            .all()
        )
    return panel._grant_view(fam[0].grant_id, fam, datetime.now(timezone.utc), {})[
        "token_id"
    ]


@pytest.mark.parametrize("rotated", [False, True])
async def test_panel_downgrade_applies_after_a_rotation(db, rotated):
    tok = await seed_dcr(db)
    tid = await shown_token_id(db)
    if rotated:
        assert (await refresh(tok["refresh_token"], client_id="c1")).status_code == 200
    req = request("/admin/oauth/token/1/scope")
    req.scope["session"] = {}
    async with db() as s:
        r = await panel.update_oauth_token_scope(
            tid,
            req,
            "read",
            s,
            panel._SingleUserSentinel()
            if hasattr(panel, "_SingleUserSentinel")
            else None,
        )
    assert r.status_code == 303
    live = await live_tokens(db)
    assert live and all(t.scope == "offline_access read" for t in live), (
        [t.scope for t in live],
        "flash:",
        dict(req.scope["session"]),
    )


async def test_a_scope_change_on_a_revoked_grant_says_so(db):
    tok = await seed_dcr(db)
    tid = await shown_token_id(db)
    async with db() as s:
        await s.execute(update(OAuthToken).values(revoked=True))
        await s.commit()
    req = request("/admin/oauth/token/1/scope")
    req.scope["session"] = {}
    async with db() as s:
        await panel.update_oauth_token_scope(
            tid, req, "read", s, panel._SingleUserSentinel()
        )
    assert "already revoked" in req.scope["session"]["flash_oauth_error"], tok


async def test_oauth_page_statements_do_not_grow_with_registrations(db):
    await seed_dcr(db)
    out = {}
    for total in (100, 4300):
        async with db() as s:
            await s.execute(
                insert(OAuthClient),
                [
                    dict(
                        client_id=uuid.uuid4().hex,
                        token_endpoint_auth_method="none",
                        client_name="x",
                        redirect_uris=["https://e.example/cb"],
                        scope="read",
                    )
                    for _ in range(total)
                ],
            )
            await s.commit()
        n = [0]
        async with db() as s:
            eng = s.bind.sync_engine
            f = lambda *a: n.__setitem__(0, n[0] + 1)
            event.listen(eng, "before_cursor_execute", f)
            req = request("/admin/oauth")
            req.scope["session"] = {}
            try:
                r = await panel.oauth_page(req, s, panel._SingleUserSentinel())
            finally:
                event.remove(eng, "before_cursor_execute", f)
            out[total] = (n[0], len(r.body))
    assert out[4300][0] <= out[100][0], out
    assert (
        out[4300][1] <= out[100][1] + 100 and b"never approved are not listed" in r.body
    )


@pytest.mark.parametrize("name", ["max\x00", "ma\ud800x"])
async def test_a_login_name_postgres_cannot_hold_is_a_401(db, name):
    from src.auth.routes import login_submit
    from src.limiter import limiter

    limiter.reset()
    req = request("/admin/auth/login")
    req.scope["session"] = {}
    async with db() as s:
        assert (await login_submit(req, name, "pw", "/admin/", s)).status_code == 401


@pytest.mark.parametrize(
    "aged,said",
    [
        (["access", "refresh"], "has expired"),
        (["access"], None),  # the refresh token still works: the grant is live
        (["lifetime"], "has expired"),
    ],
)
async def test_a_scope_change_on_an_expired_grant_says_so(db, aged, said):
    await seed_dcr(db)
    tid = await shown_token_id(db)
    past = datetime.now(timezone.utc) - timedelta(minutes=1)
    async with db() as s:
        if aged == ["lifetime"]:
            await s.execute(update(OAuthToken).values(grant_issued_at=past - timedelta(days=4000)))
        else:
            await s.execute(update(OAuthToken).where(OAuthToken.token_type.in_(aged)).values(expires_at=past))
        await s.commit()
    req = request("/admin/oauth/token/1/scope")
    req.scope["session"] = {}
    async with db() as s:
        await panel.update_oauth_token_scope(tid, req, "read", s, panel._SingleUserSentinel())
    flash = req.scope["session"].get("flash_oauth_error")
    scopes = {t.scope for t in await live_tokens(db)}
    if said:
        assert said in flash and scopes == {"offline_access readwrite"}
    else:
        assert flash is None and scopes == {"offline_access read"}


@pytest.mark.parametrize("value", [b"%ED%A0%80", b"%FF", b"%00", b"%C3%A9"])
async def test_a_urlencoded_revocation_of_odd_text_is_a_200(db, value):
    from src.limiter import limiter

    limiter.reset()
    req = request("/revoke")
    req.scope["headers"] += [(b"content-type", b"application/x-www-form-urlencoded; charset=utf-7")]

    async def receive():
        return {"type": "http.request", "body": b"token=" + value + b"&client_id=" + value, "more_body": False}

    r = await oauth.revoke_token(Request(req.scope, receive))
    assert (r.status_code, body(r)) == (200, {})
