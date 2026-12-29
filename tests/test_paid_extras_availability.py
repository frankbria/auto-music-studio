"""Paid extras a deployment can't run are refused with 503 before anything is charged.

Stems and MIDI need optional libraries; cover art and mastering need provider keys. conftest's autouse fixture turns
the checks on for every other suite; these tests put the real checks, or a "not available" answer, back.
"""

import pytest
from beanie import PydanticObjectId

from acemusic.api.auth.tokens import create_access_token
from acemusic.api.main import API_V1_PREFIX, create_app
from acemusic.api.models import Clip, Job, User, Workspace
from acemusic.api.services import availability
from acemusic.api.services.tiers import PRO
from acemusic.api.settings import ApiSettings
from acemusic.midi_client import MIDI_OUTPUT_LABELS
from acemusic.stems_client import STEM_LABELS
from tests.users import make_user

# ---------------------------------------------------------------------------
# The checks themselves (no database)
# ---------------------------------------------------------------------------


# Collected before any fixture runs, so these are the real checks, not conftest's stand-ins.
_REAL_CHECKS = {
    name: getattr(availability, name)
    for name in ("stems_available", "midi_available", "artwork_available", "mastering_available")
}


@pytest.fixture
def real_checks(monkeypatch):
    """Put the real checks back for this module's unit tests."""
    for name, check in _REAL_CHECKS.items():
        monkeypatch.setattr(availability, name, check)
    return availability


def _settings(**values) -> ApiSettings:
    return ApiSettings(_env_file=None, **values)


class TestChecks:
    def test_stems_need_demucs_and_the_torch_audio_stack(self, real_checks, monkeypatch):
        installed = {"demucs", "torch", "torchaudio"}
        monkeypatch.setattr(real_checks, "find_spec", lambda name: object() if name in installed else None)
        assert real_checks.stems_available()
        installed.discard("demucs")
        assert not real_checks.stems_available()

    def test_midi_needs_basic_pitch(self, real_checks, monkeypatch):
        monkeypatch.setattr(real_checks, "find_spec", lambda name: None)
        assert not real_checks.midi_available()
        monkeypatch.setattr(real_checks, "find_spec", lambda name: object())
        assert real_checks.midi_available()

    def test_artwork_needs_an_openai_key(self, real_checks):
        assert not real_checks.artwork_available(_settings())
        assert real_checks.artwork_available(_settings(openai_api_key="k"))

    def test_mastering_needs_the_requested_service_configured(self, real_checks):
        assert not real_checks.mastering_available(_settings(), "bakuage")
        assert real_checks.mastering_available(_settings(bakuage_api_key="k"), "bakuage")
        # Another service's key doesn't make the requested one runnable.
        landr_only = _settings(landr_api_key="k", landr_api_secret="s")
        assert not real_checks.mastering_available(landr_only, "bakuage")
        assert real_checks.mastering_available(landr_only, "landr")
        assert not real_checks.mastering_available(_settings(bakuage_api_key="k"), "landr")


# ---------------------------------------------------------------------------
# The routes refuse before charging (database)
# ---------------------------------------------------------------------------


@pytest.fixture
def settings(mongo_db, mongo_settings) -> ApiSettings:
    return mongo_settings.model_copy(
        update={"jwt_secret_key": "test-secret-key-at-least-32-bytes-long-xx", "job_processor_enabled": False}
    )


@pytest.fixture
async def client(settings):
    import httpx

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(settings)), base_url="http://testserver"
    ) as ac:
        yield ac


async def _pro_user_with_wav_clip(email: str):
    user = await make_user(email, tier=PRO)
    workspace = Workspace(name="WS", user_id=user.id)
    await workspace.insert()
    clip_id = PydanticObjectId()
    clip = Clip(
        id=clip_id,
        user_id=user.id,
        workspace_id=workspace.id,
        file_path=f"{user.id}/{workspace.id}/clips/{clip_id}.wav",
        format="wav",
        duration=10.0,
    )
    await clip.insert()
    return user, clip


def _headers(user, settings: ApiSettings) -> dict[str, str]:
    token = create_access_token(
        user_id=str(user.id), email=user.email, subscription_tier=user.subscription_tier, settings=settings
    )
    return {"Authorization": f"Bearer {token}"}


async def _assert_refused_free_of_charge(resp, user, detail: str) -> None:
    assert resp.status_code == 503, resp.text
    assert resp.json()["detail"] == detail
    after = await User.get(user.id)
    assert after.credits_balance == user.credits_balance
    assert await Job.find(Job.user_id == user.id).count() == 0


@pytest.mark.parametrize(
    ("check", "path", "detail"),
    [
        ("stems_available", "stems", availability.STEMS_COMING_SOON_DETAIL),
        ("midi_available", "midi", availability.MIDI_COMING_SOON_DETAIL),
    ],
)
async def test_extraction_without_its_library_is_refused_free_of_charge(
    client, settings, monkeypatch, check, path, detail
):
    monkeypatch.setattr(availability, check, lambda settings=None: False)
    user, clip = await _pro_user_with_wav_clip(f"{path}-off@example.com")
    resp = await client.post(f"{API_V1_PREFIX}/clips/{clip.id}/{path}", headers=_headers(user, settings))
    await _assert_refused_free_of_charge(resp, user, detail)


@pytest.mark.parametrize("check", ["stems_available", "midi_available"])
async def test_daw_export_without_a_library_it_needs_is_refused(client, settings, monkeypatch, check):
    monkeypatch.setattr(availability, check, lambda settings=None: False)
    user, clip = await _pro_user_with_wav_clip(f"daw-{check}@example.com")
    resp = await client.post(f"{API_V1_PREFIX}/clips/{clip.id}/export/daw", headers=_headers(user, settings))
    await _assert_refused_free_of_charge(resp, user, availability.DAW_EXPORT_COMING_SOON_DETAIL)


async def test_daw_export_of_a_song_with_stems_and_midi_stored_needs_neither_library(client, settings, monkeypatch):
    monkeypatch.setattr(availability, "stems_available", lambda settings=None: False)
    monkeypatch.setattr(availability, "midi_available", lambda settings=None: False)
    user, clip = await _pro_user_with_wav_clip("daw-cached@example.com")
    for label in STEM_LABELS:
        await Clip(
            user_id=user.id,
            workspace_id=clip.workspace_id,
            file_path=f"{clip.file_path}.{label}.wav",
            format="wav",
            title=label,
            generation_mode="stems",
            parent_clip_ids=[clip.id],
        ).insert()
    clip.midi_paths = {label: f"{clip.file_path}.{label}.mid" for label in MIDI_OUTPUT_LABELS}
    await clip.save()

    resp = await client.post(f"{API_V1_PREFIX}/clips/{clip.id}/export/daw", headers=_headers(user, settings))

    assert resp.status_code == 202, resp.text


async def test_cover_art_without_a_key_is_refused_free_of_charge(client, settings, monkeypatch):
    monkeypatch.setattr(availability, "artwork_available", lambda settings: False)
    user, clip = await _pro_user_with_wav_clip("art-off@example.com")
    resp = await client.post(
        f"{API_V1_PREFIX}/clips/{clip.id}/artwork/generate", json={}, headers=_headers(user, settings)
    )
    await _assert_refused_free_of_charge(resp, user, availability.ARTWORK_COMING_SOON_DETAIL)


async def test_mastering_without_a_service_is_refused_free_of_charge(client, settings, monkeypatch):
    seen = []

    def unavailable(settings, service):
        seen.append(service)
        return False

    monkeypatch.setattr(availability, "mastering_available", unavailable)
    user, clip = await _pro_user_with_wav_clip("master-off@example.com")
    resp = await client.post(
        f"{API_V1_PREFIX}/mastering/jobs",
        json={"clip_id": str(clip.id), "profile": "streaming"},
        headers=_headers(user, settings),
    )
    await _assert_refused_free_of_charge(resp, user, availability.MASTERING_COMING_SOON_DETAIL)
    assert seen == ["bakuage"]

    resp = await client.post(
        f"{API_V1_PREFIX}/mastering/batch",
        json={"clip_ids": [str(clip.id)], "profile": "streaming"},
        headers=_headers(user, settings),
    )
    await _assert_refused_free_of_charge(resp, user, availability.MASTERING_COMING_SOON_DETAIL)


async def test_an_admin_asking_for_an_unconfigured_service_is_refused_free_of_charge(client, settings, monkeypatch):
    monkeypatch.setattr(availability, "mastering_available", lambda settings, service: service == "bakuage")
    user, clip = await _pro_user_with_wav_clip("master-admin@example.com")
    user.is_admin = True
    await user.save()

    resp = await client.post(
        f"{API_V1_PREFIX}/mastering/jobs",
        json={"clip_id": str(clip.id), "profile": "streaming", "service": "landr"},
        headers=_headers(user, settings),
    )
    await _assert_refused_free_of_charge(resp, user, availability.MASTERING_COMING_SOON_DETAIL)
