"""US-26.1: what each action costs, and what happens when the balance cannot cover it.

Stems, MIDI and remaster shipped **free** — both routers documented them as
"non-generative local CPU work, so no credits are deducted". This story prices them,
so these tests pin the new behaviour *and* the boundaries that keep it fair: a cached
result costs nothing, and a rejected request costs nothing.
"""

import httpx
import pytest
from beanie import PydanticObjectId

from acemusic.api.auth.tokens import create_access_token
from acemusic.api.main import API_V1_PREFIX, create_app
from acemusic.api.models import Clip, CreditTransaction, Job, JobStatus, User
from acemusic.api.services import credits as credits_service
from acemusic.api.services.tiers import PRO
from acemusic.api.settings import ApiSettings
from tests.users import make_user

pytestmark = pytest.mark.integration

BALANCE_URL = f"{API_V1_PREFIX}/credits/balance"


@pytest.fixture
def settings(mongo_db, mongo_settings) -> ApiSettings:
    return mongo_settings.model_copy(
        update={
            "jwt_secret_key": "test-secret-key-at-least-32-bytes-long-xx",
            "job_processor_enabled": False,
        }
    )


@pytest.fixture
async def client(settings):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(settings)), base_url="http://testserver"
    ) as ac:
        yield ac


def _auth(user: User, settings: ApiSettings) -> dict[str, str]:
    token = create_access_token(
        user_id=str(user.id),
        email=user.email,
        subscription_tier=user.subscription_tier,
        settings=settings,
    )
    return {"Authorization": f"Bearer {token}"}


# Pro: this file is about what an action *costs*, and stems/midi/remaster became
# Pro-only in US-26.2. A free user would be refused before the charge, which would
# test the gate instead of the price. The gate is tested in test_tier_enforcement_api.py.


async def _wav_clip(user: User) -> Clip:
    workspace_id = PydanticObjectId()
    clip = Clip(
        user_id=user.id,
        workspace_id=workspace_id,
        file_path=f"{user.id}/{workspace_id}/clips/source.wav",
        format="wav",
        duration=30.0,
    )
    await clip.insert()
    return clip


async def _balance(user: User) -> float:
    return (await User.get(user.id)).credits_balance


async def _give_stems(clip: Clip) -> None:
    for label in ("drums", "bass", "other", "vocals"):
        await Clip(
            user_id=clip.user_id,
            workspace_id=clip.workspace_id,
            file_path=f"{clip.file_path}.{label}.wav",
            format="wav",
            title=label,
            generation_mode="stems",
            parent_clip_ids=[clip.id],
        ).insert()


async def _give_midi(clip: Clip) -> None:
    clip.midi_paths = {label: f"{clip.file_path}.{label}.mid" for label in ("melody", "chords", "drums", "bass")}
    await clip.save()


class TestDawPackCost:
    """The owner's bundle rule (29 Dec 2026): 2, less 1 for each of stems and MIDI the song already has."""

    @pytest.mark.parametrize(
        ("has_stems", "has_midi", "cost"),
        [(False, False, 2.0), (True, False, 1.0), (False, True, 1.0), (True, True, 0.0)],
    )
    def test_cost(self, has_stems, has_midi, cost) -> None:
        assert credits_service.daw_pack_cost(has_stems=has_stems, has_midi=has_midi) == cost

    def test_one_song_never_totals_more_than_two(self) -> None:
        for has_stems in (False, True):
            for has_midi in (False, True):
                bought = credits_service.STEMS_COST * has_stems + credits_service.MIDI_COST * has_midi
                assert bought + credits_service.daw_pack_cost(has_stems=has_stems, has_midi=has_midi) == 2.0


class TestDawExport:
    """The DAW pack (a song's stems and MIDI): 2 credits, less 1 for each of them the song already has."""

    _URL = "export/daw"

    async def test_two_credits_are_charged_and_recorded(self, client, settings) -> None:
        user = await make_user("daw-cost@example.com", tier=PRO, credits_balance=10.0)
        clip = await _wav_clip(user)

        resp = await client.post(f"{API_V1_PREFIX}/clips/{clip.id}/{self._URL}", headers=_auth(user, settings))

        assert resp.status_code == 202, resp.text
        assert await _balance(user) == 8.0
        rows = await CreditTransaction.find(CreditTransaction.job_id == resp.json()["job_id"]).to_list()
        assert [(r.action_type, r.amount) for r in rows] == [("daw_export", -2.0)]

    async def test_with_stems_bought_it_costs_one(self, client, settings) -> None:
        user = await make_user("daw-stems-bought@example.com", tier=PRO, credits_balance=10.0)
        clip = await _wav_clip(user)
        await _give_stems(clip)

        resp = await client.post(f"{API_V1_PREFIX}/clips/{clip.id}/{self._URL}", headers=_auth(user, settings))

        assert resp.status_code == 202, resp.text
        assert await _balance(user) == 9.0
        rows = await CreditTransaction.find(CreditTransaction.job_id == resp.json()["job_id"]).to_list()
        assert [(r.action_type, r.amount) for r in rows] == [("daw_export", -1.0)]

    async def test_with_midi_bought_it_costs_one(self, client, settings) -> None:
        user = await make_user("daw-midi-bought@example.com", tier=PRO, credits_balance=10.0)
        clip = await _wav_clip(user)
        await _give_midi(clip)

        resp = await client.post(f"{API_V1_PREFIX}/clips/{clip.id}/{self._URL}", headers=_auth(user, settings))

        assert resp.status_code == 202, resp.text
        assert await _balance(user) == 9.0

    async def test_with_both_bought_it_is_free(self, client, settings) -> None:
        user = await make_user("daw-both-bought@example.com", tier=PRO, credits_balance=0.0)
        clip = await _wav_clip(user)
        await _give_stems(clip)
        await _give_midi(clip)

        resp = await client.post(f"{API_V1_PREFIX}/clips/{clip.id}/{self._URL}", headers=_auth(user, settings))

        assert resp.status_code == 202, resp.text
        assert await _balance(user) == 0.0
        assert await CreditTransaction.find(CreditTransaction.job_id == resp.json()["job_id"]).count() == 0

    async def test_too_few_credits_is_refused_and_charges_nothing(self, client, settings) -> None:
        user = await make_user("daw-short@example.com", tier=PRO, credits_balance=1.0)
        clip = await _wav_clip(user)

        resp = await client.post(f"{API_V1_PREFIX}/clips/{clip.id}/{self._URL}", headers=_auth(user, settings))

        assert resp.status_code == 402, resp.text
        assert await _balance(user) == 1.0
        assert await Job.find(Job.user_id == user.id).count() == 0

    async def test_a_failed_export_is_refunded(self, client, settings) -> None:
        user = await make_user("daw-refund@example.com", tier=PRO, credits_balance=10.0)
        clip = await _wav_clip(user)
        resp = await client.post(f"{API_V1_PREFIX}/clips/{clip.id}/{self._URL}", headers=_auth(user, settings))
        job = await Job.get(PydanticObjectId(resp.json()["job_id"]))
        job.status = JobStatus.FAILED
        await job.save()

        await credits_service.refund_failed_job(job)

        assert await _balance(user) == 10.0

    @pytest.mark.parametrize(("kept", "balance"), [(1.0, 9.0), (2.0, 8.0), (5.0, 8.0)])
    async def test_a_failed_export_keeps_what_it_delivered(self, client, settings, kept, balance) -> None:
        user = await make_user(f"daw-kept-{kept}@example.com", tier=PRO, credits_balance=10.0)
        clip = await _wav_clip(user)
        resp = await client.post(f"{API_V1_PREFIX}/clips/{clip.id}/{self._URL}", headers=_auth(user, settings))
        job = await Job.get(PydanticObjectId(resp.json()["job_id"]))
        job.status = JobStatus.FAILED
        job.kept_credits = kept
        await job.save()

        await credits_service.refund_failed_job(job)
        await credits_service.refund_failed_job(job)  # a second call pays nothing more

        assert await _balance(user) == balance


class TestAskedTwice:
    """A second request for work already queued or running for the song (a double click) gets that job and pays
    nothing, so one song's stems, MIDI or pack is only ever paid for once."""

    @pytest.mark.parametrize(("op", "first_cost"), [("stems", 1.0), ("midi", 1.0), ("export/daw", 2.0)])
    async def test_the_second_request_gets_the_same_job_for_free(self, client, settings, op, first_cost) -> None:
        user = await make_user(f"twice-{op.replace('/', '-')}@example.com", tier=PRO, credits_balance=10.0)
        clip = await _wav_clip(user)
        url = f"{API_V1_PREFIX}/clips/{clip.id}/{op}"

        first = await client.post(url, headers=_auth(user, settings))
        second = await client.post(url, headers=_auth(user, settings))

        assert first.status_code == second.status_code == 202, (first.text, second.text)
        assert second.json()["job_id"] == first.json()["job_id"]
        assert await _balance(user) == 10.0 - first_cost
        rows = await CreditTransaction.find(CreditTransaction.job_id == first.json()["job_id"]).to_list()
        assert [r.amount for r in rows] == [-first_cost]

    async def test_a_finished_pack_does_not_block_a_new_one(self, client, settings) -> None:
        user = await make_user("twice-after-done@example.com", tier=PRO, credits_balance=10.0)
        clip = await _wav_clip(user)
        url = f"{API_V1_PREFIX}/clips/{clip.id}/export/daw"
        first = await client.post(url, headers=_auth(user, settings))
        await (await Job.get(PydanticObjectId(first.json()["job_id"]))).set({Job.status: JobStatus.FAILED})

        second = await client.post(url, headers=_auth(user, settings))

        assert second.json()["job_id"] != first.json()["job_id"]

    async def test_a_job_queued_between_the_looks_returns_the_charge(self, settings) -> None:
        user = await make_user("twice-race@example.com", tier=PRO, credits_balance=10.0)
        other = Job(user_id=user.id, workspace_id=PydanticObjectId(), job_type="daw_export", input_params={})
        looks = []

        async def existing():
            looks.append(1)
            return None if len(looks) == 1 else other  # nothing at first; queued by then on the second look

        async def create():
            raise AssertionError("must not make a second job")

        job = await credits_service.charge_and_create(
            user_id=user.id, cost=2.0, action_type="daw_export", create=create, existing=existing
        )

        assert job is other
        assert await _balance(user) == 10.0
        assert await CreditTransaction.find(CreditTransaction.user_id == user.id).count() == 0


class TestNewlyPricedActions:
    """These three used to be free. Changing that is the point of the story."""

    @pytest.mark.parametrize(
        "op,body,cost",
        [
            ("stems", None, 1.0),
            ("midi", None, 1.0),
            ("remaster", {"target_lufs": -14.0}, 0.5),
        ],
    )
    async def test_the_documented_cost_is_deducted(self, client, settings, op, body, cost) -> None:
        user = await make_user(f"{op}-cost@example.com", tier=PRO, credits_balance=10.0)
        clip = await _wav_clip(user)

        resp = await client.post(
            f"{API_V1_PREFIX}/clips/{clip.id}/{op}",
            json=body,
            headers=_auth(user, settings),
        )

        assert resp.status_code == 202, resp.text
        assert await _balance(user) == 10.0 - cost

    @pytest.mark.parametrize(
        "op,body,action_type",
        [
            ("stems", None, "stems"),
            ("midi", None, "midi"),
            ("remaster", {"target_lufs": -14.0}, "remaster"),
        ],
    )
    async def test_the_charge_lands_in_the_history(self, client, settings, op, body, action_type) -> None:
        # A balance that drops with no row to explain it is the complaint this avoids.
        user = await make_user(f"{op}-ledger@example.com", tier=PRO, credits_balance=10.0)
        clip = await _wav_clip(user)

        resp = await client.post(
            f"{API_V1_PREFIX}/clips/{clip.id}/{op}",
            json=body,
            headers=_auth(user, settings),
        )
        job_id = resp.json()["job_id"]

        rows = await CreditTransaction.find(CreditTransaction.job_id == job_id).to_list()
        assert [r.action_type for r in rows] == [action_type]
        assert rows[0].amount < 0

    @pytest.mark.parametrize(
        "op,body",
        [("stems", None), ("midi", None), ("remaster", {"target_lufs": -14.0})],
    )
    async def test_an_empty_balance_is_refused_and_charges_nothing(self, client, settings, op, body) -> None:
        user = await make_user(f"{op}-broke@example.com", tier=PRO, credits_balance=0.0)
        clip = await _wav_clip(user)

        resp = await client.post(
            f"{API_V1_PREFIX}/clips/{clip.id}/{op}",
            json=body,
            headers=_auth(user, settings),
        )

        assert resp.status_code == 402, resp.text
        assert await _balance(user) == 0.0
        assert await Job.find(Job.user_id == user.id).count() == 0, "a job was queued without payment"

    @pytest.mark.parametrize("op", ["stems", "midi"])
    async def test_a_rejected_request_costs_nothing(self, client, settings, op) -> None:
        # A format the job can't read is rejected before the charge, so a request
        # that could never run is free — the ordering that makes pricing these fair.
        user = await make_user(f"{op}-aac@example.com", tier=PRO, credits_balance=10.0)
        workspace_id = PydanticObjectId()
        clip = Clip(
            user_id=user.id,
            workspace_id=workspace_id,
            file_path=f"{user.id}/{workspace_id}/clips/source.aac",
            format="aac",
            duration=30.0,
        )
        await clip.insert()

        resp = await client.post(f"{API_V1_PREFIX}/clips/{clip.id}/{op}", headers=_auth(user, settings))

        assert resp.status_code == 422, resp.text
        assert await _balance(user) == 10.0

    async def test_cached_stems_are_free(self, client, settings) -> None:
        # The credit buys the separation, not the lookup. Without this, polling the
        # endpoint would bill on every call.
        from acemusic.stems_client import STEM_LABELS

        user = await make_user("stems-cached@example.com", tier=PRO, credits_balance=10.0)
        clip = await _wav_clip(user)
        for label in STEM_LABELS:
            stem = Clip(
                user_id=user.id,
                workspace_id=clip.workspace_id,
                file_path=f"{user.id}/{clip.workspace_id}/clips/{label}.wav",
                format="wav",
                title=label,
                parent_clip_ids=[clip.id],
                generation_mode="stems",
            )
            await stem.insert()

        resp = await client.post(f"{API_V1_PREFIX}/clips/{clip.id}/stems", headers=_auth(user, settings))

        assert resp.status_code == 200, resp.text
        assert await _balance(user) == 10.0

    async def test_cached_midi_is_free(self, client, settings) -> None:
        user = await make_user("midi-cached@example.com", tier=PRO, credits_balance=10.0)
        clip = await _wav_clip(user)
        clip.midi_paths = {"melody": f"{user.id}/midi/melody.mid"}
        await clip.save()

        resp = await client.post(f"{API_V1_PREFIX}/clips/{clip.id}/midi", headers=_auth(user, settings))

        assert resp.status_code == 200, resp.text
        assert await _balance(user) == 10.0


class TestStillFreeActions:
    """Crop and speed were free before this story and stay free."""

    @pytest.mark.parametrize(
        "op,body",
        [
            ("crop", {"start": "0s", "end": "10s"}),
            ("speed", {"multiplier": 1.5}),
        ],
    )
    async def test_local_edits_remain_free(self, client, settings, op, body) -> None:
        user = await make_user(f"{op}-free@example.com", tier=PRO, credits_balance=10.0)
        clip = await _wav_clip(user)

        resp = await client.post(
            f"{API_V1_PREFIX}/clips/{clip.id}/{op}",
            json=body,
            headers=_auth(user, settings),
        )

        assert resp.status_code == 202, resp.text
        assert await _balance(user) == 10.0

    async def test_a_free_edit_writes_no_ledger_row(self, client, settings) -> None:
        user = await make_user("crop-noledger@example.com", tier=PRO, credits_balance=10.0)
        clip = await _wav_clip(user)

        resp = await client.post(
            f"{API_V1_PREFIX}/clips/{clip.id}/crop",
            json={"start": "0s", "end": "10s"},
            headers=_auth(user, settings),
        )

        rows = await CreditTransaction.find(CreditTransaction.job_id == resp.json()["job_id"]).to_list()
        assert rows == []


class TestInsufficientCreditsResponse:
    async def test_the_402_says_what_is_needed_and_where_to_go(self, client, settings) -> None:
        user = await make_user("402-shape@example.com", tier=PRO, credits_balance=0.0)
        clip = await _wav_clip(user)

        resp = await client.post(f"{API_V1_PREFIX}/clips/{clip.id}/stems", headers=_auth(user, settings))

        assert resp.status_code == 402
        detail = resp.json()["detail"]
        assert detail["error"] == "insufficient_credits"
        assert detail["required"] == 1.0
        assert detail["balance"] == 0.0
        # An error that only says "no" leaves the musician stuck.
        assert detail["upgrade_url"] == credits_service.UPGRADE_URL
        assert "credits" in detail["message"]


class TestBalanceEndpoint:
    async def test_it_returns_the_current_balance(self, client, settings) -> None:
        user = await make_user("balance@example.com", tier=PRO, credits_balance=42.5)

        resp = await client.get(BALANCE_URL, headers=_auth(user, settings))

        assert resp.status_code == 200, resp.text
        assert resp.json()["balance"] == 42.5
        assert resp.json()["upgrade_url"] == credits_service.UPGRADE_URL

    async def test_it_reflects_a_deduction_made_after_the_token_was_issued(self, client, settings) -> None:
        # The sidebar shows this on every page, so a stale claim-derived figure would
        # tell the musician they still have credits they have already spent.
        user = await make_user("balance-fresh@example.com", tier=PRO, credits_balance=10.0)
        headers = _auth(user, settings)
        clip = await _wav_clip(user)

        await client.post(f"{API_V1_PREFIX}/clips/{clip.id}/stems", headers=headers)
        resp = await client.get(BALANCE_URL, headers=headers)

        assert resp.json()["balance"] == 9.0

    async def test_it_needs_a_token(self, client) -> None:
        assert (await client.get(BALANCE_URL)).status_code == 401
