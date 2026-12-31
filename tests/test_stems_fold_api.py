"""Stems carry their song's name and fold under it.

A separation stores four stem clips titled "<song> - Vocals", "- Drums", "- Bass" and "- Other", folded under the song
(``Clip.stems_of``), so they leave every clip list: the Library shows the song, and its Stems dialog lists the four.
Moderation, deletes and stems made before the fold behave as for Get Full Song sections (test_full_song_steps_api.py).
All ``integration``, over a local MongoDB.
"""

import itertools
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from beanie import PydanticObjectId

from acemusic.api.auth.tokens import create_access_token
from acemusic.api.main import API_V1_PREFIX, create_app
from acemusic.api.models import Clip, Job, User, VisibilityState, Workspace
from acemusic.api.services import extraction as extraction_service
from acemusic.api.services.tiers import PRO
from acemusic.api.settings import ApiSettings
from acemusic.api.tasks import extraction as extraction_tasks
from acemusic.api.tasks.daw_export import stem_children
from acemusic.stems_client import STEM_LABELS
from acemusic.storage import get_storage_backend
from tests.users import make_user

CLIPS_URL = f"{API_V1_PREFIX}/clips"
WORKSPACES_URL = f"{API_V1_PREFIX}/workspaces"
TITLES = {"vocals": "Vocals", "drums": "Drums", "bass": "Bass", "other": "Other"}


@pytest.fixture
def settings(mongo_db, mongo_settings) -> ApiSettings:
    return mongo_settings.model_copy(
        update={"jwt_secret_key": "test-secret-key-at-least-32-bytes-long-xx", "job_processor_enabled": False}
    )


@pytest.fixture
async def client(settings):
    transport = httpx.ASGITransport(app=create_app(settings))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac


@pytest.fixture
def local_storage(monkeypatch, tmp_path):
    monkeypatch.setenv("ACEMUSIC_STORAGE_BACKEND", "local")
    monkeypatch.setenv("ACEMUSIC_STORAGE_LOCAL_ROOT", str(tmp_path / "storage"))
    return tmp_path


def _auth(user, settings: ApiSettings) -> dict[str, str]:
    token = create_access_token(
        user_id=str(user.id), email=user.email, subscription_tier=user.subscription_tier, settings=settings
    )
    return {"Authorization": f"Bearer {token}"}


_SEQ = itertools.count(1)


async def _song(email: str, title: str | None = "Midnight"):
    user = await make_user(email, tier=PRO)
    workspace = Workspace(name="WS", user_id=user.id)
    await workspace.insert()
    clip_id = PydanticObjectId()
    song = Clip(
        id=clip_id,
        user_id=user.id,
        workspace_id=workspace.id,
        file_path=f"{user.id}/{workspace.id}/clips/{clip_id}.wav",
        format="wav",
        title=title,
        style_tags=["lofi"],
        bpm=90,
        duration=30.0,
        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=next(_SEQ)),
    )
    await song.insert()
    get_storage_backend().upload(song.file_path, b"RIFF-song")
    return user, workspace, song


class _FakeRemote:
    """The worker's stems, without a GPU: one short byte string per part."""

    async def run(self, job_type, labels, **inputs):
        return [(label, f"stems:{label}".encode()) for label in labels]


async def _separate(user, song: Clip) -> list[Clip]:
    """Run a stems job for ``song`` the way the processor would, and return its four stem clips."""
    job = await extraction_service.create_extraction_job(
        user_id=user.id,
        workspace_id=song.workspace_id,
        job_type=extraction_service.STEMS_JOB_TYPE,
        clip_id=song.id,
    )
    result = await extraction_tasks.process_stems_job(job, get_storage_backend(), remote=_FakeRemote())
    return [await Clip.get(PydanticObjectId(clip_id)) for clip_id in result["clip_ids"]]


async def _listed_ids(client, settings, user, **params) -> set[str]:
    resp = await client.get(CLIPS_URL, params=params, headers=_auth(user, settings))
    assert resp.status_code == 200
    return {clip["id"] for clip in resp.json()["clips"]}


@pytest.mark.integration
class TestNames:
    async def test_each_stem_is_named_after_its_song(self, settings, local_storage) -> None:
        user, _, song = await _song("stems-names@example.com")

        stems = await _separate(user, song)

        assert {stem.stem_label: stem.title for stem in stems} == {
            "vocals": "Midnight - Vocals",
            "drums": "Midnight - Drums",
            "bass": "Midnight - Bass",
            "other": "Midnight - Other",
        }

    async def test_an_untitled_songs_stems_are_named_for_their_part(self, settings, local_storage) -> None:
        user, _, song = await _song("stems-untitled@example.com", title=None)

        stems = await _separate(user, song)

        assert {stem.stem_label: stem.title for stem in stems} == TITLES

    async def test_the_dialog_still_gets_each_stems_part(self, client, settings, local_storage) -> None:
        user, _, song = await _song("stems-dialog@example.com")
        stems = await _separate(user, song)

        resp = await client.get(f"{CLIPS_URL}/{song.id}/stems", headers=_auth(user, settings))

        assert resp.status_code == 200
        body = resp.json()
        assert sorted(body["labels"]) == sorted(STEM_LABELS)
        assert set(body["stem_clip_ids"]) == {str(stem.id) for stem in stems}

    async def test_the_daw_pack_and_midi_still_find_each_part(self, settings, local_storage) -> None:
        user, _, song = await _song("stems-daw@example.com")
        stems = await _separate(user, song)

        by_label = await stem_children(song.id)

        assert set(by_label) == set(STEM_LABELS)
        assert {clip.id for clip in by_label.values()} == {stem.id for stem in stems}
        assert set(await extraction_tasks._bought_stems(song)) == set(STEM_LABELS)


@pytest.mark.integration
class TestFold:
    async def test_the_library_lists_the_song_not_its_stems(self, client, settings, local_storage) -> None:
        user, workspace, song = await _song("stems-library@example.com")
        await _separate(user, song)

        assert await _listed_ids(client, settings, user) == {str(song.id)}
        assert await _listed_ids(client, settings, user, search="Vocals") == set()
        workspace_resp = await client.get(f"{WORKSPACES_URL}/{workspace.id}", headers=_auth(user, settings))
        assert workspace_resp.json()["clip_count"] == 1
        list_resp = await client.get(WORKSPACES_URL, headers=_auth(user, settings))
        assert [ws["clip_count"] for ws in list_resp.json()["workspaces"] if ws["id"] == str(workspace.id)] == [1]

    async def test_each_stems_own_page_still_opens(self, client, settings, local_storage) -> None:
        user, _, song = await _song("stems-page@example.com")
        stems = await _separate(user, song)

        resp = await client.get(f"{CLIPS_URL}/{stems[0].id}", headers=_auth(user, settings))

        assert resp.status_code == 200

    async def test_related_songs_leave_out_stems(self, client, settings, local_storage) -> None:
        user, _, song = await _song("stems-similar@example.com")
        await _separate(user, song)
        other = (await _song("stems-similar-other@example.com"))[2]
        await Clip.find_one({"_id": other.id}).update({"$set": {"user_id": user.id}})

        resp = await client.get(
            f"{CLIPS_URL}/{song.id}/similar", params={"scope": "mine"}, headers=_auth(user, settings)
        )

        assert {clip["id"] for clip in resp.json()["clips"]} == {str(other.id)}

    async def test_a_public_stem_leaves_public_lists(self, client, settings, local_storage) -> None:
        user, _, song = await _song("stems-public@example.com")
        stems = await _separate(user, song)
        await Clip.find_one({"_id": stems[0].id}).update(
            {"$set": {"visibility": VisibilityState.PUBLIC.value, "is_public": True}}
        )

        resp = await client.get(
            f"{CLIPS_URL}/{song.id}/similar", params={"scope": "public"}, headers=_auth(user, settings)
        )

        assert str(stems[0].id) not in {clip["id"] for clip in resp.json()["clips"]}

    @pytest.mark.parametrize("field", ["flagged_at", "removed_at"])
    async def test_a_stem_under_moderation_stays_listed_for_its_appeal(
        self, client, settings, local_storage, field
    ) -> None:
        user, _, song = await _song(f"stems-moderated-{field}@example.com")
        stems = await _separate(user, song)
        await Clip.find_one({"_id": stems[0].id}).update({"$set": {field: datetime(2026, 12, 31, tzinfo=timezone.utc)}})

        assert await _listed_ids(client, settings, user) == {str(song.id), str(stems[0].id)}

    async def test_deleting_the_song_brings_its_stems_back(self, client, settings, local_storage) -> None:
        user, _, song = await _song("stems-delete-song@example.com")
        stems = await _separate(user, song)

        resp = await client.delete(f"{CLIPS_URL}/{song.id}", headers=_auth(user, settings))

        assert resp.status_code == 204
        assert await _listed_ids(client, settings, user) == {str(stem.id) for stem in stems}

    async def test_deleting_one_stem_brings_the_others_back(self, client, settings, local_storage) -> None:
        user, _, song = await _song("stems-delete-stem@example.com")
        stems = await _separate(user, song)

        resp = await client.delete(f"{CLIPS_URL}/{stems[0].id}", headers=_auth(user, settings))

        assert resp.status_code == 204
        assert await _listed_ids(client, settings, user) == {str(song.id), *(str(stem.id) for stem in stems[1:])}

    async def test_separating_again_replaces_the_folded_set(self, client, settings, local_storage) -> None:
        user, _, song = await _song("stems-again@example.com")
        first = await _separate(user, song)

        second = await _separate(user, song)

        for stem in first:
            assert await Clip.get(stem.id) is None
        assert all(stem.stems_of == song.id for stem in second)
        assert await _listed_ids(client, settings, user) == {str(song.id)}

    async def test_stems_made_before_the_fold_stay_listed_and_still_work(self, client, settings, local_storage) -> None:
        user, _, song = await _song("stems-legacy@example.com")
        legacy = []
        for label in STEM_LABELS:
            clip = Clip(
                user_id=user.id,
                workspace_id=song.workspace_id,
                file_path=f"{user.id}/{song.workspace_id}/clips/{PydanticObjectId()}.wav",
                title=label,
                format="wav",
                parent_clip_ids=[song.id],
                generation_mode="stems",
            )
            await clip.insert()
            legacy.append(clip)

        assert await _listed_ids(client, settings, user) == {str(song.id), *(str(clip.id) for clip in legacy)}
        resp = await client.get(f"{CLIPS_URL}/{song.id}/stems", headers=_auth(user, settings))
        assert resp.status_code == 200
        assert sorted(resp.json()["labels"]) == sorted(STEM_LABELS)

        balance = (await User.get(user.id)).credits_balance
        again = await client.post(f"{CLIPS_URL}/{song.id}/stems", headers=_auth(user, settings))
        assert again.status_code == 200
        assert set(again.json()["stem_clip_ids"]) == {str(clip.id) for clip in legacy}
        assert (await User.get(user.id)).credits_balance == balance
        assert await Job.find(Job.user_id == user.id).count() == 0


@pytest.mark.integration
class TestDeletesAroundStems:
    async def test_deleting_a_stem_brings_back_its_own_stems_too(self, client, settings, local_storage) -> None:
        user, _, song = await _song("stems-nested@example.com")
        stems = await _separate(user, song)
        vocals = next(stem for stem in stems if stem.stem_label == "vocals")
        get_storage_backend().upload(vocals.file_path, b"RIFF-vocals")
        nested = await _separate(user, vocals)

        resp = await client.delete(f"{CLIPS_URL}/{vocals.id}", headers=_auth(user, settings))

        assert resp.status_code == 204
        listed = await _listed_ids(client, settings, user)
        assert {str(stem.id) for stem in nested} <= listed
        assert {str(stem.id) for stem in stems if stem.id != vocals.id} <= listed

    async def test_stems_finished_after_their_song_was_deleted_stay_listed(
        self, client, settings, local_storage
    ) -> None:
        user, _, song = await _song("stems-orphan@example.com")
        job = await extraction_service.create_extraction_job(
            user_id=user.id,
            workspace_id=song.workspace_id,
            job_type=extraction_service.STEMS_JOB_TYPE,
            clip_id=song.id,
        )

        class _DeletesTheSongMidway:
            async def run(self, job_type, labels, **inputs):
                resp = await client.delete(f"{CLIPS_URL}/{song.id}", headers=_auth(user, settings))
                assert resp.status_code == 204
                return [(label, f"stems:{label}".encode()) for label in labels]

        result = await extraction_tasks.process_stems_job(job, get_storage_backend(), remote=_DeletesTheSongMidway())

        assert await _listed_ids(client, settings, user) == set(result["clip_ids"])

    async def test_replacing_an_incomplete_set_brings_back_stems_of_a_replaced_stem(
        self, client, settings, local_storage
    ) -> None:
        user, _, song = await _song("stems-replace-nested@example.com")
        stems = await _separate(user, song)
        vocals = next(stem for stem in stems if stem.stem_label == "vocals")
        drums = next(stem for stem in stems if stem.stem_label == "drums")
        get_storage_backend().upload(vocals.file_path, b"RIFF-vocals")
        nested = await _separate(user, vocals)
        await drums.delete()

        replacement = await _separate(user, song)

        assert await Clip.get(vocals.id) is None
        listed = await _listed_ids(client, settings, user)
        assert {str(stem.id) for stem in nested} <= listed
        assert not {str(stem.id) for stem in replacement} & listed
