"""Email sign-in by one-time code.

Two layers, like the rest of the auth tests:

* unit tests for the pure pieces (address normalisation, the code and its keyed hash,
  the Resend request), which need no database;
* integration tests of ``/api/v1/auth/email/start`` and ``/verify`` against a real local
  MongoDB through the ``mongo_db`` fixture, driven over ``httpx.ASGITransport``.

The only thing stood in for is the outside email service, ``email_code.send_code_email``,
the same way ``test_auth_routes`` stands in for the OAuth providers. The stand-in records
each code "sent", which is how a test reads the code it then enters.
"""

import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from acemusic.api.auth import email_code, oauth
from acemusic.api.main import API_V1_PREFIX, create_app
from acemusic.api.models import SigninCode, User
from acemusic.api.settings import ApiSettings
from tests.users import make_user

SECRET = "test-secret-key-at-least-32-bytes-long-xx"
START = f"{API_V1_PREFIX}/auth/email/start"
VERIFY = f"{API_V1_PREFIX}/auth/email/verify"


def _enabled(base: ApiSettings) -> ApiSettings:
    return base.model_copy(
        update={
            "jwt_secret_key": SECRET,
            "resend_api_key": "re_test_key_not_real",
            "email_from": "Auto Music Studio <no-reply@example.com>",
            "email_reply_to": "support@example.com",
            # The test client speaks plain HTTP, so a Secure cookie would never come back.
            "oauth_cookie_secure": False,
        }
    )


# ---------------------------------------------------------------------------
# Unit: no database
# ---------------------------------------------------------------------------


class TestPieces:
    def test_addresses_are_trimmed_and_lower_cased(self):
        assert email_code.normalize_email("  Foo.Bar+Tag@Example.COM ") == "foo.bar+tag@example.com"

    def test_codes_are_six_digits_and_keep_leading_zeros(self, monkeypatch):
        monkeypatch.setattr(email_code.secrets, "randbelow", lambda n: 42)
        assert email_code.generate_code() == "000042"
        monkeypatch.undo()
        for _ in range(200):
            code = email_code.generate_code()
            assert len(code) == 6 and code.isdigit()

    def test_the_stored_hash_is_keyed_and_bound_to_the_address(self):
        settings = ApiSettings(_env_file=None, jwt_secret_key=SECRET)
        other_key = ApiSettings(_env_file=None, jwt_secret_key=SECRET + "-other")
        h = email_code.code_hmac("a@example.com", "123456", settings)
        assert "123456" not in h
        assert h == email_code.code_hmac("a@example.com", "123456", settings)
        assert h != email_code.code_hmac("b@example.com", "123456", settings)
        assert h != email_code.code_hmac("a@example.com", "123457", settings)
        assert h != email_code.code_hmac("a@example.com", "123456", other_key)
        assert email_code.hmac_matches(h, email_code.code_hmac("a@example.com", "123456", settings))
        assert not email_code.hmac_matches(h, email_code.code_hmac("a@example.com", "000000", settings))

    def test_the_cookie_nonce_is_stored_only_as_a_hash(self):
        nonce, digest = email_code.new_challenge()
        assert nonce not in digest
        assert email_code.hash_challenge(nonce) == digest


class TestEnabled:
    @pytest.mark.parametrize(
        "update, enabled",
        [
            ({}, False),
            ({"resend_api_key": "k"}, False),
            ({"email_from": "x <a@b.c>"}, False),
            ({"resend_api_key": "k", "email_from": "x <a@b.c>"}, True),
            ({"resend_api_key": "k", "email_from": "x <a@b.c>", "jwt_secret_key": None}, False),
        ],
    )
    def test_needs_the_key_the_sender_and_the_secret(self, update, enabled):
        settings = ApiSettings(_env_file=None, jwt_secret_key=SECRET).model_copy(update=update)
        assert settings.email_signin_enabled is enabled
        assert ("email" in oauth.configured_providers(settings)) is enabled


class TestResendClient:
    async def _send(self, handler, **settings_update):
        settings = _enabled(ApiSettings(_env_file=None)).model_copy(update=settings_update)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await email_code.send_code_email("a@example.com", "123456", "rec-1", settings, client=client)

    async def test_returns_the_whole_accounts_emails_today_when_resend_reports_them(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"id": "email-id"}, headers={"x-resend-daily-quota": "83"})

        assert await self._send(handler) == 83

    @pytest.mark.parametrize("headers", [{}, {"x-resend-daily-quota": "not-a-number"}])
    async def test_returns_none_when_resend_reports_no_daily_figure(self, headers):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"id": "email-id"}, headers=headers)

        assert await self._send(handler) is None

    async def test_sends_one_idempotent_message_from_the_configured_sender(self):
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={"id": "email-id"})

        await self._send(handler)
        (request,) = seen
        assert str(request.url) == "https://api.resend.com/emails"
        assert request.headers["authorization"] == "Bearer re_test_key_not_real"
        assert request.headers["idempotency-key"] == "rec-1"
        body = json.loads(request.content)
        assert body["from"] == "Auto Music Studio <no-reply@example.com>"
        assert body["to"] == ["a@example.com"]
        assert body["reply_to"] == "support@example.com"
        assert "123456" in body["subject"] and "123456" in body["text"]

    @pytest.mark.parametrize("status", [401, 422, 429, 500])
    async def test_a_refusal_is_an_error_that_names_only_the_status(self, status):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status, json={"message": "nope"})

        with pytest.raises(email_code.EmailSendError) as info:
            await self._send(handler)
        message = str(info.value)
        assert str(status) in message
        for secret in ("re_test_key_not_real", "a@example.com", "123456"):
            assert secret not in message

    async def test_a_refused_recipient_is_its_own_error_naming_no_address(self):
        # Resend blocks test domains such as example.com with a 422 validation_error; its message quotes the address.
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                422, json={"statusCode": 422, "name": "validation_error", "message": "Invalid `to`: a@example.com"}
            )

        with pytest.raises(email_code.EmailAddressRejected) as info:
            await self._send(handler)
        assert "422" in str(info.value) and "validation_error" in str(info.value)
        assert "a@example.com" not in str(info.value)

    @pytest.mark.parametrize(
        "status,body",
        [
            (422, {"name": "missing_required_field", "message": "x"}),  # our request, not the address
            (422, {"message": "no name"}),
            (422, "not json"),
            (500, {"name": "validation_error"}),
            (429, {"name": "daily_quota_exceeded"}),
        ],
    )
    async def test_other_refusals_are_not_blamed_on_the_address(self, status, body):
        def handler(request: httpx.Request) -> httpx.Response:
            if isinstance(body, str):
                return httpx.Response(status, text=body)
            return httpx.Response(status, json=body)

        with pytest.raises(email_code.EmailSendError) as info:
            await self._send(handler)
        assert not isinstance(info.value, email_code.EmailAddressRejected)

    async def test_an_unreachable_service_is_an_error_too(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused", request=request)

        with pytest.raises(email_code.EmailSendError):
            await self._send(handler)


# ---------------------------------------------------------------------------
# Integration: real MongoDB
# ---------------------------------------------------------------------------


@pytest.fixture
def outbox(monkeypatch) -> list[dict]:
    """Stand in for the email service: record each send instead of calling Resend."""
    sent: list[dict] = []

    async def fake_send(to, code, idempotency_key, settings, client=None):
        sent.append({"to": to, "code": code, "key": idempotency_key})

    monkeypatch.setattr(email_code, "send_code_email", fake_send)
    return sent


@pytest.fixture
def settings(mongo_db, mongo_settings) -> ApiSettings:
    return _enabled(mongo_settings)


def _client(app, ip: str = "203.0.113.7") -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app, client=(ip, 50000))
    return httpx.AsyncClient(transport=transport, base_url="http://testserver")


@pytest.fixture
async def app(settings):
    return create_app(settings)


@pytest.fixture
async def client(app):
    async with _client(app) as ac:
        yield ac


async def _age_codes(minutes: int) -> None:
    """Move every code back in time, past the per-minute limits, instead of sleeping."""
    await SigninCode.get_pymongo_collection().update_many(
        {},
        {
            "$set": {"created_at": datetime.now(timezone.utc) - timedelta(minutes=minutes)},
            "$inc": {"send_slot": -minutes},
        },
    )


async def _start(client, email="Musician@Example.com"):
    return await client.post(START, json={"email": email})


async def _sign_in(client, outbox, email="Musician@Example.com"):
    assert (await _start(client, email)).status_code == 200
    return await client.post(VERIFY, json={"email": email, "code": outbox[-1]["code"]})


@pytest.mark.integration
class TestHiddenUntilConfigured:
    async def test_without_the_key_nothing_is_stored_or_sent(self, mongo_db, mongo_settings, outbox):
        settings = mongo_settings.model_copy(update={"jwt_secret_key": SECRET, "oauth_cookie_secure": False})
        async with _client(create_app(settings)) as client:
            providers = await client.get(f"{API_V1_PREFIX}/auth/providers")
            start = await _start(client)
            verify = await client.post(VERIFY, json={"email": "musician@example.com", "code": "123456"})
        assert "email" not in providers.json()["providers"]
        assert start.status_code == 503 and verify.status_code == 503
        assert outbox == []
        assert await SigninCode.find_all().count() == 0
        assert "set-cookie" not in start.headers

    async def test_listed_once_configured(self, client):
        response = await client.get(f"{API_V1_PREFIX}/auth/providers")
        assert "email" in response.json()["providers"]


@pytest.mark.integration
class TestStart:
    async def test_sends_a_code_and_stores_only_its_hash(self, client, outbox):
        response = await _start(client)
        assert response.status_code == 200
        assert response.json() == {"expires_in": 600}
        (sent,) = outbox
        assert sent["to"] == "musician@example.com"
        (record,) = await SigninCode.find_all().to_list()
        assert record.email == "musician@example.com"
        assert sent["code"] not in record.code_hmac
        assert record.code_hmac == email_code.code_hmac(
            "musician@example.com", sent["code"], _enabled(ApiSettings(_env_file=None))
        )
        assert sent["key"] == str(record.id)
        cookie = client.cookies.get(email_code.CHALLENGE_COOKIE)
        assert cookie and record.challenge_hash == email_code.hash_challenge(cookie)
        assert cookie not in record.challenge_hash
        set_cookie = response.headers["set-cookie"].lower()
        assert "httponly" in set_cookie and "path=/api/v1/auth" in set_cookie

    async def test_answers_the_same_with_or_without_an_account(self, client, outbox):
        await make_user("known@example.com")
        known = await _start(client, "known@example.com")
        unknown = await _start(client, "nobody@example.com")
        assert known.status_code == unknown.status_code == 200
        assert known.json() == unknown.json()

    async def test_a_new_code_retires_the_old_one(self, client, outbox):
        await _start(client)
        first = outbox[-1]["code"]
        # Age the first code past the 60-second limit rather than sleeping.
        await _age_codes(minutes=2)
        await _start(client)
        second = outbox[-1]["code"]
        if first != second:
            old = await client.post(VERIFY, json={"email": "musician@example.com", "code": first})
            assert old.status_code == 400
        assert (await client.post(VERIFY, json={"email": "musician@example.com", "code": second})).status_code == 200

    async def test_one_code_a_minute_per_address(self, client, outbox):
        assert (await _start(client)).status_code == 200
        again = await _start(client, "MUSICIAN@example.com")
        assert again.status_code == 429
        assert 1 <= int(again.headers["retry-after"]) <= 61
        assert len(outbox) == 1

    async def test_too_soon_in_the_browser_that_asked_says_its_code_still_works(self, client, outbox):
        assert (await _start(client)).status_code == 200
        again = await _start(client)
        assert again.status_code == 429
        assert again.json()["code"] == "code_already_sent"
        assert "Enter it below" in again.json()["detail"]
        assert 1 <= int(again.headers["retry-after"]) <= 61
        # The code it holds still signs in.
        signed_in = await client.post(VERIFY, json={"email": "musician@example.com", "code": outbox[-1]["code"]})
        assert signed_in.status_code == 200

    async def test_too_soon_from_another_browser_is_a_plain_wait(self, app, client, outbox):
        assert (await _start(client)).status_code == 200
        async with _client(app, ip="198.51.100.9") as other:
            blocked = await _start(other)
            assert blocked.status_code == 429
            assert blocked.json()["code"] == "code_not_usable_here"
            other.cookies.set(email_code.CHALLENGE_COOKIE, "someone-elses-nonce")
            assert (await _start(other)).json()["code"] == "code_not_usable_here"

    async def test_too_soon_after_this_browsers_code_was_used_is_a_plain_wait(self, client, outbox):
        assert (await _start(client)).status_code == 200
        nonce = client.cookies.get(email_code.CHALLENGE_COOKIE)
        verified = await client.post(VERIFY, json={"email": "musician@example.com", "code": outbox[-1]["code"]})
        assert verified.status_code == 200
        client.cookies.set(email_code.CHALLENGE_COOKIE, nonce)  # the same cookie, its code now spent
        assert (await _start(client)).json()["code"] == "code_not_usable_here"

    async def test_ten_codes_a_day_per_address(self, client, outbox):
        old = datetime.now(timezone.utc) - timedelta(hours=2)
        for i in range(10):
            await SigninCode(
                email="musician@example.com",
                code_hmac="x",
                challenge_hash="y",
                expires_at=old,
                delete_at=old + timedelta(days=1),
                created_at=old,
                send_slot=i,
            ).insert()
        assert (await _start(client)).status_code == 429
        assert outbox == []

    async def test_ten_sends_an_hour_per_network(self, client, outbox):
        for i in range(10):
            assert (await _start(client, f"user{i}@example.com")).status_code == 200
        blocked = await _start(client, "user10@example.com")
        assert blocked.status_code == 429
        assert blocked.json()["code"] == "rate_limited"  # not a claim about any code
        assert len(outbox) == 10

    async def test_concurrent_requests_send_one_code(self, app, outbox):
        clients = [_client(app, ip=f"198.51.100.{i}") for i in range(5)]
        try:
            responses = await asyncio.gather(*(_start(c) for c in clients))
        finally:
            await asyncio.gather(*(c.aclose() for c in clients))
        assert sorted(r.status_code for r in responses) == [200, 429, 429, 429, 429]
        assert len(outbox) == 1
        assert await SigninCode.find_all().count() == 1

    async def test_another_browser_asking_leaves_this_code_usable(self, app, client, outbox):
        await _start(client)
        mine = outbox[-1]["code"]
        await _age_codes(minutes=2)
        async with _client(app, ip="198.51.100.9") as other:
            assert (await _start(other)).status_code == 200
        response = await client.post(VERIFY, json={"email": "musician@example.com", "code": mine})
        assert response.status_code == 200

    async def test_a_failed_resend_keeps_the_earlier_code(self, client, outbox, monkeypatch):
        await _start(client)
        first = outbox[-1]["code"]
        await _age_codes(minutes=2)

        async def failing_send(to, code, idempotency_key, settings, client=None):
            raise email_code.EmailSendError("email service answered HTTP 429")

        monkeypatch.setattr(email_code, "send_code_email", failing_send)
        assert (await _start(client)).status_code == 503
        response = await client.post(VERIFY, json={"email": "musician@example.com", "code": first})
        assert response.status_code == 200

    async def test_warns_on_the_shared_accounts_total_not_just_this_apps(self, client, monkeypatch, caplog):
        # Auto Author sends from the same Resend account: its emails count towards the free plan's 100 a day.
        async def send_reporting(to, code, idempotency_key, settings, client=None):
            return email_code.DAILY_VOLUME_WARNING

        monkeypatch.setattr(email_code, "send_code_email", send_reporting)
        assert (await _start(client)).status_code == 200
        assert f"shared Resend account: {email_code.DAILY_VOLUME_WARNING}" in caplog.text

    async def test_no_warning_below_the_line(self, client, monkeypatch, caplog):
        async def send_reporting(to, code, idempotency_key, settings, client=None):
            return email_code.DAILY_VOLUME_WARNING - 1

        monkeypatch.setattr(email_code, "send_code_email", send_reporting)
        assert (await _start(client)).status_code == 200
        assert "sent today" not in caplog.text

    async def test_a_failed_send_is_not_kept_or_counted(self, client, monkeypatch):
        async def failing_send(to, code, idempotency_key, settings, client=None):
            raise email_code.EmailSendError("email service answered HTTP 429")

        monkeypatch.setattr(email_code, "send_code_email", failing_send)
        response = await _start(client)
        assert response.status_code == 503
        assert await SigninCode.find_all().count() == 0
        assert "set-cookie" not in response.headers

    async def test_a_refused_address_asks_the_person_to_check_it(self, client, monkeypatch):
        async def refusing_send(to, code, idempotency_key, settings, client=None):
            raise email_code.EmailAddressRejected("email service answered HTTP 422 (validation_error)")

        monkeypatch.setattr(email_code, "send_code_email", refusing_send)
        response = await _start(client)
        assert response.status_code == 400
        assert response.json()["detail"] == "Check the email address and try again."
        assert await SigninCode.find_all().count() == 0
        assert "set-cookie" not in response.headers


@pytest.mark.integration
class TestVerify:
    async def test_a_right_code_opens_a_new_account_with_no_public_name(self, client, outbox):
        response = await _sign_in(client, outbox)
        assert response.status_code == 200
        tokens = response.json()
        assert tokens["access_token"] and tokens["refresh_token"]
        user = await User.find_one(User.email == "musician@example.com")
        assert user is not None
        assert user.name == "" and user.display_name is None
        assert user.identities == [] and user.oauth_provider is None

    async def test_a_code_signs_in_once(self, client, outbox):
        assert (await _sign_in(client, outbox)).status_code == 200
        again = await client.post(VERIFY, json={"email": "musician@example.com", "code": outbox[-1]["code"]})
        assert again.status_code == 400

    async def test_concurrent_right_answers_sign_in_once(self, client, outbox):
        await _start(client)
        code = outbox[-1]["code"]
        responses = await asyncio.gather(
            *(client.post(VERIFY, json={"email": "musician@example.com", "code": code}) for _ in range(4))
        )
        assert sorted(r.status_code for r in responses) == [200, 400, 400, 400]

    async def test_spaces_in_the_code_are_forgiven(self, client, outbox):
        await _start(client)
        code = outbox[-1]["code"]
        spaced = f" {code[:3]} {code[3:]} "
        assert (await client.post(VERIFY, json={"email": "musician@example.com", "code": spaced})).status_code == 200

    async def test_needs_the_browser_that_asked(self, app, client, outbox):
        await _start(client)
        code = outbox[-1]["code"]
        async with _client(app, ip="198.51.100.9") as other:
            no_cookie = await other.post(VERIFY, json={"email": "musician@example.com", "code": code})
            other.cookies.set(email_code.CHALLENGE_COOKIE, "someone-elses-nonce")
            wrong_cookie = await other.post(VERIFY, json={"email": "musician@example.com", "code": code})
        assert no_cookie.status_code == 400 and wrong_cookie.status_code == 400
        # Still usable where it was asked for.
        assert (await client.post(VERIFY, json={"email": "musician@example.com", "code": code})).status_code == 200

    async def test_five_wrong_guesses_retire_the_code(self, client, outbox):
        await _start(client)
        right = outbox[-1]["code"]
        wrong = "000000" if right != "000000" else "111111"
        for _ in range(email_code.MAX_ATTEMPTS):
            response = await client.post(VERIFY, json={"email": "musician@example.com", "code": wrong})
            assert response.status_code == 400
        late = await client.post(VERIFY, json={"email": "musician@example.com", "code": right})
        assert late.status_code == 400
        (record,) = await SigninCode.find_all().to_list()
        assert record.superseded and record.used_at is None

    async def test_an_expired_code_fails(self, client, outbox):
        await _start(client)
        await SigninCode.get_pymongo_collection().update_many(
            {}, {"$set": {"expires_at": datetime.now(timezone.utc) - timedelta(seconds=1)}}
        )
        response = await client.post(VERIFY, json={"email": "musician@example.com", "code": outbox[-1]["code"]})
        assert response.status_code == 400

    async def test_every_failure_reads_the_same(self, app, client, outbox):
        await _start(client)
        right = outbox[-1]["code"]
        wrong = "000000" if right != "000000" else "111111"
        bad_code = await client.post(VERIFY, json={"email": "musician@example.com", "code": wrong})
        bad_address = await client.post(VERIFY, json={"email": "someone@example.com", "code": right})
        not_digits = await client.post(VERIFY, json={"email": "musician@example.com", "code": "abcdef"})
        other_digits = await client.post(VERIFY, json={"email": "musician@example.com", "code": "\u0661" * 6})
        assert other_digits.status_code == 400
        assert bad_code.json() == bad_address.json() == not_digits.json() == other_digits.json()

    async def test_lands_in_an_existing_account_whatever_the_case(self, client, outbox):
        existing = await make_user("Musician@Example.com", name="Ada")
        response = await _sign_in(client, outbox, "musician@EXAMPLE.com")
        assert response.status_code == 200
        assert await User.find_all().count() == 1
        user = await User.get(existing.id)
        assert user.name == "Ada"

    async def test_a_suspended_account_is_refused(self, client, outbox):
        user = await make_user("musician@example.com")
        user.banned_at = datetime.now(timezone.utc)
        await user.save()
        assert (await _sign_in(client, outbox)).status_code == 403

    async def test_thirty_attempts_an_hour_per_network(self, client, outbox):
        await _start(client)
        for _ in range(email_code.IP_VERIFIES_PER_HOUR):
            await client.post(VERIFY, json={"email": "nobody@example.com", "code": "123456"})
        blocked = await client.post(VERIFY, json={"email": "musician@example.com", "code": outbox[-1]["code"]})
        assert blocked.status_code == 429


@pytest.mark.integration
class TestSignupSource:
    async def test_a_new_account_records_the_link_that_brought_it(self, client, outbox):
        assert (await _start(client)).status_code == 200
        resp = await client.post(
            VERIFY,
            json={"email": "Musician@Example.com", "code": outbox[-1]["code"], "source": "youtube|paid|launch-dec"},
        )
        assert resp.status_code == 200

        user = await User.find_one(User.email == "musician@example.com")
        assert user.signup_source.model_dump() == {"source": "youtube", "medium": "paid", "campaign": "launch-dec"}

    async def test_a_malformed_source_is_ignored(self, client, outbox):
        assert (await _start(client)).status_code == 200
        resp = await client.post(
            VERIFY, json={"email": "Musician@Example.com", "code": outbox[-1]["code"], "source": "<b>|x"}
        )
        assert resp.status_code == 200
        assert (await User.find_one(User.email == "musician@example.com")).signup_source is None

    async def test_an_existing_account_keeps_what_it_had(self, client, outbox):
        assert (await _sign_in(client, outbox)).status_code == 200
        await _age_codes(60)
        assert (await _start(client)).status_code == 200
        resp = await client.post(
            VERIFY, json={"email": "Musician@Example.com", "code": outbox[-1]["code"], "source": "youtube|paid"}
        )
        assert resp.status_code == 200

        assert (await User.find_one(User.email == "musician@example.com")).signup_source is None
