"""Integration tests for the auth router (US-8.3, Step 7).

Run against a real local MongoDB via the ``mongo_db`` fixture (which binds the
Beanie models for the process). The app is built with ``create_app`` and driven
with an ``httpx.AsyncClient`` over an ``ASGITransport`` so requests execute on
the *same* asyncio event loop the ``mongo_db`` fixture initialized the Mongo
client on (Starlette's ``TestClient`` runs handlers on its own worker loop, which
pymongo's async client refuses to share). The app's lifespan is not run, so the
router reuses the already-initialized test database rather than re-connecting.

The ONLY thing mocked is the external OAuth provider HTTP performed inside
``acemusic.api.auth.oauth.exchange_code_for_user`` — never our own services.
"""

import logging
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
import pytest
from beanie import PydanticObjectId
from fastapi import APIRouter, Depends

from acemusic.api.auth import oauth as oauth_module
from acemusic.api.auth.dependencies import CurrentUser, get_current_user
from acemusic.api.auth.oauth import (
    STATE_COOKIE_PREFIX,
    OAuthError,
    OAuthUserInfo,
    build_authorization_request,
)
from acemusic.api.auth.tokens import create_access_token, decode_access_token
from acemusic.api.main import API_V1_PREFIX, create_app
from acemusic.api.models import User
from acemusic.api.settings import ApiSettings
from tests.users import make_user

pytestmark = pytest.mark.integration


def _auth_settings(mongo_settings: ApiSettings) -> ApiSettings:
    """Clone the isolated-DB settings, adding JWT + provider credentials."""
    return mongo_settings.model_copy(
        update={
            "jwt_secret_key": "test-secret-key-at-least-32-bytes-long-xx",
            "google_client_id": "google-id",
            "google_client_secret": "google-secret",
            "google_redirect_uri": "https://app.example.com/api/v1/auth/callback/google",
            "discord_client_id": "discord-id",
            "discord_client_secret": "discord-secret",
            "discord_redirect_uri": "https://app.example.com/api/v1/auth/callback/discord",
            # The test client speaks plain HTTP, so a Secure cookie would never be
            # sent back; disable Secure here (production default stays True).
            "oauth_cookie_secure": False,
        }
    )


@pytest.fixture
def settings(mongo_db, mongo_settings) -> ApiSettings:
    # mongo_db initializes Beanie against the isolated DB on this test's loop.
    return _auth_settings(mongo_settings)


def _async_client(app) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(transport=transport, base_url="http://testserver")


@pytest.fixture
async def client(settings):
    async with _async_client(create_app(settings)) as ac:
        yield ac


def _bind_state(client: httpx.AsyncClient, provider: str, settings: ApiSettings) -> str:
    """Mint a client-bound state and place its nonce in the client's cookie jar.

    Mirrors what ``POST /login/{provider}`` does (issue #110): the callback only
    succeeds when the request carries the cookie nonce matching the state. The
    real login-sets-the-cookie path is covered separately by
    ``TestLogin::test_login_sets_state_cookie`` and ``TestCallback::
    test_end_to_end_login_then_callback``.
    """
    req = build_authorization_request(provider, settings)
    client.cookies.set(req.cookie_name, req.state_nonce)
    return parse_qs(urlparse(req.url).query)["state"][0]


def _fake_exchange(monkeypatch, info: OAuthUserInfo) -> None:
    async def _stub(provider, code, settings):
        return info

    monkeypatch.setattr(oauth_module, "exchange_code_for_user", _stub)


class TestProviders:
    async def test_lists_only_the_providers_that_are_fully_configured(self, settings) -> None:
        """#803: production had no Discord credentials, yet offered a Discord button that could only fail."""
        for missing in ("discord_client_id", "discord_client_secret", "discord_redirect_uri"):
            async with _async_client(create_app(settings.model_copy(update={missing: None}))) as client:
                resp = await client.get(f"{API_V1_PREFIX}/auth/providers")
                assert (resp.status_code, resp.json()) == (200, {"providers": ["google"]})

    async def test_lists_none_when_no_login_could_be_signed(self, settings) -> None:
        async with _async_client(create_app(settings.model_copy(update={"jwt_secret_key": None}))) as client:
            assert (await client.get(f"{API_V1_PREFIX}/auth/providers")).json() == {"providers": []}

    async def test_lists_every_configured_provider(self, client) -> None:
        resp = await client.get(f"{API_V1_PREFIX}/auth/providers")
        assert resp.json() == {"providers": ["google", "discord"]}


class TestStartupLog:
    @pytest.mark.parametrize(
        ("update", "names"),
        [({}, "google, discord"), ({"discord_client_secret": None}, "google"), ({"jwt_secret_key": None}, "none")],
    )
    async def test_names_the_configured_providers_and_no_values(self, settings, caplog, update, names) -> None:
        """#813: a provider missing its settings shows in the logs at start."""
        app = create_app(settings.model_copy(update={"job_processor_enabled": False, **update}))
        with caplog.at_level(logging.INFO, logger="acemusic.api.main"):
            async with app.router.lifespan_context(app):
                pass
        lines = [r.getMessage() for r in caplog.records if r.name == "acemusic.api.main"]
        assert lines == [f"OAuth sign-in providers configured: {names}"]


class TestLogin:
    async def test_login_google_returns_authorization_url(self, client):
        resp = await client.post(f"{API_V1_PREFIX}/auth/login/google")
        assert resp.status_code == 200
        url = resp.json()["authorization_url"]
        assert url.startswith(oauth_module.GOOGLE_AUTHORIZE_URL)
        assert "state=" in url

    async def test_login_discord_returns_authorization_url(self, client):
        resp = await client.post(f"{API_V1_PREFIX}/auth/login/discord")
        assert resp.status_code == 200
        assert resp.json()["authorization_url"].startswith(oauth_module.DISCORD_AUTHORIZE_URL)

    async def test_login_unknown_provider_400(self, client):
        resp = await client.post(f"{API_V1_PREFIX}/auth/login/github")
        assert resp.status_code == 400

    async def test_login_sets_client_binding_state_cookie(self, client):
        """Login must set the HttpOnly+SameSite state cookie that binds the flow
        to this client (issue #110)."""
        resp = await client.post(f"{API_V1_PREFIX}/auth/login/google")
        assert resp.status_code == 200
        set_cookie = resp.headers.get("set-cookie")
        assert set_cookie is not None
        assert STATE_COOKIE_PREFIX in set_cookie
        assert "httponly" in set_cookie.lower()
        assert "samesite=lax" in set_cookie.lower()
        # Secure is disabled only because the test client speaks HTTP; the
        # production default (oauth_cookie_secure=True) would add it.
        assert "secure" not in set_cookie.lower()
        assert any(name.startswith(STATE_COOKIE_PREFIX) for name in client.cookies.keys())

    async def test_login_cookie_honors_samesite_none_for_split_origin(self, settings):
        """A split-origin deployment can emit SameSite=None; Secure so the cookie
        is sent on the cross-site callback (issue #110 contract)."""
        split = settings.model_copy(update={"oauth_cookie_samesite": "none", "oauth_cookie_secure": True})
        async with _async_client(create_app(split)) as ac:
            resp = await ac.post(f"{API_V1_PREFIX}/auth/login/google")
        assert resp.status_code == 200
        set_cookie = (resp.headers.get("set-cookie") or "").lower()
        assert "samesite=none" in set_cookie
        assert "secure" in set_cookie


class TestCallback:
    async def test_end_to_end_login_then_callback(self, client, settings, monkeypatch):
        """The cookie set by the real /login flows to /callback and validates."""
        _fake_exchange(
            monkeypatch,
            OAuthUserInfo(provider="google", oauth_id="e2e-1", email="e2e@example.com", name="E", email_verified=True),
        )
        login = await client.post(f"{API_V1_PREFIX}/auth/login/google")
        assert login.status_code == 200
        state = parse_qs(urlparse(login.json()["authorization_url"]).query)["state"][0]
        # The state cookie is now in the client jar from login; reuse the client.
        resp = await client.post(
            f"{API_V1_PREFIX}/auth/callback/google",
            json={"code": "auth-code", "state": state},
        )
        assert resp.status_code == 200

    async def test_callback_without_state_cookie_returns_400(self, client, settings, monkeypatch):
        """A state replayed without the initiating client's cookie is rejected
        (login CSRF / session fixation, issue #110)."""
        _fake_exchange(
            monkeypatch,
            OAuthUserInfo(provider="google", oauth_id="csrf-1", email="v@example.com", name="V", email_verified=True),
        )
        # Mint a perfectly valid, signed state but DON'T set the matching cookie.
        req = build_authorization_request("google", settings)
        state = parse_qs(urlparse(req.url).query)["state"][0]
        resp = await client.post(
            f"{API_V1_PREFIX}/auth/callback/google",
            json={"code": "auth-code", "state": state},
        )
        assert resp.status_code == 400
        # The victim's account is never created from a replayed state.
        assert await User.find_one(User.email == "v@example.com") is None

    async def test_callback_with_mismatched_state_cookie_returns_400(self, client, settings, monkeypatch):
        """A state bound to one client cannot be completed with a different nonce."""
        _fake_exchange(
            monkeypatch,
            OAuthUserInfo(provider="google", oauth_id="csrf-2", email="w@example.com", name="W", email_verified=True),
        )
        req = build_authorization_request("google", settings)
        state = parse_qs(urlparse(req.url).query)["state"][0]
        # Attacker-controlled cookie (right name, wrong value) that does not match
        # the state's commitment.
        client.cookies.set(req.cookie_name, "some-other-clients-nonce")
        resp = await client.post(
            f"{API_V1_PREFIX}/auth/callback/google",
            json={"code": "auth-code", "state": state},
        )
        assert resp.status_code == 400

    async def test_callback_clears_state_cookie_on_success(self, client, settings, monkeypatch):
        """The single-use state cookie is cleared once the callback consumes it."""
        _fake_exchange(
            monkeypatch,
            OAuthUserInfo(provider="google", oauth_id="clr-1", email="clr@example.com", name="C", email_verified=True),
        )
        state = _bind_state(client, "google", settings)
        resp = await client.post(
            f"{API_V1_PREFIX}/auth/callback/google",
            json={"code": "auth-code", "state": state},
        )
        assert resp.status_code == 200
        set_cookie = (resp.headers.get("set-cookie") or "").lower()
        assert STATE_COOKIE_PREFIX in set_cookie
        assert "max-age=0" in set_cookie or "expires=" in set_cookie

    async def test_concurrent_logins_do_not_clobber_each_other(self, client, settings, monkeypatch):
        """Two login flows in one browser stay independent (per-flow cookies).

        Regression guard: a single shared cookie would let the second /login
        overwrite the first flow's nonce, breaking the first callback.
        """
        _fake_exchange(
            monkeypatch,
            OAuthUserInfo(provider="google", oauth_id="cc-1", email="cc@example.com", name="CC", email_verified=True),
        )
        first = await client.post(f"{API_V1_PREFIX}/auth/login/google")
        first_state = parse_qs(urlparse(first.json()["authorization_url"]).query)["state"][0]
        # A second login (e.g. another tab / double-click) before the first completes.
        second = await client.post(f"{API_V1_PREFIX}/auth/login/google")
        assert second.status_code == 200
        # The first flow still completes — its per-flow cookie was not overwritten.
        resp = await client.post(
            f"{API_V1_PREFIX}/auth/callback/google",
            json={"code": "auth-code", "state": first_state},
        )
        assert resp.status_code == 200

    async def test_google_callback_creates_user_and_returns_jwt(self, client, settings, monkeypatch):
        _fake_exchange(
            monkeypatch,
            OAuthUserInfo(
                provider="google", oauth_id="g-1", email="alice@example.com", name="Alice", email_verified=True
            ),
        )
        state = _bind_state(client, "google", settings)
        resp = await client.post(
            f"{API_V1_PREFIX}/auth/callback/google",
            json={"code": "auth-code", "state": state},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["token_type"] == "bearer"
        assert body["expires_in"] == settings.access_token_expire_minutes * 60
        claims = decode_access_token(body["access_token"], settings)
        assert claims["email"] == "alice@example.com"
        assert claims["tier"] == "free"
        user = await User.find_one(User.oauth_provider == "google", User.oauth_id == "g-1")
        assert user is not None
        assert claims["sub"] == str(user.id)
        assert body["refresh_token"]

    async def test_callback_creates_default_workspace_for_new_user(self, client, settings, monkeypatch):
        """Registration bootstraps a default workspace (US-9.4)."""
        from acemusic.api.models import Workspace
        from acemusic.api.services.workspaces import DEFAULT_WORKSPACE_NAME

        _fake_exchange(
            monkeypatch,
            OAuthUserInfo(provider="google", oauth_id="g-ws", email="ws@example.com", name="W", email_verified=True),
        )
        resp = await client.post(
            f"{API_V1_PREFIX}/auth/callback/google",
            json={"code": "auth-code", "state": _bind_state(client, "google", settings)},
        )
        assert resp.status_code == 200
        user = await User.find_one(User.oauth_provider == "google", User.oauth_id == "g-ws")
        workspaces = await Workspace.find(Workspace.user_id == user.id).to_list()
        assert len(workspaces) == 1
        assert workspaces[0].is_default is True
        assert workspaces[0].name == DEFAULT_WORKSPACE_NAME

    async def test_callback_records_the_link_that_brought_a_new_user(self, client, settings, monkeypatch):
        _fake_exchange(
            monkeypatch,
            OAuthUserInfo(provider="google", oauth_id="g-src", email="src@example.com", name="S", email_verified=True),
        )
        resp = await client.post(
            f"{API_V1_PREFIX}/auth/callback/google",
            json={"code": "auth-code", "state": _bind_state(client, "google", settings), "source": "tiktok|paid"},
        )
        assert resp.status_code == 200
        user = await User.find_one(User.oauth_provider == "google", User.oauth_id == "g-src")
        assert user.signup_source.model_dump() == {"source": "tiktok", "medium": "paid", "campaign": None}

    async def test_repeat_login_does_not_create_second_default_workspace(self, client, settings, monkeypatch):
        from acemusic.api.models import Workspace

        info = OAuthUserInfo(
            provider="google", oauth_id="g-ws2", email="ws2@example.com", name="W", email_verified=True
        )
        for code in ("c1", "c2"):
            _fake_exchange(monkeypatch, info)
            resp = await client.post(
                f"{API_V1_PREFIX}/auth/callback/google",
                json={"code": code, "state": _bind_state(client, "google", settings)},
            )
            assert resp.status_code == 200
        user = await User.find_one(User.oauth_provider == "google", User.oauth_id == "g-ws2")
        workspaces = await Workspace.find(Workspace.user_id == user.id).to_list()
        assert len(workspaces) == 1

    async def test_discord_callback_creates_user_and_returns_jwt(self, client, settings, monkeypatch):
        _fake_exchange(
            monkeypatch,
            OAuthUserInfo(provider="discord", oauth_id="d-1", email="bob@example.com", name="Bob", email_verified=True),
        )
        state = _bind_state(client, "discord", settings)
        resp = await client.post(
            f"{API_V1_PREFIX}/auth/callback/discord",
            json={"code": "auth-code", "state": state},
        )
        assert resp.status_code == 200
        claims = decode_access_token(resp.json()["access_token"], settings)
        assert claims["email"] == "bob@example.com"
        user = await User.find_one(User.oauth_provider == "discord", User.oauth_id == "d-1")
        assert user is not None

    async def test_banned_user_cannot_sign_in(self, client, settings, monkeypatch):
        await make_user("banned@example.com", banned_at=datetime.now(timezone.utc))
        _fake_exchange(
            monkeypatch,
            OAuthUserInfo(
                provider="google",
                oauth_id="g-banned@example.com",
                email="banned@example.com",
                name="Banned",
                email_verified=True,
            ),
        )
        state = _bind_state(client, "google", settings)
        resp = await client.post(f"{API_V1_PREFIX}/auth/callback/google", json={"code": "auth-code", "state": state})
        assert resp.status_code == 403
        assert (
            resp.json()["detail"]
            == "This account has been suspended. To contest it, contact the platform's support team."
        )
        assert "refresh_token" not in resp.json()

    async def test_existing_user_is_updated_not_duplicated(self, client, settings, monkeypatch):
        _fake_exchange(
            monkeypatch,
            OAuthUserInfo(provider="google", oauth_id="g-9", email="old@example.com", name="Old", email_verified=True),
        )
        await client.post(
            f"{API_V1_PREFIX}/auth/callback/google",
            json={"code": "c1", "state": _bind_state(client, "google", settings)},
        )
        _fake_exchange(
            monkeypatch,
            OAuthUserInfo(provider="google", oauth_id="g-9", email="new@example.com", name="New", email_verified=True),
        )
        await client.post(
            f"{API_V1_PREFIX}/auth/callback/google",
            json={"code": "c2", "state": _bind_state(client, "google", settings)},
        )
        users = await User.find(User.oauth_provider == "google", User.oauth_id == "g-9").to_list()
        assert len(users) == 1
        assert users[0].email == "new@example.com"
        assert users[0].name == "New"
        assert users[0].updated_at is not None

    async def test_a_new_account_on_a_throwaway_address_is_refused_while_the_rules_are_on(self, settings, monkeypatch):
        rules_on = settings.model_copy(update={"free_credit_rules_enabled": True})
        async with _async_client(create_app(rules_on)) as client:
            _fake_exchange(
                monkeypatch,
                OAuthUserInfo(
                    provider="discord", oauth_id="d-t", email="temp@mailinator.com", name="T", email_verified=True
                ),
            )
            resp = await client.post(
                f"{API_V1_PREFIX}/auth/callback/discord",
                json={"code": "auth-code", "state": _bind_state(client, "discord", rules_on)},
            )
        assert resp.status_code == 400
        assert "permanent email address" in resp.json()["detail"]
        assert await User.find_one(User.email == "temp@mailinator.com") is None

    async def test_an_existing_identity_on_a_throwaway_address_still_signs_in(self, settings, monkeypatch):
        await make_user("temp@mailinator.com", oauth_provider="discord", oauth_id="d-old")
        rules_on = settings.model_copy(update={"free_credit_rules_enabled": True})
        async with _async_client(create_app(rules_on)) as client:
            _fake_exchange(
                monkeypatch,
                OAuthUserInfo(
                    provider="discord", oauth_id="d-old", email="temp@mailinator.com", name="T", email_verified=True
                ),
            )
            resp = await client.post(
                f"{API_V1_PREFIX}/auth/callback/discord",
                json={"code": "auth-code", "state": _bind_state(client, "discord", rules_on)},
            )
        assert resp.status_code == 200, resp.text

    async def test_unverified_email_returns_403(self, client, settings, monkeypatch):
        _fake_exchange(
            monkeypatch,
            OAuthUserInfo(
                provider="google", oauth_id="g-u", email="unverified@example.com", name="U", email_verified=False
            ),
        )
        resp = await client.post(
            f"{API_V1_PREFIX}/auth/callback/google",
            json={"code": "auth-code", "state": _bind_state(client, "google", settings)},
        )
        assert resp.status_code == 403
        # No account is created on an unverified address.
        assert await User.find_one(User.email == "unverified@example.com") is None

    @pytest.mark.parametrize(
        ("email", "google", "detail"),
        [
            (
                "d@example.com",
                True,
                "Your Discord account's email isn't verified. Verify it in Discord, or continue with Google.",
            ),
            (
                "",
                True,
                "Your Discord account has no email address. Add and verify one in Discord, or continue with Google.",
            ),
            ("", False, "Your Discord account has no email address. Add and verify one in Discord, then try again."),
        ],
    )
    async def test_an_unusable_discord_email_is_refused_with_what_to_do(
        self, settings, monkeypatch, email, google, detail
    ):
        """#813: the web shows this text, and only names another sign-in this deployment offers."""
        if not google:
            settings = settings.model_copy(update={"google_client_id": None})
        _fake_exchange(
            monkeypatch,
            OAuthUserInfo(provider="discord", oauth_id="d-u", email=email, name="U", email_verified=False),
        )
        async with _async_client(create_app(settings)) as client:
            resp = await client.post(
                f"{API_V1_PREFIX}/auth/callback/discord",
                json={"code": "auth-code", "state": _bind_state(client, "discord", settings)},
            )
        assert (resp.status_code, resp.json()["detail"]) == (403, detail)
        assert await User.find_all().count() == 0

    async def test_same_email_via_second_provider_links_to_one_account(self, client, settings, monkeypatch):
        """#111: the second provider signs into the same account rather than being refused.

        This asserted a 409 until multi-identity linking landed. The old behaviour was
        deterministic and safe — no duplicate accounts, no 500 on the unique index — but it
        meant someone with the same address on Google and Discord could only ever use
        whichever they happened to sign up with.
        """
        _fake_exchange(
            monkeypatch,
            OAuthUserInfo(
                provider="google", oauth_id="g-shared", email="shared@example.com", name="Shared", email_verified=True
            ),
        )
        first = await client.post(
            f"{API_V1_PREFIX}/auth/callback/google",
            json={"code": "c1", "state": _bind_state(client, "google", settings)},
        )
        assert first.status_code == 200

        _fake_exchange(
            monkeypatch,
            OAuthUserInfo(
                provider="discord", oauth_id="d-shared", email="shared@example.com", name="Shared", email_verified=True
            ),
        )
        second = await client.post(
            f"{API_V1_PREFIX}/auth/callback/discord",
            json={"code": "c2", "state": _bind_state(client, "discord", settings)},
        )

        assert second.status_code == 200
        # One account, now reachable by either provider.
        users = await User.find(User.email == "shared@example.com").to_list()
        assert len(users) == 1
        assert {(i.provider, i.oauth_id) for i in users[0].identities} == {
            ("google", "g-shared"),
            ("discord", "d-shared"),
        }
        # The primary identity does not move — the partial-unique index is built on it.
        assert users[0].oauth_provider == "google"
        # Both logins mint a token for the same account — which is the point of linking.
        # (The tokens themselves can be byte-identical: same claims, same second.)
        import jwt as _jwt

        claims = [
            _jwt.decode(r.json()["access_token"], settings.jwt_secret_key, algorithms=["HS256"])
            for r in (first, second)
        ]
        assert claims[0]["sub"] == claims[1]["sub"] == str(users[0].id)

    async def test_an_unverified_second_provider_never_reaches_the_link(self, client, settings, monkeypatch):
        """Linking hands a new provider control of an existing account.

        The 403 gate is what keeps that from happening on an address nobody vouched for,
        so it has to fire on a *collision* too — not only on a fresh signup.
        """
        _fake_exchange(
            monkeypatch,
            OAuthUserInfo(
                provider="google", oauth_id="g-own", email="owned@example.com", name="Owner", email_verified=True
            ),
        )
        await client.post(
            f"{API_V1_PREFIX}/auth/callback/google",
            json={"code": "c1", "state": _bind_state(client, "google", settings)},
        )

        _fake_exchange(
            monkeypatch,
            OAuthUserInfo(
                provider="discord", oauth_id="d-imposter", email="owned@example.com", name="X", email_verified=False
            ),
        )
        second = await client.post(
            f"{API_V1_PREFIX}/auth/callback/discord",
            json={"code": "c2", "state": _bind_state(client, "discord", settings)},
        )

        assert second.status_code == 403
        users = await User.find(User.email == "owned@example.com").to_list()
        assert [(i.provider, i.oauth_id) for i in users[0].identities] == [("google", "g-own")]

    async def test_existing_identity_email_change_to_owned_address_does_not_500(self, client, settings, monkeypatch):
        """If a provider reports an email already owned by another account, the
        known-identity update keeps its current email rather than violating the
        unique index — the user still logs into their own account."""
        # Account A owns alice@example.com (via Google).
        _fake_exchange(
            monkeypatch,
            OAuthUserInfo(
                provider="google", oauth_id="g-A", email="alice@example.com", name="Alice", email_verified=True
            ),
        )
        a = await client.post(
            f"{API_V1_PREFIX}/auth/callback/google",
            json={"code": "cA", "state": _bind_state(client, "google", settings)},
        )
        assert a.status_code == 200

        # Account B exists (via Discord) with a different email.
        _fake_exchange(
            monkeypatch,
            OAuthUserInfo(provider="discord", oauth_id="d-B", email="bob@example.com", name="Bob", email_verified=True),
        )
        b = await client.post(
            f"{API_V1_PREFIX}/auth/callback/discord",
            json={"code": "cB", "state": _bind_state(client, "discord", settings)},
        )
        assert b.status_code == 200
        account_b_id = decode_access_token(b.json()["access_token"], settings)["sub"]

        # B logs in again, but Discord now reports alice@example.com (already A's).
        _fake_exchange(
            monkeypatch,
            OAuthUserInfo(
                provider="discord", oauth_id="d-B", email="alice@example.com", name="Bob", email_verified=True
            ),
        )
        resp = await client.post(
            f"{API_V1_PREFIX}/auth/callback/discord",
            json={"code": "cB2", "state": _bind_state(client, "discord", settings)},
        )
        # No duplicate-key 500; B logs into its own account, email unchanged.
        assert resp.status_code == 200
        assert decode_access_token(resp.json()["access_token"], settings)["sub"] == account_b_id
        b_user = await User.find_one(User.oauth_provider == "discord", User.oauth_id == "d-B")
        assert b_user.email == "bob@example.com"
        # A still uniquely owns alice@example.com.
        assert len(await User.find(User.email == "alice@example.com").to_list()) == 1

    async def test_bad_state_returns_400(self, client, settings, monkeypatch):
        _fake_exchange(
            monkeypatch,
            OAuthUserInfo(provider="google", oauth_id="g-2", email="x@example.com", name="X", email_verified=True),
        )
        resp = await client.post(
            f"{API_V1_PREFIX}/auth/callback/google",
            json={"code": "auth-code", "state": "tampered-state"},
        )
        assert resp.status_code == 400

    async def test_expired_state_returns_400(self, client, settings, monkeypatch):
        _fake_exchange(
            monkeypatch,
            OAuthUserInfo(provider="google", oauth_id="g-3", email="y@example.com", name="Y", email_verified=True),
        )
        now = datetime.now(timezone.utc)
        expired = jwt.encode(
            {
                "type": oauth_module.STATE_TOKEN_TYPE,
                "provider": "google",
                "iat": now - timedelta(hours=1),
                "exp": now - timedelta(minutes=1),
            },
            settings.jwt_secret_key,
            algorithm=settings.jwt_algorithm,
        )
        resp = await client.post(
            f"{API_V1_PREFIX}/auth/callback/google",
            json={"code": "auth-code", "state": expired},
        )
        assert resp.status_code == 400

    async def test_provider_exchange_error_returns_502(self, client, settings, monkeypatch):
        async def _boom(provider, code, settings):
            raise OAuthError("provider rejected the code")

        monkeypatch.setattr(oauth_module, "exchange_code_for_user", _boom)
        resp = await client.post(
            f"{API_V1_PREFIX}/auth/callback/google",
            json={"code": "bad", "state": _bind_state(client, "google", settings)},
        )
        assert resp.status_code == 502


async def _login(client, settings, monkeypatch, *, oauth_id="r-1", email="r@example.com") -> dict:
    _fake_exchange(
        monkeypatch,
        OAuthUserInfo(provider="google", oauth_id=oauth_id, email=email, name="R", email_verified=True),
    )
    resp = await client.post(
        f"{API_V1_PREFIX}/auth/callback/google",
        json={"code": "code", "state": _bind_state(client, "google", settings)},
    )
    assert resp.status_code == 200
    return resp.json()


class TestRefresh:
    async def test_refresh_rotates_and_old_token_rejected(self, client, settings, monkeypatch):
        tokens = await _login(client, settings, monkeypatch)
        old_refresh = tokens["refresh_token"]

        resp = await client.post(f"{API_V1_PREFIX}/auth/refresh", json={"refresh_token": old_refresh})
        assert resp.status_code == 200
        new = resp.json()
        assert new["access_token"]
        assert new["refresh_token"] != old_refresh
        claims = decode_access_token(new["access_token"], settings)
        assert claims["email"] == "r@example.com"
        reuse = await client.post(f"{API_V1_PREFIX}/auth/refresh", json={"refresh_token": old_refresh})
        assert reuse.status_code == 401

    async def test_replaying_a_spent_token_signs_the_session_out(self, client, settings, monkeypatch):
        """#525: a replay is a stolen-token signal, so the live credential dies with it."""
        from acemusic.api.auth.services import REUSE_LEEWAY_SECONDS, _hash_token
        from acemusic.api.models import RefreshToken

        tokens = await _login(client, settings, monkeypatch, oauth_id="r-reuse", email="reuse@example.com")
        spent = tokens["refresh_token"]

        rotated = await client.post(f"{API_V1_PREFIX}/auth/refresh", json={"refresh_token": spent})
        assert rotated.status_code == 200
        live = rotated.json()["refresh_token"]

        # Age the rotation past the leeway that keeps a client's own racing retry benign.
        await RefreshToken.get_pymongo_collection().update_one(
            {"previous_token_hashes": _hash_token(spent)},
            {"$set": {"rotated_at": datetime.now(timezone.utc) - timedelta(seconds=REUSE_LEEWAY_SECONDS + 5)}},
        )

        replay = await client.post(f"{API_V1_PREFIX}/auth/refresh", json={"refresh_token": spent})
        assert replay.status_code == 401

        dead = await client.post(f"{API_V1_PREFIX}/auth/refresh", json={"refresh_token": live})
        assert dead.status_code == 401, "the token the real client is holding must be dead too"

    async def test_refresh_invalid_token_401(self, client):
        resp = await client.post(f"{API_V1_PREFIX}/auth/refresh", json={"refresh_token": "never-issued"})
        assert resp.status_code == 401

    async def test_a_refresh_failing_after_rotation_leaves_no_live_token(self, client, settings, monkeypatch):
        """#527: the account vanished mid-refresh. The rotated token went to nobody, so it must not stay live."""
        from acemusic.api.models import RefreshToken, User

        tokens = await _login(client, settings, monkeypatch, oauth_id="r-gone", email="gone@example.com")
        user = await User.find_one(User.email == "gone@example.com")
        await user.delete()

        resp = await client.post(f"{API_V1_PREFIX}/auth/refresh", json={"refresh_token": tokens["refresh_token"]})

        assert resp.status_code == 401
        assert await RefreshToken.find({"user_id": user.id, "revoked": False}).count() == 0

    async def test_a_banned_refresh_leaves_no_live_token(self, client, settings, monkeypatch):
        from acemusic.api.models import RefreshToken, User

        tokens = await _login(client, settings, monkeypatch, oauth_id="r-ban", email="ban-mid@example.com")
        user = await User.find_one(User.email == "ban-mid@example.com")
        # Banned directly, without the ban action's token sweep: the token is still live going in.
        await User.find_one(User.id == user.id).update({"$set": {"banned_at": datetime.now(timezone.utc)}})

        resp = await client.post(f"{API_V1_PREFIX}/auth/refresh", json={"refresh_token": tokens["refresh_token"]})

        assert resp.status_code == 403
        assert await RefreshToken.find({"user_id": user.id, "revoked": False}).count() == 0

    async def test_a_refresh_whose_access_token_cannot_be_minted_leaves_no_live_token(
        self, client, settings, monkeypatch
    ):
        from acemusic.api.models import RefreshToken, User
        from acemusic.api.routers import auth as auth_router

        tokens = await _login(client, settings, monkeypatch, oauth_id="r-mint", email="mint@example.com")
        user = await User.find_one(User.email == "mint@example.com")

        def broken_mint(*_args):
            raise RuntimeError("signing key unavailable")

        monkeypatch.setattr(auth_router, "_mint_access_token", broken_mint)
        with pytest.raises(RuntimeError):
            await client.post(f"{API_V1_PREFIX}/auth/refresh", json={"refresh_token": tokens["refresh_token"]})

        assert await RefreshToken.find({"user_id": user.id, "revoked": False}).count() == 0

    async def test_refresh_revoked_token_401(self, client, settings, monkeypatch):
        tokens = await _login(client, settings, monkeypatch)
        from acemusic.api.auth.services import revoke_refresh_token

        await revoke_refresh_token(tokens["refresh_token"])
        resp = await client.post(f"{API_V1_PREFIX}/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
        assert resp.status_code == 401


class TestPluginToken:
    """``POST /auth/plugin-token`` (#445): a refresh token for the VST3 plugin."""

    async def test_requires_a_bearer(self, client):
        resp = await client.post(f"{API_V1_PREFIX}/auth/plugin-token")
        assert resp.status_code == 401

    async def test_mints_an_independent_pair_that_refreshes(self, client, settings, monkeypatch):
        tokens = await _login(client, settings, monkeypatch)
        auth = {"Authorization": f"Bearer {tokens['access_token']}"}

        resp = await client.post(f"{API_V1_PREFIX}/auth/plugin-token", headers=auth)
        assert resp.status_code == 200
        plugin = resp.json()
        assert plugin["refresh_token"] != tokens["refresh_token"]
        assert decode_access_token(plugin["access_token"], settings)["email"] == "r@example.com"

        # The plugin's token works at /refresh...
        rotated = await client.post(f"{API_V1_PREFIX}/auth/refresh", json={"refresh_token": plugin["refresh_token"]})
        assert rotated.status_code == 200
        # ...and the web session's own token was not consumed by minting it.
        web = await client.post(f"{API_V1_PREFIX}/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
        assert web.status_code == 200

    async def test_deleted_user_gets_404(self, client, settings, monkeypatch):
        tokens = await _login(client, settings, monkeypatch)
        await User.find_one(User.email == "r@example.com").delete()

        resp = await client.post(
            f"{API_V1_PREFIX}/auth/plugin-token",
            headers={"Authorization": f"Bearer {tokens['access_token']}"},
        )
        assert resp.status_code == 404


class TestPluginTokenCap:
    """#526: an account holds at most PLUGIN_TOKEN_CAP live plugin tokens, so the Settings list stays readable."""

    async def test_minting_past_the_cap_is_a_409_until_one_is_revoked(self, client, settings, monkeypatch):
        from acemusic.api.routers.auth import PLUGIN_TOKEN_CAP

        tokens = await _login(client, settings, monkeypatch, oauth_id="r-cap", email="cap@example.com")
        auth = {"Authorization": f"Bearer {tokens['access_token']}"}
        for _ in range(PLUGIN_TOKEN_CAP):
            assert (await client.post(f"{API_V1_PREFIX}/auth/plugin-token", headers=auth)).status_code == 200

        refused = await client.post(f"{API_V1_PREFIX}/auth/plugin-token", headers=auth)
        assert refused.status_code == 409
        assert refused.json()["detail"] == (
            f"You already have {PLUGIN_TOKEN_CAP} plugin tokens. Revoke one below to create another."
        )

        oldest = (await client.get(f"{API_V1_PREFIX}/auth/plugin-tokens", headers=auth)).json()[-1]
        await client.delete(f"{API_V1_PREFIX}/auth/plugin-tokens/{oldest['id']}", headers=auth)
        assert (await client.post(f"{API_V1_PREFIX}/auth/plugin-token", headers=auth)).status_code == 200

    async def test_an_account_already_over_the_cap_lists_them_all_and_cannot_mint_more(
        self, client, settings, monkeypatch
    ):
        from acemusic.api.auth.services import store_refresh_token
        from acemusic.api.auth.tokens import create_refresh_token
        from acemusic.api.models import User
        from acemusic.api.routers.auth import PLUGIN_TOKEN_CAP

        tokens = await _login(client, settings, monkeypatch, oauth_id="r-over", email="over@example.com")
        auth = {"Authorization": f"Bearer {tokens['access_token']}"}
        user = await User.find_one(User.email == "over@example.com")
        expires = datetime.now(timezone.utc) + timedelta(days=7)
        for _ in range(PLUGIN_TOKEN_CAP + 2):  # minted before the cap existed
            await store_refresh_token(user.id, create_refresh_token(), expires, kind="plugin")

        listed = await client.get(f"{API_V1_PREFIX}/auth/plugin-tokens", headers=auth)
        assert listed.status_code == 200
        assert len(listed.json()) == PLUGIN_TOKEN_CAP + 2
        assert (await client.post(f"{API_V1_PREFIX}/auth/plugin-token", headers=auth)).status_code == 409

    async def test_expired_tokens_do_not_count_toward_the_cap(self, client, settings, monkeypatch):
        from acemusic.api.auth.services import store_refresh_token
        from acemusic.api.auth.tokens import create_refresh_token
        from acemusic.api.models import User
        from acemusic.api.routers.auth import PLUGIN_TOKEN_CAP

        tokens = await _login(client, settings, monkeypatch, oauth_id="r-exp", email="expired-cap@example.com")
        auth = {"Authorization": f"Bearer {tokens['access_token']}"}
        user = await User.find_one(User.email == "expired-cap@example.com")
        expired = datetime.now(timezone.utc) - timedelta(days=1)
        for _ in range(PLUGIN_TOKEN_CAP):
            await store_refresh_token(user.id, create_refresh_token(), expired, kind="plugin")

        assert (await client.post(f"{API_V1_PREFIX}/auth/plugin-token", headers=auth)).status_code == 200


class TestPluginTokenList:
    """``GET``/``DELETE /auth/plugin-tokens`` (#515): see and revoke plugin tokens."""

    async def test_requires_a_bearer(self, client):
        assert (await client.get(f"{API_V1_PREFIX}/auth/plugin-tokens")).status_code == 401
        resp = await client.delete(f"{API_V1_PREFIX}/auth/plugin-tokens/{PydanticObjectId()}")
        assert resp.status_code == 401

    async def test_lists_minted_plugin_tokens_without_the_secret(self, client, settings, monkeypatch):
        tokens = await _login(client, settings, monkeypatch)
        auth = {"Authorization": f"Bearer {tokens['access_token']}"}
        minted = (await client.post(f"{API_V1_PREFIX}/auth/plugin-token", headers=auth)).json()

        resp = await client.get(f"{API_V1_PREFIX}/auth/plugin-tokens", headers=auth)
        assert resp.status_code == 200
        listed = resp.json()
        assert len(listed) == 1
        entry = listed[0]
        assert set(entry) == {"id", "created_at", "expires_at"}
        # Offsets are explicit: JavaScript reads an offset-less date-time as local
        # time, which would slide the displayed day across the timezone boundary.
        for field in ("created_at", "expires_at"):
            parsed = datetime.fromisoformat(entry[field])
            assert parsed.tzinfo is not None, f"{field} must carry an offset"
            assert parsed.utcoffset() == timedelta(0)
        # The credential itself is never returned by the listing.
        assert minted["refresh_token"] not in resp.text

    async def test_web_session_is_not_listed_and_cannot_be_revoked(self, client, settings, monkeypatch):
        """AC3: the web session's own refresh token is invisible to this UI."""
        tokens = await _login(client, settings, monkeypatch)
        auth = {"Authorization": f"Bearer {tokens['access_token']}"}
        await client.post(f"{API_V1_PREFIX}/auth/plugin-token", headers=auth)

        listed = (await client.get(f"{API_V1_PREFIX}/auth/plugin-tokens", headers=auth)).json()
        assert len(listed) == 1, "only the plugin token, not the web session"

        from acemusic.api.auth.services import _hash_token
        from acemusic.api.models import RefreshToken

        web = await RefreshToken.find_one(RefreshToken.token_hash == _hash_token(tokens["refresh_token"]))
        assert str(web.id) not in [entry["id"] for entry in listed]

        resp = await client.delete(f"{API_V1_PREFIX}/auth/plugin-tokens/{web.id}", headers=auth)
        assert resp.status_code == 404
        # ...and the web session still refreshes.
        alive = await client.post(f"{API_V1_PREFIX}/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
        assert alive.status_code == 200

    async def test_rotation_keeps_the_same_entry(self, client, settings, monkeypatch):
        """AC2: refreshing a plugin token updates its entry rather than adding one."""
        tokens = await _login(client, settings, monkeypatch)
        auth = {"Authorization": f"Bearer {tokens['access_token']}"}
        minted = (await client.post(f"{API_V1_PREFIX}/auth/plugin-token", headers=auth)).json()
        before = (await client.get(f"{API_V1_PREFIX}/auth/plugin-tokens", headers=auth)).json()

        rotated = await client.post(f"{API_V1_PREFIX}/auth/refresh", json={"refresh_token": minted["refresh_token"]})
        assert rotated.status_code == 200

        after = (await client.get(f"{API_V1_PREFIX}/auth/plugin-tokens", headers=auth)).json()
        assert len(after) == 1
        assert after[0]["id"] == before[0]["id"]
        assert after[0]["created_at"] == before[0]["created_at"]

    async def test_revoking_kills_the_next_refresh(self, client, settings, monkeypatch):
        """AC1: after revocation the plugin's next refresh is rejected (401)."""
        tokens = await _login(client, settings, monkeypatch)
        auth = {"Authorization": f"Bearer {tokens['access_token']}"}
        first = (await client.post(f"{API_V1_PREFIX}/auth/plugin-token", headers=auth)).json()
        second = (await client.post(f"{API_V1_PREFIX}/auth/plugin-token", headers=auth)).json()
        listed = (await client.get(f"{API_V1_PREFIX}/auth/plugin-tokens", headers=auth)).json()
        assert len(listed) == 2

        # Revoke exactly the first token's entry.
        from acemusic.api.auth.services import _hash_token
        from acemusic.api.models import RefreshToken

        doc = await RefreshToken.find_one(RefreshToken.token_hash == _hash_token(first["refresh_token"]))
        resp = await client.delete(f"{API_V1_PREFIX}/auth/plugin-tokens/{doc.id}", headers=auth)
        assert resp.status_code == 204

        dead = await client.post(f"{API_V1_PREFIX}/auth/refresh", json={"refresh_token": first["refresh_token"]})
        assert dead.status_code == 401
        # The other plugin token is untouched.
        alive = await client.post(f"{API_V1_PREFIX}/auth/refresh", json={"refresh_token": second["refresh_token"]})
        assert alive.status_code == 200
        remaining = (await client.get(f"{API_V1_PREFIX}/auth/plugin-tokens", headers=auth)).json()
        assert str(doc.id) not in [entry["id"] for entry in remaining]

    async def test_revoke_is_idempotent_and_unknown_id_404s(self, client, settings, monkeypatch):
        tokens = await _login(client, settings, monkeypatch)
        auth = {"Authorization": f"Bearer {tokens['access_token']}"}
        await client.post(f"{API_V1_PREFIX}/auth/plugin-token", headers=auth)
        entry = (await client.get(f"{API_V1_PREFIX}/auth/plugin-tokens", headers=auth)).json()[0]

        assert (
            await client.delete(f"{API_V1_PREFIX}/auth/plugin-tokens/{entry['id']}", headers=auth)
        ).status_code == 204
        assert (
            await client.delete(f"{API_V1_PREFIX}/auth/plugin-tokens/{entry['id']}", headers=auth)
        ).status_code == 204
        unknown = await client.delete(f"{API_V1_PREFIX}/auth/plugin-tokens/{PydanticObjectId()}", headers=auth)
        assert unknown.status_code == 404
        malformed = await client.delete(f"{API_V1_PREFIX}/auth/plugin-tokens/not-an-object-id", headers=auth)
        assert malformed.status_code == 404

    async def test_another_users_token_is_invisible(self, client, settings, monkeypatch):
        tokens = await _login(client, settings, monkeypatch)
        auth = {"Authorization": f"Bearer {tokens['access_token']}"}
        await client.post(f"{API_V1_PREFIX}/auth/plugin-token", headers=auth)
        entry = (await client.get(f"{API_V1_PREFIX}/auth/plugin-tokens", headers=auth)).json()[0]

        intruder = create_access_token(
            user_id=str(PydanticObjectId()),
            email="intruder@example.com",
            subscription_tier="free",
            settings=settings,
        )
        headers = {"Authorization": f"Bearer {intruder}"}
        assert (await client.get(f"{API_V1_PREFIX}/auth/plugin-tokens", headers=headers)).json() == []
        resp = await client.delete(f"{API_V1_PREFIX}/auth/plugin-tokens/{entry['id']}", headers=headers)
        assert resp.status_code == 404


class TestLogout:
    async def test_logout_revokes_and_is_idempotent(self, client, settings, monkeypatch):
        tokens = await _login(client, settings, monkeypatch)
        refresh = tokens["refresh_token"]

        resp = await client.post(f"{API_V1_PREFIX}/auth/logout", json={"refresh_token": refresh})
        assert resp.status_code == 204
        reuse = await client.post(f"{API_V1_PREFIX}/auth/refresh", json={"refresh_token": refresh})
        assert reuse.status_code == 401
        # Idempotent: logging out an unknown/already-revoked token is still 204.
        again = await client.post(f"{API_V1_PREFIX}/auth/logout", json={"refresh_token": refresh})
        assert again.status_code == 204
        unknown = await client.post(f"{API_V1_PREFIX}/auth/logout", json={"refresh_token": "unknown"})
        assert unknown.status_code == 204


class TestRouteProtectionPattern:
    """Proves a router guarded by Depends(get_current_user) enforces auth.

    Mounts a representative protected route under the v1 prefix on the real app
    to test the dependency pattern in isolation from any production router
    (which have their own auth-gate tests, e.g. tests/test_workspaces_api.py).
    """

    @pytest.fixture
    async def protected_client(self, settings):
        app = create_app(settings)
        router = APIRouter(prefix="/secret")

        @router.get("")
        def secret(user: CurrentUser = Depends(get_current_user)) -> dict:
            return {"user_id": user.user_id}

        app.include_router(router, prefix=API_V1_PREFIX)
        async with _async_client(app) as ac:
            yield ac

    async def test_no_token_401(self, protected_client):
        resp = await protected_client.get(f"{API_V1_PREFIX}/secret")
        assert resp.status_code == 401

    async def test_expired_token_401(self, protected_client, settings):
        now = datetime.now(timezone.utc)
        expired = jwt.encode(
            {"sub": "u", "email": "e@x.com", "tier": "free", "type": "access", "exp": now - timedelta(hours=1)},
            settings.jwt_secret_key,
            algorithm=settings.jwt_algorithm,
        )
        resp = await protected_client.get(f"{API_V1_PREFIX}/secret", headers={"Authorization": f"Bearer {expired}"})
        assert resp.status_code == 401

    async def test_valid_token_200(self, protected_client, settings):
        token = create_access_token(
            user_id="507f1f77bcf86cd799439011",
            email="ok@example.com",
            subscription_tier="free",
            settings=settings,
        )
        resp = await protected_client.get(f"{API_V1_PREFIX}/secret", headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == 200
        assert resp.json()["user_id"] == "507f1f77bcf86cd799439011"

    async def test_health_stays_unprotected(self, protected_client):
        resp = await protected_client.get(f"{API_V1_PREFIX}/health")
        assert resp.status_code == 200
