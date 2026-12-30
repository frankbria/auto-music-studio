"""The backup song engine on Modal (deploy/modal): what the function returns, and that no request text is logged.

Modal itself isn't needed: ``ams_songs_core`` holds the function's body, and the log test runs it through the real
``docker/handler.py`` against a fake ACE-Step server started by the handler's own start-up code. The fake server, like
the real one (acestep/inference.py), prints each song's caption and lyrics.
"""

from __future__ import annotations

import importlib.util
import logging
import socket
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

_ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


core = _load("ams_songs_core", _ROOT / "deploy" / "modal" / "ams_songs_core.py")

WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 40
LOCAL = "http://localhost:8001/v1/audio?path=/tmp/out/{}.wav"


def _worker(out: dict, clips: dict[str, bytes] | None = None):
    """A stand-in for docker/handler.py with the four names the function uses."""
    calls = []

    def handler(event):
        calls.append(event)
        return out

    clips = clips or {}
    return (
        SimpleNamespace(
            handler=handler,
            _is_worker_local=lambda url: url.startswith("http://localhost:8001/"),
            _download_clip=lambda url: clips[url],
            _audio_ext=lambda url: "." + url.rsplit(".", 1)[-1],
        ),
        calls,
    )


class TestRunSong:
    def test_returns_each_clip_as_bytes_with_its_format(self):
        urls = [LOCAL.format("a"), LOCAL.format("b").replace(".wav", ".flac")]
        worker, calls = _worker({"status": "completed", "audio_urls": urls}, {urls[0]: WAV, urls[1]: b"fLaC..."})
        out = core.run_song({"prompt": "p", "lyrics": "l"}, "job-1", worker)
        assert out == {
            "status": "completed",
            "clips": [{"format": "wav", "bytes": WAV}, {"format": "flac", "bytes": b"fLaC..."}],
        }
        assert calls == [{"input": {"prompt": "p", "lyrics": "l"}, "id": "job-1"}]

    @pytest.mark.parametrize("task", ["stems", "midi"])
    def test_stems_and_midi_are_refused_before_the_worker_runs(self, task):
        worker, calls = _worker({"status": "completed", "audio_urls": []})
        assert core.run_song({"worker_task": task}, "j", worker) == core.failure(core.SONGS_ONLY)
        assert calls == []

    def test_the_workers_failure_is_returned_as_it_is(self):
        worker, _ = _worker({"status": "failed", "error": "ACE-Step generation timed out", "audio_urls": []})
        assert core.run_song({"prompt": "p"}, "j", worker) == core.failure("ACE-Step generation timed out")

    def test_an_address_outside_the_worker_is_not_fetched(self):
        worker, _ = _worker({"status": "completed", "audio_urls": ["https://elsewhere.example/a.wav"]})
        assert core.run_song({"prompt": "p"}, "j", worker) == core.failure(core.NOT_LOCAL)

    def test_audio_over_modals_limit_fails_instead_of_being_cut(self, monkeypatch):
        monkeypatch.setattr(core, "MAX_RESULT_BYTES", 100)
        urls = [LOCAL.format("a"), LOCAL.format("b")]
        worker, _ = _worker({"status": "completed", "audio_urls": urls}, {urls[0]: b"x" * 60, urls[1]: b"x" * 60})
        assert core.run_song({"prompt": "p"}, "j", worker) == core.failure(core.TOO_BIG)

    def test_no_audio_is_a_failure(self):
        worker, _ = _worker({"status": "completed", "audio_urls": []})
        assert core.run_song({"prompt": "p"}, "j", worker) == core.failure(core.NO_AUDIO)


# ---------------------------------------------------------------------------
# The log test: no prompt, style or lyrics in anything the function and the worker log (advisor, 29 Dec 17:44Z)
# ---------------------------------------------------------------------------

MARKERS = {"prompt": "zebracactus prompt", "style": "quokkalantern style", "lyrics": "marmotviolin lyrics"}

# Answers like ACE-Step's API server (the handler's own tests pin these shapes) and, like it, prints each song's
# caption and lyrics to its output (acestep/inference.py, generate_music) and to stderr.
FAKE_SERVER = textwrap.dedent("""
    import json, sys
    from http.server import BaseHTTPRequestHandler, HTTPServer

    WAV = b"RIFF\\x24\\x00\\x00\\x00WAVEfmt " + b"\\x00" * 40

    class H(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _json(self, body):
            data = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path.startswith("/v1/stats"):
                return self._json({"data": {}})
            if self.path.startswith("/health"):
                return self._json(
                    {"data": {"models_initialized": True, "llm_initialized": True,
                              "loaded_lm_model": "acestep-5Hz-lm-1.7B"}}
                )
            if self.path.startswith("/v1/audio"):
                self.send_response(200)
                self.send_header("Content-Length", str(len(WAV)))
                self.end_headers()
                return self.wfile.write(WAV)
            self.send_response(404)
            self.end_headers()

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
            if self.path == "/release_task":
                print(f"[generate_music] using params.caption='{body.get('prompt')}' style='{body.get('style')}'"
                      f" params.lyrics='{body.get('lyrics')}'", flush=True)
                print(f"lyrics again on stderr: {body.get('lyrics')}", file=sys.stderr, flush=True)
                return self._json({"data": {"task_id": "t-1"}})
            if self.path == "/query_result":
                return self._json(
                    {"data": [{"status": 1, "result": json.dumps([{"file": "/v1/audio?path=/tmp/out/a.wav"}])}]}
                )
            self.send_response(404)
            self.end_headers()

    HTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
    """)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def worker_on_fake_server(tmp_path, monkeypatch):
    """The real docker/handler.py, its server started by its own start-up code, as on Modal (ams_songs.WORKER_ENV)."""
    worker = _load("acestep_handler_modal", _ROOT / "docker" / "handler.py")
    port = _free_port()
    script = tmp_path / "fake_acestep.py"
    script.write_text(FAKE_SERVER)
    base = f"http://127.0.0.1:{port}"
    monkeypatch.setattr(worker, "SERVER_COMMAND", [sys.executable, str(script), str(port)])
    monkeypatch.setattr(worker, "APP_DIR", str(tmp_path))
    monkeypatch.setattr(worker, "API_BASE_URL", base)
    monkeypatch.setattr(worker, "_LOCAL_ORIGIN", worker.urllib.parse.urlsplit(base))
    # The image's weights and folders aren't here: those checks have their own tests.
    monkeypatch.setattr(worker, "link_checkpoints", lambda cache, link=None: str(tmp_path / "checkpoints"))
    monkeypatch.setattr(worker, "require_model_weights", lambda checkpoints, env: None)
    monkeypatch.setenv("ACESTEP_BAKED_MODELS", str(tmp_path / "models"))
    monkeypatch.setenv("ACESTEP_CONFIG_PATH", "acestep-v15-turbo")
    monkeypatch.setenv("ACESTEP_LM_MODEL_PATH", "acestep-5Hz-lm-1.7B")
    monkeypatch.setenv("ACESTEP_SERVER_OUTPUT", str(tmp_path / "acestep-server.log"))
    for name in ("ACEMUSIC_S3_BUCKET", "RUNPOD_ENDPOINT_ID", "ACESTEP_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    yield worker, tmp_path / "acestep-server.log"
    worker._stop_api_server()


def test_no_prompt_style_or_lyrics_reach_any_log(worker_on_fake_server, capfd, caplog):
    worker, server_output = worker_on_fake_server
    job_input = {**MARKERS, "audio_format": "wav", "audio_duration": 60}

    with caplog.at_level(logging.DEBUG):
        out = core.run_song(job_input, "job-markers", worker)

    assert out["status"] == "completed", out
    assert out["clips"][0]["bytes"].startswith(b"RIFF")
    captured = capfd.readouterr()
    logged = captured.out + captured.err + caplog.text
    for marker in MARKERS.values():
        assert marker not in logged, f"{marker!r} reached a log"
    # The fake server did print them: they went to the file inside the container, not to the log.
    assert all(marker in server_output.read_text() for marker in MARKERS.values())


def test_on_the_runpod_path_too_no_marker_reaches_the_workers_output(worker_on_fake_server, monkeypatch, capfd, caplog):
    """RunPod's worker has no setting for this: the redirect is the handler's default, so removing it fails here."""
    worker, _ = worker_on_fake_server
    monkeypatch.delenv("ACESTEP_SERVER_OUTPUT")
    default = worker_on_fake_server[1].with_name("default-server-output.log")
    monkeypatch.setattr(worker, "DEFAULT_SERVER_OUTPUT", str(default))
    monkeypatch.setenv("RUNPOD_ENDPOINT_ID", "ams-songs-test")

    with caplog.at_level(logging.DEBUG):
        out = worker.handler({"input": {**MARKERS, "audio_format": "wav"}, "id": "job-runpod"})

    # Without a bucket here the RunPod path stops at delivery, after the server has printed the request.
    assert out["status"] == "failed" and "ACEMUSIC_S3_BUCKET" in out["error"], out
    captured = capfd.readouterr()
    logged = captured.out + captured.err + caplog.text + out["error"]
    for marker in MARKERS.values():
        assert marker not in logged, f"{marker!r} reached the worker's output"
    assert all(marker in default.read_text() for marker in MARKERS.values())
    # Our own line for the failed job is on the worker's log: the job id and the reason.
    failed = [r for r in caplog.records if r.levelno == logging.ERROR and "job-runpod" in r.getMessage()]
    assert len(failed) == 1 and failed[0].getMessage() == "Job job-runpod failed on the worker: delivery"


class TestAFailedStartShowsWhy:
    """The output stays out of the log, so a server that fails its start-up check has the tail of its output shown on
    stderr. It is shown only for a server the same call started, before any request reached it: no user text."""

    FAILING_SERVER = (
        "import sys\n"
        "print('Loading acestep-v15-turbo', flush=True)\n"
        "print('RuntimeError: CUDA out of memory while loading the DiT', file=sys.stderr, flush=True)\n"
        "sys.exit(1)\n"
    )

    @pytest.fixture
    def failing(self, worker_on_fake_server, tmp_path, monkeypatch):
        worker, server_output = worker_on_fake_server
        script = tmp_path / "failing_acestep.py"
        script.write_text(self.FAILING_SERVER)
        monkeypatch.setattr(worker, "SERVER_COMMAND", [sys.executable, str(script)])
        monkeypatch.setattr(worker, "_HEALTH_INTERVAL", 0.05)
        return worker, server_output

    def test_the_reason_reaches_stderr(self, failing, capfd):
        worker, _ = failing
        out = worker.handler({"input": {**MARKERS}, "id": "job-start-fails"})
        assert out["status"] == "failed" and "exited with code 1" in out["error"], out
        err = capfd.readouterr().err
        assert "failed its start-up check" in err
        assert "CUDA out of memory while loading the DiT" in err and "Loading acestep-v15-turbo" in err
        assert not any(marker in err for marker in MARKERS.values())

    def test_an_earlier_servers_output_is_never_shown(self, failing, capfd):
        """A server that died after making songs left their text in the file: the new server starts a fresh one."""
        worker, server_output = failing
        server_output.write_text(f"params.lyrics='{MARKERS['lyrics']}'\n")
        worker.handler({"input": {"prompt": "p"}, "id": "job-restart"})
        assert MARKERS["lyrics"] not in capfd.readouterr().err
        assert MARKERS["lyrics"] not in server_output.read_text()

    def test_a_warm_server_failing_its_check_shows_nothing(self, worker_on_fake_server, monkeypatch, capfd):
        """A server already running has served songs: its output may hold their text, so none of it is shown."""
        worker, server_output = worker_on_fake_server
        server_output.write_text(f"params.lyrics='{MARKERS['lyrics']}'\n")
        monkeypatch.setattr(
            worker,
            "api_process",
            SimpleNamespace(poll=lambda: None, terminate=lambda: None, kill=lambda: None, wait=lambda timeout=None: 0),
        )

        def refused(env):
            raise worker.HandlerError("ACE-Step API server failed to start: it refused the handler's API key")

        monkeypatch.setattr(worker, "_wait_until_healthy", refused)
        out = worker.handler({"input": {"prompt": "p"}, "id": "job-warm"})
        assert out["status"] == "failed"
        err = capfd.readouterr().err
        assert "failed its start-up check" not in err and MARKERS["lyrics"] not in err


class TestServerOutputPath:
    """The file stays in the container's temp folder: never on a network volume, which outlives the worker."""

    @pytest.fixture
    def worker(self):
        return _load("acestep_handler_paths", _ROOT / "docker" / "handler.py")

    def test_unset_is_the_default_in_the_temp_folder(self, worker):
        import tempfile

        assert worker.server_output_path({}) == worker.DEFAULT_SERVER_OUTPUT
        assert worker.DEFAULT_SERVER_OUTPUT.startswith(tempfile.gettempdir())

    @pytest.mark.parametrize(
        "asked",
        [
            "/runpod-volume/acestep-server.log",
            "/workspace/models/acestep-server.log",
            "/var/log/acestep.log",
            "relative/acestep.log",
        ],
    )
    def test_a_path_outside_the_temp_folder_is_ignored(self, worker, asked, caplog):
        with caplog.at_level(logging.WARNING):
            assert worker.server_output_path({"ACESTEP_SERVER_OUTPUT": asked}) == worker.DEFAULT_SERVER_OUTPUT
        assert "Ignoring ACESTEP_SERVER_OUTPUT" in caplog.text

    def test_escaping_the_temp_folder_or_naming_it_is_ignored(self, worker):
        import tempfile

        temp = tempfile.gettempdir()
        for asked in (f"{temp}/../runpod-volume/x.log", temp):
            assert worker.server_output_path({"ACESTEP_SERVER_OUTPUT": asked}) == worker.DEFAULT_SERVER_OUTPUT

    def test_a_link_out_of_the_temp_folder_is_ignored(self, worker, tmp_path):
        outside = Path("/runpod-volume-test-not-created")
        link = tmp_path / "sneaky.log"
        link.symlink_to(outside / "x.log")
        assert worker.server_output_path({"ACESTEP_SERVER_OUTPUT": str(link)}) == worker.DEFAULT_SERVER_OUTPUT

    def test_a_file_in_the_temp_folder_is_used(self, worker, tmp_path):
        asked = tmp_path / "server.log"
        assert worker.server_output_path({"ACESTEP_SERVER_OUTPUT": str(asked)}) == str(asked.resolve())


class TestTheModalApp:
    """deploy/modal/ams_songs.py, read without Modal installed: the settings this plan depends on."""

    @pytest.fixture(scope="class")
    def app(self):
        import ast

        tree = ast.parse((_ROOT / "deploy" / "modal" / "ams_songs.py").read_text())
        env = next(
            node.value for node in tree.body if isinstance(node, ast.Assign) and node.targets[0].id == "WORKER_ENV"
        )
        generate = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "generate")
        options = {kw.arg: kw.value for kw in generate.decorator_list[0].keywords}
        return ast.literal_eval(env), options

    def test_the_server_output_stays_in_the_container(self, app):
        env, _ = app
        assert env["ACESTEP_SERVER_OUTPUT"].startswith("/tmp/")

    def test_no_retries_and_the_gpus_in_order(self, app):
        import ast

        _, options = app
        assert ast.literal_eval(options["retries"]) == 0
        assert ast.literal_eval(options["gpu"]) == ["L4", "A10", "L40S"]
        assert ast.literal_eval(options["min_containers"]) == 0
        assert "secrets" not in options
