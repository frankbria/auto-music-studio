"""Unit tests for the RunPod serverless handler (US-11.3, ``docker/handler.py``).

The handler lives in ``docker/`` (it is copied into the Docker image), not inside the
``acemusic`` package, so it is loaded by path. All HTTP (httpx), the subprocess spawn,
and ``time.sleep`` are patched so these tests run in CI without Docker, a GPU, model
weights, or the network.

The handler must speak the *real* ACE-Step API contract (mirroring
:class:`acemusic.client.AceStepClient`): the ``{"data": ..., "code": 200}`` envelope,
``/query_result`` with ``{"task_id_list": [...]}``, and integer status codes
(0=pending, 1=completed, 2=failed). Its returned ``output`` uses the
``{"status", "audio_urls"}`` shape the platform's ``RunPodClient._extract_audio_urls``
(US-11.2) already understands.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest

_HANDLER_PATH = Path(__file__).resolve().parent.parent / "docker" / "handler.py"


def _load_handler():
    """Load docker/handler.py as a standalone module (fresh globals each call)."""
    spec = importlib.util.spec_from_file_location("acestep_handler", _HANDLER_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def handler_mod():
    return _load_handler()


@pytest.fixture(autouse=True)
def _server_output_in_tmp(handler_mod, monkeypatch, tmp_path):
    """The server's output file goes to the test's own folder, not the machine's /tmp."""
    monkeypatch.setattr(handler_mod, "DEFAULT_SERVER_OUTPUT", str(tmp_path / "acestep-server.log"))
    monkeypatch.delenv("ACESTEP_SERVER_OUTPUT", raising=False)


@pytest.fixture(autouse=True)
def _volume_mounted(handler_mod, monkeypatch):
    """Most tests are about requests, not mounts: treat the volume as present. TestModelVolume loads its own module."""
    monkeypatch.setattr(handler_mod, "require_model_volume", lambda env: None)
    monkeypatch.setattr(handler_mod, "require_model_weights", lambda checkpoints, env: None)


class TestModelVolume:
    """A serverless worker without its network volume fails loudly instead of downloading the models every start."""

    @pytest.fixture
    def real(self, monkeypatch, tmp_path):
        mod = _load_handler()
        monkeypatch.setattr(mod, "SERVERLESS_VOLUME_ROOT", str(tmp_path / "runpod-volume"))
        return mod

    @pytest.mark.parametrize("hf_home", [None, "/workspace/models/.cache"])
    def test_no_volume_fails_the_job_before_starting_anything(self, real, hf_home):
        env = {} if hf_home is None else {"HF_HOME": hf_home}
        with patch.dict(real.os.environ, env, clear=True), patch.object(real, "start_api_server") as start:
            out = real.handler({"input": {"prompt": "x"}})
        assert out["status"] == "failed"
        assert "no network volume is mounted" in out["error"]
        start.assert_not_called()

    def test_a_mounted_volume_passes(self, real):
        os.mkdir(real.SERVERLESS_VOLUME_ROOT)
        real.require_model_volume({})

    def test_an_explicit_hf_home_is_trusted(self, real):
        real.require_model_volume({"HF_HOME": "/models/.cache"})


def _resp(json_data: dict, status_code: int = 200) -> MagicMock:
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = status_code
    resp.json.return_value = json_data
    resp.text = str(json_data)
    if status_code >= 400:
        resp.raise_for_status.side_effect = httpx.HTTPStatusError("error", request=MagicMock(), response=resp)
    else:
        resp.raise_for_status.return_value = None
    return resp


def _release(task_id: str = "task-1") -> MagicMock:
    """A /release_task response in the real `{data: {...}, code: 200}` envelope."""
    return _resp({"data": {"task_id": task_id}, "code": 200, "error": None})


def _query(status: int, *, result: str = "[]", error=None) -> MagicMock:
    """A /query_result response: data is a list of items with integer status."""
    return _resp({"data": [{"status": status, "result": result, "error": error}], "code": 200})


def _health(models: bool = True, llm: bool = False, lm_path: str = "") -> MagicMock:
    """A GET /health response as ACE-Step's ``model_service_routes.py`` writes it."""
    return _resp(
        {
            "data": {
                "status": "ok",
                "models_initialized": models,
                "llm_initialized": llm,
                "loaded_model": "acestep-v15-turbo" if models else None,
                "loaded_lm_model": lm_path or None,
            },
            "code": 200,
        }
    )


def _ready_server(health: MagicMock | None = None):
    """A fake ``httpx.get`` for a server that has loaded its models: /v1/stats answers, /health says loaded."""
    health = health or _health()

    def get(url, headers=None, timeout=None):
        return health if url.endswith("/health") else _resp({"data": {}})

    return get


_RESULT_TWO_CLIPS = '[{"file": "/v1/audio?path=a.wav"}, {"file": "/v1/audio?path=b.wav"}]'
_RESULT_ONE_CLIP = '[{"file": "/v1/audio?path=a.wav"}]'


def _audio_resp(body: bytes) -> MagicMock:
    """A /v1/audio download response carrying raw clip bytes."""
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = 200
    resp.content = body
    resp.raise_for_status.return_value = None
    return resp


def _mock_boto3():
    """A stand-in boto3 whose S3 client records uploads and mints predictable URLs."""
    client = MagicMock()
    client.generate_presigned_url.side_effect = lambda op, Params, ExpiresIn: f"https://s3.test/{Params['Key']}?sig"
    module = MagicMock()
    module.client.return_value = client
    return module, client


class TestLinkCheckpoints:
    """ACE-Step's checkpoints folder is linked onto the volume, so models download there once."""

    def test_links_the_folder_beside_the_cache(self, handler_mod, tmp_path):
        cache = tmp_path / "volume" / "models" / ".cache"
        link = tmp_path / "app" / "checkpoints"
        link.parent.mkdir()
        target = handler_mod.link_checkpoints(str(cache), link=str(link))
        assert target == str(tmp_path / "volume" / "models" / "checkpoints")
        assert link.is_symlink() and os.readlink(link) == target

    def test_keeps_shipped_files_and_never_overwrites_the_volume(self, handler_mod, tmp_path):
        cache = tmp_path / "volume" / "models" / ".cache"
        target = tmp_path / "volume" / "models" / "checkpoints"
        (target / "acestep-v15-turbo").mkdir(parents=True)
        (target / "acestep-v15-turbo" / "weights").write_text("from the volume")
        link = tmp_path / "app" / "checkpoints"
        (link / "acestep-v15-turbo").mkdir(parents=True)
        (link / "acestep-v15-turbo" / "weights").write_text("from the image")
        (link / "README").write_text("shipped")

        handler_mod.link_checkpoints(str(cache), link=str(link))

        assert link.is_symlink()
        assert (target / "acestep-v15-turbo" / "weights").read_text() == "from the volume"
        assert (target / "README").read_text() == "shipped"

    def test_merges_a_model_folder_both_sides_hold_without_losing_files(self, handler_mod, tmp_path):
        # Codex, #851: a partly downloaded folder on the volume must gain the image's extra files, not lose them.
        cache = tmp_path / "volume" / "models" / ".cache"
        target = tmp_path / "volume" / "models" / "checkpoints"
        (target / "acestep-v15-turbo").mkdir(parents=True)
        (target / "acestep-v15-turbo" / "model.safetensors").write_text("volume")
        link = tmp_path / "app" / "checkpoints"
        (link / "acestep-v15-turbo" / "sub").mkdir(parents=True)
        (link / "acestep-v15-turbo" / "model.safetensors").write_text("image")
        (link / "acestep-v15-turbo" / "config.json").write_text("{}")
        (link / "acestep-v15-turbo" / "sub" / "extra.bin").write_text("x")

        handler_mod.link_checkpoints(str(cache), link=str(link))

        assert (target / "acestep-v15-turbo" / "model.safetensors").read_text() == "volume"
        assert (target / "acestep-v15-turbo" / "config.json").read_text() == "{}"
        assert (target / "acestep-v15-turbo" / "sub" / "extra.bin").read_text() == "x"

    @pytest.mark.parametrize("cache_under", ["", "sub/deeper"])
    def test_a_cache_inside_the_checkpoints_folder_fails_loudly(self, handler_mod, tmp_path, cache_under):
        # Codex and QA, #851: with HF_HOME inside ACE-Step's folder, linking would delete the models, and leaving it
        # unlinked would download them again on every cold start. So it raises, which fails the job with a message.
        app = tmp_path / "app"
        link = app / "checkpoints"
        (link / "acestep-v15-turbo").mkdir(parents=True)
        (link / "acestep-v15-turbo" / "weights").write_text("keep")
        base = link / cache_under if cache_under else app
        with pytest.raises(OSError, match="point it at the volume"):
            handler_mod.link_checkpoints(str(base / ".cache"), link=str(link))
        assert not link.is_symlink()
        assert (link / "acestep-v15-turbo" / "weights").read_text() == "keep"

    def test_a_cache_reached_through_a_symlinked_folder_fails_loudly(self, handler_mod, tmp_path):
        # Codex, #851: /mnt/models is a symlink to the ACE-Step folder, so /mnt/models/checkpoints is the link itself.
        app = tmp_path / "app"
        link = app / "checkpoints"
        (link / "acestep-v15-turbo").mkdir(parents=True)
        (link / "acestep-v15-turbo" / "weights").write_text("keep")
        (tmp_path / "mnt").mkdir()
        (tmp_path / "mnt" / "models").symlink_to(app)
        with pytest.raises(OSError, match="point it at the volume"):
            handler_mod.link_checkpoints(str(tmp_path / "mnt" / "models" / ".cache"), link=str(link))
        assert (link / "acestep-v15-turbo" / "weights").read_text() == "keep"

    def test_a_correct_link_is_left_alone_without_a_false_alarm(self, handler_mod, tmp_path):
        # QA, #851: on a warm worker the link resolves to the target; that must not read as "inside".
        cache = tmp_path / "volume" / "models" / ".cache"
        link = tmp_path / "app" / "checkpoints"
        link.parent.mkdir()
        target = handler_mod.link_checkpoints(str(cache), link=str(link))
        with patch.object(handler_mod.os, "symlink") as symlink:
            assert handler_mod.link_checkpoints(str(cache), link=str(link)) == target
        symlink.assert_not_called()

    def test_is_idempotent_across_warm_invocations(self, handler_mod, tmp_path):
        cache = tmp_path / "volume" / "models" / ".cache"
        link = tmp_path / "app" / "checkpoints"
        link.parent.mkdir()
        first = handler_mod.link_checkpoints(str(cache), link=str(link))
        assert handler_mod.link_checkpoints(str(cache), link=str(link)) == first
        assert os.readlink(link) == first


class TestStartupBudget:
    @pytest.mark.parametrize(
        ("raw", "attempts"),
        [
            (None, 480),
            ("", 480),
            ("600", 600),
            ("90.5", 90),
            ("5m", 480),
            ("0", 1),
            ("-3", 1),
            ("NaN", 480),
            ("inf", 480),
            ("-inf", 480),
        ],
    )
    def test_reads_seconds_and_falls_back_on_nonsense(self, handler_mod, raw, attempts):
        assert handler_mod._startup_attempts(raw) == attempts

    def test_an_unusable_volume_fails_the_job_with_a_clear_message(self, handler_mod):
        with patch.object(handler_mod, "start_api_server", side_effect=PermissionError("read-only")):
            out = handler_mod.handler({"input": {"prompt": "x"}})
        assert out["status"] == "failed"
        assert "model folder on the volume unusable" in out["error"]


class TestStartApiServer:
    @pytest.fixture(autouse=True)
    def _no_real_checkpoint_link(self, handler_mod, monkeypatch):
        # The link touches /app and the volume; it has its own tests above.
        monkeypatch.setattr(handler_mod, "link_checkpoints", lambda cache: f"{cache}/../checkpoints")

    def test_spawns_from_app_dir_with_api_key_and_hf_home(self, handler_mod, monkeypatch):
        monkeypatch.setenv("ACESTEP_API_KEY", "secret-key")
        monkeypatch.delenv("HF_HOME", raising=False)
        monkeypatch.setattr(handler_mod, "SERVERLESS_VOLUME_ROOT", "/nonexistent-runpod-volume")
        popen = MagicMock()
        popen.return_value.poll.return_value = None
        with (
            patch.object(handler_mod.subprocess, "Popen", popen),
            patch.object(handler_mod.httpx, "get", side_effect=_ready_server()),
            patch.object(handler_mod.time, "sleep"),
        ):
            assert handler_mod.start_api_server() is True
        args, kwargs = popen.call_args
        assert args[0] == ["uv", "run", "acestep-api"]
        # Runs from the installed project (has the venv), NOT the weights volume.
        assert kwargs["cwd"] == handler_mod.APP_DIR
        assert kwargs["env"]["ACESTEP_API_KEY"] == "secret-key"
        # Weights load from the Network Volume cache via HF_HOME.
        assert kwargs["env"]["HF_HOME"] == handler_mod.MODEL_CACHE

    def test_respects_preset_hf_home(self, handler_mod, monkeypatch):
        monkeypatch.setenv("HF_HOME", "/custom/cache")
        popen = MagicMock()
        popen.return_value.poll.return_value = None
        with (
            patch.object(handler_mod.subprocess, "Popen", popen),
            patch.object(handler_mod.httpx, "get", side_effect=_ready_server()),
            patch.object(handler_mod.time, "sleep"),
        ):
            handler_mod.start_api_server()
        assert popen.call_args.kwargs["env"]["HF_HOME"] == "/custom/cache"

    def _spawned_hf_home(self, handler_mod) -> str:
        popen = MagicMock()
        popen.return_value.poll.return_value = None
        with (
            patch.object(handler_mod.subprocess, "Popen", popen),
            patch.object(handler_mod.httpx, "get", side_effect=_ready_server()),
            patch.object(handler_mod.time, "sleep"),
        ):
            handler_mod.start_api_server()
        return popen.call_args.kwargs["env"]["HF_HOME"]

    def test_serverless_mount_wins_over_image_default(self, handler_mod, monkeypatch, tmp_path):
        # #799: serverless endpoints mount the volume at /runpod-volume, while the image
        # ENV HF_HOME points under /workspace (container disk there). The handler must
        # switch to the volume cache when the serverless mount exists.
        volume = tmp_path / "runpod-volume"
        volume.mkdir()
        monkeypatch.setattr(handler_mod, "SERVERLESS_VOLUME_ROOT", str(volume))
        monkeypatch.setenv("HF_HOME", handler_mod.POD_MODEL_CACHE)  # the Dockerfile ENV
        assert self._spawned_hf_home(handler_mod) == f"{volume}/models/.cache"

    def test_serverless_mount_used_when_hf_home_unset(self, handler_mod, monkeypatch, tmp_path):
        volume = tmp_path / "runpod-volume"
        volume.mkdir()
        monkeypatch.setattr(handler_mod, "SERVERLESS_VOLUME_ROOT", str(volume))
        monkeypatch.delenv("HF_HOME", raising=False)
        assert self._spawned_hf_home(handler_mod) == f"{volume}/models/.cache"

    def test_pod_keeps_workspace_cache_without_serverless_mount(self, handler_mod, monkeypatch, tmp_path):
        monkeypatch.setattr(handler_mod, "SERVERLESS_VOLUME_ROOT", str(tmp_path / "absent"))
        monkeypatch.setenv("HF_HOME", handler_mod.POD_MODEL_CACHE)
        assert self._spawned_hf_home(handler_mod) == "/workspace/models/.cache"

    def test_explicit_hf_home_beats_serverless_mount(self, handler_mod, monkeypatch, tmp_path):
        volume = tmp_path / "runpod-volume"
        volume.mkdir()
        monkeypatch.setattr(handler_mod, "SERVERLESS_VOLUME_ROOT", str(volume))
        monkeypatch.setenv("HF_HOME", "/custom/cache")
        assert self._spawned_hf_home(handler_mod) == "/custom/cache"

    def test_serverless_cache_matches_setup_script_layout(self, handler_mod, monkeypatch, tmp_path):
        # runpod-setup.py writes models/.cache at the volume root (mounted at /workspace
        # on its pod); serverless must read the same relative path under its mount.
        assert handler_mod.POD_MODEL_CACHE == "/workspace/models/.cache"
        assert handler_mod.SERVERLESS_VOLUME_ROOT == "/runpod-volume"
        volume = tmp_path / "runpod-volume"
        volume.mkdir()
        monkeypatch.setattr(handler_mod, "SERVERLESS_VOLUME_ROOT", str(volume))
        assert handler_mod.resolve_model_cache({}) == f"{volume}/models/.cache"

    def test_returns_false_when_never_healthy(self, handler_mod):
        popen = MagicMock()
        popen.return_value.poll.return_value = None  # still running, just never answering
        with (
            patch.object(handler_mod.subprocess, "Popen", popen),
            patch.object(handler_mod.httpx, "get", side_effect=httpx.ConnectError("down")),
            patch.object(handler_mod.time, "sleep") as sleep,
        ):
            assert handler_mod.start_api_server() is False
        # Polled the full budget before giving up.
        assert sleep.call_count == handler_mod._HEALTH_ATTEMPTS

    def test_reuses_already_running_process(self, handler_mod):
        running = MagicMock()
        running.poll.return_value = None  # still alive
        handler_mod.api_process = running
        popen = MagicMock()
        with (
            patch.object(handler_mod.subprocess, "Popen", popen),
            patch.object(handler_mod.httpx, "get", side_effect=_ready_server()),
            patch.object(handler_mod.time, "sleep"),
        ):
            assert handler_mod.start_api_server() is True
        popen.assert_not_called()


def _acestep_auth_server(popen: MagicMock):
    """A fake ``GET /v1/stats`` that applies ACE-Step's own auth rule to the env the server was spawned with.

    ``acestep/api_server.py`` reads ``os.getenv("ACESTEP_API_KEY", None)`` and
    ``acestep/api/http/auth.py`` enforces auth for any key that is not ``None`` — an empty
    string included — answering 401 to a request without a matching ``Authorization`` header.
    """

    def get(url, headers=None, timeout=None):
        if url.endswith("/health"):  # ACE-Step's /health needs no key
            return _health()
        server_key = popen.call_args.kwargs["env"].get("ACESTEP_API_KEY")
        if server_key is None:
            return _resp({"data": {}})
        sent = (headers or {}).get("Authorization", "")
        token = sent[7:] if sent.startswith("Bearer ") else sent
        return _resp({"detail": "Invalid API key"}, 401) if not sent or token != server_key else _resp({"data": {}})

    return get


class TestApiKeyContract:
    """The handler and the ACE-Step server it spawns must agree on the key (24 Dec: every probe got 401).

    The endpoint set no ``ACESTEP_API_KEY``. The handler passed the server an empty one, which
    ACE-Step treats as auth on, and probed ``/v1/stats`` without a header, so the server that
    was up in 22 s was refused for the whole 300 s budget and the song failed.
    """

    @pytest.fixture(autouse=True)
    def _no_real_checkpoint_link(self, handler_mod, monkeypatch):
        monkeypatch.setattr(handler_mod, "link_checkpoints", lambda cache: f"{cache}/../checkpoints")

    @pytest.fixture
    def popen(self):
        popen = MagicMock()
        popen.return_value.poll.return_value = None
        return popen

    @pytest.mark.parametrize("key", [None, "", "a-real-key"])
    def test_the_server_answers_the_handlers_health_probe(self, handler_mod, monkeypatch, popen, key):
        if key is None:
            monkeypatch.delenv("ACESTEP_API_KEY", raising=False)
        else:
            monkeypatch.setenv("ACESTEP_API_KEY", key)
        with (
            patch.object(handler_mod.subprocess, "Popen", popen),
            patch.object(handler_mod.httpx, "get", _acestep_auth_server(popen)),
            patch.object(handler_mod.time, "sleep") as sleep,
        ):
            assert handler_mod.start_api_server() is True
        sleep.assert_not_called()

    @pytest.mark.parametrize("key", [None, ""])
    def test_no_key_means_the_server_runs_without_one(self, handler_mod, monkeypatch, popen, key):
        if key is None:
            monkeypatch.delenv("ACESTEP_API_KEY", raising=False)
        else:
            monkeypatch.setenv("ACESTEP_API_KEY", key)
        get = MagicMock(side_effect=_ready_server())
        with (
            patch.object(handler_mod.subprocess, "Popen", popen),
            patch.object(handler_mod.httpx, "get", get),
            patch.object(handler_mod.time, "sleep"),
        ):
            handler_mod.start_api_server()
        assert "ACESTEP_API_KEY" not in popen.call_args.kwargs["env"]
        assert get.call_args.kwargs["headers"] == {}

    def test_a_key_is_sent_on_every_local_request(self, handler_mod, monkeypatch, popen):
        monkeypatch.setenv("ACESTEP_API_KEY", "k1")
        get = MagicMock(side_effect=_ready_server())
        post = MagicMock(side_effect=[_release("t"), _query(0), _query(1, result="[]")])
        with (
            patch.object(handler_mod.subprocess, "Popen", popen),
            patch.object(handler_mod.httpx, "get", get),
            patch.object(handler_mod.httpx, "post", post),
            patch.object(handler_mod.time, "sleep"),
        ):
            handler_mod.handler({"input": {"prompt": "x"}})
        bearer = {"Authorization": "Bearer k1"}
        assert get.call_args.kwargs["headers"] == bearer
        assert [c.kwargs["headers"] for c in post.call_args_list] == [bearer, bearer, bearer]

    @pytest.mark.parametrize("status", [401, 403])
    def test_a_refused_key_fails_at_once_with_the_reason(self, handler_mod, monkeypatch, popen, status):
        monkeypatch.setenv("ACESTEP_API_KEY", "k1")
        post = MagicMock()
        with (
            patch.object(handler_mod.subprocess, "Popen", popen),
            patch.object(handler_mod.httpx, "get", return_value=_resp({"detail": "Invalid API key"}, status)),
            patch.object(handler_mod.httpx, "post", post),
            patch.object(handler_mod.time, "sleep") as sleep,
        ):
            out = handler_mod.handler({"input": {}})
        assert out["status"] == "failed"
        assert out["error"].startswith("ACE-Step API server failed to start: it refused the handler's API key")
        assert f"HTTP {status}" in out["error"]
        assert "k1" not in out["error"]
        sleep.assert_not_called()  # not 300 one-second waits
        post.assert_not_called()

    @pytest.mark.parametrize("server_running", [False, True])
    def test_a_non_ascii_key_fails_the_job_instead_of_crashing(self, handler_mod, monkeypatch, popen, server_running):
        # httpx can't put a non-ASCII value in a header (UnicodeEncodeError, not an HTTPError).
        monkeypatch.setenv("ACESTEP_API_KEY", "cl\u00e9")
        if server_running:  # a warm worker skips the spawn and goes straight to the probe
            handler_mod.api_process = popen.return_value
        get, post = MagicMock(), MagicMock()
        with (
            patch.object(handler_mod.subprocess, "Popen", popen),
            patch.object(handler_mod.httpx, "get", get),
            patch.object(handler_mod.httpx, "post", post),
            patch.object(handler_mod.time, "sleep"),
        ):
            out = handler_mod.handler({"input": {}})
        assert out == {
            "status": "failed",
            "error": "ACESTEP_API_KEY must contain only ASCII characters",
            "audio_urls": [],
        }
        if not server_running:
            popen.assert_not_called()
        get.assert_not_called()
        post.assert_not_called()

    def test_a_server_that_exits_fails_at_once_with_its_exit_code(self, handler_mod, popen):
        popen.return_value.poll.return_value = 1
        handler_mod.api_process = None
        get = MagicMock(side_effect=httpx.ConnectError("refused"))
        with (
            patch.object(handler_mod.subprocess, "Popen", popen),
            patch.object(handler_mod.httpx, "get", get),
            patch.object(handler_mod.time, "sleep") as sleep,
        ):
            out = handler_mod.handler({"input": {}})
        assert out == {
            "status": "failed",
            "error": "ACE-Step API server failed to start: the server process exited with code 1"
            f" (its output is in {handler_mod.DEFAULT_SERVER_OUTPUT} on the worker)",
            "audio_urls": [],
        }
        sleep.assert_not_called()


class TestHandlerHappyPath:
    def test_returns_completed_with_audio_urls(self, handler_mod):
        post = MagicMock(side_effect=[_release("t9"), _query(1, result=_RESULT_TWO_CLIPS)])
        with (
            patch.object(handler_mod, "start_api_server", return_value=True),
            patch.object(handler_mod.httpx, "post", post),
            patch.object(handler_mod.time, "sleep"),
        ):
            out = handler_mod.handler({"input": {"prompt": "lofi beats"}})
        assert out["status"] == "completed"
        assert out["audio_urls"] == [
            "http://localhost:8001/v1/audio?path=a.wav",
            "http://localhost:8001/v1/audio?path=b.wav",
        ]

    def test_submit_unwraps_data_envelope_and_uses_task_id_list(self, handler_mod):
        post = MagicMock(side_effect=[_release("abc"), _query(1, result=_RESULT_TWO_CLIPS)])
        with (
            patch.object(handler_mod, "start_api_server", return_value=True),
            patch.object(handler_mod.httpx, "post", post),
            patch.object(handler_mod.time, "sleep"),
        ):
            handler_mod.handler({"input": {"prompt": "x"}})
        release_call, query_call = post.call_args_list
        assert release_call.args[0].endswith("/release_task")
        assert release_call.kwargs["json"] == {"prompt": "x"}
        assert query_call.args[0].endswith("/query_result")
        assert query_call.kwargs["json"] == {"task_id_list": ["abc"]}

    def test_polls_while_pending_then_completes(self, handler_mod):
        post = MagicMock(side_effect=[_release("t"), _query(0), _query(0), _query(1, result=_RESULT_TWO_CLIPS)])
        with (
            patch.object(handler_mod, "start_api_server", return_value=True),
            patch.object(handler_mod.httpx, "post", post),
            patch.object(handler_mod.time, "sleep") as sleep,
        ):
            out = handler_mod.handler({"input": {}})
        assert out["status"] == "completed"
        assert sleep.call_count == 2  # slept between the two pending polls


class TestWriteLyrics:
    """write_lyrics: lyrics come from /v1/create_sample, then the song keeps its own length."""

    def _run(self, handler_mod, post_side_effect, payload):
        post = MagicMock(side_effect=post_side_effect)
        with (
            patch.object(handler_mod, "start_api_server", return_value=True),
            patch.object(handler_mod.httpx, "post", post),
            patch.object(handler_mod.time, "sleep"),
        ):
            out = handler_mod.handler({"input": payload})
        return out, post

    def test_lyrics_are_written_first_and_the_length_is_kept(self, handler_mod):
        sample = _resp({"data": {"lyrics": "[Verse]\nhello", "duration": 410}, "code": 200, "error": None})
        out, post = self._run(
            handler_mod,
            [sample, _release("t"), _query(1, result=_RESULT_TWO_CLIPS)],
            {"prompt": "a love song", "write_lyrics": True, "audio_duration": 120, "lm_temperature": 1.15},
        )
        assert out["status"] == "completed"
        sample_call, release_call, _ = post.call_args_list
        assert sample_call.args[0].endswith("/v1/create_sample")
        assert sample_call.kwargs["json"] == {"query": "a love song", "instrumental": False, "temperature": 1.15}
        sent = release_call.kwargs["json"]
        assert sent["lyrics"] == "[Verse]\nhello"
        assert sent["audio_duration"] == 120  # not the 410 s the sample chose
        assert "write_lyrics" not in sent

    def test_without_the_flag_no_lyrics_are_asked_for(self, handler_mod):
        out, post = self._run(
            handler_mod, [_release("t"), _query(1, result=_RESULT_TWO_CLIPS)], {"prompt": "x", "lyrics": "la"}
        )
        assert out["status"] == "completed"
        assert post.call_args_list[0].args[0].endswith("/release_task")

    @pytest.mark.parametrize(
        "answer",
        [
            {"data": None, "code": 500, "error": "Failed to create sample"},
            {"data": {"lyrics": "  "}, "code": 200, "error": None},
        ],
    )
    def test_no_lyrics_fails_the_job_instead_of_an_instrumental(self, handler_mod, answer):
        out, post = self._run(handler_mod, [_resp(answer), _resp(answer)], {"prompt": "x", "write_lyrics": True})
        assert out["status"] == "failed"
        assert "could not write lyrics" in out["error"]
        assert post.call_count == 2  # one retry, and no song was started
        assert all(call.args[0].endswith("/v1/create_sample") for call in post.call_args_list)

    _TAGS_ONLY = "[Piano Intro - Gentle arpeggios]\n\n[Instrumental Section]\n\n[Outro - Music fades out]"

    def test_tag_only_lyrics_are_asked_for_once_more_with_a_vocal_hint(self, handler_mod):
        tags = _resp({"data": {"lyrics": self._TAGS_ONLY}, "code": 200, "error": None})
        sung = _resp({"data": {"lyrics": "[Verse]\nsoft light on the water"}, "code": 200, "error": None})
        out, post = self._run(
            handler_mod,
            [tags, sung, _release("t"), _query(1, result=_RESULT_TWO_CLIPS)],
            {"prompt": "warm acoustic pop, soft piano.", "write_lyrics": True, "audio_duration": 30},
        )
        assert out["status"] == "completed"
        first, retry, release_call, _ = post.call_args_list
        assert first.kwargs["json"]["query"] == "warm acoustic pop, soft piano."
        assert retry.kwargs["json"]["query"] == f"warm acoustic pop, soft piano. {handler_mod._VOCAL_HINT}"
        assert retry.kwargs["json"]["instrumental"] is False
        assert release_call.kwargs["json"]["lyrics"] == "[Verse]\nsoft light on the water"

    def test_tag_only_lyrics_twice_fail_the_job_and_say_why(self, handler_mod):
        tags = {"data": {"lyrics": self._TAGS_ONLY}, "code": 200, "error": None}
        out, post = self._run(handler_mod, [_resp(tags), _resp(tags)], {"prompt": "", "write_lyrics": True})
        assert out["status"] == "failed"
        assert "only section tags" in out["error"]
        assert post.call_count == 2
        assert post.call_args_list[1].kwargs["json"]["query"] == handler_mod._VOCAL_HINT

    @pytest.mark.parametrize(
        ("lyrics", "expected"),
        [
            ("[Verse]\nhello", True),
            ("just one line", True),
            ("[Intro]\n(humming)\n[Outro]", False),
            ("[Instrumental]", False),
            ("  \n ", False),
            ("", False),
            (None, False),
            (42, False),
        ],
    )
    def test_has_sung_words(self, handler_mod, lyrics, expected):
        assert handler_mod._has_sung_words(lyrics) is expected

    def test_vocal_hint_matches_the_platform_copy(self, handler_mod):
        from acemusic.engine_request import VOCAL_HINT

        assert handler_mod._VOCAL_HINT == VOCAL_HINT

    def test_an_http_error_from_create_sample_fails_the_job(self, handler_mod):
        out, _ = self._run(handler_mod, [_resp({}, status_code=503)], {"prompt": "x", "write_lyrics": True})
        assert out["status"] == "failed"


class TestHandlerFailurePaths:
    def test_a_failed_job_logs_one_line_with_its_id_and_a_fixed_reason(self, handler_mod, caplog):
        post = MagicMock(side_effect=[_release("t"), _query(2, error="CUDA OOM on GPU")])
        with (
            patch.object(handler_mod, "start_api_server", return_value=True),
            patch.object(handler_mod.httpx, "post", post),
            patch.object(handler_mod.time, "sleep"),
            caplog.at_level(logging.INFO),
        ):
            out = handler_mod.handler({"input": {"prompt": "kept out"}, "id": "job-oom"})
        assert out["status"] == "failed"
        errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
        assert errors == ["Job job-oom failed on the worker: out of GPU memory"]
        assert "kept out" not in caplog.text

    def test_an_engine_error_quoting_a_lyric_reaches_the_api_but_not_the_worker_log(self, handler_mod, caplog):
        lyric = "marmotviolin lyric line"
        post = MagicMock(side_effect=[_release("t"), _query(2, error=f"bad token in '{lyric}'")])
        with (
            patch.object(handler_mod, "start_api_server", return_value=True),
            patch.object(handler_mod.httpx, "post", post),
            patch.object(handler_mod.time, "sleep"),
            caplog.at_level(logging.DEBUG),
        ):
            out = handler_mod.handler({"input": {"lyrics": lyric}, "id": "job-lyric"})
        assert lyric in out["error"]  # what our API stores as Job.error_detail
        assert lyric not in caplog.text
        errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
        assert errors == ["Job job-lyric failed on the worker: engine error"]

    def test_an_unexpected_exception_fails_the_job_and_logs_only_its_kind(self, handler_mod, caplog):
        lyric = "marmotviolin lyric line"
        with (
            patch.object(handler_mod, "_handle", side_effect=KeyError(lyric)),
            caplog.at_level(logging.DEBUG),
        ):
            out = handler_mod.handler({"input": {"lyrics": lyric}, "id": "job-bug"})
        assert out["status"] == "failed" and "KeyError" in out["error"] and lyric in out["error"]
        assert lyric not in caplog.text
        assert [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR] == [
            "Job job-bug failed on the worker: worker error"
        ]

    def test_runpods_sdk_is_kept_at_info_unless_the_endpoint_asks(self, handler_mod):
        env: dict[str, str] = {}
        handler_mod.quiet_runpod_logs(env)
        assert env == {"RUNPOD_LOG_LEVEL": "INFO"}
        asked = {"RUNPOD_LOG_LEVEL": "DEBUG"}
        handler_mod.quiet_runpod_logs(asked)
        assert asked == {"RUNPOD_LOG_LEVEL": "DEBUG"}

    @pytest.mark.parametrize(
        ("error", "reason"),
        [
            ("ACE-Step API server failed to start: the server process exited with code 1", "start-up"),
            ("ACE-Step generation timed out", "timeout"),
            ("ACE-Step finished without an audio file: saving the audio failed (see x)", "no audio"),
            ("Failed to deliver audio to S3: AccessDenied for some-key", "delivery"),
            ("Couldn't download the source audio (src_audio_url): HTTP 403", "source audio download"),
            ("CUDA out of memory while decoding", "out of GPU memory"),
            ("anything the engine says, 'a lyric' included", "engine error"),
            (None, "engine error"),
        ],
    )
    def test_each_failure_kind_has_one_fixed_reason(self, handler_mod, error, reason):
        assert handler_mod.log_reason(error) == reason

    def test_failed_status_surfaces_error(self, handler_mod):
        post = MagicMock(side_effect=[_release("t"), _query(2, error="OOM on GPU")])
        with (
            patch.object(handler_mod, "start_api_server", return_value=True),
            patch.object(handler_mod.httpx, "post", post),
            patch.object(handler_mod.time, "sleep"),
        ):
            out = handler_mod.handler({"input": {}})
        assert out["status"] == "failed"
        assert "OOM on GPU" in out["error"]
        assert out["audio_urls"] == []

    @pytest.mark.parametrize(
        "result",
        [
            # What ACE-Step reports when it couldn't save the file: success, empty path.
            json.dumps([{"file": "", "wave": "", "status": 1}]),
            "[]",
            None,
        ],
    )
    def test_completed_without_an_audio_file_is_a_failure(self, handler_mod, result):
        # None: an answer with no "result" key at all.
        query = _query(1, result=result) if result is not None else _resp({"data": [{"status": 1}], "code": 200})
        post = MagicMock(side_effect=[_release("t"), query])
        with (
            patch.object(handler_mod, "start_api_server", return_value=True),
            patch.object(handler_mod.httpx, "post", post),
            patch.object(handler_mod.time, "sleep"),
            patch.object(handler_mod, "_deliver_audio") as deliver,
        ):
            out = handler_mod.handler({"input": {}})
        assert out["status"] == "failed"
        assert "without an audio file" in out["error"]
        assert out["audio_urls"] == []
        deliver.assert_not_called()

    def test_missing_task_id_returns_failed(self, handler_mod):
        post = MagicMock(return_value=_resp({"data": {}, "code": 200}))
        with (
            patch.object(handler_mod, "start_api_server", return_value=True),
            patch.object(handler_mod.httpx, "post", post),
        ):
            out = handler_mod.handler({"input": {}})
        assert out["status"] == "failed"
        assert out["audio_urls"] == []

    def test_api_server_down_returns_failed_without_http(self, handler_mod):
        post = MagicMock()
        with (
            patch.object(handler_mod, "start_api_server", return_value=False),
            patch.object(handler_mod.httpx, "post", post),
        ):
            out = handler_mod.handler({"input": {}})
        assert out["status"] == "failed"
        post.assert_not_called()

    def test_http_error_returns_failed(self, handler_mod):
        with (
            patch.object(handler_mod, "start_api_server", return_value=True),
            patch.object(handler_mod.httpx, "post", side_effect=httpx.ConnectError("refused")),
        ):
            out = handler_mod.handler({"input": {}})
        assert out["status"] == "failed"
        assert out["audio_urls"] == []

    def test_timeout_returns_failed(self, handler_mod):
        post = MagicMock(side_effect=[_release("t")] + [_query(0)] * 50)
        # monotonic jumps past the deadline after the first poll.
        clock = iter([0.0] + [handler_mod._POLL_TIMEOUT + 1] * 50)
        with (
            patch.object(handler_mod, "start_api_server", return_value=True),
            patch.object(handler_mod.httpx, "post", post),
            patch.object(handler_mod.time, "sleep"),
            patch.object(handler_mod.time, "monotonic", lambda: next(clock)),
        ):
            out = handler_mod.handler({"input": {}})
        assert out["status"] == "failed"
        assert "timed out" in out["error"].lower()


class TestFirstSongOnAFreshWorker:
    """25 Dec: a first song failed after 33 s. ACE-Step loaded its models on the first request, inside its
    event loop, so it stopped answering, and the handler's 10 s status poll timed out and failed the job."""

    @pytest.fixture(autouse=True)
    def _no_real_checkpoint_link(self, handler_mod, monkeypatch):
        monkeypatch.setattr(handler_mod, "link_checkpoints", lambda cache: f"{cache}/../checkpoints")

    @pytest.fixture
    def popen(self):
        popen = MagicMock()
        popen.return_value.poll.return_value = None
        return popen

    def test_the_server_loads_its_models_before_it_listens(self, handler_mod, monkeypatch, popen):
        monkeypatch.setenv("ACESTEP_NO_INIT", "true")  # even an endpoint setting can't bring the lazy load back
        with (
            patch.object(handler_mod.subprocess, "Popen", popen),
            patch.object(handler_mod.httpx, "get", side_effect=_ready_server()),
            patch.object(handler_mod.time, "sleep"),
        ):
            assert handler_mod.start_api_server() is True
        assert popen.call_args.kwargs["env"]["ACESTEP_NO_INIT"] == "false"

    def test_a_slow_answer_while_polling_is_waited_out(self, handler_mod):
        post = MagicMock(
            side_effect=[
                _release("t"),
                httpx.ReadTimeout("busy"),
                httpx.ReadTimeout("busy"),
                _query(0),
                _query(1, result=_RESULT_ONE_CLIP),
            ]
        )
        with (
            patch.object(handler_mod, "start_api_server", return_value=True),
            patch.object(handler_mod.httpx, "post", post),
            patch.object(handler_mod.time, "sleep"),
        ):
            out = handler_mod.handler({"input": {}})
        assert out == {"status": "completed", "audio_urls": ["http://localhost:8001/v1/audio?path=a.wav"]}

    def test_slow_answers_still_end_at_the_deadline(self, handler_mod):
        post = MagicMock(side_effect=[_release("t")] + [httpx.ReadTimeout("busy")] * 5)
        clock = iter([0.0, 1.0, handler_mod._POLL_TIMEOUT + 1])
        with (
            patch.object(handler_mod, "start_api_server", return_value=True),
            patch.object(handler_mod.httpx, "post", post),
            patch.object(handler_mod.time, "sleep"),
            patch.object(handler_mod.time, "monotonic", lambda: next(clock)),
        ):
            out = handler_mod.handler({"input": {}})
        assert out == {"status": "failed", "error": "ACE-Step generation timed out", "audio_urls": []}

    def test_a_refused_connection_while_polling_still_fails_at_once(self, handler_mod):
        post = MagicMock(side_effect=[_release("t"), httpx.ConnectError("refused")])
        with (
            patch.object(handler_mod, "start_api_server", return_value=True),
            patch.object(handler_mod.httpx, "post", post),
        ):
            out = handler_mod.handler({"input": {}})
        assert out["status"] == "failed"
        assert post.call_count == 2

    def test_ready_means_the_model_is_loaded_not_just_answering(self, handler_mod, popen):
        with (
            patch.object(handler_mod.subprocess, "Popen", popen),
            patch.object(handler_mod.httpx, "get", side_effect=_ready_server(_health(models=False))),
            patch.object(handler_mod.time, "sleep"),
        ):
            out = handler_mod.handler({"input": {}})
        assert out == {
            "status": "failed",
            "error": "ACE-Step API server failed to start: it answered, but reports its model is not loaded",
            "audio_urls": [],
        }
        # Not left running for the next job to reuse and fail on: the next job starts a fresh server.
        popen.return_value.terminate.assert_called_once()
        assert handler_mod.api_process is None

    @pytest.mark.parametrize("body", [b"", b"not json", b"[1, 2]", b'{"data": "ok"}'])
    def test_an_unreadable_health_answer_fails_the_job_cleanly(self, handler_mod, popen, body):
        bad = MagicMock(status_code=200, content=body)
        bad.json.side_effect = lambda: json.loads(body)
        with (
            patch.object(handler_mod.subprocess, "Popen", popen),
            patch.object(handler_mod.httpx, "get", side_effect=_ready_server(bad)),
            patch.object(handler_mod.time, "sleep"),
        ):
            out = handler_mod.handler({"input": {}})
        assert out["status"] == "failed"
        assert out["error"].startswith("ACE-Step API server failed to start: unreadable /health answer")
        assert handler_mod.api_process is None

    def test_a_configured_language_model_must_be_loaded(self, handler_mod, monkeypatch, popen):
        monkeypatch.setenv("ACESTEP_LM_MODEL_PATH", "acestep-5Hz-lm-1.7B")
        with (
            patch.object(handler_mod.subprocess, "Popen", popen),
            patch.object(handler_mod.httpx, "get", side_effect=_ready_server(_health(llm=False))),
            patch.object(handler_mod.time, "sleep"),
        ):
            out = handler_mod.handler({"input": {}})
        assert out["status"] == "failed"
        assert out["error"] == (
            "ACE-Step API server failed to start: the language model acestep-5Hz-lm-1.7B is not loaded (it reports none)"
        )

    def test_a_different_language_model_loaded_also_fails(self, handler_mod, monkeypatch, popen):
        monkeypatch.setenv("ACESTEP_LM_MODEL_PATH", "acestep-5Hz-lm-1.7B")
        health = _health(llm=True, lm_path="/app/ACE-Step-1.5/checkpoints/acestep-5Hz-lm-0.6B")
        with (
            patch.object(handler_mod.subprocess, "Popen", popen),
            patch.object(handler_mod.httpx, "get", side_effect=_ready_server(health)),
            patch.object(handler_mod.time, "sleep"),
        ):
            out = handler_mod.handler({"input": {}})
        assert out["status"] == "failed"
        assert "acestep-5Hz-lm-0.6B" in out["error"]

    def test_the_configured_language_model_loaded_passes(self, handler_mod, monkeypatch, popen):
        monkeypatch.setenv("ACESTEP_LM_MODEL_PATH", "acestep-5Hz-lm-1.7B")
        health = _health(llm=True, lm_path="/app/ACE-Step-1.5/checkpoints/acestep-5Hz-lm-1.7B")
        with (
            patch.object(handler_mod.subprocess, "Popen", popen),
            patch.object(handler_mod.httpx, "get", side_effect=_ready_server(health)),
            patch.object(handler_mod.time, "sleep"),
        ):
            assert handler_mod.start_api_server() is True

    @pytest.mark.parametrize("setting", ["acestep-5Hz-lm-1.7B/", " acestep-5Hz-lm-1.7B ", "/x/acestep-5Hz-lm-1.7B"])
    def test_a_language_model_setting_with_a_slash_or_a_path_still_matches(
        self, handler_mod, monkeypatch, popen, setting
    ):
        monkeypatch.setenv("ACESTEP_LM_MODEL_PATH", setting)
        health = _health(llm=True, lm_path="/app/ACE-Step-1.5/checkpoints/acestep-5Hz-lm-1.7B/")
        with (
            patch.object(handler_mod.subprocess, "Popen", popen),
            patch.object(handler_mod.httpx, "get", side_effect=_ready_server(health)),
            patch.object(handler_mod.time, "sleep"),
        ):
            assert handler_mod.start_api_server() is True

    def test_a_language_model_turned_off_is_not_required(self, handler_mod, monkeypatch, popen):
        monkeypatch.setenv("ACESTEP_LM_MODEL_PATH", "acestep-5Hz-lm-1.7B")
        monkeypatch.setenv("ACESTEP_INIT_LLM", "false")
        with (
            patch.object(handler_mod.subprocess, "Popen", popen),
            patch.object(handler_mod.httpx, "get", side_effect=_ready_server(_health(llm=False))),
            patch.object(handler_mod.time, "sleep"),
        ):
            assert handler_mod.start_api_server() is True


class TestModelWeights:
    """The worker never lets ACE-Step download a model onto the shared volume at start-up."""

    @pytest.fixture
    def real(self):
        return _load_handler()  # its own module: the autouse fixture stubs the check on handler_mod

    def _write(self, root, name, size=8):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * size)

    def test_lists_the_files_the_server_loads(self, real):
        env = {"ACESTEP_CONFIG_PATH": "acestep-v15-turbo", "ACESTEP_LM_MODEL_PATH": "acestep-5Hz-lm-1.7B"}
        assert real.required_weight_files(env) == [
            "vae/diffusion_pytorch_model.safetensors",
            "Qwen3-Embedding-0.6B/model.safetensors",
            "acestep-v15-turbo/model.safetensors",
            "acestep-5Hz-lm-1.7B/model.safetensors",
        ]
        assert real.required_weight_files({})[-1] == "acestep-v15-turbo/model.safetensors"

    def test_a_language_model_left_unset_is_refused(self, real, tmp_path):
        with pytest.raises(real.HandlerError, match="ACESTEP_LM_MODEL_PATH is not set"):
            real.require_model_weights(str(tmp_path), {})
        env = {"ACESTEP_INIT_LLM": "false"}
        for name in real.required_weight_files(env):
            self._write(tmp_path, name)
        real.require_model_weights(str(tmp_path), env)  # turned off: no language model needed

    def test_a_sharded_model_counts_when_every_shard_is_there(self, real, tmp_path):
        env = {"ACESTEP_LM_MODEL_PATH": "acestep-5Hz-lm-4B"}
        for name in real.required_weight_files(env)[:-1]:
            self._write(tmp_path, name)
        index = {"weight_map": {"a": "model-00001-of-00002.safetensors", "b": "model-00002-of-00002.safetensors"}}
        self._write(tmp_path, "acestep-5Hz-lm-4B/model-00001-of-00002.safetensors")
        (tmp_path / "acestep-5Hz-lm-4B/model.safetensors.index.json").write_text(json.dumps(index))
        with pytest.raises(real.HandlerError, match="acestep-5Hz-lm-4B/model.safetensors"):
            real.require_model_weights(str(tmp_path), env)  # second shard missing
        self._write(tmp_path, "acestep-5Hz-lm-4B/model-00002-of-00002.safetensors")
        real.require_model_weights(str(tmp_path), env)

    def test_every_model_slot_is_required(self, real):
        env = {"ACESTEP_CONFIG_PATH2": "acestep-v15-base", "ACESTEP_CONFIG_PATH3": " acestep-v15-sft/ "}
        files = real.required_weight_files(env)
        assert "acestep-v15-turbo/model.safetensors" in files
        assert "acestep-v15-base/model.safetensors" in files
        assert "acestep-v15-sft/model.safetensors" in files

    def test_names_are_cleaned_like_the_server_reads_them(self, real):
        env = {"ACESTEP_CONFIG_PATH": "acestep-v15-turbo/", "ACESTEP_LM_MODEL_PATH": "/x/acestep-5Hz-lm-1.7B/"}
        assert real.required_weight_files(env)[-2:] == [
            "acestep-v15-turbo/model.safetensors",
            "acestep-5Hz-lm-1.7B/model.safetensors",
        ]

    @pytest.mark.parametrize("off", ["false", "0", "off", "No"])
    def test_a_language_model_turned_off_needs_no_weights(self, real, off):
        env = {"ACESTEP_LM_MODEL_PATH": "acestep-5Hz-lm-1.7B", "ACESTEP_INIT_LLM": off}
        assert not any("lm" in f for f in real.required_weight_files(env))

    def test_all_present_passes(self, real, tmp_path):
        env = {"ACESTEP_LM_MODEL_PATH": "acestep-5Hz-lm-1.7B"}
        for name in real.required_weight_files(env):
            self._write(tmp_path, name)
        real.require_model_weights(str(tmp_path), env)

    def test_missing_or_empty_files_are_named_and_nothing_starts(self, real, tmp_path, monkeypatch):
        env = {"ACESTEP_LM_MODEL_PATH": "acestep-5Hz-lm-1.7B"}
        self._write(tmp_path, "vae/diffusion_pytorch_model.safetensors")
        self._write(tmp_path, "acestep-v15-turbo/model.safetensors", size=0)
        with pytest.raises(real.HandlerError) as err:
            real.require_model_weights(str(tmp_path), env)
        message = str(err.value)
        assert "Qwen3-Embedding-0.6B/model.safetensors" in message
        assert "acestep-v15-turbo/model.safetensors" in message
        assert "acestep-5Hz-lm-1.7B/model.safetensors" in message
        assert "vae/" not in message
        assert "scripts/runpod-setup.py" in message

    def test_a_worker_without_its_weights_fails_the_job_before_spawning(self, real, tmp_path, monkeypatch):
        monkeypatch.setenv("ACESTEP_LM_MODEL_PATH", "acestep-5Hz-lm-1.7B")
        monkeypatch.setattr(real, "require_model_volume", lambda env: None)
        monkeypatch.setattr(real, "link_checkpoints", lambda cache: str(tmp_path))
        popen = MagicMock()
        with patch.object(real.subprocess, "Popen", popen):
            out = real.handler({"input": {}})
        assert out["status"] == "failed"
        assert out["error"].startswith("model weights missing on the volume:")
        popen.assert_not_called()


class TestBakedModels:
    """The image builds the weights in: the worker uses them with no volume, prefers them to one, never downloads."""

    LM = "acestep-5Hz-lm-1.7B"

    @pytest.fixture
    def real(self, monkeypatch, tmp_path):
        mod = _load_handler()  # its own module: the autouse fixture stubs the checks on handler_mod
        monkeypatch.setattr(mod, "SERVERLESS_VOLUME_ROOT", str(tmp_path / "runpod-volume"))
        link = tmp_path / "ace" / "checkpoints"
        link.parent.mkdir()
        real_link = mod.link_checkpoints
        monkeypatch.setattr(mod, "link_checkpoints", lambda cache: real_link(cache, str(link)))
        mod.test_link = link
        return mod

    def _bake(self, real, root, env):
        for name in real.required_weight_files(env):
            path = root / "checkpoints" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x" * 8)

    def _run(self, real, env):
        popen = MagicMock()
        popen.return_value.poll.return_value = None
        with (
            patch.dict(real.os.environ, env, clear=True),
            patch.object(real.subprocess, "Popen", popen),
            patch.object(real.httpx, "get", side_effect=_ready_server(_health(llm=True, lm_path=self.LM))),
            patch.object(real.httpx, "post"),
            patch.object(real.time, "sleep"),
            patch.object(real, "_submit_task", side_effect=real.HandlerError("stop after start")),
        ):
            out = real.handler({"input": {}})
        return out, popen

    def test_the_baked_cache_wins_over_a_volume_and_a_preset(self, real, tmp_path):
        os.mkdir(real.SERVERLESS_VOLUME_ROOT)
        env = {"ACESTEP_BAKED_MODELS": "/app/models", "HF_HOME": "/runpod-volume/models/.cache"}
        assert real.resolve_model_cache(env) == "/app/models/.cache"

    def test_no_volume_is_needed(self, real):
        real.require_model_volume({"ACESTEP_BAKED_MODELS": "/app/models"})  # no volume mounted: passes

    def test_a_worker_with_no_volume_starts_on_the_baked_weights(self, real, tmp_path):
        baked = tmp_path / "models"
        env = {"ACESTEP_BAKED_MODELS": str(baked), "ACESTEP_LM_MODEL_PATH": self.LM}
        self._bake(real, baked, env)
        out, popen = self._run(real, env)
        popen.assert_called_once()
        assert popen.call_args.kwargs["env"]["HF_HOME"] == str(baked / ".cache")
        assert popen.call_args.kwargs["env"]["HF_HUB_OFFLINE"] == "1"  # never a download at start
        assert os.readlink(real.test_link) == str(baked / "checkpoints")
        assert out["error"].endswith("stop after start")  # got past the start, to the request

    def test_baked_weights_are_used_even_with_a_volume_attached(self, real, tmp_path):
        os.mkdir(real.SERVERLESS_VOLUME_ROOT)
        baked = tmp_path / "models"
        env = {"ACESTEP_BAKED_MODELS": str(baked), "ACESTEP_LM_MODEL_PATH": self.LM}
        self._bake(real, baked, env)
        _, popen = self._run(real, env)
        assert popen.call_args.kwargs["env"]["HF_HOME"] == str(baked / ".cache")
        assert os.listdir(real.SERVERLESS_VOLUME_ROOT) == []  # nothing written to the volume

    def test_missing_baked_weights_fail_loudly_and_nothing_starts(self, real, tmp_path):
        env = {"ACESTEP_BAKED_MODELS": str(tmp_path / "models"), "ACESTEP_LM_MODEL_PATH": self.LM}
        out, popen = self._run(real, env)
        assert out["status"] == "failed"
        assert "model weights missing from the image" in out["error"]
        assert "acestep-v15-turbo/model.safetensors" in out["error"]
        popen.assert_not_called()

    def test_the_volume_path_is_unchanged(self, real, tmp_path):
        os.mkdir(real.SERVERLESS_VOLUME_ROOT)
        env = {"ACESTEP_BAKED_MODELS": "", "ACESTEP_INIT_LLM": "false"}
        with patch.dict(real.os.environ, env, clear=True):
            server_env = real._server_env()
        assert server_env["HF_HOME"] == f"{real.SERVERLESS_VOLUME_ROOT}/models/.cache"
        assert "HF_HUB_OFFLINE" not in server_env

    def test_empty_goes_back_to_the_volume(self, real):
        env = {"ACESTEP_BAKED_MODELS": "", "ACESTEP_LM_MODEL_PATH": self.LM}
        out, popen = self._run(real, env)
        assert "no network volume is mounted" in out["error"]
        popen.assert_not_called()

    def test_the_manifest_bakes_every_file_the_endpoint_loads(self, real):
        manifest = json.loads((_HANDLER_PATH.parent / "weights-manifest.json").read_text())
        baked = {entry["path"] for entry in manifest["files"]}
        needed = real.required_weight_files(
            {"ACESTEP_CONFIG_PATH": "acestep-v15-turbo", "ACESTEP_LM_MODEL_PATH": self.LM}
        )
        assert set(needed) <= baked


class TestAudioUrlExtraction:
    def test_parses_json_string_result(self, handler_mod):
        urls = handler_mod._extract_audio_urls({"result": _RESULT_TWO_CLIPS})
        assert urls == [
            "http://localhost:8001/v1/audio?path=a.wav",
            "http://localhost:8001/v1/audio?path=b.wav",
        ]

    def test_malformed_result_yields_empty(self, handler_mod):
        assert handler_mod._extract_audio_urls({"result": "not-json"}) == []

    def test_absolute_url_passed_through(self, handler_mod):
        item = {"result": '[{"file": "https://cdn.test/x.wav"}]'}
        assert handler_mod._extract_audio_urls(item) == ["https://cdn.test/x.wav"]


class TestS3Delivery:
    """US-11.x: when S3 is configured the handler re-hosts clips and returns presigned URLs."""

    def test_no_bucket_returns_worker_local_urls(self, handler_mod, monkeypatch):
        # Local / pod use (not a serverless worker): localhost is reachable, so the
        # worker-local URLs pass through unchanged.
        monkeypatch.delenv("ACEMUSIC_S3_BUCKET", raising=False)
        monkeypatch.delenv("RUNPOD_ENDPOINT_ID", raising=False)
        post = MagicMock(side_effect=[_release("t"), _query(1, result=_RESULT_TWO_CLIPS)])
        with (
            patch.object(handler_mod, "start_api_server", return_value=True),
            patch.object(handler_mod.httpx, "post", post),
            patch.object(handler_mod.time, "sleep"),
        ):
            out = handler_mod.handler({"input": {}})
        assert out["audio_urls"] == [
            "http://localhost:8001/v1/audio?path=a.wav",
            "http://localhost:8001/v1/audio?path=b.wav",
        ]

    def test_serverless_without_bucket_fails_loudly(self, handler_mod, monkeypatch):
        # On a real serverless worker the platform is remote; missing storage is a
        # misconfiguration, not a silent fall-back to unreachable localhost URLs.
        monkeypatch.delenv("ACEMUSIC_S3_BUCKET", raising=False)
        monkeypatch.setenv("RUNPOD_ENDPOINT_ID", "ep-123")
        post = MagicMock(side_effect=[_release("t"), _query(1, result=_RESULT_ONE_CLIP)])
        with (
            patch.object(handler_mod, "start_api_server", return_value=True),
            patch.object(handler_mod.httpx, "post", post),
            patch.object(handler_mod.time, "sleep"),
        ):
            out = handler_mod.handler({"input": {}})
        assert out["status"] == "failed"
        assert "ACEMUSIC_S3_BUCKET" in out["error"]
        assert out["audio_urls"] == []

    def test_token_not_sent_to_external_result_host(self, handler_mod, monkeypatch):
        # ACE-Step can return an absolute third-party URL; the ACE-Step token must not
        # be disclosed to it (only the worker-local server gets the bearer header).
        monkeypatch.setenv("ACEMUSIC_S3_BUCKET", "b")
        monkeypatch.setenv("ACESTEP_API_KEY", "secret")
        boto3_mod, _ = _mock_boto3()
        post = MagicMock(side_effect=[_release("job"), _query(1, result='[{"file": "https://cdn.test/x.wav"}]')])
        get = MagicMock(return_value=_audio_resp(b"x"))
        with (
            patch.object(handler_mod, "boto3", boto3_mod),
            patch.object(handler_mod, "start_api_server", return_value=True),
            patch.object(handler_mod.httpx, "post", post),
            patch.object(handler_mod.httpx, "get", get),
            patch.object(handler_mod.time, "sleep"),
        ):
            handler_mod.handler({"input": {}})
        assert get.call_args.args[0] == "https://cdn.test/x.wav"
        assert get.call_args.kwargs["headers"] == {}

    def test_token_not_leaked_via_userinfo_spoofed_host(self, handler_mod, monkeypatch):
        # A userinfo-spoofed URL parses to an attacker-controlled host, so the parsed
        # origin (not a string prefix) decides whether the token is attached.
        monkeypatch.setenv("ACEMUSIC_S3_BUCKET", "b")
        monkeypatch.setenv("ACESTEP_API_KEY", "secret")
        boto3_mod, _ = _mock_boto3()
        spoof = "http://localhost@attacker.example/x.wav"
        post = MagicMock(side_effect=[_release("job"), _query(1, result=f'[{{"file": "{spoof}"}}]')])
        get = MagicMock(return_value=_audio_resp(b"x"))
        with (
            patch.object(handler_mod, "boto3", boto3_mod),
            patch.object(handler_mod, "start_api_server", return_value=True),
            patch.object(handler_mod.httpx, "post", post),
            patch.object(handler_mod.httpx, "get", get),
            patch.object(handler_mod.time, "sleep"),
        ):
            handler_mod.handler({"input": {}})
        assert get.call_args.args[0] == spoof
        assert get.call_args.kwargs["headers"] == {}

    def test_origin_check_rejects_port_prefixed_spoof(self, handler_mod):
        # Regression for the codex finding: a string-prefix check would accept a URL of
        # the form <local-base>@otherhost (it starts with the base) yet httpx connects to
        # otherhost. Built from parts so no literal credential string is committed.
        port_spoof = handler_mod.API_BASE_URL + "@attacker.example/x.wav"
        assert port_spoof.startswith(handler_mod.API_BASE_URL)  # the trap a prefix check falls into
        assert handler_mod._is_worker_local(port_spoof) is False

    @pytest.mark.parametrize("value", ["not-an-int", "0", "-5"])
    def test_invalid_url_expiry_falls_back_to_default(self, handler_mod, monkeypatch, value):
        monkeypatch.setenv("ACEMUSIC_S3_URL_EXPIRY", value)
        assert handler_mod._s3_url_expiry() == 3600

    def test_valid_url_expiry_is_used(self, handler_mod, monkeypatch):
        monkeypatch.setenv("ACEMUSIC_S3_URL_EXPIRY", "900")
        assert handler_mod._s3_url_expiry() == 900

    def test_uploads_clips_to_s3_and_returns_presigned_urls(self, handler_mod, monkeypatch):
        monkeypatch.setenv("ACEMUSIC_S3_BUCKET", "clips-bucket")
        monkeypatch.delenv("ACEMUSIC_S3_PREFIX", raising=False)
        monkeypatch.delenv("ACESTEP_API_KEY", raising=False)
        boto3_mod, client = _mock_boto3()
        post = MagicMock(side_effect=[_release("job7"), _query(1, result=_RESULT_TWO_CLIPS)])
        get = MagicMock(return_value=_audio_resp(b"RIFFdata"))
        with (
            patch.object(handler_mod, "boto3", boto3_mod),
            patch.object(handler_mod, "start_api_server", return_value=True),
            patch.object(handler_mod.httpx, "post", post),
            patch.object(handler_mod.httpx, "get", get),
            patch.object(handler_mod.time, "sleep"),
        ):
            out = handler_mod.handler({"input": {"prompt": "x"}})
        assert out["status"] == "completed"
        # Presigned S3 URLs replace the unreachable worker-local URLs.
        assert out["audio_urls"] == [
            "https://s3.test/runpod/job7/0.wav?sig",
            "https://s3.test/runpod/job7/1.wav?sig",
        ]
        # Each clip was fetched from the worker-local ACE-Step server...
        assert [c.args[0] for c in get.call_args_list] == [
            "http://localhost:8001/v1/audio?path=a.wav",
            "http://localhost:8001/v1/audio?path=b.wav",
        ]
        # ...then uploaded under runpod/<task_id>/<i><ext> with bytes + audio content type.
        first = client.put_object.call_args_list[0].kwargs
        assert [c.kwargs["Key"] for c in client.put_object.call_args_list] == [
            "runpod/job7/0.wav",
            "runpod/job7/1.wav",
        ]
        assert first["Bucket"] == "clips-bucket"
        assert first["Body"] == b"RIFFdata"
        assert first["ContentType"].startswith("audio/")

    def test_prefix_prepended_to_s3_key(self, handler_mod, monkeypatch):
        monkeypatch.setenv("ACEMUSIC_S3_BUCKET", "b")
        monkeypatch.setenv("ACEMUSIC_S3_PREFIX", "audio/")
        boto3_mod, client = _mock_boto3()
        post = MagicMock(side_effect=[_release("job"), _query(1, result=_RESULT_ONE_CLIP)])
        with (
            patch.object(handler_mod, "boto3", boto3_mod),
            patch.object(handler_mod, "start_api_server", return_value=True),
            patch.object(handler_mod.httpx, "post", post),
            patch.object(handler_mod.httpx, "get", MagicMock(return_value=_audio_resp(b"x"))),
            patch.object(handler_mod.time, "sleep"),
        ):
            handler_mod.handler({"input": {}})
        assert client.put_object.call_args.kwargs["Key"] == "audio/runpod/job/0.wav"

    def test_clip_download_sends_api_key(self, handler_mod, monkeypatch):
        monkeypatch.setenv("ACEMUSIC_S3_BUCKET", "b")
        monkeypatch.setenv("ACESTEP_API_KEY", "secret")
        boto3_mod, _ = _mock_boto3()
        post = MagicMock(side_effect=[_release("job"), _query(1, result=_RESULT_ONE_CLIP)])
        get = MagicMock(return_value=_audio_resp(b"x"))
        with (
            patch.object(handler_mod, "boto3", boto3_mod),
            patch.object(handler_mod, "start_api_server", return_value=True),
            patch.object(handler_mod.httpx, "post", post),
            patch.object(handler_mod.httpx, "get", get),
            patch.object(handler_mod.time, "sleep"),
        ):
            handler_mod.handler({"input": {}})
        assert get.call_args.kwargs["headers"] == {"Authorization": "Bearer secret"}

    def test_s3_upload_failure_returns_failed(self, handler_mod, monkeypatch):
        monkeypatch.setenv("ACEMUSIC_S3_BUCKET", "b")
        boto3_mod, client = _mock_boto3()
        client.put_object.side_effect = RuntimeError("AccessDenied")
        post = MagicMock(side_effect=[_release("job"), _query(1, result=_RESULT_ONE_CLIP)])
        with (
            patch.object(handler_mod, "boto3", boto3_mod),
            patch.object(handler_mod, "start_api_server", return_value=True),
            patch.object(handler_mod.httpx, "post", post),
            patch.object(handler_mod.httpx, "get", MagicMock(return_value=_audio_resp(b"x"))),
            patch.object(handler_mod.time, "sleep"),
        ):
            out = handler_mod.handler({"input": {}})
        assert out["status"] == "failed"
        assert "deliver audio to s3" in out["error"].lower()
        assert out["audio_urls"] == []

    def test_bucket_set_but_boto3_missing_returns_failed(self, handler_mod, monkeypatch):
        monkeypatch.setenv("ACEMUSIC_S3_BUCKET", "b")
        post = MagicMock(side_effect=[_release("job"), _query(1, result=_RESULT_ONE_CLIP)])
        with (
            patch.object(handler_mod, "boto3", None),
            patch.object(handler_mod, "start_api_server", return_value=True),
            patch.object(handler_mod.httpx, "post", post),
            patch.object(handler_mod.time, "sleep"),
        ):
            out = handler_mod.handler({"input": {}})
        assert out["status"] == "failed"
        assert "boto3" in out["error"].lower()
        assert out["audio_urls"] == []


class TestModuleContract:
    def test_importable_without_runpod_and_exposes_callables(self, handler_mod):
        # The module imported via the fixture without the runpod SDK installed,
        # proving runpod.serverless.start is not invoked at import time.
        assert callable(handler_mod.handler)
        assert callable(handler_mod.start_api_server)


class TestSourceAudio:
    """Editing jobs name their source song by a presigned link; the worker downloads it and passes the engine a path."""

    @pytest.fixture(autouse=True)
    def _staging_host(self, monkeypatch):
        monkeypatch.setenv("ACEMUSIC_S3_ENDPOINT_URL", "https://bucket.example")

    @staticmethod
    def _stream(chunks=(b"RIFFdata",), status=200, error=None):
        seen = {}

        class _Response:
            status_code = status

            def iter_bytes(self):
                yield from chunks

        class _Ctx:
            def __enter__(self):
                return _Response()

            def __exit__(self, *exc):
                return False

        def stream(method, url, **kwargs):
            seen.setdefault("urls", []).append(url)
            seen["kwargs"] = kwargs
            if error:
                raise error
            return _Ctx()

        return stream, seen

    def _run(self, handler_mod, task_input, stream):
        post = MagicMock(side_effect=[_release("t"), _query(1, result=_RESULT_TWO_CLIPS)])
        with (
            patch.object(handler_mod, "start_api_server", return_value=True),
            patch.object(handler_mod.httpx, "post", post),
            patch.object(handler_mod.httpx, "stream", stream),
            patch.object(handler_mod.time, "sleep"),
        ):
            out = handler_mod.handler({"input": task_input})
        return out, post

    def test_downloads_the_sources_and_sends_paths(self, handler_mod):
        stream, seen = self._stream()
        sent = {}

        def post_side(url, **kwargs):
            if url.endswith("/release_task"):
                body = kwargs["json"]
                sent.update(body)
                # The files exist while the engine is asked to read them.
                sent["exists"] = all(os.path.exists(body[f]) for f in ("src_audio_path", "reference_audio_path"))
                return _release("t")
            return _query(1, result=_RESULT_TWO_CLIPS)

        with (
            patch.object(handler_mod, "start_api_server", return_value=True),
            patch.object(handler_mod.httpx, "post", MagicMock(side_effect=post_side)),
            patch.object(handler_mod.httpx, "stream", stream),
            patch.object(handler_mod.time, "sleep"),
        ):
            out = handler_mod.handler(
                {
                    "input": {
                        "task_type": "repaint",
                        "src_audio_url": "https://bucket.example/runpod/sources/j1/source.mp3?X-Amz-Signature=s",
                        "reference_audio_url": "https://bucket.example/runpod/sources/j1/ref.wav?X-Amz-Signature=s",
                    }
                }
            )
        assert out["status"] == "completed"
        assert "src_audio_url" not in sent and "reference_audio_url" not in sent
        assert sent["src_audio_path"].endswith(".mp3")
        assert sent["exists"] is True
        # Removed once the job is over.
        assert not os.path.exists(sent["src_audio_path"])
        assert "headers" not in seen["kwargs"]  # no worker credential goes to the bucket

    def test_a_job_without_sources_is_unchanged(self, handler_mod):
        stream, seen = self._stream()
        _, post = self._run(handler_mod, {"prompt": "x"}, stream)
        assert post.call_args_list[0].kwargs["json"] == {"prompt": "x"}
        assert "urls" not in seen

    def test_only_https_links(self, handler_mod):
        stream, seen = self._stream()
        out, post = self._run(handler_mod, {"src_audio_url": "file:///etc/passwd"}, stream)
        assert out["status"] == "failed"
        assert "https" in out["error"]
        assert "urls" not in seen
        post.assert_not_called()

    def test_a_failed_download_fails_the_job_without_naming_the_link(self, handler_mod):
        stream, _ = self._stream(status=403)
        out, post = self._run(
            handler_mod, {"src_audio_url": "https://bucket.example/x.wav?X-Amz-Signature=secret"}, stream
        )
        assert out["status"] == "failed"
        assert "HTTP 403" in out["error"]
        assert "secret" not in out["error"]
        post.assert_not_called()

    def test_a_network_error_does_not_leak_the_link(self, handler_mod):
        stream, _ = self._stream(error=httpx.ConnectError("boom https://bucket.example/x?X-Amz-Signature=secret"))
        out, _ = self._run(
            handler_mod, {"src_audio_url": "https://bucket.example/x.wav?X-Amz-Signature=secret"}, stream
        )
        assert out["status"] == "failed"
        assert "secret" not in out["error"]

    def test_an_oversized_source_is_refused(self, handler_mod, monkeypatch):
        monkeypatch.setattr(handler_mod, "_SOURCE_AUDIO_MAX_BYTES", 4)
        stream, _ = self._stream(chunks=(b"abc", b"def"))
        out, _ = self._run(handler_mod, {"src_audio_url": "https://bucket.example/x.wav"}, stream)
        assert out["status"] == "failed"
        assert "larger" in out["error"]

    def test_an_empty_source_is_refused(self, handler_mod):
        stream, _ = self._stream(chunks=())
        out, _ = self._run(handler_mod, {"src_audio_url": "https://bucket.example/x.wav"}, stream)
        assert out["status"] == "failed"
        assert "empty" in out["error"]


class TestSourceAudioHost:
    """Source links are fetched only from the staging bucket's host (the worker's ACEMUSIC_S3_ENDPOINT_URL)."""

    def _run(self, handler_mod, url):
        stream, seen = TestSourceAudio._stream()
        out, post = TestSourceAudio()._run(handler_mod, {"src_audio_url": url}, stream)
        return out, post, seen

    @pytest.mark.parametrize(
        "url",
        [
            "https://evil.example/runpod/sources/j/x.wav",
            "https://bucket.example.evil.example/x.wav",
            "https://bucket.example@evil.example/x.wav",
            "https://bucket.example:8443/x.wav",
            "https://169.254.169.254/latest/meta-data",
        ],
    )
    def test_any_other_host_is_refused(self, handler_mod, monkeypatch, url):
        monkeypatch.setenv("ACEMUSIC_S3_ENDPOINT_URL", "https://bucket.example")
        out, post, seen = self._run(handler_mod, url)
        assert out["status"] == "failed"
        assert "not on the staging bucket's host" in out["error"]
        assert "urls" not in seen
        post.assert_not_called()

    def test_the_staging_host_is_fetched(self, handler_mod, monkeypatch):
        monkeypatch.setenv("ACEMUSIC_S3_ENDPOINT_URL", "https://Bucket.Example")
        out, _, seen = self._run(handler_mod, "https://bucket.example/ams-runpod-audio/runpod/sources/j/x.wav?sig=s")
        assert out["status"] == "completed"
        assert len(seen["urls"]) == 1

    def test_without_the_endpoint_setting_every_link_is_refused(self, handler_mod, monkeypatch):
        monkeypatch.delenv("ACEMUSIC_S3_ENDPOINT_URL", raising=False)
        out, post, seen = self._run(handler_mod, "https://bucket.example/x.wav")
        assert out["status"] == "failed"
        assert "ACEMUSIC_S3_ENDPOINT_URL" in out["error"]
        assert "urls" not in seen
