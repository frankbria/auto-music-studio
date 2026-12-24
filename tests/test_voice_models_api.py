"""Tests for voice model training (US-25.1, issue #325).

Validation and the auth gate run in CI (no DB); the rest are ``integration`` and
drive the real app with ``httpx.AsyncClient`` over a local MongoDB, mirroring
``tests/test_clips_crud_api.py``.

The thing most worth protecting here is the *order* of validation: the musician
is only charged once every check that can reject the request has passed, so a bad
upload never costs credits.
"""

import asyncio
import io

import httpx
import numpy as np
import pytest
import soundfile as sf
from beanie import PydanticObjectId
from fastapi.testclient import TestClient

from acemusic.api.auth.tokens import create_access_token
from acemusic.api.main import API_V1_PREFIX, create_app
from acemusic.api.models import CreditTransaction, Job, User, VoiceModel, VoiceModelStatus
from acemusic.api.services import credits as credits_service, voice_models as voice_service
from acemusic.api.services.tiers import PRO
from acemusic.api.settings import ApiSettings
from acemusic.storage import get_storage_backend
from tests.users import make_user

TRAIN_URL = f"{API_V1_PREFIX}/voice-models/train"
LIST_URL = f"{API_V1_PREFIX}/voice-models"


def wav(freq: float = 200.0, seconds: float = 2.0, sample_rate: int = 44100, amplitude: float = 0.5) -> bytes:
    """A tone as a real WAV container."""
    t = np.arange(int(sample_rate * seconds)) / sample_rate
    buf = io.BytesIO()
    sf.write(buf, amplitude * np.sin(2 * np.pi * freq * t), sample_rate, format="WAV", subtype="PCM_16")
    return buf.getvalue()


def _files(count: int = 3, **kwargs) -> list[tuple[str, tuple[str, bytes, str]]]:
    # Slightly different tones, as separate takes of one voice would be.
    return [("files", (f"take{i}.wav", wav(freq=200.0 + 10 * i, **kwargs), "audio/wav")) for i in range(count)]


# ---------------------------------------------------------------------------
# Validation — runs in CI (no DB)
# ---------------------------------------------------------------------------


class TestValidation:
    async def _reject(self, files: list[tuple[str, bytes]]) -> str:
        with pytest.raises(voice_service.VoiceModelError) as exc:
            await voice_service.validate_references(files)
        return str(exc.value)

    async def test_three_valid_takes_are_accepted(self) -> None:
        refs = await voice_service.validate_references([("a.wav", wav(200)), ("b.wav", wav(210)), ("c.wav", wav(220))])
        assert len(refs) == 3
        assert all(r.sample_rate == 44100 for r in refs)

    @pytest.mark.parametrize("count", [0, 1, 11, 20])
    async def test_the_file_count_bounds_are_enforced(self, count: int) -> None:
        message = await self._reject([(f"{i}.wav", wav()) for i in range(count)])
        assert "reference files" in message

    async def test_a_file_below_16khz_is_rejected_and_named(self) -> None:
        # AC 2 asks for a *clear* error. "Invalid file" is useless when ten were
        # uploaded, so the message has to identify which one and why.
        message = await self._reject([("good.wav", wav()), ("thin.wav", wav(sample_rate=8000))])
        assert "thin.wav" in message
        assert "8000" in message
        assert "16000" in message

    async def test_a_silent_reference_is_rejected(self) -> None:
        # Otherwise this costs 10 credits and minutes of GPU time to learn nothing.
        message = await self._reject([("good.wav", wav()), ("silent.wav", wav(amplitude=0.0))])
        assert "silent.wav" in message

    async def test_a_body_that_is_not_audio_is_rejected(self) -> None:
        message = await self._reject([("good.wav", wav()), ("notes.wav", b"this is not audio")])
        assert "notes.wav" in message

    async def test_a_very_short_reference_is_rejected(self) -> None:
        message = await self._reject([("good.wav", wav()), ("blip.wav", wav(seconds=0.2))])
        assert "blip.wav" in message

    async def test_an_obvious_odd_one_out_is_rejected(self) -> None:
        # The mistake that actually happens: a drum loop among the vocal takes.
        message = await self._reject([("v1.wav", wav(200)), ("v2.wav", wav(210)), ("drums.wav", wav(9000))])
        assert "drums.wav" in message

    async def test_the_consistency_check_does_not_reject_ordinary_variation(self) -> None:
        # A false reject costs a usable model, which is worse than training on one
        # slightly odd take — so takes an octave apart must still pass.
        refs = await voice_service.validate_references(
            [("low.wav", wav(150)), ("mid.wav", wav(220)), ("high.wav", wav(300))]
        )
        assert len(refs) == 3


# ---------------------------------------------------------------------------
# Auth gate — runs in CI (no DB)
# ---------------------------------------------------------------------------


class TestAuthGate:
    def test_training_without_a_token_is_401(self) -> None:
        client = TestClient(create_app())
        resp = client.post(TRAIN_URL, files=_files(3), data={"name": "My voice"})
        assert resp.status_code == 401

    def test_listing_without_a_token_is_401(self) -> None:
        client = TestClient(create_app())
        assert client.get(LIST_URL).status_code == 401


def test_training_says_coming_soon_while_editing_tools_are_off() -> None:
    # Off by default; refused before the tier check or the upload is looked at, so nothing is charged.
    settings = ApiSettings(
        _env_file=None, jwt_secret_key="test-secret-key-at-least-32-bytes-long-xx", job_processor_enabled=False
    )
    token = create_access_token("64b000000000000000000001", "voice@example.com", "pro", settings)
    client = TestClient(create_app(settings), raise_server_exceptions=False)
    resp = client.post(
        TRAIN_URL, files=_files(3), data={"name": "My voice"}, headers={"Authorization": f"Bearer {token}"}
    )
    assert resp.status_code == 503
    assert resp.json()["detail"] == "Editing tools and custom voices are coming soon. You haven't been charged."


def test_training_costs_the_documented_premium_amount() -> None:
    # The story sets 10; a silent change to this changes what people are charged.
    assert credits_service.get_voice_training_cost("lora") == 75.0
    assert credits_service.get_voice_training_cost("lokr") == 5.0


# ---------------------------------------------------------------------------
# Integration — real MongoDB
# ---------------------------------------------------------------------------


def _async_client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")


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
    async with _async_client(create_app(settings)) as ac:
        yield ac


@pytest.fixture
def local_storage(monkeypatch, tmp_path):
    monkeypatch.setenv("ACEMUSIC_STORAGE_BACKEND", "local")
    monkeypatch.setenv("ACEMUSIC_STORAGE_LOCAL_ROOT", str(tmp_path))
    return tmp_path


def _auth_headers(user, settings: ApiSettings) -> dict[str, str]:
    token = create_access_token(
        user_id=str(user.id),
        email=user.email,
        subscription_tier=user.subscription_tier,
        settings=settings,
    )
    return {"Authorization": f"Bearer {token}"}


# Pro: custom voice models are a Pro capability since US-26.2, and this file tests how
# voice training behaves, not who may ask for it. The refusal is tested in
# test_tier_enforcement_api.py.


@pytest.mark.integration
class TestTraining:
    async def test_three_valid_files_return_a_job_id(self, client, settings, local_storage) -> None:
        user = await make_user("train@example.com", tier=PRO, credits_balance=200.0)

        resp = await client.post(
            TRAIN_URL,
            headers=_auth_headers(user, settings),
            files=_files(3),
            data={"name": "My voice", "description": "warm baritone"},
        )

        assert resp.status_code == 202, resp.text
        body = resp.json()
        assert body["job_id"]
        assert body["voice_model"]["name"] == "My voice"
        assert body["voice_model"]["reference_count"] == 3
        assert body["voice_model"]["status"] == VoiceModelStatus.QUEUED.value
        assert body["credits_charged"] == 75.0

        # The job really exists and is claimable by a worker.
        job = await Job.get(body["job_id"])
        assert job is not None
        assert job.job_type == "voice_training"
        assert job.input_params["voice_model_id"] == body["voice_model"]["id"]

        # And the references are in storage, all three of them.
        model = await VoiceModel.get(body["voice_model"]["id"])
        assert len(model.reference_paths) == 3
        storage = get_storage_backend()
        for path in model.reference_paths:
            assert len(storage.download(path)) > 0

    async def test_the_lora_price_is_deducted_on_submission(self, client, settings, local_storage) -> None:
        user = await make_user("charged@example.com", tier=PRO, credits_balance=100.0)

        resp = await client.post(
            TRAIN_URL,
            headers=_auth_headers(user, settings),
            files=_files(3),
            data={"name": "Voice"},
        )
        assert resp.status_code == 202, resp.text

        fresh = await User.get(user.id)
        assert fresh.credits_balance == 25.0

    async def test_the_charge_lands_in_the_credit_ledger(self, client, settings, local_storage) -> None:
        # /users/me/credits builds its history from CreditTransaction, so a balance
        # that drops with no usage row is a support ticket waiting to happen.
        user = await make_user("ledger@example.com", tier=PRO, credits_balance=140.0)

        resp = await client.post(
            TRAIN_URL, headers=_auth_headers(user, settings), files=_files(3), data={"name": "Voice"}
        )
        assert resp.status_code == 202, resp.text

        rows = await CreditTransaction.find(CreditTransaction.user_id == user.id).to_list()
        charges = [r for r in rows if r.action_type == "voice_training"]
        assert len(charges) == 1, f"expected one voice_training row, got {[r.action_type for r in rows]}"
        assert charges[0].amount == -75.0
        assert charges[0].balance_after == 65.0

        # And a refund is recorded too, so the ledger reconciles to the balance.
        model = await VoiceModel.get(resp.json()["voice_model"]["id"])
        await voice_service.fail_training(model, "boom")

        rows = await CreditTransaction.find(CreditTransaction.user_id == user.id).to_list()
        refunds = [r for r in rows if r.action_type == "voice_training_refund"]
        assert len(refunds) == 1
        assert refunds[0].amount == 75.0
        assert sum(r.amount for r in rows) == 0.0, "the ledger does not reconcile to a zero net"

    async def test_insufficient_credits_returns_402_and_charges_nothing(self, client, settings, local_storage) -> None:
        user = await make_user("broke@example.com", tier=PRO, credits_balance=3.0)

        resp = await client.post(
            TRAIN_URL,
            headers=_auth_headers(user, settings),
            files=_files(3),
            data={"name": "Voice"},
        )

        assert resp.status_code == 402
        # The same payload every other billed action returns (#493), not a bare string.
        detail = resp.json()["detail"]
        assert detail["error"] == "insufficient_credits"
        assert detail["balance"] == 3.0
        assert detail["required"] == credits_service.get_voice_training_cost("lora")
        fresh = await User.get(user.id)
        assert fresh.credits_balance == 3.0
        assert await VoiceModel.find_all().count() == 0

    async def test_a_rejected_upload_costs_nothing(self, client, settings, local_storage) -> None:
        # The order of validation is the behaviour: an 8kHz file must be refused
        # *before* the balance is touched.
        user = await make_user("rejected@example.com", tier=PRO, credits_balance=50.0)

        resp = await client.post(
            TRAIN_URL,
            headers=_auth_headers(user, settings),
            files=[
                ("files", ("ok.wav", wav(), "audio/wav")),
                ("files", ("thin.wav", wav(sample_rate=8000), "audio/wav")),
            ],
            data={"name": "Voice"},
        )

        assert resp.status_code == 422
        assert "thin.wav" in resp.json()["detail"]

        fresh = await User.get(user.id)
        assert fresh.credits_balance == 50.0, "a rejected upload was charged for"
        assert await VoiceModel.find_all().count() == 0

    @pytest.mark.parametrize("count", [1, 11])
    async def test_wrong_file_counts_are_refused_without_charge(
        self, client, settings, local_storage, count: int
    ) -> None:
        user = await make_user(f"count{count}@example.com", tier=PRO, credits_balance=50.0)

        resp = await client.post(
            TRAIN_URL,
            headers=_auth_headers(user, settings),
            files=_files(count),
            data={"name": "Voice"},
        )

        assert resp.status_code == 422
        fresh = await User.get(user.id)
        assert fresh.credits_balance == 50.0

    async def test_a_failed_run_refunds_what_it_charged(self, client, settings, local_storage) -> None:
        # AC 4's second half, and the easiest thing to get wrong.
        user = await make_user("refund@example.com", tier=PRO, credits_balance=140.0)

        resp = await client.post(
            TRAIN_URL, headers=_auth_headers(user, settings), files=_files(3), data={"name": "Voice"}
        )
        assert resp.status_code == 202
        assert (await User.get(user.id)).credits_balance == 65.0

        model = await VoiceModel.get(resp.json()["voice_model"]["id"])
        await voice_service.fail_training(model, "the GPU fell over")

        fresh = await User.get(user.id)
        assert fresh.credits_balance == 140.0, "a failed training run did not refund"

        failed = await VoiceModel.get(model.id)
        assert failed.status is VoiceModelStatus.FAILED
        assert "GPU" in failed.error
        # A failed model is not usable, whatever else is true of it.
        assert not failed.is_usable

    async def test_a_refund_uses_what_was_charged_not_the_current_price(
        self, client, settings, local_storage, monkeypatch
    ) -> None:
        # If the price changes between charging and failing, the musician gets back
        # what they actually paid.
        user = await make_user("priced@example.com", tier=PRO, credits_balance=100.0)
        resp = await client.post(
            TRAIN_URL, headers=_auth_headers(user, settings), files=_files(3), data={"name": "Voice"}
        )
        assert resp.status_code == 202

        monkeypatch.setitem(credits_service._VOICE_TRAINING_COSTS, "lora", 999.0)

        model = await VoiceModel.get(resp.json()["voice_model"]["id"])
        await voice_service.fail_training(model, "boom")

        fresh = await User.get(user.id)
        assert fresh.credits_balance == 100.0, "the refund used the new price, not the charged one"

    async def test_a_model_needs_weights_to_count_as_usable(self, client, settings, local_storage) -> None:
        # "Job completed" and "voice is usable" are different claims.
        user = await make_user("usable@example.com", tier=PRO, credits_balance=200.0)
        resp = await client.post(
            TRAIN_URL, headers=_auth_headers(user, settings), files=_files(3), data={"name": "Voice"}
        )
        model = await VoiceModel.get(resp.json()["voice_model"]["id"])

        model.status = VoiceModelStatus.READY
        await model.save()
        assert not (await VoiceModel.get(model.id)).is_usable, "ready with no weights read as usable"

        model.weights_path = "somewhere/lora.safetensors"
        await model.save()
        assert (await VoiceModel.get(model.id)).is_usable


@pytest.mark.integration
class TestLibraryScoping:
    async def test_a_user_only_sees_their_own_models(self, client, settings, local_storage) -> None:
        mine = await make_user("mine@example.com", tier=PRO, credits_balance=200.0)
        theirs = await make_user("theirs@example.com", tier=PRO, credits_balance=200.0)

        for user, name in ((mine, "Mine"), (theirs, "Theirs")):
            resp = await client.post(
                TRAIN_URL, headers=_auth_headers(user, settings), files=_files(3), data={"name": name}
            )
            assert resp.status_code == 202, resp.text

        listed = await client.get(LIST_URL, headers=_auth_headers(mine, settings))
        assert listed.status_code == 200
        assert [m["name"] for m in listed.json()] == ["Mine"]

    async def test_another_users_model_cannot_be_fetched_by_id(self, client, settings, local_storage) -> None:
        owner = await make_user("owner2@example.com", tier=PRO, credits_balance=200.0)
        intruder = await make_user("intruder2@example.com", tier=PRO, credits_balance=200.0)

        resp = await client.post(
            TRAIN_URL, headers=_auth_headers(owner, settings), files=_files(3), data={"name": "Private"}
        )
        model_id = resp.json()["voice_model"]["id"]

        assert await voice_service.find_owned_model(model_id, str(owner.id)) is not None
        assert await voice_service.find_owned_model(model_id, str(intruder.id)) is None

    async def test_a_malformed_id_is_not_found_rather_than_an_error(self, client, settings) -> None:
        user = await make_user("malformed@example.com", tier=PRO, credits_balance=200.0)
        assert await voice_service.find_owned_model("not-an-object-id", str(user.id)) is None


# ---------------------------------------------------------------------------
# The training worker — real MongoDB, stubbed ACE-Step
# ---------------------------------------------------------------------------


def _acestep_stub(
    *, training_error: str | None = None, exports: bool = True, ever_starts: bool = True, samples: int = 3
):
    """A stand-in for ACE-Step's real training API.

    The shapes here are ACE-Step's own, taken from its request models and a live
    probe of the running server -- **not** invented. Training reports a *boolean*
    ``is_training`` alongside a human ``status`` string ("Idle"), not a
    "completed"/"failed" word; an earlier version of this stub guessed the latter
    and the worker was written to match the guess, so both agreed and both were
    wrong.

    The status sequence is: not started -> training -> finished.
    """
    calls = {"status": 0, "labelled": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path

        if path.endswith("/dataset/scan"):
            assert "audio_dir" in request.read().decode(), "scan needs an audio_dir"
            return httpx.Response(
                200,
                json={"data": {"num_samples": 3, "samples": [{"index": i, "labeled": False} for i in range(3)]}},
            )

        if "/dataset/sample/" in path:
            # Labelling is not optional: preprocessing skips unlabelled samples and
            # returns "No labeled samples to preprocess".
            assert "sample_idx" in request.read().decode(), "labelling needs a sample_idx"
            calls["labelled"] += 1
            return httpx.Response(200, json={"data": {"message": "updated"}})

        if path.endswith("/dataset/preprocess_async"):
            assert calls["labelled"] == 3, "preprocess ran before every sample was labelled"
            assert "output_dir" in request.read().decode(), "preprocess needs an output_dir"
            return httpx.Response(200, json={"data": {"task_id": "ds-1"}})

        if "/dataset/preprocess_status" in path:
            return httpx.Response(200, json={"data": {"status": "completed", "current": 3, "total": 3}})

        if path.endswith("/training/start"):
            body = request.read().decode()
            assert "tensor_dir" in body, "training/start needs a tensor_dir"
            assert "lora_output_dir" in body, "training/start needs a lora_output_dir"
            return httpx.Response(200, json={"data": {"started": True}})

        if path.endswith("/training/start_lokr"):
            # ACE-Step's StartLoKRTrainingRequest names the directory output_dir, not lora_output_dir (#694).
            body = request.read().decode()
            assert "tensor_dir" in body and '"output_dir"' in body, "start_lokr needs tensor_dir and output_dir"
            assert "lora_output_dir" not in body, "start_lokr has no lora_output_dir"
            return httpx.Response(200, json={"data": {"started": True}})

        if path.endswith("/training/status"):
            calls["status"] += 1
            if training_error:
                return httpx.Response(200, json={"data": {"is_training": False, "error": training_error}})
            if not ever_starts:
                return httpx.Response(200, json={"data": {"is_training": False, "status": "Idle", "error": None}})
            # First poll is mid-run, then it finishes.
            running = calls["status"] < 2
            return httpx.Response(
                200,
                json={
                    "data": {
                        "is_training": running,
                        "status": "Training" if running else "Idle",
                        "current_step": 10 * calls["status"],
                        "current_epoch": 1,
                        "current_loss": 0.42,
                        "estimated_time_remaining": 30.0,
                        "error": None,
                    }
                },
            )

        if path.endswith("/training/export"):
            if not exports:
                return httpx.Response(404, json={"detail": "No trained model found"})
            body = request.read().decode()
            assert "export_path" in body, "export needs an export_path"
            assert "lora_output_dir" in body, "export needs a lora_output_dir"
            return httpx.Response(200, json={"data": {"export_path": "demo/voice.safetensors"}})

        return httpx.Response(404, json={"error": f"unexpected {path}"})

    return httpx.MockTransport(handler)


@pytest.mark.integration
class TestTrainingWorker:
    async def _queued(self, client, settings, user, method=None):
        data = {"name": "Voice"} | ({"method": method} if method else {})
        resp = await client.post(TRAIN_URL, headers=_auth_headers(user, settings), files=_files(3), data=data)
        assert resp.status_code == 202, resp.text
        body = resp.json()
        return await VoiceModel.get(body["voice_model"]["id"]), await Job.get(body["job_id"])

    async def _run(self, job, monkeypatch, **stub_kwargs):
        from acemusic.api.tasks import voice_training

        transport = _acestep_stub(**stub_kwargs)
        original = httpx.AsyncClient

        def patched(*args, **kwargs):
            kwargs["transport"] = transport
            return original(*args, **kwargs)

        monkeypatch.setattr(voice_training.httpx, "AsyncClient", patched)
        return await voice_training.process_voice_training_job(
            job,
            storage=get_storage_backend(),
            base_url="http://acestep.test",
            poll_interval=0.0,
            poll_timeout=5.0,
        )

    async def test_a_successful_run_stores_weights_and_marks_the_voice_ready(
        self, client, settings, local_storage, monkeypatch
    ) -> None:
        user = await make_user("worker-ok@example.com", tier=PRO, credits_balance=140.0)
        model, job = await self._queued(client, settings, user)

        result = await self._run(job, monkeypatch)

        # The export path is a directory; the loadable PEFT adapter is inside it,
        # and pointing /v1/lora/load at the root is rejected. Verified against a
        # real trained model, so this is the path that actually loads.
        assert result["weights_path"] == "demo/voice.safetensors/adapter"
        fresh = await VoiceModel.get(model.id)
        assert fresh.status is VoiceModelStatus.READY
        assert fresh.is_usable, "a completed run did not produce a usable voice"
        # A successful run keeps the charge.
        assert (await User.get(user.id)).credits_balance == 65.0

    async def test_a_lokr_run_trains_on_its_own_route_and_stores_the_weights_file(
        self, client, settings, local_storage, monkeypatch
    ) -> None:
        """#694: LoKr is five credits, trains through /training/start_lokr, and loads from a single safetensors file."""
        user = await make_user("worker-lokr@example.com", tier=PRO, credits_balance=20.0)
        model, job = await self._queued(client, settings, user, method="lokr")
        assert (await User.get(user.id)).credits_balance == 15.0
        assert job.input_params["method"] == "lokr"

        result = await self._run(job, monkeypatch)

        assert result["weights_path"] == "demo/voice.safetensors/lokr_weights.safetensors"
        assert (await VoiceModel.get(model.id)).is_usable

    async def test_an_unknown_training_method_is_rejected_before_any_charge(
        self, client, settings, local_storage
    ) -> None:
        user = await make_user("worker-badmethod@example.com", tier=PRO, credits_balance=200.0)
        resp = await client.post(
            TRAIN_URL,
            headers=_auth_headers(user, settings),
            files=_files(3),
            data={"name": "Voice", "method": "dreambooth"},
        )
        assert resp.status_code == 422
        assert (await User.get(user.id)).credits_balance == 200.0

    async def test_progress_writes_do_not_clobber_the_heartbeat(
        self, client, settings, local_storage, monkeypatch
    ) -> None:
        """#427: the processor heartbeats the job behind the handler's back, so a
        whole-document save of the handler's stale copy would reset the heartbeat
        to claim time and make a live training run look orphaned."""
        from datetime import timedelta, timezone

        from acemusic.api.models.common import utcnow

        user = await make_user("worker-hb@example.com", tier=PRO, credits_balance=140.0)
        _, job = await self._queued(client, settings, user)
        job.heartbeat_at = utcnow() - timedelta(hours=1)  # what the handler's copy carries from claim time
        live = utcnow()
        await Job.find_one(Job.id == job.id).set({Job.heartbeat_at: live})  # the heartbeat task, meanwhile

        await self._run(job, monkeypatch)

        fresh = await Job.get(job.id)
        stored = fresh.heartbeat_at.replace(tzinfo=timezone.utc)
        assert abs((stored - live).total_seconds()) < 1, "a progress write reset the heartbeat to claim time"

    async def test_a_failed_run_refunds_and_records_why(self, client, settings, local_storage, monkeypatch) -> None:
        user = await make_user("worker-fail@example.com", tier=PRO, credits_balance=140.0)
        model, job = await self._queued(client, settings, user)
        assert (await User.get(user.id)).credits_balance == 65.0

        with pytest.raises(Exception):
            await self._run(job, monkeypatch, training_error="CUDA out of memory")

        fresh = await VoiceModel.get(model.id)
        assert fresh.status is VoiceModelStatus.FAILED
        assert fresh.error
        assert not fresh.is_usable
        assert (await User.get(user.id)).credits_balance == 140.0, "a failed run did not refund"

    async def test_training_that_reports_success_but_exports_nothing_is_a_failure(
        self, client, settings, local_storage, monkeypatch
    ) -> None:
        # "Completed" and "produced a usable voice" are different claims; a run
        # with no weights must not leave a model that looks ready.
        user = await make_user("worker-noweights@example.com", tier=PRO, credits_balance=140.0)
        model, job = await self._queued(client, settings, user)

        with pytest.raises(Exception):
            await self._run(job, monkeypatch, exports=False)

        fresh = await VoiceModel.get(model.id)
        assert fresh.status is VoiceModelStatus.FAILED
        assert not fresh.is_usable
        assert (await User.get(user.id)).credits_balance == 140.0

    async def test_a_run_that_never_starts_is_a_failure_not_a_success(
        self, client, settings, local_storage, monkeypatch
    ) -> None:
        # is_training reads false both *before* a run begins and *after* it ends.
        # Treating the first as "already finished" would report success for a run
        # that never happened -- and keep the credits.
        from acemusic.api.tasks import voice_training

        monkeypatch.setattr(voice_training, "TRAINING_START_GRACE_S", 0.0)

        user = await make_user("worker-nostart@example.com", tier=PRO, credits_balance=140.0)
        model, job = await self._queued(client, settings, user)

        with pytest.raises(Exception):
            await self._run(job, monkeypatch, ever_starts=False)

        fresh = await VoiceModel.get(model.id)
        assert fresh.status is VoiceModelStatus.FAILED
        assert (await User.get(user.id)).credits_balance == 140.0

    async def test_a_cancelled_run_is_requeued_rather_than_refunded(
        self, client, settings, local_storage, monkeypatch
    ) -> None:
        # JobProcessor re-raises CancelledError without failing the job, so it is
        # requeued as stale. Refunding here would give the credits back for a run
        # that then succeeds -- or refund twice, since refunds are not idempotent.
        from acemusic.api.tasks import voice_training

        user = await make_user("worker-cancel@example.com", tier=PRO, credits_balance=140.0)
        model, job = await self._queued(client, settings, user)
        assert (await User.get(user.id)).credits_balance == 65.0

        async def cancel(*args, **kwargs):
            raise asyncio.CancelledError()

        monkeypatch.setattr(voice_training, "_materialise_references", cancel)

        with pytest.raises(asyncio.CancelledError):
            await voice_training.process_voice_training_job(
                job,
                storage=get_storage_backend(),
                base_url="http://acestep.test",
                poll_interval=0.0,
                poll_timeout=1.0,
            )

        fresh = await VoiceModel.get(model.id)
        assert fresh.status is VoiceModelStatus.QUEUED, "a cancelled run was marked failed"
        assert (await User.get(user.id)).credits_balance == 65.0, "a requeued run was refunded"

    async def test_the_references_are_written_where_acestep_scans(
        self, client, settings, local_storage, monkeypatch, tmp_path
    ) -> None:
        # ACE-Step scans a directory on its own filesystem; the uploads live in the
        # platform's storage backend. Without this copy every real job scans an
        # empty directory and refunds.
        from acemusic.api.tasks import voice_training

        user = await make_user("worker-materialise@example.com", tier=PRO, credits_balance=140.0)
        model, job = await self._queued(client, settings, user)

        root = tmp_path / "training-root"
        await voice_training._materialise_references(model, get_storage_backend(), str(root))

        written = sorted((root / str(model.id) / "refs").glob("*"))
        assert len(written) == 3, f"expected 3 references on disk, found {written}"
        assert all(p.stat().st_size > 0 for p in written)

    async def test_a_notification_failure_does_not_undo_a_successful_run(
        self, client, settings, local_storage, monkeypatch
    ) -> None:
        # The notification is recorded after the model is saved READY. If it raised
        # from there it would land in the failure path and refund a run that
        # actually worked -- undoing a real training run over a transient insert.
        from acemusic.api.services import voice_models as vs

        user = await make_user("worker-notifyfail@example.com", tier=PRO, credits_balance=140.0)
        model, job = await self._queued(client, settings, user)

        async def boom(*args, **kwargs):
            raise RuntimeError("notification_events unavailable")

        monkeypatch.setattr(vs, "notify_training_finished", boom)

        result = await self._run(job, monkeypatch)

        assert result["weights_path"], "a notification failure lost the training result"
        fresh = await VoiceModel.get(model.id)
        assert fresh.status is VoiceModelStatus.READY, "a notification failure marked the run failed"
        assert fresh.is_usable
        # And the charge stands, because the run succeeded.
        assert (await User.get(user.id)).credits_balance == 65.0

    async def test_a_job_pointing_at_a_missing_model_fails_loudly(
        self, client, settings, local_storage, monkeypatch
    ) -> None:
        user = await make_user("worker-orphan@example.com", tier=PRO, credits_balance=200.0)
        _, job = await self._queued(client, settings, user)
        job.input_params = {"voice_model_id": "000000000000000000000000"}
        await job.save()

        with pytest.raises(Exception):
            await self._run(job, monkeypatch)


# ---------------------------------------------------------------------------
# US-25.2 — training progress and notifications
# ---------------------------------------------------------------------------

STATUS_URL = f"{API_V1_PREFIX}/voice-models/train"


def test_a_percentage_is_never_fabricated() -> None:
    # ACE-Step reports steps and epochs, not a fraction. Where no total is
    # knowable the field must be null -- a progress bar that lies is worse than
    # one that says "working".
    from acemusic.api.models import Job as JobModel

    # model_construct: a Beanie Document cannot be instantiated without init, and
    # describe_progress is a pure function that never touches the database.
    model = VoiceModel.model_construct(user_id=PydanticObjectId(), name="V", status=VoiceModelStatus.TRAINING)

    job = JobModel.model_construct(progress="training", progress_detail={"step": 40, "eta_seconds": 12.0})
    without_total = voice_service.describe_progress(job, model)
    assert without_total["progress"] is None, "invented a percentage with no total to divide by"
    assert without_total["step"] == 40
    assert without_total["eta_seconds"] == 12.0

    job = JobModel.model_construct(progress="training", progress_detail={"step": 40, "total_steps": 80})
    with_total = voice_service.describe_progress(job, model)
    assert with_total["progress"] == 50.0

    # And a percentage can never exceed 100 or go negative, whatever the server says.
    job = JobModel.model_construct(progress="training", progress_detail={"step": 999, "total_steps": 10})
    assert voice_service.describe_progress(job, model)["progress"] == 100.0


def test_terminal_states_report_themselves_plainly() -> None:
    ready = VoiceModel.model_construct(user_id=PydanticObjectId(), name="V", status=VoiceModelStatus.READY)
    assert voice_service.describe_progress(None, ready)["progress"] == 100.0
    assert voice_service.describe_progress(None, ready)["phase"] == "complete"

    failed = VoiceModel.model_construct(
        user_id=PydanticObjectId(), name="V", status=VoiceModelStatus.FAILED, error="CUDA out of memory"
    )
    described = voice_service.describe_progress(None, failed)
    assert described["phase"] == "failed"
    # A failure has no percentage; 0 or 100 would both be misleading.
    assert described["progress"] is None
    assert described["error"] == "CUDA out of memory"


class TestStatusAuthGate:
    def test_status_without_a_token_is_401(self) -> None:
        client = TestClient(create_app())
        assert client.get(f"{STATUS_URL}/{PydanticObjectId()}/status").status_code == 401


@pytest.mark.integration
class TestTrainingStatus:
    async def _queued(self, client, settings, user, method=None):
        data = {"name": "Voice"} | ({"method": method} if method else {})
        resp = await client.post(TRAIN_URL, headers=_auth_headers(user, settings), files=_files(3), data=data)
        assert resp.status_code == 202, resp.text
        return resp.json()

    async def test_status_tracks_the_run_through_its_phases(self, client, settings, local_storage) -> None:
        user = await make_user("status@example.com", tier=PRO, credits_balance=200.0)
        body = await self._queued(client, settings, user)
        job_id = body["job_id"]

        first = await client.get(f"{STATUS_URL}/{job_id}/status", headers=_auth_headers(user, settings))
        assert first.status_code == 200, first.text
        assert first.json()["status"] == VoiceModelStatus.QUEUED.value

        # The worker records the phase and ACE-Step's own counters as it goes.
        job = await Job.get(job_id)
        job.progress = "training"
        job.progress_detail = {"step": 5, "total_steps": 10, "eta_seconds": 30.0, "epoch": 1, "loss": 0.4}
        await job.save()
        model = await VoiceModel.get(body["voice_model"]["id"])
        model.status = VoiceModelStatus.TRAINING
        await model.save()

        during = await client.get(f"{STATUS_URL}/{job_id}/status", headers=_auth_headers(user, settings))
        payload = during.json()
        assert payload["phase"] == "training"
        assert payload["progress"] == 50.0
        assert payload["eta_seconds"] == 30.0
        assert payload["epoch"] == 1

        model.status = VoiceModelStatus.READY
        model.weights_path = "somewhere/adapter"
        await model.save()

        done = await client.get(f"{STATUS_URL}/{job_id}/status", headers=_auth_headers(user, settings))
        assert done.json()["phase"] == "complete"
        assert done.json()["progress"] == 100.0

    async def test_another_users_training_run_is_not_found(self, client, settings, local_storage) -> None:
        owner = await make_user("statusowner@example.com", tier=PRO, credits_balance=200.0)
        intruder = await make_user("statusintruder@example.com", tier=PRO, credits_balance=200.0)
        body = await self._queued(client, settings, owner)

        resp = await client.get(f"{STATUS_URL}/{body['job_id']}/status", headers=_auth_headers(intruder, settings))
        # 404, not 403: another user's run should be indistinguishable from one
        # that does not exist.
        assert resp.status_code == 404

    async def test_an_unknown_or_malformed_job_is_404(self, client, settings, local_storage) -> None:
        user = await make_user("statusmissing@example.com", tier=PRO, credits_balance=200.0)
        headers = _auth_headers(user, settings)

        assert (await client.get(f"{STATUS_URL}/{PydanticObjectId()}/status", headers=headers)).status_code == 404
        assert (await client.get(f"{STATUS_URL}/not-an-id/status", headers=headers)).status_code == 404


@pytest.mark.integration
class TestTrainingNotifications:
    async def test_a_finished_run_records_an_in_app_notification(self, client, settings, local_storage) -> None:
        from acemusic.api.models import NotificationEvent

        user = await make_user("notify@example.com", tier=PRO, credits_balance=200.0)
        resp = await client.post(
            TRAIN_URL, headers=_auth_headers(user, settings), files=_files(3), data={"name": "My voice"}
        )
        model = await VoiceModel.get(resp.json()["voice_model"]["id"])

        await voice_service.notify_training_finished(model, succeeded=True)

        events = await NotificationEvent.find(NotificationEvent.user_id == user.id).to_list()
        assert len(events) == 1
        assert events[0].event_type == "voice_training_complete"
        assert events[0].voice_model_id == model.id
        assert events[0].payload["name"] == "My voice"
        # Recorded, not delivered: there is no delivery worker yet.
        assert events[0].delivered_at is None

    async def test_a_failed_run_records_why(self, client, settings, local_storage) -> None:
        from acemusic.api.models import NotificationEvent

        user = await make_user("notifyfail@example.com", tier=PRO, credits_balance=200.0)
        resp = await client.post(TRAIN_URL, headers=_auth_headers(user, settings), files=_files(3), data={"name": "V"})
        model = await VoiceModel.get(resp.json()["voice_model"]["id"])
        await voice_service.fail_training(model, "CUDA out of memory")
        await voice_service.notify_training_finished(await VoiceModel.get(model.id), succeeded=False)

        events = await NotificationEvent.find(NotificationEvent.user_id == user.id).to_list()
        assert len(events) == 1
        assert events[0].event_type == "voice_training_failed"
        # "Training failed" with no cause is not actionable.
        assert "CUDA" in events[0].payload["error"]

    async def test_release_notifications_still_work_unchanged(self, client, settings) -> None:
        # release_id became optional so voice models could share the model; the
        # distribution path (US-21.x) must be untouched by that.
        from acemusic.api.models import NotificationEvent

        user = await make_user("release-notify@example.com", tier=PRO, credits_balance=200.0)
        release_id = PydanticObjectId()
        event = NotificationEvent(user_id=user.id, release_id=release_id, event_type="status_live", channel="in_app")
        await event.insert()

        stored = await NotificationEvent.get(event.id)
        assert stored.release_id == release_id
        assert stored.voice_model_id is None


# ---------------------------------------------------------------------------
# US-25.3 — library management
# ---------------------------------------------------------------------------


class TestLibraryAuthGate:
    def test_patch_and_delete_require_a_token(self) -> None:
        client = TestClient(create_app())
        model_id = str(PydanticObjectId())
        assert client.patch(f"{LIST_URL}/{model_id}", json={"name": "x"}).status_code == 401
        assert client.delete(f"{LIST_URL}/{model_id}").status_code == 401


@pytest.mark.integration
class TestLibraryManagement:
    async def _ready_model(self, client, settings, user, name: str = "Voice"):
        resp = await client.post(TRAIN_URL, headers=_auth_headers(user, settings), files=_files(3), data={"name": name})
        assert resp.status_code == 202, resp.text
        model = await VoiceModel.get(resp.json()["voice_model"]["id"])
        # Pretend training finished, with weights in storage to be freed later.
        storage = get_storage_backend()
        model.weights_path = f"{user.id}/voice-models/{model.id}/adapter"
        storage.upload(model.weights_path, b"fake adapter weights")
        model.status = VoiceModelStatus.READY
        await model.save()
        return model

    async def test_renaming_updates_the_one_row_it_lives_in(self, client, settings, local_storage) -> None:
        # "Updates everywhere it appears" holds because the name is not
        # denormalised. This test documents that, and that a notification already
        # sent keeps the name it was sent with -- which is correct, it describes
        # what happened at the time.
        from acemusic.api.models import NotificationEvent

        user = await make_user("rename@example.com", tier=PRO, credits_balance=200.0)
        model = await self._ready_model(client, settings, user, name="Old name")
        await voice_service.notify_training_finished(model, succeeded=True)

        resp = await client.patch(
            f"{LIST_URL}/{model.id}",
            headers=_auth_headers(user, settings),
            json={"name": "New name", "description": "warmer"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["name"] == "New name"
        assert resp.json()["description"] == "warmer"

        listed = await client.get(LIST_URL, headers=_auth_headers(user, settings))
        assert [m["name"] for m in listed.json()] == ["New name"]

        event = (await NotificationEvent.find(NotificationEvent.user_id == user.id).to_list())[0]
        assert event.payload["name"] == "Old name"

    async def test_a_blank_name_is_refused(self, client, settings, local_storage) -> None:
        user = await make_user("blankname@example.com", tier=PRO, credits_balance=200.0)
        model = await self._ready_model(client, settings, user)

        resp = await client.patch(f"{LIST_URL}/{model.id}", headers=_auth_headers(user, settings), json={"name": "   "})
        assert resp.status_code == 422
        assert (await VoiceModel.get(model.id)).name == "Voice"

    async def test_status_and_weights_cannot_be_set_by_a_client(self, client, settings, local_storage) -> None:
        user = await make_user("forbidden@example.com", tier=PRO, credits_balance=200.0)
        model = await self._ready_model(client, settings, user)

        resp = await client.patch(
            f"{LIST_URL}/{model.id}",
            headers=_auth_headers(user, settings),
            json={"name": "ok", "status": "ready", "weights_path": "/etc/passwd"},
        )
        assert resp.status_code == 422, "a client smuggled system fields through PATCH"

    async def test_deleting_removes_the_record_and_frees_the_storage(self, client, settings, local_storage) -> None:
        user = await make_user("delete@example.com", tier=PRO, credits_balance=200.0)
        model = await self._ready_model(client, settings, user)
        storage = get_storage_backend()

        keys = [*model.reference_paths, model.weights_path]
        for key in keys:
            assert storage.download(key), f"{key} was not stored to begin with"

        resp = await client.delete(f"{LIST_URL}/{model.id}", headers=_auth_headers(user, settings))
        assert resp.status_code == 204, resp.text

        assert await VoiceModel.get(model.id) is None
        for key in keys:
            with pytest.raises(Exception):
                storage.download(key)

    async def test_deleting_a_model_still_training_is_refused(self, client, settings, local_storage) -> None:
        # Deleting the row out from under a running job strands the worker and
        # the credits it charged.
        user = await make_user("deletetraining@example.com", tier=PRO, credits_balance=200.0)
        resp = await client.post(TRAIN_URL, headers=_auth_headers(user, settings), files=_files(3), data={"name": "V"})
        model_id = resp.json()["voice_model"]["id"]

        deleted = await client.delete(f"{LIST_URL}/{model_id}", headers=_auth_headers(user, settings))
        assert deleted.status_code == 409
        assert await VoiceModel.get(model_id) is not None

    async def test_another_user_can_neither_rename_nor_delete(self, client, settings, local_storage) -> None:
        owner = await make_user("libowner@example.com", tier=PRO, credits_balance=200.0)
        intruder = await make_user("libintruder@example.com", tier=PRO, credits_balance=200.0)
        model = await self._ready_model(client, settings, owner, name="Private")

        patched = await client.patch(
            f"{LIST_URL}/{model.id}", headers=_auth_headers(intruder, settings), json={"name": "Mine now"}
        )
        deleted = await client.delete(f"{LIST_URL}/{model.id}", headers=_auth_headers(intruder, settings))

        # 404, not 403: another user's model should be indistinguishable from one
        # that does not exist.
        assert patched.status_code == 404
        assert deleted.status_code == 404

        survivor = await VoiceModel.get(model.id)
        assert survivor is not None and survivor.name == "Private"

    async def test_a_missing_storage_object_does_not_make_a_model_undeletable(
        self, client, settings, local_storage
    ) -> None:
        user = await make_user("halfgone@example.com", tier=PRO, credits_balance=200.0)
        model = await self._ready_model(client, settings, user)

        # The backend has already lost one object; the record must still go.
        get_storage_backend().delete(model.reference_paths[0])

        resp = await client.delete(f"{LIST_URL}/{model.id}", headers=_auth_headers(user, settings))
        assert resp.status_code == 204, resp.text
        assert await VoiceModel.get(model.id) is None
