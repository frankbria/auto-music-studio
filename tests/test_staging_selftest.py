"""The staging self-test (``python -m acemusic.api.services.staging_selftest``), against a stubbed object store.

The stub answers only object-level calls (put, presign, delete): any other call, such as a bucket-level check,
fails the test. Its links are https and carry a signature, so the tests can check that none is ever printed.
"""

from __future__ import annotations

import io

import httpx
import pytest

from acemusic.api.services import staging_selftest
from acemusic.api.services.source_staging import SourceStager

SIGNATURE = "X-Amz-Signature=secretsig"


class _Store:
    """An in-memory bucket behind the three calls the stager makes."""

    def __init__(self, *, put_error=None, delete_error=None, keep_on_delete=False, link_scheme="https"):
        self.objects: dict[str, bytes] = {}
        self.put_error = put_error
        self.delete_error = delete_error
        self.keep_on_delete = keep_on_delete
        self.link_scheme = link_scheme
        self.calls: list[str] = []

    def put_object(self, *, Bucket, Key, Body):
        self.calls.append("put_object")
        if self.put_error:
            raise self.put_error
        self.objects[Key] = Body.read()

    def generate_presigned_url(self, operation, *, Params, ExpiresIn):
        self.calls.append("generate_presigned_url")
        return f"{self.link_scheme}://r2.example/{Params['Bucket']}/{Params['Key']}?{SIGNATURE}"

    def delete_object(self, *, Bucket, Key):
        self.calls.append("delete_object")
        if self.delete_error:
            raise self.delete_error
        if not self.keep_on_delete:
            self.objects.pop(Key, None)

    def __getattr__(self, name):  # head_bucket, list_objects... must never be called
        raise AssertionError(f"the self-test made a call it must not: {name}")


def _fetcher(store: _Store, *, mangle: bool = False, error: Exception | None = None):
    def fetch(url: str) -> httpx.Response:
        if error:
            raise error
        key = url.split("/selftest-bucket/", 1)[1].split("?", 1)[0]
        if key not in store.objects:
            return httpx.Response(404)
        body = store.objects[key]
        return httpx.Response(200, content=body[:-1] if mangle else body)

    return fetch


def _run(store: _Store, fetch=None) -> tuple[int, str, SourceStager]:
    stager = SourceStager(store, "selftest-bucket", "selftest-abc123")
    out = io.StringIO()
    code = staging_selftest.run(stager, fetch or _fetcher(store), out=out)
    return code, out.getvalue(), stager


class TestSelfTest:
    def test_ok_when_staged_fetched_matched_and_deleted(self) -> None:
        store = _Store()
        code, out, _ = _run(store)
        assert code == 0
        assert out.startswith("OK")
        assert store.objects == {}
        assert store.calls == ["put_object", "generate_presigned_url", "delete_object"]

    def test_the_object_goes_under_runpod_sources_selftest(self) -> None:
        store = _Store(keep_on_delete=True)
        _run(store)
        [key] = store.objects
        assert key.startswith("runpod/sources/selftest-abc123/")

    def test_names_a_failed_upload_by_class_only(self) -> None:
        code, out, _ = _run(_Store(put_error=PermissionError("AccessDenied for key runpod/sources/... secret")))
        assert code == 1
        assert out.strip() == (
            "FAILED at upload and presign: Couldn't stage the source song for the GPU worker (PermissionError)"
        )

    def test_a_link_that_is_not_https_fails(self) -> None:
        code, out, _ = _run(_Store(link_scheme="http"))
        assert code == 1
        assert out.startswith("FAILED at presign:")

    def test_names_a_failed_fetch_by_class_only(self) -> None:
        store = _Store()
        code, out, stager = _run(store, _fetcher(store, error=httpx.ConnectError("could not reach https://...")))
        assert out.strip() == "FAILED at fetch over https: ConnectError"
        assert code == 1
        assert store.objects == {}  # what was staged is still removed

    def test_different_bytes_fail_the_compare(self) -> None:
        store = _Store()
        code, out, _ = _run(store, _fetcher(store, mangle=True))
        assert code == 1
        assert out.startswith("FAILED at compare:")

    def test_names_a_failed_delete_by_class_only(self) -> None:
        code, out, _ = _run(_Store(delete_error=PermissionError("denied")))
        assert code == 1
        assert out.splitlines()[0] == "FAILED at delete: PermissionError"

    def test_a_delete_that_did_not_happen_is_caught(self) -> None:
        code, out, _ = _run(_Store(keep_on_delete=True))
        assert code == 1
        assert out.strip() == "FAILED at check the delete: the object still answers HTTP 200, not 404"

    @pytest.mark.parametrize(
        "store",
        [_Store(), _Store(put_error=RuntimeError("x")), _Store(delete_error=RuntimeError("x"))],
        ids=["ok", "upload", "delete"],
    )
    def test_never_prints_a_link_key_or_signature(self, store) -> None:
        _, out, _ = _run(store)
        assert "secretsig" not in out
        assert "runpod/sources" not in out
        assert "https://" not in out

    def test_unconfigured_staging_says_so(self, monkeypatch, capsys) -> None:
        for name in ("BUCKET", "ENDPOINT_URL", "ACCESS_KEY_ID", "SECRET_ACCESS_KEY"):
            monkeypatch.delenv(f"ACEMUSIC_API_STAGING_{name}", raising=False)
        assert staging_selftest.main() == 2
        assert "staging isn't configured" in capsys.readouterr().out


class TestNothingSecretAnywhere:
    def test_a_refused_delete_leaks_nothing_to_stdout_stderr_or_logs(self, capsys, caplog) -> None:
        import logging

        store = _Store(delete_error=PermissionError("AccessDenied on runpod/sources/selftest-abc123/x.txt secretsig"))
        with caplog.at_level(logging.DEBUG):
            code, out, _ = _run(store)
        captured = capsys.readouterr()
        assert code == 1
        assert out.splitlines() == [
            "FAILED at delete: PermissionError",
            "Also couldn't remove the test object (PermissionError); the bucket's 1-day expiry will.",
        ]
        everything = out + captured.out + captured.err + caplog.text
        for secret in ("secretsig", "runpod/sources", "https://", "AccessDenied"):
            assert secret not in everything

    def test_an_unexpected_upload_error_prints_its_class_only(self, monkeypatch) -> None:
        store = _Store()
        stager = SourceStager(store, "selftest-bucket", "selftest-abc123")

        def explode(path):
            raise ValueError("odd text with runpod/sources/key and secretsig")

        monkeypatch.setattr(stager, "stage", explode)
        out = io.StringIO()
        assert staging_selftest.run(stager, _fetcher(store), out=out) == 1
        assert out.getvalue().strip() == "FAILED at upload and presign: ValueError"
