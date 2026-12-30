"""Tests for the public models-list endpoint (US-16.4).

The endpoint is a pure read over :data:`acemusic.constants.MODELS` enriched with
display metadata, so these tests need no database — they drive the app directly.
"""

import httpx
import pytest

from acemusic.api.main import API_V1_PREFIX, create_app
from acemusic.api.settings import ApiSettings
from acemusic.constants import MODELS


def _async_client(app) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(transport=transport, base_url="http://testserver")


@pytest.fixture
def app():
    # No Mongo needed; minimal settings with a valid-length JWT secret. Not the developer's .env, and ACE Music off as
    # in production's default, whatever the environment says, so its listing never depends on the machine.
    settings = ApiSettings(
        _env_file=None, jwt_secret_key="test-secret-key-at-least-32-bytes-long-xx", ace_enabled=False
    )
    return create_app(settings)


@pytest.fixture
async def client(app):
    async with _async_client(app) as ac:
        yield ac


class TestListModels:
    async def test_public_no_auth_required(self, client):
        resp = await client.get(f"{API_V1_PREFIX}/models")
        assert resp.status_code == 200

    async def test_returns_all_registry_models(self, client):
        resp = await client.get(f"{API_V1_PREFIX}/models")
        body = resp.json()
        keys = {m["key"] for m in body["models"]}
        # Our engine's models. ACE Music is off by default, so it is not listed.
        assert keys == set(MODELS.keys())


class TestAceMusicListing:
    """ACE Music (services/ace_music.py) is hidden entirely until go-live: no partner name or price while off."""

    _BASE = {"jwt_secret_key": "test-secret-key-at-least-32-bytes-long-xx"}

    async def _models(self, **overrides) -> list[dict]:
        settings = ApiSettings(_env_file=None, **self._BASE, **overrides)
        async with _async_client(create_app(settings)) as ac:
            resp = await ac.get(f"{API_V1_PREFIX}/models")
        assert resp.status_code == 200
        return resp.json()["models"]

    async def test_switched_off_it_is_not_listed_and_nothing_names_it(self):
        models = await self._models(ace_enabled=False, ace_api_key="ace-test-key")
        assert "ace-music-v1.1" not in {m["key"] for m in models}
        assert not any("ACE Music" in m["display_name"] or m["category"] == "ACE Music" for m in models)
        assert all(m["credits"] is None for m in models)

    async def test_switched_on_without_its_key_it_is_not_listed(self):
        models = await self._models(ace_enabled=True, ace_api_key=None)
        assert "ace-music-v1.1" not in {m["key"] for m in models}

    async def test_switched_on_it_is_listed_available_with_its_price(self):
        models = await self._models(ace_enabled=True, ace_api_key="ace-test-key")
        entry = next(m for m in models if m["key"] == "ace-music-v1.1")
        assert entry["available"] is True and entry["pro_only"] is True
        assert entry["credits"] == 3.0

    async def test_each_model_has_display_and_technical_metadata(self, client):
        resp = await client.get(f"{API_V1_PREFIX}/models")
        for m in resp.json()["models"]:
            for field in ("key", "display_name", "category", "description", "pro_only", "vram", "steps", "dit_size"):
                assert field in m, f"{m['key']} missing {field}"
            if m["key"] == "ace-music-v1.1":
                continue
            # Technical fields mirror the constants registry exactly.
            assert m["description"] == MODELS[m["key"]]["description"]
            assert m["vram"] == MODELS[m["key"]]["vram"]
            assert m["dit_size"] == MODELS[m["key"]]["dit_size"]

    async def test_xl_variants_marked_pro_only(self, client):
        resp = await client.get(f"{API_V1_PREFIX}/models")
        by_key = {m["key"]: m for m in resp.json()["models"]}
        assert by_key["xl-base"]["pro_only"] is True
        assert by_key["xl-sft"]["pro_only"] is True
        assert by_key["xl-turbo"]["pro_only"] is True
        # Non-XL variants are available to all tiers.
        assert by_key["base"]["pro_only"] is False
        assert by_key["turbo"]["pro_only"] is False
        assert by_key["sft"]["pro_only"] is False


async def _availability(settings: ApiSettings) -> dict[str, bool]:
    async with _async_client(create_app(settings)) as ac:
        resp = await ac.get(f"{API_V1_PREFIX}/models")
    assert resp.status_code == 200
    # ACE Music's availability is its own switch (tests/test_ace_music.py), not our engine's.
    return {m["key"]: m["available"] for m in resp.json()["models"] if m["key"] != "ace-music-v1.1"}


class TestAvailability:
    """Where RunPod is the preferred engine, only its loaded models are offered; elsewhere nothing changes."""

    _BASE = {"jwt_secret_key": "test-secret-key-at-least-32-bytes-long-xx"}
    _RUNPOD = {"runpod_api_key": "rp-key", "runpod_endpoint_id": "ep-1"}

    @pytest.mark.parametrize("preference", ["local_first", "local_only"])
    async def test_every_model_available_without_a_runpod_preference(self, preference):
        settings = ApiSettings(
            _env_file=None, **self._BASE, **self._RUNPOD, compute_preference=preference, runpod_models="turbo"
        )
        assert set((await _availability(settings)).values()) == {True}

    async def test_every_model_available_when_runpod_is_not_configured(self):
        settings = ApiSettings(_env_file=None, **self._BASE, compute_preference="remote_only", runpod_models="turbo")
        assert set((await _availability(settings)).values()) == {True}

    @pytest.mark.parametrize("preference", ["remote_only", "remote_first"])
    async def test_only_loaded_models_available_where_runpod_is_preferred(self, preference):
        settings = ApiSettings(
            _env_file=None, **self._BASE, **self._RUNPOD, compute_preference=preference, runpod_models="turbo"
        )
        available = await _availability(settings)
        assert [key for key, ok in available.items() if ok] == ["turbo"]

    async def test_the_setting_alone_brings_a_model_back(self):
        settings = ApiSettings(
            **self._BASE, **self._RUNPOD, compute_preference="remote_only", runpod_models="turbo,base"
        )
        available = await _availability(settings)
        assert available["base"] is True and available["xl-base"] is False
