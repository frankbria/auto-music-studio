"""Which links bring the people who sign up (services/signup_source) and the admin report on it."""

from datetime import timedelta

import httpx
import pytest
from beanie import PydanticObjectId

from acemusic.api.auth.tokens import create_access_token
from acemusic.api.main import API_V1_PREFIX, create_app
from acemusic.api.models import BillingEvent, Job, JobStatus, SignupSource, User
from acemusic.api.models.common import utcnow
from acemusic.api.services import signup_source
from acemusic.api.settings import ApiSettings
from tests.users import make_user

REPORT = f"{API_V1_PREFIX}/admin/reports/signup-sources"


class TestParse:
    def test_source_medium_and_campaign(self):
        assert signup_source.parse("youtube|paid|launch-dec") == SignupSource(
            source="youtube", medium="paid", campaign="launch-dec"
        )

    def test_medium_and_campaign_are_optional(self):
        assert signup_source.parse("newsletter") == SignupSource(source="newsletter")
        assert signup_source.parse("reddit||spring") == SignupSource(source="reddit", campaign="spring")

    @pytest.mark.parametrize(
        "raw",
        [None, "", "|paid", "YouTube", "you tube", "a|b|c|d", "x" * 65, "ok|<b>", "ok|paid|" + "c" * 65],
    )
    def test_anything_else_is_ignored(self, raw):
        assert signup_source.parse(raw) is None


@pytest.fixture
def settings(mongo_db, mongo_settings) -> ApiSettings:
    return mongo_settings.model_copy(
        update={"jwt_secret_key": "test-secret-key-at-least-32-bytes-long-xx", "job_processor_enabled": False}
    )


@pytest.fixture
async def client(settings):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(settings)), base_url="http://t") as c:
        yield c


def _auth(user, settings) -> dict[str, str]:
    token = create_access_token(
        user_id=str(user.id), email=user.email, subscription_tier=user.subscription_tier, settings=settings
    )
    return {"Authorization": f"Bearer {token}"}


async def _job(user: User, *, job_type: str = "generate", status: JobStatus = JobStatus.COMPLETED) -> None:
    await Job(user_id=user.id, workspace_id=PydanticObjectId(), job_type=job_type, status=status).insert()


async def _paid(user: User, cents: int = 900) -> None:
    await BillingEvent(
        user_id=user.id,
        stripe_event_id=f"evt_{user.id}",
        event_type="invoice.paid",
        status="paid",
        amount_cents=cents,
    ).insert()


@pytest.mark.integration
class TestReport:
    async def test_counts_signups_songs_and_payments_by_source(self, client, settings):
        yt = SignupSource(source="youtube", medium="paid", campaign="launch-dec")
        a = await make_user("a@example.com", signup_source=yt)
        b = await make_user("b@example.com", signup_source=yt)
        c = await make_user("c@example.com", signup_source=yt)
        d = await make_user("d@example.com")
        e = await make_user("e@example.com", topups={"pi_1": {"credits": 50.0}})
        admin = await make_user("admin@example.com", is_admin=True)
        await _job(a)
        await _job(a)
        await _job(b)
        await _paid(a)
        await _job(d)
        await _paid(d, cents=0)
        # No song came out of these: one failed, one still queued, and artwork isn't a song.
        await _job(c, status=JobStatus.FAILED)
        await _job(c, status=JobStatus.QUEUED)
        await _job(c, job_type="artwork")
        await _job(e, status=JobStatus.FAILED)

        resp = await client.get(REPORT, headers=_auth(admin, settings))

        assert resp.status_code == 200
        assert resp.json() == {
            "days": 30,
            # Equal sign-ups sort by source name.
            "rows": [
                # e bought a credit pack and nothing else: it counts as paid.
                {"source": "direct", "medium": None, "campaign": None, "signups": 3, "made_a_song": 1, "paid": 1},
                {
                    "source": "youtube",
                    "medium": "paid",
                    "campaign": "launch-dec",
                    "signups": 3,
                    "made_a_song": 2,
                    "paid": 1,
                },
            ],
        }

    async def test_only_accounts_opened_in_the_window(self, client, settings):
        await make_user(
            "old@example.com", signup_source=SignupSource(source="old"), created_at=utcnow() - timedelta(days=40)
        )
        admin = await make_user("admin@example.com", is_admin=True)

        rows = (await client.get(REPORT, params={"days": 30}, headers=_auth(admin, settings))).json()["rows"]

        assert [r["source"] for r in rows] == ["direct"]

    async def test_admins_only(self, client, settings):
        user = await make_user("someone@example.com")

        assert (await client.get(REPORT, headers=_auth(user, settings))).status_code == 403
