"""ACE Music v1.1 Preview as a paid model: the client, the switch, the route, the worker lane and the job handler.

Nothing here calls ACE: the client runs on an ``httpx.MockTransport`` and the processor on a fake client whose answers
follow ACE's documented shapes (acemusic.ai/api-docs). The tests marked ``integration`` use the local MongoDB.
"""

from __future__ import annotations

import hashlib
import json
import logging

import httpx
import pytest
from beanie import PydanticObjectId

from acemusic.ace_music_client import AceMusicClient, AceMusicError, audio_format, song_links
from acemusic.api import observability
from acemusic.api.auth.tokens import create_access_token
from acemusic.api.main import API_V1_PREFIX, create_app
from acemusic.api.models import Clip, CreditTransaction, Job, JobStatus, User, Workspace
from acemusic.api.services import ace_music, credits as credits_service, voice_models as voice_service
from acemusic.api.services.tiers import FREE, PRO
from acemusic.api.settings import ApiSettings
from acemusic.api.tasks.common import JobProcessingError
from acemusic.api.tasks.processor import JobProcessor
from tests.users import make_user

KEY = "test-ace-key-not-real"
WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 40
MP3 = b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\x00" * 40


# ---------------------------------------------------------------------------
# The client, on recorded answers
# ---------------------------------------------------------------------------


def _client(handler) -> AceMusicClient:
    return AceMusicClient(KEY, transport=httpx.MockTransport(handler))


def _error(status: int, type_: str, *, code=None, retryable=False, retry_after=None) -> httpx.Response:
    error = {"type": type_, "message": "m", "retryable": retryable}
    if code:
        error["code"] = code
    if retry_after is not None:
        error["retry_after_sec"] = retry_after
    return httpx.Response(status, json={"error": error})


class TestClient:
    def test_submit_sends_one_song_task_with_the_key_and_idempotency_key(self):
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["url"] = str(request.url)
            seen["auth"] = request.headers["Authorization"]
            seen["key"] = request.headers["Idempotency-Key"]
            seen["body"] = json.loads(request.content)
            return httpx.Response(202, json={"status": "queued", "task_id": "t_" + "a" * 32})

        task_id = _client(handler).submit({"model": "acemusic1.1-preview", "caption": "c"}, idempotency_key="job-1-0")
        assert task_id == "t_" + "a" * 32
        assert seen["url"] == "https://api.acemusic.ai/v1/tasks"
        assert seen["auth"] == f"Bearer {KEY}"
        assert seen["key"] == "job-1-0"
        assert seen["body"] == {
            "capability": "song_generate",
            "params": {"model": "acemusic1.1-preview", "caption": "c"},
        }

    def test_a_429_says_wait(self):
        with pytest.raises(AceMusicError) as exc:
            _client(lambda r: _error(429, "rate_limited", retry_after=12)).submit({}, idempotency_key="k")
        assert exc.value.rate_limited and exc.value.retry_after == 12.0
        assert not exc.value.account_problem

    @pytest.mark.parametrize(
        ("status", "type_", "code"),
        [
            (402, "insufficient_credit", None),
            (403, "forbidden", "model_not_enabled"),
            (403, "forbidden", "key_revoked"),
        ],
    )
    def test_account_problems_are_marked(self, status, type_, code):
        with pytest.raises(AceMusicError) as exc:
            _client(lambda r: _error(status, type_, code=code)).submit({}, idempotency_key="k")
        assert exc.value.account_problem and not exc.value.retryable
        assert exc.value.code == code

    def test_a_non_json_error_still_names_its_status(self):
        with pytest.raises(AceMusicError) as exc:
            _client(lambda r: httpx.Response(413, text="too large")).submit({}, idempotency_key="k")
        assert exc.value.status == 413

    @pytest.mark.parametrize(
        ("response", "status", "message", "retryable", "retry_after"),
        [
            (httpx.Response(429, json={"error": "slow down"}), 429, "slow down", False, None),
            (httpx.Response(503, json={"error": ["odd"]}), 503, "", True, None),
            (httpx.Response(502, text="<html>Bad gateway</html>"), 502, "", True, None),
            (httpx.Response(429, json=["not", "an", "object"]), 429, "", False, None),
            (
                httpx.Response(429, json={"error": {"type": "rate_limited", "retry_after_sec": "soon"}}),
                429,
                "",
                False,
                None,
            ),
            (
                httpx.Response(
                    429, headers={"Retry-After": "7"}, json={"error": {"retry_after_sec": [1], "retryable": "yes"}}
                ),
                429,
                "",
                False,
                7.0,
            ),
            (httpx.Response(429, content=b'{"error": {"retry_after_sec": NaN}}'), 429, "", False, None),
            (httpx.Response(429, json={"error": {"retry_after_sec": -3}}), 429, "", False, None),
        ],
    )
    def test_any_error_shape_is_an_ace_error(self, response, status, message, retryable, retry_after):
        with pytest.raises(AceMusicError) as exc:
            _client(lambda r: response).submit({}, idempotency_key="k")
        assert (exc.value.status, exc.value.message, exc.value.retryable, exc.value.retry_after) == (
            status,
            message,
            retryable,
            retry_after,
        )

    @pytest.mark.parametrize(
        "response",
        [
            httpx.Response(202, text="<html>maintenance</html>"),
            httpx.Response(202, json=["t_1"]),
            httpx.Response(202, json="t_1"),
            httpx.Response(202, json={"task": "t_1"}),
        ],
    )
    def test_a_malformed_submit_answer_is_a_retryable_ace_error(self, response):
        """Resent, it carries the same idempotency key, so it can't make a second song."""
        with pytest.raises(AceMusicError) as exc:
            _client(lambda r: response).submit({}, idempotency_key="k")
        assert exc.value.type == "bad_response" and exc.value.retryable

    @pytest.mark.parametrize("response", [httpx.Response(200, text="<html/>"), httpx.Response(200, json=[1])])
    def test_a_malformed_task_answer_is_a_retryable_ace_error(self, response):
        with pytest.raises(AceMusicError) as exc:
            _client(lambda r: response).get_task("t_1")
        assert exc.value.type == "bad_response" and exc.value.retryable

    def test_the_key_never_appears_in_an_error_or_repr(self):
        client = _client(lambda r: _error(403, "forbidden", code="key_disabled"))
        with pytest.raises(AceMusicError) as exc:
            client.get_task("t_x")
        assert KEY not in str(exc.value) and KEY not in repr(exc.value) and KEY not in repr(client)

    def test_a_download_sends_no_key(self):
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["auth"] = request.headers.get("Authorization")
            return httpx.Response(200, content=WAV)

        assert _client(handler).download("https://api.acemusic.ai/v1/dl/tok") == WAV
        assert seen["auth"] is None

    @pytest.mark.parametrize("log_format", ["json", "text"])
    def test_a_download_logs_no_link(self, caplog, log_format):
        """A result link is the credential: once logging is set up, httpx's request lines (which name the whole
        address, redirects included) don't reach the logs."""

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/dl/secret-token":
                return httpx.Response(302, headers={"Location": "https://cdn.example/f/signed-path?sig=s3cr3t"})
            return httpx.Response(200, content=WAV)

        httpx_logger, root = logging.getLogger("httpx"), logging.getLogger()
        level, root_level, root_handlers = httpx_logger.level, root.level, list(root.handlers)
        try:
            observability.configure_logging(ApiSettings(_env_file=None, log_format=log_format))
            with caplog.at_level(logging.DEBUG):
                assert _client(handler).download("https://api.acemusic.ai/v1/dl/secret-token") == WAV
        finally:
            httpx_logger.setLevel(level)
            root.setLevel(root_level)
            root.handlers = root_handlers
        assert "secret-token" not in caplog.text and "signed-path" not in caplog.text

    def test_song_links_and_formats(self):
        task = {"result": {"songs": [{"audio_url": "a", "wav_url": "w", "flac_url": None, "duration_sec": 151.2}]}}
        assert song_links(task) == {"mp3": "a", "wav": "w", "flac": None}
        assert song_links({"result": None}) == {"mp3": None, "wav": None, "flac": None}
        assert (audio_format(WAV, "mp3"), audio_format(MP3, "wav"), audio_format(b"fLaC....", "mp3")) == (
            "wav",
            "mp3",
            "flac",
        )


class TestParams:
    def test_what_is_sent(self):
        sent = ace_music.params({"prompt": "Sunny pop", "style": "upbeat", "lyrics": "la la", "duration": 61.6})
        assert sent == {
            "model": "acemusic1.1-preview",
            "caption": "Sunny pop\n\nStyle: upbeat",
            "lyrics": "la la",
            "duration_sec": 62,
            "formats": ["mp3", "wav"],
        }

    def test_instrumental_sends_no_lyrics(self):
        sent = ace_music.params({"prompt": "p", "lyrics": "la", "instrumental": True, "format": "mp3"})
        assert sent["instrumental"] is True and "lyrics" not in sent and "formats" not in sent


class TestCheckRequest:
    """The route's own 30-240 s check comes first; this backs it for ACE's limits."""

    @pytest.mark.parametrize("duration", [20, 241, 360])
    def test_lengths_ace_or_we_cannot_make(self, duration):
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            ace_music.check_request(mode="song", prompt="p", style=None, lyrics=None, duration=duration)
        assert exc.value.detail == ace_music.DURATION_DETAIL

    def test_lyrics_over_ace_limit(self):
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            ace_music.check_request(mode="song", prompt="p", style=None, lyrics="l" * 5001, duration=60)
        assert exc.value.detail == ace_music.LENGTH_DETAIL

    def test_a_fine_request_passes(self):
        ace_music.check_request(mode="song", prompt="p", style="s", lyrics="l" * 5000, duration=30)

    @pytest.mark.parametrize("lyrics", [None, "", "   "])
    def test_vocals_without_lyrics_are_refused_as_ace_would_make_an_instrumental(self, lyrics):
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            ace_music.check_request(mode="song", prompt="p", style=None, lyrics=lyrics, duration=60)
        assert exc.value.status_code == 422 and exc.value.detail == ace_music.LYRICS_NEEDED_DETAIL

    def test_an_instrumental_needs_no_lyrics(self):
        ace_music.check_request(mode="song", prompt="p", style=None, lyrics=None, duration=60, instrumental=True)

    @pytest.mark.parametrize(
        "control", [{"bpm": 120}, {"key": "C major"}, {"time_signature": "3/4"}, {"seed": 0}, {"seed": 42}]
    )
    def test_controls_ace_does_not_take_are_refused_not_dropped(self, control):
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            ace_music.check_request(mode="song", prompt="p", style=None, lyrics="la", duration=60, **control)
        assert exc.value.status_code == 422 and exc.value.detail == ace_music.CONTROLS_DETAIL

    def test_auto_tempo_and_empty_controls_pass(self):
        ace_music.check_request(
            mode="song", prompt="p", style=None, lyrics="la", duration=60, bpm="auto", key="", time_signature=" "
        )


class TestSongModelPreference:
    """ACE Music can be saved as the default model and in a preset; editing routes still refuse it."""

    def test_the_default_model_can_be_ace(self):
        from acemusic.api.routers.users import UserProfileUpdate

        assert UserProfileUpdate(default_model=ace_music.MODEL_KEY).default_model == ace_music.MODEL_KEY

    def test_a_preset_can_be_ace(self):
        from acemusic.api.routers.presets import PresetCreate, PresetUpdate

        assert PresetCreate(name="ACE", model=ace_music.MODEL_KEY).model == ace_music.MODEL_KEY
        assert PresetUpdate(model=ace_music.MODEL_KEY).model == ace_music.MODEL_KEY

    def test_an_unknown_model_is_still_refused_and_editing_keeps_our_models_only(self):
        from pydantic import ValidationError

        from acemusic.api.routers._validators import validate_model
        from acemusic.api.routers.presets import PresetCreate
        from acemusic.api.routers.users import UserProfileUpdate

        with pytest.raises(ValidationError):
            UserProfileUpdate(default_model="not-a-model")
        with pytest.raises(ValidationError):
            PresetCreate(name="x", model="not-a-model")
        with pytest.raises(ValueError):
            validate_model(ace_music.MODEL_KEY)


class TestSettings:
    def test_off_by_default(self):
        settings = ApiSettings(_env_file=None)
        assert not settings.ace_ready and settings.ace_versions == 1 and settings.ace_concurrency == 1

    def test_the_production_key_name_is_read(self, monkeypatch):
        monkeypatch.setenv("ACE_API_KEY", KEY)
        monkeypatch.setenv("ACEMUSIC_API_ACE_ENABLED", "true")
        settings = ApiSettings(_env_file=None)
        assert settings.ace_ready
        assert KEY not in repr(settings)

    def test_versions_are_held_at_one(self):
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            ApiSettings(_env_file=None, ace_versions=2)

    def test_switched_on_without_a_key_stays_off(self):
        assert not ApiSettings(_env_file=None, ace_enabled=True).ace_ready

    @pytest.mark.parametrize(
        ("update", "said"),
        [
            ({}, "off"),
            ({"ace_enabled": True}, "switched on but no key"),
            ({"ace_enabled": True, "ace_api_key": KEY}, "on"),
        ],
    )
    def test_the_startup_line_says_whether_it_is_on_and_never_the_key(self, caplog, update, said):
        caplog.set_level(logging.INFO, logger="acemusic.api.services.ace_music")
        ace_music.log_at_startup(ApiSettings(_env_file=None, **update))
        lines = [r.getMessage() for r in caplog.records if r.name == "acemusic.api.services.ace_music"]
        assert lines == [f"ACE Music: {said}"]
        assert KEY not in caplog.text

    def test_the_price_is_three_credits(self):
        assert credits_service.ace_request_cost(1) == 3.0
        assert credits_service.ace_request_cost(2) == 6.0


# ---------------------------------------------------------------------------
# The route (MongoDB)
# ---------------------------------------------------------------------------


@pytest.fixture
def settings(mongo_db, mongo_settings) -> ApiSettings:
    return mongo_settings.model_copy(
        update={
            "jwt_secret_key": "test-secret-key-at-least-32-bytes-long-xx",
            "job_processor_enabled": False,
            "ace_enabled": True,
            "ace_api_key": ApiSettings(_env_file=None, ace_api_key=KEY).ace_api_key,
        }
    )


async def _post(settings, user, **body):
    token = create_access_token(
        user_id=str(user.id), email=user.email, subscription_tier=user.subscription_tier, settings=settings
    )
    transport = httpx.ASGITransport(app=create_app(settings))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        return await ac.post(
            f"{API_V1_PREFIX}/generate",
            json={"prompt": "Sunny pop", "lyrics": "la la la", "model": ace_music.MODEL_KEY, **body},
            headers={"Authorization": f"Bearer {token}"},
        )


async def _balance(user) -> float:
    return (await User.get(user.id)).credits_balance


@pytest.mark.integration
class TestRoute:
    async def test_switched_on_it_charges_three_and_goes_to_the_ace_lane(self, settings):
        user = await make_user("ace-ok@example.com", tier=PRO, credits_balance=10.0)
        resp = await _post(settings, user, duration=60)
        assert resp.status_code == 202, resp.text
        job = await Job.get(PydanticObjectId(resp.json()["job_id"]))
        assert job.compute_target == "ace"
        assert job.input_params["ace_versions"] == 1
        assert await _balance(user) == 7.0
        rows = await CreditTransaction.find(CreditTransaction.job_id == str(job.id)).to_list()
        assert [(r.action_type, r.amount) for r in rows] == [("ace_song", -3.0)]

    async def test_two_versions_charge_for_two_songs(self, settings):
        user = await make_user("ace-two-charge@example.com", tier=PRO, credits_balance=10.0)
        two = settings.model_copy(update={"ace_versions": 2})
        resp = await _post(two, user, duration=60)
        assert resp.status_code == 202, resp.text
        job = await Job.get(PydanticObjectId(resp.json()["job_id"]))
        assert job.input_params["ace_versions"] == 2
        assert await _balance(user) == 4.0
        transport = httpx.ASGITransport(app=create_app(two))
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
            models = (await ac.get(f"{API_V1_PREFIX}/models")).json()["models"]
        assert next(m for m in models if m["key"] == ace_music.MODEL_KEY)["credits"] == 6.0

    async def test_the_job_status_shows_an_ace_job(self, settings):
        user = await make_user("ace-status@example.com", tier=PRO, credits_balance=10.0)
        resp = await _post(settings, user, duration=60)
        token = create_access_token(
            user_id=str(user.id), email=user.email, subscription_tier=user.subscription_tier, settings=settings
        )
        transport = httpx.ASGITransport(app=create_app(settings))
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
            status_resp = await ac.get(
                f"{API_V1_PREFIX}/jobs/{resp.json()['job_id']}/status", headers={"Authorization": f"Bearer {token}"}
            )
        assert status_resp.status_code == 200, status_resp.text
        assert status_resp.json()["compute_target"] == "ace"
        assert status_resp.json()["estimated_time_seconds"] == resp.json()["estimated_time_seconds"] > 0

    async def test_settings_ace_has_no_parameter_for_are_not_recorded(self, settings):
        user = await make_user("ace-not-sent@example.com", tier=PRO, credits_balance=10.0)
        resp = await _post(settings, user, duration=60, vocal_language="es", inference_steps=32)
        assert resp.status_code == 202, resp.text
        job = await Job.get(PydanticObjectId(resp.json()["job_id"]))
        assert "vocal_language" not in job.input_params and "inference_steps" not in job.input_params

    async def test_switched_off_it_is_refused_free(self, settings):
        user = await make_user("ace-off@example.com", tier=PRO, credits_balance=10.0)
        resp = await _post(settings.model_copy(update={"ace_enabled": False}), user)
        assert resp.status_code == 503
        assert (
            resp.json()["detail"]
            == f"The {ace_music.MODEL_KEY} model isn't available right now. You haven't been charged."
        )
        assert await _balance(user) == 10.0

    async def test_a_free_plan_is_refused_free(self, settings):
        user = await make_user("ace-free@example.com", tier=FREE, credits_balance=10.0)
        resp = await _post(settings, user)
        assert resp.status_code == 403
        assert resp.json()["detail"]["capability"] == "ace_music"
        assert resp.json()["detail"]["message"].endswith(
            "upgrade to a paid plan to create with ACE Music v1.1 Preview."
        )
        assert await _balance(user) == 10.0

    @pytest.mark.parametrize(
        ("body", "detail"),
        [
            ({"prompt": "p" * 1500, "style": "s" * 600}, ace_music.LENGTH_DETAIL),
            ({"mode": "sound", "sound_type": "loop"}, ace_music.DURATION_DETAIL),
            ({"lyrics": None}, ace_music.LYRICS_NEEDED_DETAIL),
            ({"bpm": 120}, ace_music.CONTROLS_DETAIL),
            ({"seed": 7}, ace_music.CONTROLS_DETAIL),
        ],
    )
    async def test_what_ace_would_refuse_is_refused_free(self, settings, body, detail):
        user = await make_user(f"ace-bad-{len(json.dumps(body))}@example.com", tier=PRO, credits_balance=10.0)
        resp = await _post(settings, user, **body)
        assert resp.status_code == 422, resp.text
        assert resp.json()["detail"] == detail
        assert await _balance(user) == 10.0

    async def test_past_the_queue_cap_it_is_refused_free(self, settings):
        user = await make_user("ace-busy@example.com", tier=PRO, credits_balance=50.0)
        for _ in range(settings.ace_concurrency + settings.ace_queue_cap):
            assert (await _post(settings, user)).status_code == 202
        before = await _balance(user)
        resp = await _post(settings, user)
        assert resp.status_code == 503
        assert resp.json()["detail"] == ace_music.BUSY_DETAIL
        assert await _balance(user) == before

    async def test_the_model_menu_shows_it(self, settings):
        transport = httpx.ASGITransport(app=create_app(settings))
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
            on = (await ac.get(f"{API_V1_PREFIX}/models")).json()["models"]
        entry = next(m for m in on if m["key"] == ace_music.MODEL_KEY)
        assert entry["available"] and entry["pro_only"] and entry["capability"] == "ace_music"
        assert entry["credits"] == 3.0
        transport = httpx.ASGITransport(app=create_app(settings.model_copy(update={"ace_enabled": False})))
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
            off = (await ac.get(f"{API_V1_PREFIX}/models")).json()["models"]
        assert ace_music.MODEL_KEY not in {m["key"] for m in off}  # hidden, not "coming soon"


# ---------------------------------------------------------------------------
# The worker lane and the handler (MongoDB)
# ---------------------------------------------------------------------------


class _FakeAce:
    """Follows ACE's documented answers: 202 with a task id, then queued → succeeded with the song's links."""

    def __init__(self, *, refuse_first=0, outcome="succeeded", error=None, data=WAV):
        self.refuse_first = refuse_first
        self.outcome = outcome
        self.error = error
        self.data = data
        self.submits: list[tuple[dict, str]] = []
        self.polls = 0

    def submit(self, params, *, idempotency_key):
        if self.error is not None:
            raise self.error
        self.submits.append((params, idempotency_key))
        if len(self.submits) <= self.refuse_first:
            raise AceMusicError(status=429, type="rate_limited", retryable=False, retry_after=0.01)
        return f"t_{len(self.submits)}"

    def get_task(self, task_id):
        self.polls += 1
        if self.polls == 1:
            return {"task_id": task_id, "status": "queued", "result": None}
        if self.outcome == "failed":
            return {"status": "failed", "error": {"type": "upstream_error", "message": "boom", "retryable": True}}
        if self.outcome == "running":
            return {"status": "running", "result": None}
        return {
            "status": "succeeded",
            "result": {
                "songs": [
                    {"audio_url": "https://api.acemusic.ai/v1/dl/m", "wav_url": "https://api.acemusic.ai/v1/dl/w"}
                ]
            },
        }

    def download(self, url):
        assert url.endswith("/w"), "the stored format (wav) is the one downloaded"
        return self.data


@pytest.fixture
def storage(monkeypatch, tmp_path):
    from acemusic.storage import get_storage_backend

    monkeypatch.setenv("ACEMUSIC_STORAGE_BACKEND", "local")
    monkeypatch.setenv("ACEMUSIC_STORAGE_LOCAL_ROOT", str(tmp_path / "storage"))
    return get_storage_backend()


def _processor(ace, storage, **overrides) -> JobProcessor:
    kwargs = dict(
        concurrency=0,
        client_factory=lambda: pytest.fail("an ACE Music job must not use our engine"),
        storage_factory=lambda: storage,
        ace_music_client_factory=lambda: ace,
        ace_music_poll_interval=0.01,
        ace_music_timeout=5.0,
    )
    kwargs.update(overrides)
    return JobProcessor(**kwargs)


async def _ace_job(email, *, status=JobStatus.QUEUED, versions=1, cost=3.0) -> tuple[User, Job]:
    user = await make_user(email, tier=PRO, credits_balance=10.0)
    workspace = Workspace(name="WS", user_id=user.id)
    await workspace.insert()
    job = await credits_service.charge_and_create(
        user_id=user.id,
        cost=cost,
        action_type="ace_song",
        create=lambda: Job(
            user_id=user.id,
            workspace_id=workspace.id,
            job_type="generate",
            compute_target="ace",
            input_params={
                "prompt": "Sunny pop",
                "model": ace_music.MODEL_KEY,
                "format": "wav",
                "ace_versions": versions,
            },
        ).insert(),
    )
    if status is not JobStatus.QUEUED:
        await job.set({Job.status: status})
    return user, job


@pytest.mark.integration
class TestLane:
    async def test_the_shared_lane_never_claims_an_ace_job(self, mongo_db, storage):
        await _ace_job("lane-shared@example.com")
        assert await _processor(_FakeAce(), storage)._claim_next_job() is None

    async def test_the_ace_lane_claims_it(self, mongo_db, storage):
        _, job = await _ace_job("lane-ace@example.com")
        claimed = await _processor(_FakeAce(), storage)._claim_next_job(ace=True)
        assert claimed.id == job.id and claimed.status == JobStatus.PROCESSING

    async def test_one_ace_song_at_a_time(self, mongo_db, storage):
        await _ace_job("lane-busy-1@example.com", status=JobStatus.PROCESSING)
        await _ace_job("lane-busy-2@example.com")
        assert await _processor(_FakeAce(), storage)._claim_next_job(ace=True) is None

    async def test_the_ace_lane_never_claims_other_jobs(self, mongo_db, storage):
        user = await make_user("lane-other@example.com", tier=PRO)
        await Job(user_id=user.id, workspace_id=PydanticObjectId(), job_type="generate", input_params={}).insert()
        assert await _processor(_FakeAce(), storage)._claim_next_job(ace=True) is None


@pytest.mark.integration
class TestHandler:
    async def test_a_song_is_made_stored_and_marked_as_ace_music(self, mongo_db, storage):
        _, job = await _ace_job("ace-made@example.com")
        ace = _FakeAce()
        out = await _processor(ace, storage)._handle_generate(job)
        assert len(out["clip_ids"]) == 1
        clip = await Clip.get(PydanticObjectId(out["clip_ids"][0]))
        assert clip.model == ace_music.MODEL_KEY and clip.format == "wav"
        assert clip.content_sha256 == hashlib.sha256(WAV).hexdigest()
        assert storage.download(clip.file_path) == WAV
        assert ace.submits[0][1] == f"job-{job.id}-0"
        assert (await Job.get(job.id)).provider_task_ids == ["t_1"]
        # ACE's links are never kept.
        assert "acemusic.ai" not in json.dumps(out) and "acemusic.ai" not in clip.model_dump_json()

    async def test_a_429_waits_and_resends_with_the_same_key(self, mongo_db, storage):
        _, job = await _ace_job("ace-429@example.com")
        ace = _FakeAce(refuse_first=2)
        await _processor(ace, storage)._handle_generate(job)
        assert [key for _, key in ace.submits] == [f"job-{job.id}-0"] * 3

    async def test_a_requeued_job_resumes_its_task_without_resubmitting(self, mongo_db, storage):
        _, job = await _ace_job("ace-resume@example.com")
        await job.set({Job.provider_task_ids: ["t_earlier"]})
        ace = _FakeAce()
        await _processor(ace, storage)._handle_generate(job)
        assert ace.submits == []

    async def test_a_song_stored_before_a_crash_is_not_stored_again(self, mongo_db, storage):
        """A hard crash between storing the clip and completing the job: the requeued job reuses that clip."""
        user, job = await _ace_job("ace-crash-stored@example.com")
        ace = _FakeAce()
        first = await _processor(ace, storage)._handle_generate(job)  # stored; the crash comes before completion
        crashed = await Job.get(job.id)
        assert crashed.provider_clips == [{"task_id": "t_1", "clip_id": first["clip_ids"][0]}]

        polls = ace.polls
        again = await _processor(ace, storage)._handle_generate(crashed)

        assert again["clip_ids"] == first["clip_ids"]
        assert await Clip.find(Clip.user_id == user.id).count() == 1
        assert len(ace.submits) == 1 and ace.polls == polls  # neither resubmitted nor fetched again

    async def test_a_song_recorded_but_not_yet_stored_keeps_its_id(self, mongo_db, storage):
        """A crash after the clip id was saved but before the clip was: the song is stored once, under that id."""
        user, job = await _ace_job("ace-crash-unstored@example.com")
        recorded = str(PydanticObjectId())
        await job.set({Job.provider_task_ids: ["t_1"], Job.provider_clips: [{"task_id": "t_1", "clip_id": recorded}]})
        out = await _processor(_FakeAce(), storage)._handle_generate(job)
        assert out["clip_ids"] == [recorded]
        assert await Clip.find(Clip.user_id == user.id).count() == 1

    async def test_a_song_stored_before_a_crash_is_kept_and_paid_for_when_the_next_fails(
        self, mongo_db, storage, monkeypatch
    ):
        import asyncio

        user, job = await _ace_job("ace-crash-then-fail@example.com", versions=2, cost=6.0)

        class _CrashOnSecond(_FakeAce):
            def get_task(self, task_id):
                if task_id == "t_2":
                    raise asyncio.CancelledError
                return super().get_task(task_id)

        class _SecondFails(_FakeAce):
            def submit(self, params, *, idempotency_key):  # pragma: no cover - both tasks were saved
                raise AssertionError("resubmitted")

            def get_task(self, task_id):
                if task_id == "t_2":
                    return {"status": "failed", "error": {"type": "upstream_error", "message": "m"}}
                return super().get_task(task_id)

        # A hard crash: song 1 is stored and nothing is rolled back.
        crashing = _processor(_CrashOnSecond(), storage)

        async def no_rollback(*args):
            return None

        monkeypatch.setattr(crashing, "_rollback_clips", no_rollback)
        with pytest.raises(asyncio.CancelledError):
            await crashing._handle_generate(job)

        await _processor(_SecondFails(), storage)._process_job(await Job.get(job.id))

        assert (await Job.get(job.id)).status == JobStatus.FAILED
        assert await Clip.find(Clip.user_id == user.id).count() == 1
        assert await _balance(user) == 7.0  # paid 6; song 1 kept at its price, the failed song's 3 refunded

    async def test_versions_come_from_the_job(self, mongo_db, storage):
        _, job = await _ace_job("ace-two@example.com", versions=2)
        ace = _FakeAce()
        out = await _processor(ace, storage)._handle_generate(job)
        assert len(out["clip_ids"]) == 2
        assert [key for _, key in ace.submits] == [f"job-{job.id}-0", f"job-{job.id}-1"]

    async def test_a_failed_song_is_refunded_in_full_once_and_leaves_nothing(self, mongo_db, storage):
        user, job = await _ace_job("ace-failed@example.com")
        processor = _processor(_FakeAce(outcome="failed"), storage)
        await processor._process_job(job)
        assert (await Job.get(job.id)).status == JobStatus.FAILED
        assert await Clip.find(Clip.user_id == user.id).count() == 0
        await credits_service.refund_failed_job(await Job.get(job.id))  # a second refund pays nothing
        assert await _balance(user) == 10.0

    async def test_two_songs_one_failed_keeps_the_made_one_and_refunds_the_other(self, mongo_db, storage):
        user, job = await _ace_job("ace-half@example.com", versions=2, cost=6.0)

        class _SecondFails(_FakeAce):
            def get_task(self, task_id):
                if task_id == "t_2":
                    return {"status": "failed", "error": {"type": "upstream_error", "message": "m"}}
                return super().get_task(task_id)

        await _processor(_SecondFails(), storage)._process_job(job)

        assert (await Job.get(job.id)).status == JobStatus.FAILED
        assert await Clip.find(Clip.user_id == user.id).count() == 1
        assert await _balance(user) == 7.0  # paid 6, the undelivered song's 3 refunded

    async def test_a_failed_first_song_does_not_lose_the_second(self, mongo_db, storage):
        user, job = await _ace_job("ace-first-fails@example.com", versions=2, cost=6.0)

        class _FirstFails(_FakeAce):
            def get_task(self, task_id):
                if task_id == "t_1":
                    return {"status": "failed", "error": {"type": "upstream_error", "message": "m"}}
                return super().get_task(task_id)

        await _processor(_FirstFails(), storage)._process_job(job)

        assert (await Job.get(job.id)).status == JobStatus.FAILED
        assert await Clip.find(Clip.user_id == user.id).count() == 1
        assert await _balance(user) == 7.0  # paid 6, the failed song's 3 refunded

    async def test_a_refused_second_submit_keeps_the_accepted_song(self, mongo_db, storage):
        user, job = await _ace_job("ace-second-refused@example.com", versions=2, cost=6.0)

        class _SecondRefused(_FakeAce):
            def submit(self, params, *, idempotency_key):
                if idempotency_key.endswith("-1"):
                    raise AceMusicError(status=402, type="insufficient_credits", message="top up")
                return super().submit(params, idempotency_key=idempotency_key)

        await _processor(_SecondRefused(), storage)._process_job(job)

        assert (await Job.get(job.id)).status == JobStatus.FAILED
        assert await Clip.find(Clip.user_id == user.id).count() == 1
        assert await _balance(user) == 7.0  # paid 6, the refused song's 3 refunded

    async def test_a_shutdown_mid_request_stores_nothing(self, mongo_db, storage):
        import asyncio

        user, job = await _ace_job("ace-shutdown@example.com", versions=2, cost=6.0)

        class _StoppedOnSecond(_FakeAce):
            def get_task(self, task_id):
                if task_id == "t_2":
                    raise asyncio.CancelledError  # the worker is stopped while the second song is polled
                return super().get_task(task_id)

        with pytest.raises(asyncio.CancelledError):
            await _processor(_StoppedOnSecond(), storage)._handle_generate(job)

        # The first song was stored, then rolled back: the requeued job collects both from its saved task ids.
        assert await Clip.find(Clip.user_id == user.id).count() == 0
        saved = await Job.get(job.id)
        assert saved.kept_credits == 0.0
        assert saved.provider_task_ids == ["t_1", "t_2"]

    async def test_a_timeout_is_refunded_and_logged_for_collection(self, mongo_db, storage, caplog):
        user, job = await _ace_job("ace-timeout@example.com")
        await _processor(_FakeAce(outcome="running"), storage, ace_music_timeout=0.05)._process_job(job)
        assert (await Job.get(job.id)).status == JobStatus.FAILED
        assert await _balance(user) == 10.0
        assert "may still finish at ACE" in caplog.text

    async def test_an_account_problem_alerts_and_refunds(self, mongo_db, storage, caplog):
        caplog.set_level(logging.ERROR)
        user, job = await _ace_job("ace-402@example.com")
        ace = _FakeAce(error=AceMusicError(status=402, type="insufficient_credit"))
        await _processor(ace, storage)._process_job(job)
        assert "ACE Music account problem" in caplog.text and "402" in caplog.text
        assert KEY not in caplog.text
        assert await _balance(user) == 10.0

    async def test_without_the_client_it_fails_clearly(self, mongo_db, storage):
        _, job = await _ace_job("ace-noclient@example.com")
        with pytest.raises(JobProcessingError, match="not configured"):
            await _processor(None, storage, ace_music_client_factory=None)._handle_generate(job)


# ---------------------------------------------------------------------------
# Voice training refuses an ACE Music song (MongoDB)
# ---------------------------------------------------------------------------


@pytest.mark.integration
async def test_voice_training_refuses_an_exact_copy_of_an_ace_song(mongo_db):
    user = await make_user("ace-voice@example.com", tier=PRO)
    await Clip(
        user_id=user.id,
        workspace_id=PydanticObjectId(),
        file_path="x.wav",
        format="wav",
        model=ace_music.MODEL_KEY,
        content_sha256=hashlib.sha256(WAV).hexdigest(),
    ).insert()
    with pytest.raises(voice_service.VoiceModelError, match="made with ACE Music"):
        await voice_service.refuse_ace_music_songs([("a.wav", b"other"), ("b.wav", WAV)])
    await voice_service.refuse_ace_music_songs([("a.wav", b"other")])  # anything else passes
