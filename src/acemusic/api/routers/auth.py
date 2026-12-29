"""OAuth2 login + JWT token router (US-8.3, Step 7).

Endpoints (mounted under ``/api/v1/auth``):

* ``GET /providers``            → the sign-in providers this deployment has configured (#803)
* ``POST /login/{provider}``    → ``{"authorization_url": ...}`` (302-style redirect URL)
* ``POST /callback/{provider}`` → exchange code, upsert the user, mint tokens
* ``POST /email/start``         → send a one-time sign-in code (503 until email sign-in is configured)
* ``POST /email/verify``        → check the code in the browser that asked, upsert the user, mint tokens
* ``POST /refresh``             → rotate the refresh token, mint a new access token
* ``POST /logout``              → revoke a refresh token (idempotent, 204)
* ``POST /plugin-token``        → mint a separate token pair for the VST3 plugin (#445); 409 at the cap (#526)
* ``GET /plugin-tokens``        → list the caller's live plugin tokens, metadata only (#515)
* ``DELETE /plugin-tokens/{id}`` → revoke one plugin token (#515)

State (CSRF) validation is stateless via the signed ``state`` JWT minted in
:mod:`acemusic.api.auth.oauth`. ``exchange_code_for_user`` is referenced through
the ``oauth`` module (not imported by name) so route tests can substitute a stub
for the external provider HTTP without touching our own logic.

**Client-binding cookie (issue #110).** ``/login`` sets a per-flow, HttpOnly state
cookie whose nonce ``/callback`` must echo back, which is what stops a replayed
``state`` from completing in another browser (login CSRF / session fixation). This
means the client MUST preserve cookies between ``/login`` and ``/callback``:

* Same-origin frontend + API (recommended; e.g. the SPA served behind the same
  origin as the API via a reverse proxy): the default ``SameSite=Lax`` works.
* Split-origin SPA (frontend and API on different origins): the browser only
  sends the cookie on the cross-site callback when it is ``SameSite=None`` AND
  ``Secure`` (so, over HTTPS) and the fetch is credentialed
  (``credentials: 'include'``; CORS already allows credentials). Set
  ``ACEMUSIC_API_OAUTH_COOKIE_SAMESITE=none`` for that deployment.

Local development: a cross-origin **plain-HTTP** pair (e.g. ``localhost:3000`` →
``localhost:8000``) cannot carry this cookie at all — ``SameSite=None`` needs
``Secure`` and ``Secure`` needs HTTPS. This is a browser constraint, not a
limitation of this code: any login-CSRF defense needs a secret the victim's
browser holds, which over cross-origin HTTP is impossible. Run the SPA as a
same-origin proxy to the API in dev (recommended) or serve both over HTTPS.

HTTP status choices (documented for callers):
* unknown provider → ``400`` (client asked for something we don't support)
* unconfigured provider credentials → ``503`` (server misconfiguration, retryable
  once an operator sets the env vars)
* bad/expired/tampered ``state`` → ``400`` (treated as a malformed CSRF request)
* invalid/revoked/expired refresh token → ``401``
* provider rejects the code / userinfo fails → ``502`` (upstream dependency failed;
  the detail is generic so no provider secrets leak)
* logout → ``204`` always (idempotent; revoking an unknown token is a no-op)
* revoking a plugin token that is not the caller's own plugin token → ``404``
  (an unknown id, another account's token, and the caller's own *web session*
  are deliberately indistinguishable: this endpoint exists to manage DAW
  credentials, and must not become a way to probe for or sign out anything else)
"""

import logging
from datetime import datetime, timedelta, timezone

from beanie import PydanticObjectId
from bson.errors import InvalidId
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, EmailStr, Field
from pymongo.errors import DuplicateKeyError

from ..auth import email_code, oauth, services
from ..auth.dependencies import CurrentUser, get_current_user
from ..auth.oauth import (
    STATE_EXPIRE_MINUTES,
    OAuthError,
    UnknownProviderError,
    build_authorization_request,
)
from ..auth.tokens import create_access_token, create_refresh_token
from ..errors import error_response
from ..exceptions import EmailAlreadyRegisteredError
from ..models import SigninCode, User
from ..services import free_credits, signup_source, users as user_service, workspaces as workspace_service
from ..settings import ApiSettings
from ..utils.rate_limit import client_key

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["auth"])


class ProvidersResponse(BaseModel):
    providers: list[str]


class LoginResponse(BaseModel):
    authorization_url: str


class CallbackRequest(BaseModel):
    code: str
    state: str
    #: The ad tags of the link that brought this browser, if any (``services/signup_source``).
    source: str | None = Field(default=None, max_length=200)


class RefreshRequest(BaseModel):
    refresh_token: str


class EmailStartRequest(BaseModel):
    email: EmailStr


class EmailStartResponse(BaseModel):
    #: Seconds the code stays valid. The same answer whether or not the address has an account.
    expires_in: int


class EmailVerifyRequest(BaseModel):
    email: EmailStr
    code: str = Field(min_length=1, max_length=20)
    #: As on :class:`CallbackRequest`.
    source: str | None = Field(default=None, max_length=200)


class LogoutRequest(BaseModel):
    refresh_token: str


class PluginTokenSummary(BaseModel):
    """One live plugin token, as Settings lists it (#515).

    Metadata only — the credential itself is unrecoverable by design (only its
    SHA-256 hash is stored), and ``id`` is all a revoke needs.
    """

    id: str
    created_at: datetime
    expires_at: datetime


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int  # seconds until the access token expires
    #: Seconds the web app keeps ``free_credits.BROWSER_COOKIE`` in this browser, or None to set nothing.
    free_credits_browser_mark: int | None = None


def _settings(request: Request) -> ApiSettings:
    return request.app.state.settings


def _state_cookie_path(request: Request) -> str:
    """Scope the state cookie to the auth prefix (e.g. ``/api/v1/auth``).

    Derived from the request path so the router stays agnostic of the mount
    prefix; ``/login`` and ``/callback`` resolve to the same path, so the cookie
    set at login is sent to (and can be cleared by) the callback.
    """
    path = request.url.path
    for marker in ("/login/", "/callback/", "/email/"):
        if marker in path:
            return path.rsplit(marker, 1)[0] or "/"
    return "/"


def _as_utc(value: datetime) -> datetime:
    """Stamp a MongoDB datetime as UTC before it is serialized.

    MongoDB returns naive UTC datetimes, and a naive value serializes without an
    offset. JavaScript parses an offset-less date-time as *local* time, so the
    browser would render a token created at 23:40 UTC as the previous day west of
    Greenwich — the one thing this listing is read for is telling two tokens apart
    by their date.
    """
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _mint_access_token(user: User, settings: ApiSettings) -> str:
    """Mint an access token for ``user``.

    One place builds the claim set: ``/refresh`` needs only this half (it rotates
    the refresh token in place rather than issuing a new one), and a change to the
    claims should not have to be made in two files that can drift apart.
    """
    return create_access_token(
        user_id=str(user.id),
        email=user.email,
        subscription_tier=user.subscription_tier,
        settings=settings,
    )


def _mint_token_pair(user: User, settings: ApiSettings) -> tuple[str, str]:
    """Mint a fresh ``(access_token, refresh_token)`` pair for ``user``."""
    return _mint_access_token(user, settings), create_refresh_token()


def _unverified_email_detail(info: oauth.OAuthUserInfo, settings: ApiSettings) -> str:
    """Why the sign-in was refused and what to do about it; the web shows this as written (#813)."""
    name = info.provider.capitalize()
    if info.email:
        reason = f"Your {name} account's email isn't verified. Verify it in {name}"
    else:
        reason = f"Your {name} account has no email address. Add and verify one in {name}"
    others = [
        "your email address" if p == "email" else p.capitalize()
        for p in oauth.configured_providers(settings)
        if p != info.provider
    ]
    return f"{reason}, or continue with {others[0]}." if others else f"{reason}, then try again."


@router.get("/providers", response_model=ProvidersResponse)
def providers(request: Request) -> ProvidersResponse:
    """The sign-in providers that can start a login here; the web shows only these buttons (#803)."""
    return ProvidersResponse(providers=oauth.configured_providers(_settings(request)))


@router.post("/login/{provider}", response_model=LoginResponse)
def login(provider: str, request: Request, response: Response) -> LoginResponse:
    """Return the provider's authorization URL for the client to redirect to.

    Also sets the client-binding state cookie (issue #110): its raw nonce is
    returned to the same client and re-checked at the callback, so a ``state``
    minted here cannot be replayed in another client's callback.
    """
    settings = _settings(request)
    try:
        auth_request = build_authorization_request(provider, settings)
    except UnknownProviderError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except OAuthError as exc:
        # Credentials not configured — server-side misconfiguration.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"OAuth provider {provider!r} is not configured.",
        ) from exc
    response.set_cookie(
        key=auth_request.cookie_name,
        value=auth_request.state_nonce,
        max_age=STATE_EXPIRE_MINUTES * 60,
        httponly=True,
        secure=settings.oauth_cookie_secure,
        samesite=settings.oauth_cookie_samesite,
        path=_state_cookie_path(request),
    )
    return LoginResponse(authorization_url=auth_request.url)


@router.post("/callback/{provider}", response_model=TokenResponse)
async def callback(provider: str, body: CallbackRequest, request: Request, response: Response) -> TokenResponse:
    """Complete the OAuth flow: validate state, exchange code, upsert user, mint tokens."""
    settings = _settings(request)

    try:
        consumed_cookie = oauth.validate_state(body.state, provider, settings, request.cookies)
    except UnknownProviderError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except OAuthError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid OAuth state.") from exc

    # Single-use: the state has served its purpose, so clear its per-flow cookie.
    response.delete_cookie(consumed_cookie, path=_state_cookie_path(request))

    try:
        info = await oauth.exchange_code_for_user(provider, body.code, settings)
    except UnknownProviderError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except OAuthError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"OAuth exchange with {provider!r} failed.",
        ) from exc

    if not info.email_verified:
        # An unverified address could belong to anyone; creating or linking an
        # account on it would let an attacker squat or hijack a victim's email.
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_unverified_email_detail(info, settings),
        )

    # The same refusal as email sign-in: a new account on a temporary address gets nothing. An existing one still signs in.
    if (
        settings.free_credit_rules_enabled
        and free_credits.is_throwaway(info.email)
        and not await user_service.has_oauth_account(info.provider, info.oauth_id, info.email)
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Please use an account with a permanent email address: your {info.provider.capitalize()} "
            "account's email is a temporary one.",
        )

    # Upsert the user for this verified OAuth identity (US-8.4 owns the service;
    # it also seeds the profile display_name from the provider name on creation).
    #
    # #111: an email already registered under another provider is now *linked* onto that
    # account rather than refused, so the same person can sign in with Google or Discord
    # interchangeably. The 409 below survives for the case linking must not cover — a
    # collision the provider has not verified — which this route never reaches, because
    # the check above already turned it into a 403.
    try:
        user = await user_service.get_or_create_user(
            email=info.email,
            provider=info.provider,
            oauth_id=info.oauth_id,
            name=info.name,
            # #111: what permits a second provider to be linked onto an existing account.
            # Passed explicitly rather than assumed from the 403 gate above, so the
            # service never has to infer that its caller checked — and so the gate and the
            # permission move together if either is ever changed.
            email_verified=info.email_verified,
            signup_rules=free_credits.rules_for(request, settings),
            source=signup_source.parse(body.source),
        )
    except EmailAlreadyRegisteredError as exc:
        # Unreachable from here while the 403 gate above stands, and kept deliberately:
        # it is the failure the service guarantees, and a future caller that stops
        # verifying should meet a 409 rather than an accidental account takeover.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This email is already registered with a different sign-in provider.",
        ) from exc

    return await _complete_sign_in(user, settings)


async def _complete_sign_in(user: User, settings: ApiSettings) -> TokenResponse:
    """What every sign-in method ends with once it knows the user: ban check, workspace, a web token pair."""
    user_service.reject_banned(user)

    # Every account gets a default workspace at registration (US-9.4). The call
    # is an idempotent get-or-create, so repeat logins are a cheap lookup and
    # accounts predating this hook are backfilled on their next login.
    await workspace_service.get_or_create_default_workspace(user.id)

    access, refresh = _mint_token_pair(user, settings)
    expires_at = datetime.now(timezone.utc) + timedelta(days=settings.refresh_token_expire_days)
    await services.store_refresh_token(user.id, refresh, expires_at)

    return TokenResponse(
        access_token=access,
        refresh_token=refresh,
        expires_in=settings.access_token_expire_minutes * 60,
        free_credits_browser_mark=free_credits.browser_mark_seconds(user, settings),
    )


def _require_email_signin(settings: ApiSettings) -> None:
    """503 until email sign-in is configured, before anything is stored or sent."""
    if not settings.email_signin_enabled:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Email sign-in is not available.",
        )


#: One message for every way a code can fail to sign in, so the answer says nothing about which.
_BAD_CODE = "That code is wrong or has expired. Check it, or ask for a new one."


#: The ``code`` of a 429 from :func:`email_start` when this browser already holds a code it can still use.
CODE_ALREADY_SENT = "code_already_sent"
#: The ``code`` of a 429 from :func:`email_start` when the address was sent a code recently but this browser holds no
#: usable one (it was asked for elsewhere, or this browser's was used, retired or expired). The per-network limits
#: answer plain ``rate_limited``.
CODE_NOT_USABLE_HERE = "code_not_usable_here"
_RECENTLY_SENT = "A code was sent to this address recently. Please wait before asking for another."
_ALREADY_SENT = "We already sent a code to this address. Enter it below, or wait to ask for a new one."


def _usable_code_filter(email: str, nonce: str, now: datetime) -> dict:
    """The code records that ``nonce``'s browser could still sign in to ``email`` with."""
    return {
        "email": email,
        "challenge_hash": email_code.hash_challenge(nonce),
        "used_at": None,
        "superseded": False,
        "expires_at": {"$gt": now},
        "attempts": {"$lt": email_code.MAX_ATTEMPTS},
    }


async def _recently_sent(request: Request, email: str, now: datetime, retry_after: int) -> JSONResponse:
    """The 429 for an address that was sent a code too recently.

    When this browser asked for a code it can still use, the answer says so (``code_already_sent``), so the form
    can open the code box instead of leaving the person with nowhere to type it. The cookie is this browser's own,
    so the answer tells it nothing about codes other browsers asked for.
    """
    nonce = request.cookies.get(email_code.CHALLENGE_COOKIE)
    usable = bool(nonce) and await SigninCode.find(_usable_code_filter(email, nonce, now)).count() > 0
    detail, code = (_ALREADY_SENT, CODE_ALREADY_SENT) if usable else (_RECENTLY_SENT, CODE_NOT_USABLE_HERE)
    return error_response(status.HTTP_429_TOO_MANY_REQUESTS, detail, code, {"Retry-After": str(retry_after)})


@router.post("/email/start", response_model=EmailStartResponse, responses={429: {"description": "Sent recently"}})
async def email_start(
    body: EmailStartRequest, request: Request, response: Response
) -> EmailStartResponse | JSONResponse:
    """Send a one-time sign-in code to an address.

    The answer is the same whether or not the address has an account. Limits: per client IP
    (in memory) and per address (from the code records). The browser that asked gets an
    HttpOnly cookie the code is bound to; asking again in that browser retires its earlier code.
    """
    settings = _settings(request)
    _require_email_signin(settings)

    ip = client_key(request, settings.trusted_proxy_set)
    request.app.state.email_start_hour_limiter.check(ip)
    request.app.state.email_start_day_limiter.check(ip)

    email = email_code.normalize_email(body.email)
    # Only a new account is refused: an existing one on that domain, which may have no other way in, still gets its code.
    if (
        settings.free_credit_rules_enabled
        and free_credits.is_throwaway(email)
        and not await user_service.has_account(email)
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Please use a permanent email address: we don't send sign-in codes to temporary ones.",
        )
    now = datetime.now(timezone.utc)
    limited = await email_code.address_limit(email, now)
    if limited is not None:
        return await _recently_sent(request, email, now, limited.retry_after)

    code = email_code.generate_code()
    nonce, challenge_hash = email_code.new_challenge()
    record = SigninCode(
        email=email,
        code_hmac=email_code.code_hmac(email, code, settings),
        challenge_hash=challenge_hash,
        expires_at=now + email_code.CODE_TTL,
        delete_at=now + email_code.RECORD_TTL,
        created_at=now,
        send_slot=int(now.timestamp()) // 60,
    )
    try:
        await record.insert()
    except DuplicateKeyError:
        # A concurrent request for this address took this minute's slot: the same limit as above.
        return await _recently_sent(request, email, now, 60)

    try:
        account_today = await email_code.send_code_email(email, code, str(record.id), settings)
    except email_code.EmailAddressRejected as exc:
        # The service refused this recipient: the person can fix it. Not kept or counted, as below.
        await record.delete()
        logger.warning("Sign-in code email refused for its recipient: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Check the email address and try again."
        ) from None
    except email_code.EmailSendError as exc:
        # Not kept or counted: it was never sent. Earlier codes stay usable. No address or code is logged.
        await record.delete()
        logger.error("Sign-in code email failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="We couldn't send a code just now. Please try again later, or use another sign-in option.",
        ) from None

    # Asking again in this browser retires the code it asked for before (its cookie is about to be replaced).
    # Codes other browsers asked for are left alone, so a request from elsewhere can't cancel the one being typed.
    previous = request.cookies.get(email_code.CHALLENGE_COOKIE)
    if previous:
        await SigninCode.get_pymongo_collection().update_many(
            {
                "email": email,
                "challenge_hash": email_code.hash_challenge(previous),
                "_id": {"$ne": record.id},
                "used_at": None,
            },
            {"$set": {"superseded": True}},
        )

    if account_today is not None:
        if account_today >= email_code.DAILY_VOLUME_WARNING:
            logger.warning(
                "Emails sent today from the shared Resend account: %d (the free plan stops sending at 100 a day)",
                account_today,
            )
    else:
        # Resend gave no daily figure: count this app's own codes instead.
        sent = await email_code.sent_today(now)
        if sent >= email_code.DAILY_VOLUME_WARNING:
            logger.warning("Sign-in codes sent today: %d (the free email plan stops sending at 100 a day)", sent)

    response.set_cookie(
        key=email_code.CHALLENGE_COOKIE,
        value=nonce,
        max_age=int(email_code.CODE_TTL.total_seconds()),
        httponly=True,
        secure=settings.oauth_cookie_secure,
        samesite=settings.oauth_cookie_samesite,
        path=_state_cookie_path(request),
    )
    return EmailStartResponse(expires_in=int(email_code.CODE_TTL.total_seconds()))


@router.post("/email/verify", response_model=TokenResponse)
async def email_verify(body: EmailVerifyRequest, request: Request, response: Response) -> TokenResponse:
    """Sign in with a code from :func:`email_start`, in the browser that asked for it.

    Each wrong guess is counted on the code record; the code is retired after
    :data:`email_code.MAX_ATTEMPTS`. A right code is spent atomically, so it signs in once.
    """
    settings = _settings(request)
    _require_email_signin(settings)
    request.app.state.email_verify_limiter.check(client_key(request, settings.trusted_proxy_set))

    nonce = request.cookies.get(email_code.CHALLENGE_COOKIE)
    if not nonce:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Ask for a code in this browser first, then enter it here.",
        )

    email = email_code.normalize_email(body.email)
    code = "".join(body.code.split())  # forgive spaces a mail app or a paste put in
    now = datetime.now(timezone.utc)

    # Count the guess before checking it, atomically, so parallel guesses can't share one count.
    record = await SigninCode.get_pymongo_collection().find_one_and_update(
        _usable_code_filter(email, nonce, now),
        {"$inc": {"attempts": 1}},
        return_document=True,
    )
    if record is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=_BAD_CODE)

    valid = (
        len(code) == email_code.CODE_DIGITS
        and code.isascii()
        and code.isdigit()
        and email_code.hmac_matches(record["code_hmac"], email_code.code_hmac(email, code, settings))
    )
    if not valid:
        if record["attempts"] >= email_code.MAX_ATTEMPTS:
            await SigninCode.get_pymongo_collection().update_one({"_id": record["_id"]}, {"$set": {"superseded": True}})
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=_BAD_CODE)

    spent = await SigninCode.get_pymongo_collection().update_one(
        {"_id": record["_id"], "used_at": None, "superseded": False}, {"$set": {"used_at": now}}
    )
    if spent.modified_count != 1:
        # Another request spent (or retired) it between the check and here.
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=_BAD_CODE)

    response.delete_cookie(email_code.CHALLENGE_COOKIE, path=_state_cookie_path(request))
    user = await user_service.get_or_create_email_user(
        email, signup_rules=free_credits.rules_for(request, settings), source=signup_source.parse(body.source)
    )
    return await _complete_sign_in(user, settings)


@router.post("/refresh", response_model=TokenResponse)
async def refresh(body: RefreshRequest, request: Request) -> TokenResponse:
    """Rotate a refresh token: atomically consume the old, issue a new pair."""
    settings = _settings(request)

    # The replacement is minted first so the swap below is a single atomic op:
    # validate + rotate in one ``find_one_and_update``, so a duplicated or
    # concurrent refresh can't mint two live pairs from one single-use token.
    # If the swap fails nothing was persisted and this pair is simply dropped.
    new_refresh = create_refresh_token()
    expires_at = datetime.now(timezone.utc) + timedelta(days=settings.refresh_token_expire_days)
    user_id = await services.rotate_refresh_token(body.refresh_token, new_refresh, expires_at)
    if user_id is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired refresh token.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    try:
        user = await User.get(user_id)
        if user is None:
            # The token validated but the user is gone — treat as unauthorized.
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or expired refresh token.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        user_service.reject_banned(user)
        access = _mint_access_token(user, settings)
    except Exception:
        # The rotated token goes to nobody, so it can't stay live (#527). Rotating first keeps the swap the
        # single-use gate and keeps replay detection (#525), which a validate-first order would bypass.
        await services.revoke_refresh_token(new_refresh)
        raise

    return TokenResponse(
        access_token=access,
        refresh_token=new_refresh,
        expires_in=settings.access_token_expire_minutes * 60,
    )


#: Live plugin tokens one account may hold (#526): one per DAW machine with room to spare, and a Settings list short
#: enough to find the one to revoke. Minting past it is a 409 rather than revoking the oldest, which would sign a
#: DAW out without warning.
#: shortcut: two mints racing at the cap can both pass the count; add a per-user counter if that ever matters.
PLUGIN_TOKEN_CAP = 10


@router.post("/plugin-token", response_model=TokenResponse)
async def plugin_token(request: Request, current: CurrentUser = Depends(get_current_user)) -> TokenResponse:
    """Mint a fresh token pair for the VST3 plugin (#445).

    A new refresh token rather than the web session's: refresh tokens are single-use,
    so a shared one would sign out whichever client rotated second.
    """
    settings = _settings(request)
    user = await user_service.get_user_by_id(current.user_id)
    if user is None:
        # The access token outlived the account; nothing to mint for.
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found.")
    user_service.reject_banned(user)
    if len(await services.list_plugin_tokens(user.id)) >= PLUGIN_TOKEN_CAP:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"You already have {PLUGIN_TOKEN_CAP} plugin tokens. Revoke one below to create another.",
        )
    access, refresh = _mint_token_pair(user, settings)
    expires_at = datetime.now(timezone.utc) + timedelta(days=settings.refresh_token_expire_days)
    # Tagged so it can be listed and revoked apart from the browser session (#515).
    await services.store_refresh_token(user.id, refresh, expires_at, kind="plugin")
    return TokenResponse(
        access_token=access,
        refresh_token=refresh,
        expires_in=settings.access_token_expire_minutes * 60,
    )


@router.get("/plugin-tokens", response_model=list[PluginTokenSummary])
async def list_plugin_tokens(current: CurrentUser = Depends(get_current_user)) -> list[PluginTokenSummary]:
    """List the caller's live plugin tokens, newest first (#515).

    Web sessions are not included: this is the DAW-credential list, and the
    browser session reading it is not something to revoke from here.
    """
    tokens = await services.list_plugin_tokens(PydanticObjectId(current.user_id))
    return [
        PluginTokenSummary(
            id=str(token.id),
            created_at=_as_utc(token.created_at),
            expires_at=_as_utc(token.expires_at),
        )
        for token in tokens
    ]


@router.delete("/plugin-tokens/{token_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_plugin_token(token_id: str, current: CurrentUser = Depends(get_current_user)) -> Response:
    """Revoke one of the caller's plugin tokens (#515).

    Idempotent for a token that is the caller's own: revoking it twice still
    succeeds. Everything else — an unknown id, a malformed id, another account's
    token, the caller's own web session — is a flat 404, so the endpoint reveals
    nothing about tokens it will not act on.
    """
    try:
        oid = PydanticObjectId(token_id)
    except InvalidId:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plugin token not found.") from None
    if not await services.revoke_plugin_token(PydanticObjectId(current.user_id), oid):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plugin token not found.")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(body: LogoutRequest) -> Response:
    """Revoke a refresh token. Idempotent: unknown/already-revoked tokens still 204."""
    await services.revoke_refresh_token(body.refresh_token)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
