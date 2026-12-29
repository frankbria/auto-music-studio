"""Free-credit rules: one account per address gets the free credits, a few new accounts per network a day.

Unit tests for the pure pieces (canonical addresses, the throwaway list, the limiter, when the
rules apply), then integration tests against a real local MongoDB through the sign-in routes,
the user service and the monthly reset. Only the outside email service is stood in for, as in
``test_email_signin``.
"""

import hashlib
import hmac
from datetime import datetime, timedelta, timezone

import pytest
from beanie import PydanticObjectId
from starlette.requests import Request

from acemusic.api.auth.tokens import create_access_token
from acemusic.api.main import API_V1_PREFIX, create_app
from acemusic.api.models import CreditTransaction, Job, SignupNetworkCount, User
from acemusic.api.services import credits as credits_service, free_credits, users as user_service
from acemusic.api.settings import ApiSettings
from tests.test_email_signin import (
    START,
    VERIFY,
    _age_codes,
    _client,
    _enabled,
    outbox,  # noqa: F401  (outbox is a fixture)
)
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
            ("musician-shop@yahoo.com", "musician@yahoo.com"),
            ("Musician-Shop@ymail.com", "musician@ymail.com"),
            ("musician-x@yahoo.co.uk", "musician@yahoo.co.uk"),
            # A hyphen is part of the name elsewhere.
            ("jo-smith@example.com", "jo-smith@example.com"),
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


class TestRelay:
    @pytest.mark.parametrize(
        "email",
        [
            "a1b2@simplelogin.com",
            "x.y@aleeas.com",
            "abc123@mozmail.com",
            "me@duck.com",
            "q@user.anonaddy.com",
            "abc123@privaterelay.appleid.com",
        ],
    )
    def test_relay_services_are_relays(self, email):
        assert free_credits.is_relay(email)

    @pytest.mark.parametrize("email", ["me@gmail.com", "me@proton.me", "me@icloud.com"])
    def test_ordinary_providers_are_not(self, email):
        assert not free_credits.is_relay(email)


class TestNetworkOf:
    def test_ipv6_counts_by_its_64(self):
        same = free_credits.network_slot("2001:db8:1:2::5", "x" * 40).key
        assert free_credits.network_slot("2001:db8:1:2:ffff::9", "x" * 40).key == same
        assert free_credits.network_slot("2001:db8:1:3::5", "x" * 40).key != same

    def test_ipv4_counts_by_address(self):
        assert free_credits.network_of("203.0.113.7") == "203.0.113.7"
        assert (
            free_credits.network_slot("203.0.113.8", "x" * 40).key
            != free_credits.network_slot("203.0.113.7", "x" * 40).key
        )


class TestNetworkKey:
    SECRET = "s" * 40

    def test_is_a_keyed_hash_not_the_address(self):
        key = free_credits.network_key("203.0.113.7", "2026-12-27", self.SECRET)
        assert len(key) == 64 and "203.0.113.7" not in key
        # A plain SHA-256 of the address (which anyone could reverse by trying every IPv4) is not what is stored.
        assert key != hashlib.sha256(b"203.0.113.7").hexdigest()

    def test_changes_with_the_day_the_secret_and_the_network(self):
        base = free_credits.network_key("203.0.113.7", "2026-12-27", self.SECRET)
        assert free_credits.network_key("203.0.113.7", "2026-12-28", self.SECRET) != base
        assert free_credits.network_key("203.0.113.7", "2026-12-27", "t" * 40) != base
        assert free_credits.network_key("203.0.113.8", "2026-12-27", self.SECRET) != base

    def test_is_not_the_sign_in_code_hash_for_the_same_input(self):
        # Own label: the same secret keys the sign-in codes, and the two must never collide.
        plain = hmac.new(self.SECRET.encode(), b"203.0.113.7\x002026-12-27", hashlib.sha256).hexdigest()
        assert free_credits.network_key("203.0.113.7", "2026-12-27", self.SECRET) != plain

    def test_refuses_to_run_without_a_secret(self):
        with pytest.raises(RuntimeError):
            free_credits.network_key("203.0.113.7", "2026-12-27", "")

    def test_the_rules_carry_neither_the_secret_nor_the_address(self):
        text = repr(free_credits.SignupRules(slot=free_credits.network_slot("203.0.113.7", self.SECRET)))
        assert self.SECRET not in text and "203.0.113.7" not in text

    def test_a_slot_is_the_day_of_the_request_and_expires_an_hour_after_it(self):
        late = datetime(2027, 3, 4, 23, 59, 59, tzinfo=timezone.utc)
        slot = free_credits.network_slot("203.0.113.7", self.SECRET, late)
        assert slot.key == free_credits.network_key("203.0.113.7", "2027-03-04", self.SECRET)
        assert slot.expire_at == datetime(2027, 3, 5, 1, 0, tzinfo=timezone.utc)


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
        assert rules is not None and rules.slot is not None
        assert rules.slot.key == free_credits.network_slot("198.51.100.9", "x" * 40).key

    def test_skips_the_network_rule_when_no_trusted_proxy_is_configured(self, caplog):
        # Every sign-up arrives from the web app's proxy: counting by its address would refuse everyone.
        app = self._app(free_credit_rules_enabled=True)
        rules = free_credits.rules_for(_request(app, "172.18.0.4"), app.state.settings)
        assert rules is not None and rules.slot is None
        assert "TRUSTED_PROXIES is not set" in caplog.text

    def test_skips_the_network_rule_when_no_client_ip_was_forwarded(self, caplog):
        app = self._app(free_credit_rules_enabled=True, trusted_proxies=["10.0.0.5"])
        rules = free_credits.rules_for(_request(app, "10.0.0.5"), app.state.settings)
        assert rules is not None and rules.slot is None
        assert "per-network limit is skipped" in caplog.text

    def test_skips_the_network_rule_when_no_server_secret_is_set(self, caplog):
        app = self._app(free_credit_rules_enabled=True, trusted_proxies=["10.0.0.5"])
        no_secret = app.state.settings.model_copy(update={"jwt_secret_key": None})
        rules = free_credits.rules_for(_request(app, "10.0.0.5", "198.51.100.9"), no_secret)
        assert rules is not None and rules.slot is None
        assert "JWT_SECRET_KEY is not set" in caplog.text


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

    def test_a_relay_address_is_told_why(self):
        note = free_credits.notice(self._refused(free_credits.RELAY_ADDRESS), self._settings(**_OPEN))
        assert note == (
            "Free credits don't go to accounts on email relay addresses. You can still buy credits or a plan."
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
    async def test_the_first_account_qualifies_and_its_credits_wait_for_its_first_song(self, app, outbox):  # noqa: F811
        assert (await _sign_in(app, outbox, "jo.smith@gmail.com")).status_code == 200
        user = await _account("jo.smith@gmail.com")
        assert user.canonical_email == "josmith@gmail.com"
        assert user.free_credits_withheld is None
        assert user.free_credits_pending is True
        assert user.credits_balance == 0.0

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

    async def test_a_relay_address_signs_up_with_no_free_credits(self, app, outbox):  # noqa: F811
        assert (await _sign_in(app, outbox, "a1b2c3@simplelogin.com")).status_code == 200
        user = await _account("a1b2c3@simplelogin.com")
        assert user.free_credits_withheld == free_credits.RELAY_ADDRESS
        assert user.credits_balance == 0.0

    async def test_throwaway_domains_get_no_code(self, app, outbox):  # noqa: F811
        async with _client(app) as client:
            resp = await client.post(START, json={"email": "someone@mailinator.com"})
        assert resp.status_code == 400
        assert "permanent email address" in resp.json()["detail"]
        assert outbox == []

    async def test_an_existing_account_on_a_throwaway_domain_still_gets_its_code(self, app, outbox):  # noqa: F811
        # Opened while the rules were off, it may have no other way in.
        await make_user("Someone@Mailinator.com")
        resp = await _sign_in(app, outbox, "someone@mailinator.com")
        assert resp.status_code == 200
        assert [m["to"] for m in outbox] == ["someone@mailinator.com"]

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
class TestStoredNetworkCount:
    """The per-network count is stored (#878): it survives a deploy and holds nothing that identifies anyone."""

    async def test_the_count_survives_a_new_app_instance(self, settings, outbox):  # noqa: F811
        # A deploy recreates the container: the in-memory count started again, the stored one must not.
        for n in range(3):
            await _sign_in(create_app(settings), outbox, f"person{n}@example.com")
        await _sign_in(create_app(settings), outbox, "person3@example.com")
        fourth = await _account("person3@example.com")
        assert fourth.free_credits_withheld == free_credits.NETWORK_LIMIT
        assert fourth.credits_balance == 0.0

    async def test_the_document_holds_only_a_keyed_hash_a_count_and_an_expiry(self, app, outbox):  # noqa: F811
        await _sign_in(app, outbox, "musician@example.com", ip="203.0.113.7")
        docs = await SignupNetworkCount.get_pymongo_collection().find({}).to_list(None)
        assert len(docs) == 1
        doc = docs[0]
        assert set(doc) == {"_id", "key", "count", "expire_at"}
        assert doc["count"] == 1
        stored = repr(doc)
        user = await _account("musician@example.com")
        for revealing in ("203.0.113.7", "musician", str(user.id)):
            assert revealing not in stored

    @staticmethod
    def _future_day() -> datetime:
        # MongoDB's TTL monitor runs on the real clock: a day in the past could be swept mid-test.
        today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        return today + timedelta(days=3)

    @staticmethod
    def _slot(when: datetime | None = None) -> free_credits.NetworkSlot:
        return free_credits.network_slot("203.0.113.7", "s" * 40, when)

    async def test_it_expires_an_hour_after_the_utc_day_ends(self, mongo_db):
        day = self._future_day()
        await free_credits.count_new_account(self._slot(day + timedelta(hours=23, minutes=30)))
        doc = await SignupNetworkCount.get_pymongo_collection().find_one({})
        assert doc["expire_at"].replace(tzinfo=timezone.utc) == day + timedelta(days=1, hours=1)
        indexes = await SignupNetworkCount.get_pymongo_collection().index_information()
        ttl = [i for i in indexes.values() if i.get("expireAfterSeconds") is not None]
        assert [(i["key"], i["expireAfterSeconds"]) for i in ttl] == [([("expire_at", 1)], 0)]

    async def test_each_utc_day_counts_separately(self, mongo_db):
        late = self._future_day() + timedelta(hours=23, minutes=59)
        counts = [await free_credits.count_new_account(self._slot(late)) for _ in range(3)]
        assert counts == [1, 2, 3]
        assert await free_credits.count_new_account(self._slot(late + timedelta(minutes=2))) == 1

    async def test_a_sign_up_that_loses_the_insert_race_gives_its_slot_back(self, mongo_db, monkeypatch):
        # A concurrent first sign-in for the same address saves its account between this attempt's lookup and its
        # insert. The unique index refuses the insert and the existing account is returned: only one was opened.
        existing = await make_user("raced@example.com")
        real_find = user_service._find_by_email
        lookups = []

        async def find_after_the_race(email):
            lookups.append(email)
            return None if len(lookups) == 1 else await real_find(email)

        monkeypatch.setattr(user_service, "_find_by_email", find_after_the_race)
        rules = free_credits.SignupRules(slot=self._slot())
        user = await user_service.get_or_create_email_user("raced@example.com", signup_rules=rules)
        assert user.id == existing.id
        doc = await SignupNetworkCount.get_pymongo_collection().find_one({})
        assert doc["count"] == 0

    async def test_giving_back_a_slot_never_goes_below_zero_or_raises(self, mongo_db):
        await free_credits.release_network_slot(free_credits.SignupRules(slot=self._slot()))  # nothing counted
        assert await SignupNetworkCount.get_pymongo_collection().count_documents({}) == 0
        await free_credits.release_network_slot(None)
        await free_credits.release_network_slot(free_credits.SignupRules(slot=None))

    async def test_a_failed_address_lookup_uses_no_slot(self, mongo_db, monkeypatch):
        async def lookup_fails(*args, **kwargs):
            raise RuntimeError("database read failed")

        monkeypatch.setattr(User, "find_one", lookup_fails)
        with pytest.raises(RuntimeError):
            await free_credits.withheld_reason("someone@example.com", free_credits.SignupRules(slot=self._slot()))
        assert await SignupNetworkCount.get_pymongo_collection().count_documents({}) == 0

    async def test_signing_in_again_adds_nothing_to_the_count(self, app, outbox):  # noqa: F811
        await _sign_in(app, outbox, "person0@example.com")
        outbox.clear()
        await User.get_pymongo_collection().database["signin_codes"].delete_many({})
        await _sign_in(app, outbox, "person0@example.com")
        doc = await SignupNetworkCount.get_pymongo_collection().find_one({})
        assert doc["count"] == 1

    async def test_nothing_is_stored_while_the_network_rule_is_skipped(
        self, mongo_db, mongo_settings, outbox  # noqa: F811
    ):
        # No trusted proxy configured: the rule is skipped, so there is no network to count.
        app = create_app(_enabled(mongo_settings).model_copy(update={"free_credit_rules_enabled": True}))
        await _sign_in(app, outbox, "musician@example.com")
        assert await SignupNetworkCount.get_pymongo_collection().count_documents({}) == 0


@pytest.mark.integration
class TestRulesOff:
    async def test_nothing_is_withheld_or_refused(self, mongo_db, mongo_settings, outbox):  # noqa: F811
        app = create_app(_enabled(mongo_settings))
        await _sign_in(app, outbox, "musician@example.com")
        await _sign_in(app, outbox, "musician+x@example.com")
        for n in range(4):
            await _sign_in(app, outbox, f"person{n}@example.com")
        assert await User.find(User.free_credits_withheld != None).count() == 0  # noqa: E711
        assert await SignupNetworkCount.get_pymongo_collection().count_documents({}) == 0
        # The canonical form is stored anyway, so turning the rules on later sees these accounts.
        assert (await _account("musician+x@example.com")).canonical_email == "musician@example.com"
        async with _client(app) as client:
            assert (await client.post(START, json={"email": "someone@mailinator.com"})).status_code == 200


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


# ---------------------------------------------------------------------------
# The free credits arrive with the first billed creation, under a site-wide daily ceiling
# ---------------------------------------------------------------------------


class _Job:
    id = "job-under-test"


async def _create():
    return _Job()


async def _charge(user: User) -> None:
    await credits_service.charge_and_create(user_id=user.id, cost=1.0, action_type="generation", create=_create)


@pytest.fixture
def ceiling():
    """Sets the daily ceiling for one test and puts the default back after it."""

    def set_to(cap: int) -> None:
        free_credits.configure(ApiSettings(_env_file=None, free_credit_daily_cap=cap))

    yield set_to
    free_credits.configure(ApiSettings(_env_file=None))


async def _pending(email: str, **fields) -> User:
    return await make_user(email, **{"credits_balance": 0.0, "free_credits_pending": True, **fields})


@pytest.mark.integration
class TestFirstSongGrant:
    async def test_the_first_song_grants_the_free_credits_and_pays_for_itself(self, mongo_db, ceiling):
        ceiling(200)
        user = await _pending("first-song@example.com")

        await _charge(user)

        after = await User.get(user.id)
        assert after.credits_balance == 9.0
        assert after.free_credits_pending is False
        assert after.last_active_at is not None
        rows = await CreditTransaction.find(CreditTransaction.user_id == user.id).sort("+created_at").to_list()
        assert [(row.action_type, row.amount) for row in rows] == [("free_grant", 10.0), ("generation", -1.0)]

    async def test_past_the_ceiling_the_credits_arrive_tomorrow(self, mongo_db, ceiling):
        ceiling(1)
        await _charge(await _pending("early@example.com"))
        late = await _pending("late@example.com")

        with pytest.raises(credits_service.FreeCreditsTomorrowError):
            await _charge(late)

        after = await User.get(late.id)
        assert after.free_credits_pending is True
        assert after.credits_balance == 0.0
        assert after.free_credits_deferred_at is not None
        assert free_credits.notice(after, ApiSettings(_env_file=None)) == free_credits.DEFERRED_NOTICE

    async def test_the_next_day_the_first_song_gets_them(self, mongo_db, ceiling):
        ceiling(1)
        await _charge(await _pending("early2@example.com"))
        yesterday = datetime.now(timezone.utc) - timedelta(days=1)
        late = await _pending("late2@example.com", free_credits_deferred_at=yesterday)
        await SignupNetworkCount.get_pymongo_collection().delete_many({"key": {"$regex": "^free-grants:"}})

        await _charge(late)

        after = await User.get(late.id)
        assert after.credits_balance == 9.0
        assert after.free_credits_deferred_at is None

    async def test_past_the_ceiling_bought_credits_still_pay(self, mongo_db, ceiling):
        ceiling(1)
        await _charge(await _pending("early3@example.com"))
        buyer = await _pending("buyer@example.com", purchased_credits=50.0)

        await _charge(buyer)

        after = await User.get(buyer.id)
        assert after.purchased_credits == 49.0
        assert after.free_credits_pending is True

    async def test_a_paid_plan_only_clears_the_mark(self, mongo_db, ceiling):
        ceiling(200)
        user = await _pending("paid-pending@example.com", tier="pro", credits_balance=500.0)

        await _charge(user)

        after = await User.get(user.id)
        assert after.free_credits_pending is False
        assert after.credits_balance == 499.0

    async def test_two_first_songs_at_once_grant_once(self, mongo_db, ceiling):
        import asyncio

        ceiling(200)
        user = await _pending("racing@example.com")

        await asyncio.gather(_charge(user), _charge(user))

        assert (await User.get(user.id)).credits_balance == 8.0
        count = await SignupNetworkCount.get_pymongo_collection().find_one({"key": {"$regex": "^free-grants:"}})
        assert count["count"] == 1


class TestPendingNotice:
    def test_a_pending_free_account_is_told_when_its_credits_come(self):
        user = User.model_construct(subscription_tier="free", free_credits_pending=True, free_credits_deferred_at=None)
        assert free_credits.notice(user, ApiSettings(_env_file=None)) == (
            "Your free credits arrive when you first create something."
        )

    def test_a_deferral_from_an_earlier_day_no_longer_says_tomorrow(self):
        user = User.model_construct(
            subscription_tier="free",
            free_credits_pending=True,
            free_credits_deferred_at=datetime.now(timezone.utc) - timedelta(days=2),
        )
        assert free_credits.notice(user, ApiSettings(_env_file=None)) == (
            "Your free credits arrive when you first create something."
        )


@pytest.mark.integration
class TestRefillNeedsUse:
    async def _due(self, email: str, **fields) -> User:
        now = datetime.now(timezone.utc)
        return await make_user(
            email,
            created_at=now - timedelta(days=100),
            credits_reset_at=now - timedelta(days=40),
            credits_balance=0.0,
            **fields,
        )

    async def test_a_free_account_used_lately_is_refilled(self, mongo_db):
        user = await self._due("used@example.com", last_active_at=datetime.now(timezone.utc) - timedelta(days=5))
        assert (await credits_service.apply_monthly_reset(user)).credits_balance == 10.0

    async def test_a_free_account_unused_for_60_days_is_not(self, mongo_db):
        user = await self._due("dormant@example.com", last_active_at=datetime.now(timezone.utc) - timedelta(days=70))
        assert (await credits_service.apply_monthly_reset(user)).credits_balance == 0.0

    async def test_an_account_still_waiting_for_its_first_free_credits_is_not(self, mongo_db):
        # Used lately, on bought credits, while the daily ceiling held its grant back: the grant comes with its next
        # creation, so a refill now would give it two allocations.
        user = await self._due(
            "waiting@example.com",
            free_credits_pending=True,
            last_active_at=datetime.now(timezone.utc) - timedelta(days=2),
        )
        assert (await credits_service.apply_monthly_reset(user)).credits_balance == 0.0

    async def test_an_older_account_is_judged_by_its_newest_job(self, mongo_db):
        user = await self._due("older@example.com")
        assert (await credits_service.apply_monthly_reset(user)).credits_balance == 0.0
        user = await self._due("older2@example.com")
        await Job(
            user_id=user.id,
            workspace_id=PydanticObjectId(),
            job_type="generation",
            created_at=datetime.now(timezone.utc) - timedelta(days=3),
        ).insert()
        assert (await credits_service.apply_monthly_reset(user)).credits_balance == 10.0

    async def test_a_paid_plan_is_refilled_whatever_its_use(self, mongo_db):
        user = await self._due("paid-dormant@example.com", tier="pro")
        assert (await credits_service.apply_monthly_reset(user)).credits_balance == 500.0


# ---------------------------------------------------------------------------
# One free allowance per browser every 30 days (abuse.md P4)
# ---------------------------------------------------------------------------


async def _sign_in_marked(app, outbox, email, *, marked: bool, ip="203.0.113.7"):  # noqa: F811
    async with _client(app, ip) as client:
        if marked:
            client.cookies.set(free_credits.BROWSER_COOKIE, "1")
        started = await client.post(START, json={"email": email})
        assert started.status_code == 200, started.text
        return await client.post(VERIFY, json={"email": email, "code": outbox[-1]["code"]})


@pytest.mark.integration
class TestOneAllowancePerBrowser:
    async def test_an_account_with_the_free_credits_marks_its_browser_for_30_days(self, app, outbox):  # noqa: F811
        resp = await _sign_in_marked(app, outbox, "first@example.com", marked=False)
        assert resp.status_code == 200
        mark = resp.json()["free_credits_browser_mark"]
        assert 30 * 86400 - 60 < mark <= 30 * 86400

    async def test_a_new_account_in_a_marked_browser_gets_no_free_credits(self, app, outbox):  # noqa: F811
        resp = await _sign_in_marked(app, outbox, "second@example.com", marked=True)
        assert resp.status_code == 200
        user = await _account("second@example.com")
        assert user.free_credits_withheld == free_credits.BROWSER_LIMIT
        assert user.credits_balance == 0.0
        assert resp.json()["free_credits_browser_mark"] is None

    async def test_signing_in_to_an_existing_account_is_unaffected(self, app, outbox):  # noqa: F811
        await _sign_in_marked(app, outbox, "first@example.com", marked=False)
        await _age_codes(60)
        resp = await _sign_in_marked(app, outbox, "first@example.com", marked=True, ip="198.51.100.40")
        assert resp.status_code == 200
        user = await _account("first@example.com")
        # Still entitled: its free credits arrive with its first creation (pending), as before the second sign-in.
        assert user.free_credits_withheld is None
        assert user.free_credits_pending is True


class TestBrowserMarkSeconds:
    def _settings(self, on=True) -> ApiSettings:
        return ApiSettings(_env_file=None, free_credit_rules_enabled=on)

    def _user(self, *, days_old: float, tier="free", withheld=None) -> User:
        return User.model_construct(
            email="u@example.com",
            name="",
            subscription_tier=tier,
            free_credits_withheld=withheld,
            created_at=datetime.now(timezone.utc) - timedelta(days=days_old),
        )

    def test_the_rest_of_the_30_days_after_the_account_opened(self):
        seconds = free_credits.browser_mark_seconds(self._user(days_old=10), self._settings())
        assert 20 * 86400 - 60 < seconds <= 20 * 86400

    def test_an_older_account_marks_nothing(self):
        assert free_credits.browser_mark_seconds(self._user(days_old=31), self._settings()) is None

    def test_an_account_without_the_free_credits_or_on_a_paid_plan_marks_nothing(self):
        settings = self._settings()
        assert free_credits.browser_mark_seconds(self._user(days_old=1, withheld="network_limit"), settings) is None
        assert free_credits.browser_mark_seconds(self._user(days_old=1, tier="pro"), settings) is None

    def test_nothing_while_the_rules_are_off(self):
        assert free_credits.browser_mark_seconds(self._user(days_old=1), self._settings(on=False)) is None

    def test_a_stored_time_without_a_zone_reads_as_utc(self):
        user = self._user(days_old=0)
        user.created_at = user.created_at.replace(tzinfo=None)
        assert free_credits.browser_mark_seconds(user, self._settings()) > 29 * 86400
