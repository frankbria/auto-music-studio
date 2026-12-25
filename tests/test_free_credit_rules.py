"""Free-credit rules: one account per address gets the free credits, a few new accounts per network a day.

Unit tests for the pure pieces (canonical addresses, the throwaway list, the limiter, when the
rules apply), then integration tests against a real local MongoDB through the sign-in routes,
the user service and the monthly reset. Only the outside email service is stood in for, as in
``test_email_signin``.
"""

from datetime import datetime, timedelta, timezone

import pytest
from starlette.requests import Request

from acemusic.api.auth.tokens import create_access_token
from acemusic.api.main import API_V1_PREFIX, create_app
from acemusic.api.models import User
from acemusic.api.services import credits as credits_service, free_credits, users as user_service
from acemusic.api.settings import ApiSettings
from acemusic.api.utils.rate_limit import FixedWindowRateLimiter
from tests.test_email_signin import START, VERIFY, _client, _enabled, outbox  # noqa: F401  (outbox is a fixture)
from tests.users import make_user

BALANCE = f"{API_V1_PREFIX}/credits/balance"


# ---------------------------------------------------------------------------
# Unit: no database
# ---------------------------------------------------------------------------


class TestCanonicalEmail:
    @pytest.mark.parametrize(
        ("given", "canonical"),
        [
            ("  Musician@Example.com ", "musician@example.com"),
            ("musician+songs@example.com", "musician@example.com"),
            ("musician+a+b@example.com", "musician@example.com"),
            ("Jo.Smith@gmail.com", "josmith@gmail.com"),
            ("j.o.smith+x@googlemail.com", "josmith@gmail.com"),
            # Dots matter outside Gmail: they can be different inboxes.
            ("jo.smith@example.com", "jo.smith@example.com"),
            # Nothing left before the tag: keep the address as it was.
            ("+tag@example.com", "+tag@example.com"),
            ("not-an-address", "not-an-address"),
        ],
    )
    def test_addresses_reaching_one_inbox_share_a_form(self, given, canonical):
        assert free_credits.canonical_email(given) == canonical


class TestThrowaway:
    def test_a_listed_domain_and_its_subdomains_are_throwaway(self):
        assert free_credits.is_throwaway("someone@mailinator.com")
        assert free_credits.is_throwaway("someone@Box.Mailinator.COM")

    @pytest.mark.parametrize("email", ["someone@gmail.com", "someone@example.com", "someone@pm.me"])
    def test_ordinary_providers_are_not(self, email):
        assert not free_credits.is_throwaway(email)

    def test_the_list_is_the_pinned_copy(self):
        assert len(free_credits._throwaway_domains()) == 12731


class TestLimiterAllow:
    def test_says_whether_each_hit_is_within_the_limit_and_records_only_those(self):
        limiter = FixedWindowRateLimiter(2, 86400)
        assert [limiter.allow("1.2.3.4") for _ in range(4)] == [True, True, False, False]
        assert limiter.allow("5.6.7.8")


def _request(app, peer: str, forwarded: str | None = None) -> Request:
    headers = [(b"x-forwarded-for", forwarded.encode())] if forwarded else []
    return Request({"type": "http", "app": app, "client": (peer, 50000), "headers": headers})


class TestRulesFor:
    def _app(self, **update):
        return create_app(ApiSettings(_env_file=None, jwt_secret_key="x" * 40, **update))

    def test_none_while_the_rules_are_off(self):
        app = self._app()
        assert free_credits.rules_for(_request(app, "203.0.113.7"), app.state.settings) is None

    def test_keys_on_the_forwarded_client_ip(self):
        app = self._app(free_credit_rules_enabled=True, trusted_proxies=["10.0.0.5"])
        rules = free_credits.rules_for(_request(app, "10.0.0.5", "198.51.100.9"), app.state.settings)
        assert rules is not None and rules.ip_key == "198.51.100.9"

    def test_skips_the_network_rule_when_no_trusted_proxy_is_configured(self, caplog):
        # Every sign-up arrives from the web app's proxy: counting by its address would refuse everyone.
        app = self._app(free_credit_rules_enabled=True)
        rules = free_credits.rules_for(_request(app, "172.18.0.4"), app.state.settings)
        assert rules is not None and rules.ip_key is None
        assert "TRUSTED_PROXIES is not set" in caplog.text

    def test_skips_the_network_rule_when_no_client_ip_was_forwarded(self, caplog):
        app = self._app(free_credit_rules_enabled=True, trusted_proxies=["10.0.0.5"])
        rules = free_credits.rules_for(_request(app, "10.0.0.5"), app.state.settings)
        assert rules is not None and rules.ip_key is None
        assert "per-network limit is skipped" in caplog.text


_OPEN = {
    "stripe_secret_key": "sk_test_not_real",
    "stripe_webhook_secret": "whsec_not_real",
    "stripe_price_id_pro_monthly": "price_not_real",
}


class TestNotice:
    def _settings(self, **update) -> ApiSettings:
        return ApiSettings(_env_file=None, **update)

    def _refused(self, reason=free_credits.ADDRESS_HAS_ACCOUNT, tier="free") -> User:
        return User.model_construct(subscription_tier=tier, free_credits_withheld=reason)

    def test_while_sales_are_open_it_says_credits_can_be_bought(self):
        note = free_credits.notice(self._refused(), self._settings(**_OPEN))
        assert note == (
            "Free credits go to one account per email address, and this address already has one. "
            "You can still buy credits or a plan."
        )

    def test_while_sales_are_paused_it_does_not(self):
        note = free_credits.notice(self._refused(), self._settings(**_OPEN, sales_paused=True))
        assert note == "Free credits go to one account per email address, and this address already has one."
        assert "buy" not in free_credits.notice(
            self._refused(free_credits.NETWORK_LIMIT), self._settings(**_OPEN, sales_paused=True)
        )

    def test_nor_while_billing_is_not_set_up(self):
        assert "buy" not in free_credits.notice(self._refused(), self._settings())

    def test_only_a_free_plan_account_that_was_refused_the_credits_gets_one(self):
        settings = self._settings(**_OPEN)
        assert free_credits.notice(self._refused(tier="pro"), settings) is None
        assert free_credits.notice(self._refused(reason=None), settings) is None


# ---------------------------------------------------------------------------
# Integration: real MongoDB
# ---------------------------------------------------------------------------


def _rules_on(base: ApiSettings) -> ApiSettings:
    # A proxy is configured, as in production; the test clients connect directly, so each keys on its own IP.
    return _enabled(base).model_copy(update={"free_credit_rules_enabled": True, "trusted_proxies": ["10.9.9.9"]})


@pytest.fixture
def settings(mongo_db, mongo_settings) -> ApiSettings:
    return _rules_on(mongo_settings)


@pytest.fixture
async def app(settings):
    return create_app(settings)


async def _sign_in(app, outbox, email, ip="203.0.113.7"):  # noqa: F811
    async with _client(app, ip) as client:
        started = await client.post(START, json={"email": email})
        assert started.status_code == 200, started.text
        return await client.post(VERIFY, json={"email": email, "code": outbox[-1]["code"]})


async def _account(email: str) -> User:
    user = await User.find_one(User.email == email)
    assert user is not None
    return user


@pytest.mark.integration
class TestEmailSignup:
    async def test_the_first_account_gets_the_free_credits(self, app, outbox):  # noqa: F811
        assert (await _sign_in(app, outbox, "jo.smith@gmail.com")).status_code == 200
        user = await _account("jo.smith@gmail.com")
        assert user.canonical_email == "josmith@gmail.com"
        assert user.free_credits_withheld is None
        assert user.credits_balance == 10.0

    async def test_another_form_of_the_same_inbox_signs_in_with_no_free_credits(self, app, outbox):  # noqa: F811
        await _sign_in(app, outbox, "jo.smith@gmail.com")
        resp = await _sign_in(app, outbox, "josmith+more@gmail.com", ip="198.51.100.20")
        assert resp.status_code == 200
        second = await _account("josmith+more@gmail.com")
        assert second.free_credits_withheld == free_credits.ADDRESS_HAS_ACCOUNT
        assert second.credits_balance == 0.0

    async def test_an_older_account_without_a_stored_form_still_counts(self, app, outbox):  # noqa: F811
        await make_user("musician@example.com")
        await User.get_pymongo_collection().update_many({}, {"$unset": {"canonical_email": ""}})
        await _sign_in(app, outbox, "musician+2@example.com")
        assert (await _account("musician+2@example.com")).free_credits_withheld == free_credits.ADDRESS_HAS_ACCOUNT

    async def test_three_new_accounts_a_day_per_network_get_the_free_credits(self, app, outbox):  # noqa: F811
        for n in range(4):
            assert (await _sign_in(app, outbox, f"person{n}@example.com")).status_code == 200
        reasons = [(await _account(f"person{n}@example.com")).free_credits_withheld for n in range(4)]
        assert reasons == [None, None, None, free_credits.NETWORK_LIMIT]
        assert (await _sign_in(app, outbox, "person4@example.com", ip="198.51.100.30")).status_code == 200
        assert (await _account("person4@example.com")).free_credits_withheld is None

    async def test_signing_in_to_an_existing_account_does_not_count(self, app, outbox):  # noqa: F811
        await _sign_in(app, outbox, "person0@example.com")
        for _ in range(4):
            outbox.clear()
            await User.get_pymongo_collection().database["signin_codes"].delete_many({})
            assert (await _sign_in(app, outbox, "person0@example.com")).status_code == 200
        await _sign_in(app, outbox, "person1@example.com")
        assert (await _account("person1@example.com")).free_credits_withheld is None
        assert await User.find_all().count() == 2

    async def test_throwaway_domains_get_no_code(self, app, outbox):  # noqa: F811
        async with _client(app) as client:
            resp = await client.post(START, json={"email": "someone@mailinator.com"})
        assert resp.status_code == 400
        assert "permanent email address" in resp.json()["detail"]
        assert outbox == []

    async def test_the_balance_explains_missing_credits(self, app, outbox, settings):  # noqa: F811
        await _sign_in(app, outbox, "musician@example.com")
        await _sign_in(app, outbox, "musician+x@example.com")
        user = await _account("musician+x@example.com")
        token = create_access_token(
            user_id=str(user.id), email=user.email, subscription_tier=user.subscription_tier, settings=settings
        )
        async with _client(app) as client:
            body = (await client.get(BALANCE, headers={"Authorization": f"Bearer {token}"})).json()
        assert body["balance"] == 0
        assert "already has one" in body["notice"]
        # The test settings have no billing set up, so sales aren't open: no word of buying.
        assert "buy" not in body["notice"]


@pytest.mark.integration
class TestRulesOff:
    async def test_nothing_is_withheld_or_refused(self, mongo_db, mongo_settings, outbox):  # noqa: F811
        app = create_app(_enabled(mongo_settings))
        await _sign_in(app, outbox, "musician@example.com")
        await _sign_in(app, outbox, "musician+x@example.com")
        for n in range(4):
            await _sign_in(app, outbox, f"person{n}@example.com")
        assert await User.find(User.free_credits_withheld != None).count() == 0  # noqa: E711
        # The canonical form is stored anyway, so turning the rules on later sees these accounts.
        assert (await _account("musician+x@example.com")).canonical_email == "musician@example.com"
        async with _client(app) as client:
            assert (await client.post(START, json={"email": "someone@mailinator.com"})).status_code == 200


@pytest.mark.integration
class TestOAuthSignup:
    async def test_a_provider_signup_follows_the_same_rule(self, app, mongo_db):
        await make_user("jo.smith@gmail.com")
        rules = free_credits.SignupRules(ip_key="203.0.113.7", ip_limiter=app.state.new_account_ip_limiter)
        user = await user_service.get_or_create_user(
            email="JoSmith@gmail.com", provider="discord", oauth_id="d-1", name="Jo", signup_rules=rules
        )
        assert user.free_credits_withheld == free_credits.ADDRESS_HAS_ACCOUNT
        assert user.credits_balance == 0.0


@pytest.mark.integration
class TestMonthlyTopUp:
    async def _overdue(self, **fields) -> User:
        now = datetime.now(timezone.utc)
        return await make_user(
            "refused@example.com",
            created_at=now - timedelta(days=70),
            credits_reset_at=now - timedelta(days=40),
            credits_balance=0.0,
            free_credits_withheld=free_credits.ADDRESS_HAS_ACCOUNT,
            **fields,
        )

    async def test_a_refused_free_account_is_not_topped_up(self, mongo_db):
        user = await credits_service.apply_monthly_reset(await self._overdue())
        assert user.credits_balance == 0.0

    async def test_a_paid_plan_still_gets_its_allocation(self, mongo_db):
        user = await credits_service.apply_monthly_reset(await self._overdue(tier="pro"))
        assert user.credits_balance == 500.0
