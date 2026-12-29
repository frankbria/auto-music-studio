"""Stems and MIDI jobs on the RunPod worker (``docker/handler.py`` → ``docker/extract.py``).

The handler runs ``extract.py`` as its own program and never starts the ACE-Step server for these jobs. Here the
source download, the program and S3 are all stand-ins, so nothing heavy runs: the program itself is covered by
``test_docker_extract.py`` and, inside the real image, by the worker-image CI.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

_HANDLER_PATH = Path(__file__).resolve().parent.parent / "docker" / "handler.py"
STEMS = ("drums", "bass", "other", "vocals")


@pytest.fixture
def handler_mod(monkeypatch):
    spec = importlib.util.spec_from_file_location("acestep_handler_extraction", _HANDLER_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setenv("ACEMUSIC_S3_BUCKET", "staging")
    monkeypatch.setenv("ACEMUSIC_S3_ENDPOINT_URL", "https://bucket.example")
    monkeypatch.delenv("ACEMUSIC_S3_PREFIX", raising=False)
    return mod


@pytest.fixture
def s3(handler_mod, monkeypatch):
    client = MagicMock()
    client.generate_presigned_url.side_effect = lambda op, Params, ExpiresIn: f"https://s3.test/{Params['Key']}?sig"
    module = MagicMock()
    module.client.return_value = client
    monkeypatch.setattr(handler_mod, "boto3", module)
    return client


@pytest.fixture
def downloads(handler_mod, monkeypatch):
    """Each source link 'downloads' to a small file; records which fields were fetched."""
    seen: list[tuple[str, str]] = []

    def fake_download(url, folder, field):
        seen.append((field, url))
        path = os.path.join(folder, f"{field.removesuffix('_url')}.wav")
        with open(path, "wb") as out:
            out.write(b"RIFF")
        return path

    monkeypatch.setattr(handler_mod, "_download_source", fake_download)
    return seen


def fake_program(labels, ext, *, seen=None, returncode=0, stderr="", stdout=None):
    """A stand-in for extract.py: writes one file per label into --out and prints the file list."""

    def run(args, **kwargs):
        if seen is not None:
            seen.append(list(args))
            if "--stems-dir" in args:
                stems_dir = args[args.index("--stems-dir") + 1]
                seen.append(sorted(os.listdir(stems_dir)))
        out = args[args.index("--out") + 1]
        os.makedirs(out, exist_ok=True)
        files = {}
        for label in labels:
            path = os.path.join(out, f"{label}{ext}")
            Path(path).write_bytes(b"data")
            files[label] = path
        text = stdout if stdout is not None else json.dumps({"files": files}) + "\n"
        return subprocess.CompletedProcess(args, returncode, stdout=text if returncode == 0 else "", stderr=stderr)

    return run


def run_job(handler_mod, task_input, program, job_id="job-1"):
    with (
        patch.object(handler_mod, "start_api_server") as start,
        patch.object(handler_mod.subprocess, "run", side_effect=program) as run,
    ):
        out = handler_mod.handler({"id": job_id, "input": task_input})
    start.assert_not_called()
    return out, run


class TestStems:
    def test_returns_a_link_for_each_stem_without_starting_the_engine(self, handler_mod, s3, downloads):
        seen: list = []
        out, _ = run_job(
            handler_mod,
            {"worker_task": "stems", "src_audio_url": "https://bucket.example/song.wav?sig"},
            fake_program(STEMS, ".wav", seen=seen),
        )
        assert out["status"] == "completed", out
        assert out["files"] == {label: f"https://s3.test/runpod/job-1/{label}.wav?sig" for label in STEMS}
        assert out["audio_urls"] == list(out["files"].values())
        args = seen[0]
        assert args[:3] == [handler_mod.EXTRACT_PYTHON, handler_mod.EXTRACT_SCRIPT, "stems"]
        assert downloads == [("src_audio_url", "https://bucket.example/song.wav?sig")]
        types = {call.kwargs["Key"]: call.kwargs["ContentType"] for call in s3.put_object.call_args_list}
        assert set(types.values()) <= {"audio/x-wav", "audio/wav"}

    def test_the_job_folder_is_removed_afterwards(self, handler_mod, s3, downloads):
        seen: list = []
        run_job(
            handler_mod, {"worker_task": "stems", "src_audio_url": "https://x"}, fake_program(STEMS, ".wav", seen=seen)
        )
        assert not os.path.exists(os.path.dirname(seen[0][seen[0].index("--out") + 1]))

    def test_a_missing_stem_fails_the_job(self, handler_mod, s3, downloads):
        out, _ = run_job(
            handler_mod, {"worker_task": "stems", "src_audio_url": "https://x"}, fake_program(STEMS[:3], ".wav")
        )
        assert out["status"] == "failed"
        assert "Separation produced only" in out["error"]
        s3.put_object.assert_not_called()

    def test_needs_a_source(self, handler_mod, s3, downloads):
        out, run = run_job(handler_mod, {"worker_task": "stems"}, fake_program(STEMS, ".wav"))
        assert out == {"status": "failed", "error": "A stems job needs src_audio_url", "audio_urls": []}
        run.assert_not_called()


class TestMidi:
    def test_from_stems_already_made(self, handler_mod, s3, downloads):
        seen: list = []
        stem_urls = {label: f"https://bucket.example/{label}.wav?sig" for label in STEMS}
        out, _ = run_job(
            handler_mod,
            {
                "worker_task": "midi",
                "src_audio_url": "https://bucket.example/song.wav?sig",
                "bpm": 96,
                "stem_urls": stem_urls,
            },
            fake_program(("melody", "chords", "drums", "bass"), ".mid", seen=seen),
        )
        assert out["status"] == "completed", out
        assert set(out["files"]) == {"melody", "chords", "drums", "bass"}
        args, stems_present = seen
        assert args[2] == "midi"
        assert args[args.index("--bpm") + 1] == "96.0"
        assert stems_present == sorted(f"{label}.wav" for label in STEMS)
        assert {field for field, _ in downloads} == {"src_audio_url"} | {f"stem_{label}_url" for label in STEMS}
        types = {call.kwargs["ContentType"] for call in s3.put_object.call_args_list}
        assert types == {"audio/midi"}

    def test_without_stems_separates_inside_the_program_and_returns_only_midi(self, handler_mod, s3, downloads):
        seen: list = []
        out, _ = run_job(
            handler_mod,
            {"worker_task": "midi", "src_audio_url": "https://x"},
            fake_program(("melody", "bass"), ".mid", seen=seen),
        )
        assert out["status"] == "completed"
        assert set(out["files"]) == {"melody", "bass"}
        assert "--stems-dir" not in seen[0]

    def test_files_the_program_should_not_make_are_not_returned(self, handler_mod, s3, downloads):
        # A stray stem in the output folder of a MIDI job never reaches the platform.
        out, _ = run_job(
            handler_mod,
            {"worker_task": "midi", "src_audio_url": "https://x"},
            fake_program(("melody", "vocals"), ".mid"),
        )
        assert set(out["files"]) == {"melody"}

    @pytest.mark.parametrize(
        "stem_urls", [{"drums": "https://x"}, ["https://x"], {**{s: "https://x" for s in STEMS}, "piano": "https://x"}]
    )
    def test_stem_urls_must_name_the_four_stems(self, handler_mod, s3, downloads, stem_urls):
        out, run = run_job(
            handler_mod,
            {"worker_task": "midi", "src_audio_url": "https://x", "stem_urls": stem_urls},
            fake_program((), ".mid"),
        )
        assert out["status"] == "failed"
        assert "stem_urls must name exactly" in out["error"]
        run.assert_not_called()

    @pytest.mark.parametrize("bpm", ["fast", float("nan")])
    def test_bpm_must_be_a_number(self, handler_mod, s3, downloads, bpm):
        out, run = run_job(
            handler_mod, {"worker_task": "midi", "src_audio_url": "https://x", "bpm": bpm}, fake_program((), ".mid")
        )
        assert out["error"] == "bpm must be a number"
        run.assert_not_called()


class TestFailures:
    def test_program_failure_reports_its_last_line(self, handler_mod, s3, downloads):
        program = fake_program(
            (), ".wav", returncode=1, stderr="Traceback...\n  File x\nCouldn't read the source audio: bad\n"
        )
        out, _ = run_job(handler_mod, {"worker_task": "stems", "src_audio_url": "https://x"}, program)
        assert out == {
            "status": "failed",
            "error": "Stems failed: Couldn't read the source audio: bad",
            "audio_urls": [],
        }

    def test_timeout(self, handler_mod, s3, downloads):
        def program(args, **kwargs):
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])

        out, _ = run_job(handler_mod, {"worker_task": "midi", "src_audio_url": "https://x"}, program)
        assert out["status"] == "failed"
        assert "took longer than 900 s" in out["error"]

    def test_no_file_list(self, handler_mod, s3, downloads):
        out, _ = run_job(
            handler_mod,
            {"worker_task": "stems", "src_audio_url": "https://x"},
            fake_program(STEMS, ".wav", stdout="hello\n"),
        )
        assert out["error"] == "The stems program gave no file list"

    def test_a_file_outside_the_output_folder_is_refused(self, handler_mod, s3, downloads, tmp_path):
        elsewhere = tmp_path / "secret.wav"
        elsewhere.write_bytes(b"x")
        stdout = json.dumps({"files": {label: str(elsewhere) for label in STEMS}})
        out, _ = run_job(
            handler_mod,
            {"worker_task": "stems", "src_audio_url": "https://x"},
            fake_program(STEMS, ".wav", stdout=stdout),
        )
        assert out["error"] == "The stems program named a file outside its output folder"
        s3.put_object.assert_not_called()

    def test_needs_the_bucket(self, handler_mod, s3, downloads, monkeypatch):
        monkeypatch.delenv("ACEMUSIC_S3_BUCKET")
        out, _ = run_job(
            handler_mod, {"worker_task": "stems", "src_audio_url": "https://x"}, fake_program(STEMS, ".wav")
        )
        assert out["status"] == "failed"
        assert "ACEMUSIC_S3_BUCKET" in out["error"]

    def test_upload_failure_does_not_echo_details(self, handler_mod, s3, downloads):
        s3.put_object.side_effect = RuntimeError("https://s3.test/key?X-Amz-Signature=abc")
        out, _ = run_job(
            handler_mod, {"worker_task": "stems", "src_audio_url": "https://x"}, fake_program(STEMS, ".wav")
        )
        assert out["error"] == "Failed to deliver the files to S3: RuntimeError"

    def test_unknown_worker_task(self, handler_mod, s3, downloads):
        out, run = run_job(handler_mod, {"worker_task": "mastering"}, fake_program((), ".wav"))
        assert out["error"] == "Unknown worker task: 'mastering'"
        run.assert_not_called()


class TestJobKey:
    @pytest.mark.parametrize("job_id", ["abc-123_X", "sync-0f1e"])
    def test_plain_ids_are_kept(self, handler_mod, job_id):
        assert handler_mod._job_key(job_id) == job_id

    @pytest.mark.parametrize("job_id", [None, "", "../up", "a/b", "x" * 101])
    def test_other_ids_get_a_fresh_key(self, handler_mod, job_id):
        key = handler_mod._job_key(job_id)
        assert len(key) == 24 and all(ch in "0123456789abcdef" for ch in key)


class TestProgramPython:
    """The image installs the stems and MIDI packages into the Python that runs handler.py, so that is the default."""

    def test_defaults_to_the_handlers_own_python(self, monkeypatch):
        monkeypatch.delenv("ACEMUSIC_EXTRACT_PYTHON", raising=False)
        spec = importlib.util.spec_from_file_location("acestep_handler_python", _HANDLER_PATH)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        assert mod.EXTRACT_PYTHON == sys.executable
        assert mod.EXTRACT_SCRIPT == str(_HANDLER_PATH.parent / "extract.py")
        assert os.path.isfile(mod.EXTRACT_SCRIPT)
