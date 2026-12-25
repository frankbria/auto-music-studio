"""Multiple OAuth identities per account (#111).

Before this, a second provider reporting an already-registered email was rejected with a
409: correct, but it meant someone with the same address on Google and Discord could only
ever use whichever they signed up with.

Two things these tests pin that are easy to get wrong:

* **Accounts written before this change must still be found.** They have
  ``oauth_provider``/``oauth_id`` and no ``identities`` array, so a lookup that only reads
  the new shape locks every existing user out of their account.
* **Linking is a trust transfer, so it is gated on the provider having verified the
  address.** An unverified collision is still a 409.
"""

import asyncio

import pytest
from pymongo.errors import DuplicateKeyError

from acemusic.api.exceptions import EmailAlreadyRegisteredError
from acemusic.api.models import User
from acemusic.api.services import free_credits, users as user_service
from acemusic.api.utils.rate_limit import FixedWindowRateLimiter


@pytest.fixture(autouse=True)
def _db(mongo_db):
    return mongo_db


async def _login(email: str, provider: str, oauth_id: str, *, verified: bool = True) -> User:
    return await user_service.get_or_create_user(
        email=email, provider=provider, oauth_id=oauth_id, name="Test User", email_verified=verified
    )


@pytest.mark.integration
class TestLinking:
    async def test_a_second_provider_links_onto_the_existing_account(self) -> None:
        first = await _login("shared@example.com", "google", "g-1")

        second = await _login("shared@example.com", "discord", "d-1")

        assert second.id == first.id
        assert {(i.provider, i.oauth_id) for i in second.identities} == {("google", "g-1"), ("discord", "d-1")}
        # Still one account for the address — linking, not duplicating.
        assert len(await User.find(User.email == "shared@example.com").to_list()) == 1

    async def test_either_identity_then_signs_in_to_the_same_account(self) -> None:
        first = await _login("both@example.com", "google", "g-2")
        await _login("both@example.com", "discord", "d-2")

        via_google = await _login("both@example.com", "google", "g-2")
        via_discord = await _login("both@example.com", "discord", "d-2")

        assert via_google.id == first.id
        assert via_discord.id == first.id

    async def test_linking_is_idempotent(self) -> None:
        await _login("idem@example.com", "google", "g-3")
        await _login("idem@example.com", "discord", "d-3")

        again = await _login("idem@example.com", "discord", "d-3")

        assert len(again.identities) == 2

    async def test_the_primary_identity_does_not_move_when_a_second_links(self) -> None:
        # oauth_provider/oauth_id stay pointed at identities[0] — they are the legacy
        # denormalisation the existing partial-unique index is built on, so a link must
        # not repoint them at the newcomer.
        await _login("primary@example.com", "google", "g-4")

        linked = await _login("primary@example.com", "discord", "d-4")

        assert linked.oauth_provider == "google"
        assert linked.oauth_id == "g-4"
        assert linked.identities[0].provider == "google"

    async def test_an_unverified_email_collision_is_still_a_conflict(self) -> None:
        # Linking transfers control of an account, so an unverified assertion must not do
        # it. The callback gates on verification before it ever gets here; this keeps the
        # service honest for every other caller.
        await _login("guard@example.com", "google", "g-5")

        with pytest.raises(EmailAlreadyRegisteredError):
            await _login("guard@example.com", "discord", "d-5", verified=False)

    async def test_a_repeat_login_does_not_clobber_a_concurrently_linked_identity(self) -> None:
        """The profile refresh on every login must not be a whole-document write.

        Beanie's ``save()`` replaces the document from the in-memory model (no state
        management on ``User``), so a login that loaded the account *before* a second
        provider was linked would write the pre-link ``identities`` back and silently
        delete the link. The user simply stops being able to sign in with that provider,
        with no error anywhere.

        Only reachable since this change added a concurrent ``$push`` writer — before it,
        nothing else touched the array.
        """
        first = await _login("clobber@example.com", "google", "g-7")
        # The document as a concurrent request would have loaded it: pre-link.
        stale = await User.get(first.id)

        await _login("clobber@example.com", "discord", "d-7")

        # ...and now that first request finishes, writing its profile refresh back.
        await user_service._refresh_profile(stale, email="clobber@example.com", name="Renamed")

        refreshed = await User.get(first.id)
        assert {(i.provider, i.oauth_id) for i in refreshed.identities} == {("google", "g-7"), ("discord", "d-7")}
        assert refreshed.name == "Renamed"

    async def test_a_billing_write_does_not_clobber_a_concurrently_linked_identity(self) -> None:
        """Same hazard as the login path, in the module with the widest window.

        ``billing.ensure_customer`` holds a ``User`` across a Stripe round-trip — hundreds
        of milliseconds to seconds — and every webhook handler holds one across at least
        one ``await``. A whole-document write from any of them reverts a link made in that
        window. Raised in review after the first fix, which had swept only ``users.py``.
        """
        from acemusic.api.services import billing as billing_service

        first = await _login("billing-race@example.com", "google", "g-8")
        stale = await User.get(first.id)  # as a billing call would be holding it

        await _login("billing-race@example.com", "discord", "d-8")

        await billing_service._persist_user_fields(stale, stripe_customer_id="cus_test123")

        refreshed = await User.get(first.id)
        assert {(i.provider, i.oauth_id) for i in refreshed.identities} == {("google", "g-8"), ("discord", "d-8")}
        assert refreshed.stripe_customer_id == "cus_test123"

    async def test_concurrent_links_of_the_same_identity_converge(self) -> None:
        await _login("race@example.com", "google", "g-6")

        results = await asyncio.gather(*(_login("race@example.com", "discord", "d-6") for _ in range(6)))

        assert len({u.id for u in results}) == 1
        refreshed = await User.get(results[0].id)
        assert len(refreshed.identities) == 2


@pytest.mark.integration
class TestEmailAccounts:
    """Accounts opened by email code have no provider identity; a verified provider links onto them."""

    async def test_a_provider_later_links_onto_an_email_account(self) -> None:
        email_user = await user_service.get_or_create_email_user("coded@example.com")

        linked = await _login("coded@example.com", "google", "g-email-1")

        assert linked.id == email_user.id
        assert [(i.provider, i.oauth_id) for i in linked.identities] == [("google", "g-email-1")]
        assert len(await User.find(User.email == "coded@example.com").to_list()) == 1

    async def test_an_address_matches_whatever_its_case(self) -> None:
        first = await _login("Mixed.Case@Example.com", "google", "g-case-1")

        by_code = await user_service.get_or_create_email_user("mixed.case@example.com")
        by_discord = await _login("mixed.case@example.com", "discord", "d-case-1")

        assert by_code.id == first.id
        assert by_discord.id == first.id
        assert await User.find_all().count() == 1

    async def test_provider_addresses_are_stored_in_lower_case(self) -> None:
        user = await _login("Upper.Case@Example.COM", "google", "g-upper-1")

        assert user.email == "upper.case@example.com"

    async def test_an_account_stored_with_capitals_is_still_found(self) -> None:
        legacy = User(email="Legacy@Example.com", name="Old")
        await legacy.insert()

        by_code = await user_service.get_or_create_email_user("legacy@example.com")
        by_google = await _login("LEGACY@example.com", "google", "g-legacy-1")

        assert by_code.id == legacy.id
        assert by_google.id == legacy.id
        assert await User.find_all().count() == 1

    async def test_unicode_case_folding_never_matches_another_address(self) -> None:
        # MongoDB's case-insensitive match treats the long s (U+017F) as "s".
        other = User(email="\u017fam@example.com", name="Someone else")
        await other.insert()

        mine = await user_service.get_or_create_email_user("sam@example.com")

        assert mine.id != other.id
        assert mine.email == "sam@example.com"

    async def test_the_address_is_matched_whole_not_as_a_pattern(self) -> None:
        await _login("a.b@example.com", "google", "g-dot-1")

        other = await user_service.get_or_create_email_user("axb@example.com")

        assert other.email == "axb@example.com"
        assert await User.find_all().count() == 2


@pytest.mark.integration
class TestLegacyAccounts:
    async def test_an_account_written_before_identities_existed_still_signs_in(self) -> None:
        # Exactly the on-disk shape of a pre-#111 document: no `identities` key at all.
        raw = {
            "email": "legacy@example.com",
            "name": "Legacy",
            "oauth_provider": "google",
            "oauth_id": "g-legacy",
            "subscription_tier": "free",
            "credits_balance": 10.0,
        }
        await User.get_pymongo_collection().insert_one(raw)

        found = await _login("legacy@example.com", "google", "g-legacy")

        assert found.email == "legacy@example.com"
        assert [(i.provider, i.oauth_id) for i in found.identities] == [("google", "g-legacy")]

    async def test_a_legacy_account_gets_its_identities_persisted_not_just_materialised(self) -> None:
        # Materialising on read is not enough: the new index and the linking lookup both
        # query the stored array, so it has to reach the database.
        await User.get_pymongo_collection().insert_one(
            {"email": "backfill@example.com", "name": "B", "oauth_provider": "discord", "oauth_id": "d-legacy"}
        )

        await _login("backfill@example.com", "discord", "d-legacy")

        stored = await User.get_pymongo_collection().find_one({"email": "backfill@example.com"})
        assert stored["identities"] == [{"provider": "discord", "oauth_id": "d-legacy"}] or [
            (i["provider"], i["oauth_id"]) for i in stored["identities"]
        ] == [("discord", "d-legacy")]

    async def test_a_legacy_account_can_be_linked_to_a_second_provider(self) -> None:
        await User.get_pymongo_collection().insert_one(
            {"email": "legacylink@example.com", "name": "L", "oauth_provider": "google", "oauth_id": "g-ll"}
        )

        linked = await _login("legacylink@example.com", "discord", "d-ll")

        assert {(i.provider, i.oauth_id) for i in linked.identities} == {("google", "g-ll"), ("discord", "d-ll")}


@pytest.mark.integration
class TestIdentityUniqueness:
    async def test_one_identity_cannot_be_claimed_by_two_accounts(self) -> None:
        await _login("owner@example.com", "google", "g-unique")

        # A different email arriving with an identity that is already linked elsewhere.
        # The index is the real guard; this asserts it exists and bites.
        with pytest.raises((DuplicateKeyError, EmailAlreadyRegisteredError)):
            other = User(email="thief@example.com", name="T", oauth_provider="google", oauth_id="g-unique")
            await other.insert()


@pytest.mark.integration
class TestFreeCreditRules:
    """A provider sign-up follows the free-credit rules too (the email flows are in test_free_credit_rules)."""

    async def test_another_form_of_an_address_with_an_account_gets_no_free_credits(self) -> None:
        await user_service.get_or_create_user(email="jo.smith@gmail.com", provider="google", oauth_id="g-jo", name="Jo")
        rules = free_credits.SignupRules(ip_key="203.0.113.7", ip_limiter=FixedWindowRateLimiter(3, 86400))
        user = await user_service.get_or_create_user(
            email="JoSmith@gmail.com", provider="discord", oauth_id="d-jo", name="Jo", signup_rules=rules
        )
        assert user.free_credits_withheld == free_credits.ADDRESS_HAS_ACCOUNT
        assert user.credits_balance == 0.0
