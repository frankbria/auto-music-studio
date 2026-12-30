"""Folding a finished Get Full Song build's sections under its song (``POST /clips/{id}/full-song-steps``).

The wizard extends the seed once per section, so a seven-section song leaves seven section clips before it. Folded,
they leave every clip list, so the Library shows one song; the song's history still reaches them, and deleting the
song brings them back.

The 401 auth-gate test runs in CI (no DB); the rest are ``integration`` over a local MongoDB.
"""

import itertools
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from beanie import PydanticObjectId
from fastapi.testclient import TestClient

from acemusic.api.auth.tokens import create_access_token
from acemusic.api.main import API_V1_PREFIX, create_app
from acemusic.api.models import Clip, VisibilityState, Workspace
from acemusic.api.settings import ApiSettings
from tests.users import make_user

CLIPS_URL = f"{API_V1_PREFIX}/clips"
WORKSPACES_URL = f"{API_V1_PREFIX}/workspaces"


def test_missing_auth_header_returns_401() -> None:
    client = TestClient(create_app())
    resp = client.post(
        f"{CLIPS_URL}/{PydanticObjectId()}/full-song-steps",
        json={"seed_id": str(PydanticObjectId()), "clip_ids": [str(PydanticObjectId())]},
    )
    assert resp.status_code == 401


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


def _auth(user, settings: ApiSettings) -> dict[str, str]:
    token = create_access_token(
        user_id=str(user.id), email=user.email, subscription_tier=user.subscription_tier, settings=settings
    )
    return {"Authorization": f"Bearer {token}"}


_SEQ = itertools.count(1)


async def _clip(user, workspace: Workspace, title: str, *, parent: Clip | None = None, mode: str | None = None) -> Clip:
    clip_id = PydanticObjectId()
    clip = Clip(
        id=clip_id,
        user_id=user.id,
        workspace_id=workspace.id,
        file_path=f"{user.id}/{workspace.id}/clips/{clip_id}.wav",
        format="wav",
        title=title,
        style_tags=["lofi"],
        bpm=90,
        parent_clip_ids=[parent.id] if parent else [],
        generation_mode=mode,
        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=next(_SEQ)),
    )
    await clip.insert()
    return clip


async def _build(email: str):
    """A seed, three accepted sections (the last is the song) and a rejected attempt at section two.

    Returns the accepted sections before the song, which the wizard folds, and the rejected attempt apart.
    """
    user = await make_user(email)
    workspace = Workspace(name="WS", user_id=user.id)
    await workspace.insert()
    seed = await _clip(user, workspace, "Seed")
    first = await _clip(user, workspace, "Seed (extended)", parent=seed, mode="extend")
    rejected = await _clip(user, workspace, "Seed (extended)", parent=first, mode="extend")
    second = await _clip(user, workspace, "Seed (extended)", parent=first, mode="extend")
    song = await _clip(user, workspace, "Seed (full song)", parent=second, mode="extend")
    return user, workspace, seed, [first, second], song, rejected


async def _fold(client, settings, user, song: Clip, seed: Clip, steps: list[Clip]) -> httpx.Response:
    return await client.post(
        f"{CLIPS_URL}/{song.id}/full-song-steps",
        json={"seed_id": str(seed.id), "clip_ids": [str(step.id) for step in steps]},
        headers=_auth(user, settings),
    )


async def _listed_ids(client, settings, user, **params) -> set[str]:
    resp = await client.get(CLIPS_URL, params=params, headers=_auth(user, settings))
    assert resp.status_code == 200
    return {clip["id"] for clip in resp.json()["clips"]}


@pytest.mark.integration
class TestFold:
    async def test_the_library_lists_one_song(self, client, settings) -> None:
        user, workspace, seed, steps, song, rejected = await _build("fold-library@example.com")

        resp = await _fold(client, settings, user, song, seed, steps)

        assert resp.status_code == 200
        assert resp.json() == {"clip_id": str(song.id), "folded": 2}
        assert await _listed_ids(client, settings, user) == {str(seed.id), str(song.id), str(rejected.id)}
        assert await _listed_ids(client, settings, user, search="extended") == {str(rejected.id)}
        workspace_resp = await client.get(f"{WORKSPACES_URL}/{workspace.id}", headers=_auth(user, settings))
        assert workspace_resp.json()["clip_count"] == 3
        for step in steps:
            assert (await Clip.get(step.id)).full_song_of == song.id

    async def test_the_songs_history_still_reaches_its_sections(self, client, settings) -> None:
        user, _, seed, steps, song, _rejected = await _build("fold-history@example.com")
        await _fold(client, settings, user, song, seed, steps)

        resp = await client.get(f"{CLIPS_URL}/{song.id}/lineage", headers=_auth(user, settings))

        lineage = {node["id"] for node in resp.json()["nodes"]}
        assert {str(seed.id), *(str(step.id) for step in steps)} <= lineage
        own_page = await client.get(f"{CLIPS_URL}/{steps[0].id}", headers=_auth(user, settings))
        assert own_page.status_code == 200

    async def test_related_songs_leave_out_folded_sections(self, client, settings) -> None:
        user, _, seed, steps, song, rejected = await _build("fold-similar@example.com")
        await _fold(client, settings, user, song, seed, steps)

        resp = await client.get(
            f"{CLIPS_URL}/{song.id}/similar", params={"scope": "mine"}, headers=_auth(user, settings)
        )

        assert {clip["id"] for clip in resp.json()["clips"]} == {str(seed.id), str(rejected.id)}

    async def test_a_public_section_leaves_public_lists_too(self, client, settings) -> None:
        user, _, seed, steps, song, _rejected = await _build("fold-public@example.com")
        await Clip.find_one({"_id": steps[0].id}).update(
            {"$set": {"visibility": VisibilityState.PUBLIC.value, "is_public": True}}
        )
        await _fold(client, settings, user, song, seed, steps)

        resp = await client.get(
            f"{CLIPS_URL}/{song.id}/similar", params={"scope": "public"}, headers=_auth(user, settings)
        )

        assert str(steps[0].id) not in {clip["id"] for clip in resp.json()["clips"]}

    async def test_deleting_the_song_brings_its_sections_back(self, client, settings) -> None:
        user, _, seed, steps, song, rejected = await _build("fold-delete@example.com")
        await _fold(client, settings, user, song, seed, steps)

        resp = await client.delete(f"{CLIPS_URL}/{song.id}", headers=_auth(user, settings))

        assert resp.status_code == 204
        listed = await _listed_ids(client, settings, user)
        assert listed == {str(seed.id), str(rejected.id), *(str(step.id) for step in steps)}

    async def test_deleting_a_section_brings_the_others_back(self, client, settings) -> None:
        user, _, seed, steps, song, rejected = await _build("fold-delete-section@example.com")
        await _fold(client, settings, user, song, seed, steps)

        resp = await client.delete(f"{CLIPS_URL}/{steps[1].id}", headers=_auth(user, settings))

        assert resp.status_code == 204
        listed = await _listed_ids(client, settings, user)
        assert listed == {str(seed.id), str(song.id), str(rejected.id), str(steps[0].id)}

    @pytest.mark.parametrize("field", ["flagged_at", "removed_at"])
    async def test_a_section_under_moderation_stays_listed_for_its_appeal(self, client, settings, field) -> None:
        user, workspace, seed, steps, song, rejected = await _build(f"fold-moderated-{field}@example.com")
        await _fold(client, settings, user, song, seed, steps)
        await Clip.find_one({"_id": steps[0].id}).update({"$set": {field: datetime(2026, 12, 30, tzinfo=timezone.utc)}})

        listed = await _listed_ids(client, settings, user)
        assert listed == {str(seed.id), str(song.id), str(rejected.id), str(steps[0].id)}
        assert await _listed_ids(client, settings, user, search="extended") == {str(rejected.id), str(steps[0].id)}
        workspace_resp = await client.get(f"{WORKSPACES_URL}/{workspace.id}", headers=_auth(user, settings))
        assert workspace_resp.json()["clip_count"] == 4

    async def test_a_long_build_folds_every_section(self, client, settings) -> None:
        user = await make_user("fold-long@example.com")
        workspace = Workspace(name="WS", user_id=user.id)
        await workspace.insert()
        seed = await _clip(user, workspace, "Seed")
        sections = [seed]
        for _ in range(40):
            sections.append(await _clip(user, workspace, "Seed (extended)", parent=sections[-1], mode="extend"))
        song = sections[-1]

        resp = await _fold(client, settings, user, song, seed, sections[1:-1])

        assert resp.status_code == 200
        assert resp.json()["folded"] == 39
        assert await _listed_ids(client, settings, user) == {str(seed.id), str(song.id)}

    async def test_folding_again_is_harmless(self, client, settings) -> None:
        user, _, seed, steps, song, _rejected = await _build("fold-twice@example.com")
        await _fold(client, settings, user, song, seed, steps)

        resp = await _fold(client, settings, user, song, seed, steps)

        assert resp.status_code == 200
        assert resp.json()["folded"] == 0


@pytest.mark.integration
class TestFoldRefuses:
    async def test_the_song_itself(self, client, settings) -> None:
        user, _, seed, steps, song, _rejected = await _build("fold-self@example.com")

        resp = await _fold(client, settings, user, song, seed, [*steps, song])

        assert resp.status_code == 422
        for step in steps:
            assert (await Clip.get(step.id)).full_song_of is None

    async def test_a_rejected_attempt(self, client, settings) -> None:
        user, _, seed, steps, song, rejected = await _build("fold-rejected@example.com")

        resp = await _fold(client, settings, user, song, seed, [*steps, rejected])

        assert resp.status_code == 422
        for clip in [*steps, rejected]:
            assert (await Clip.get(clip.id)).full_song_of is None

    async def test_the_seed(self, client, settings) -> None:
        user, workspace, _, _, _, _ = await _build("fold-seed@example.com")
        seed = await _clip(user, workspace, "Grown seed", parent=None, mode="extend")
        song = await _clip(user, workspace, "Grown seed (full song)", parent=seed, mode="extend")

        resp = await _fold(client, settings, user, song, seed, [seed])

        assert resp.status_code == 422

    async def test_an_edit_of_the_song(self, client, settings) -> None:
        user, workspace, seed, steps, song, _rejected = await _build("fold-later@example.com")
        later = await _clip(user, workspace, "Seed (full song) (extended)", parent=song, mode="extend")

        resp = await _fold(client, settings, user, song, seed, [later])

        assert resp.status_code == 422

    async def test_a_cover_on_the_way(self, client, settings) -> None:
        user, workspace, seed, steps, song, _rejected = await _build("fold-cover@example.com")
        cover = await _clip(user, workspace, "Seed (extended) (cover)", parent=steps[0], mode="cover")

        resp = await _fold(client, settings, user, song, seed, [cover])

        assert resp.status_code == 422
        assert (await Clip.get(cover.id)).full_song_of is None

    async def test_an_extend_of_another_song(self, client, settings) -> None:
        user, workspace, seed, steps, song, _rejected = await _build("fold-other@example.com")
        other = await _clip(user, workspace, "Other")
        stranger = await _clip(user, workspace, "Other (extended)", parent=other, mode="extend")

        resp = await _fold(client, settings, user, song, seed, [stranger])

        assert resp.status_code == 422

    async def test_a_song_not_grown_from_that_seed(self, client, settings) -> None:
        user, workspace, seed, steps, song, _rejected = await _build("fold-wrong-seed@example.com")
        other = await _clip(user, workspace, "Other")

        resp = await _fold(client, settings, user, song, other, steps)

        assert resp.status_code == 422

    async def test_someone_elses_clips(self, client, settings) -> None:
        owner, _, seed, steps, song, _rejected = await _build("fold-owner@example.com")
        intruder = await make_user("fold-intruder@example.com")

        resp = await _fold(client, settings, intruder, song, seed, steps)

        assert resp.status_code == 404
        for step in steps:
            assert (await Clip.get(step.id)).full_song_of is None
