"""docker/fetch_weights.py: the worker image's model files, fetched from one pinned revision and checked by size and
SHA-256, so a changed upstream fails the build. Loaded by path; the network is a fake opener."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import urllib.error
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parent.parent / "docker" / "fetch_weights.py"
_spec = importlib.util.spec_from_file_location("fetch_weights", _PATH)
fw = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fw)

FILES = {"model-a/model.safetensors": b"weights" * 100, "model-a/config.json": b"{}", "config.json": b"{ }"}


def _manifest(files=FILES) -> dict:
    return {
        "repo": "Org/Repo",
        "revision": "abc123",
        "files": [
            {"path": p, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()} for p, data in files.items()
        ],
    }


class _Opener:
    """Serves ``served`` by path; ``fail_first`` paths fail once with a network error."""

    def __init__(self, served=FILES, fail_first=()):
        self.served, self.fail_first, self.urls = dict(served), set(fail_first), []

    def __call__(self, url, timeout):
        self.urls.append(url)
        path = url.split("/resolve/abc123/", 1)[1]
        if path in self.fail_first:
            self.fail_first.discard(path)
            raise urllib.error.URLError("connection reset")
        return io.BytesIO(self.served[path])


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(fw.time, "sleep", lambda s: None)


def test_fetches_from_the_pinned_revision_and_checks_each_file(tmp_path):
    manifest, opener = _manifest(), _Opener()
    for entry in fw.select(manifest, ["model-a"]):
        fw.fetch_one(manifest, entry, tmp_path, opener)
    assert (tmp_path / "model-a/model.safetensors").read_bytes() == FILES["model-a/model.safetensors"]
    assert all(url.startswith("https://huggingface.co/Org/Repo/resolve/abc123/") for url in opener.urls)
    assert not (tmp_path / "config.json").exists()  # another layer's


def test_the_empty_prefix_is_the_top_level_files_only(tmp_path):
    assert [e["path"] for e in fw.select(_manifest(), [""])] == ["config.json"]


def test_a_prefix_with_no_files_fails():
    with pytest.raises(fw.WeightsError, match="no manifest files"):
        fw.select(_manifest(), ["model-b"])


@pytest.mark.parametrize("served", [b"weights" * 99, b"changed" * 100])
def test_a_changed_or_cut_off_file_fails_loudly_and_leaves_nothing(tmp_path, served):
    manifest = _manifest()
    entry = fw.select(manifest, ["model-a"])[0]
    assert entry["path"] == "model-a/model.safetensors"
    with pytest.raises(fw.WeightsError, match="doesn't match the manifest"):
        fw.fetch_one(manifest, entry, tmp_path, _Opener({entry["path"]: served}))
    assert list((tmp_path / "model-a").iterdir()) == []


def test_a_network_error_is_retried(tmp_path):
    manifest = _manifest()
    entry = fw.select(manifest, [""])[0]
    opener = _Opener(fail_first={"config.json"})
    fw.fetch_one(manifest, entry, tmp_path, opener)
    assert len(opener.urls) == 2
    assert (tmp_path / "config.json").read_bytes() == FILES["config.json"]


def test_a_source_that_keeps_failing_fails_the_build(tmp_path):
    manifest = _manifest()
    entry = fw.select(manifest, [""])[0]

    def down(url, timeout):
        raise urllib.error.URLError("no route")

    with pytest.raises(fw.WeightsError, match="download failed 4 times"):
        fw.fetch_one(manifest, entry, tmp_path, down)


def test_check_names_missing_and_wrong_sized_files(tmp_path):
    (tmp_path / "model-a").mkdir()
    (tmp_path / "model-a/model.safetensors").write_bytes(b"short")
    (tmp_path / "config.json").write_bytes(FILES["config.json"])
    problems = fw.check(_manifest(), tmp_path)
    assert problems == [
        f"model-a/model.safetensors is 5 bytes, want {len(FILES['model-a/model.safetensors'])}",
        "model-a/config.json is missing",
    ]


def test_check_passes_on_a_whole_image(tmp_path, monkeypatch, capsys):
    for path, data in FILES.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_bytes(data)
    monkeypatch.setattr(fw, "load_manifest", _manifest)
    assert fw.main(["check", str(tmp_path)]) == 0
    assert "weights ok: 3 files" in capsys.readouterr().out


class TestTheRealManifest:
    """The committed manifest: one pinned revision, every model the worker loads, sizes as on Hugging Face."""

    manifest = json.loads((_PATH.parent / "weights-manifest.json").read_text())

    def test_is_pinned_to_a_full_commit(self):
        assert self.manifest["repo"] == "ACE-Music/Ace-Step1.5"
        assert len(self.manifest["revision"]) == 40 and int(self.manifest["revision"], 16) >= 0

    def test_every_file_has_a_size_and_a_sha256(self):
        for entry in self.manifest["files"]:
            assert entry["size"] > 0 and len(entry["sha256"]) == 64, entry["path"]

    def test_the_large_files_match_their_published_sizes(self):
        sizes = {e["path"]: e["size"] for e in self.manifest["files"]}
        assert sizes["acestep-v15-turbo/model.safetensors"] == 4_787_825_604
        assert sizes["acestep-5Hz-lm-1.7B/model.safetensors"] == 3_708_521_528
        assert sizes["Qwen3-Embedding-0.6B/model.safetensors"] == 1_191_586_416
        assert sizes["vae/diffusion_pytorch_model.safetensors"] == 337_431_388

    def test_the_dockerfile_layers_cover_every_file_once(self):
        dockerfile = (_PATH.parent / "Dockerfile").read_text()
        layers = [
            line.split("/app/models/checkpoints", 1)[1].split()
            for line in dockerfile.splitlines()
            if line.startswith("RUN python /app/models/fetch_weights.py fetch")
        ]
        prefixes = ["" if p == '""' else p for layer in layers for p in layer]
        covered = [e["path"] for e in fw.select(self.manifest, prefixes)]
        assert sorted(covered) == sorted(e["path"] for e in self.manifest["files"])
        assert len(covered) == len(set(covered))
