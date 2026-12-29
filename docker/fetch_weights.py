"""Fetch ACE-Step's model files into the worker image at build time, or check that the image holds them.

The files and their sizes and SHA-256 sums are listed in ``weights-manifest.json``, read from one pinned revision of
the public Hugging Face repo (no token). Every file is checked against both after download, so a changed or cut-off
file upstream fails the build loudly instead of baking a different model into the image.

    python fetch_weights.py fetch DEST [PREFIX ...]   # the files under each PREFIX ("" for the repo's top-level files)
    python fetch_weights.py check DEST                # every file present at its listed size (no download, no GPU)

Fetching by prefix lets the Dockerfile put each model in its own layer. Standard library only: it runs on the base
image's Python before anything else is installed.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

MANIFEST = Path(__file__).with_name("weights-manifest.json")
_CHUNK = 8 * 1024 * 1024
_ATTEMPTS = 4


class WeightsError(Exception):
    pass


def load_manifest(path: Path = MANIFEST) -> dict:
    return json.loads(path.read_text())


def _under(path: str, prefix: str) -> bool:
    """Whether ``path`` belongs to ``prefix``: a folder name, or "" for the files at the top of the repo."""
    return "/" not in path if prefix == "" else path.startswith(prefix.rstrip("/") + "/")


def select(manifest: dict, prefixes: list[str]) -> list[dict]:
    chosen = [entry for entry in manifest["files"] if any(_under(entry["path"], p) for p in prefixes)]
    empty = [p for p in prefixes if not any(_under(entry["path"], p) for entry in manifest["files"])]
    if empty:
        raise WeightsError(f"no manifest files under {empty}")
    return chosen


def file_url(manifest: dict, path: str) -> str:
    return f"https://huggingface.co/{manifest['repo']}/resolve/{manifest['revision']}/{path}"


def fetch_one(manifest: dict, entry: dict, dest: Path, opener=urllib.request.urlopen) -> None:
    """Download one file to ``dest``, check its size and SHA-256, and only then move it into place."""
    target = dest / entry["path"]
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".partial")
    last: Exception | None = None
    for attempt in range(1, _ATTEMPTS + 1):
        digest, size = hashlib.sha256(), 0
        try:
            with opener(file_url(manifest, entry["path"]), timeout=60) as response, open(partial, "wb") as out:
                while chunk := response.read(_CHUNK):
                    digest.update(chunk)
                    size += len(chunk)
                    out.write(chunk)
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            last = exc
            print(f"{entry['path']}: attempt {attempt} failed ({exc}); retrying", file=sys.stderr, flush=True)
            time.sleep(5 * attempt)
            continue
        if size != entry["size"] or digest.hexdigest() != entry["sha256"]:
            partial.unlink(missing_ok=True)
            # Not retried: the source gave a different file, which a retry won't change.
            raise WeightsError(
                f"{entry['path']} doesn't match the manifest: got {size} bytes sha256 {digest.hexdigest()}, "
                f"want {entry['size']} bytes sha256 {entry['sha256']} (revision {manifest['revision']})"
            )
        os.replace(partial, target)
        print(f"{entry['path']}: {size} bytes, sha256 ok", flush=True)
        return
    partial.unlink(missing_ok=True)
    raise WeightsError(f"{entry['path']}: download failed {_ATTEMPTS} times ({last})")


def check(manifest: dict, dest: Path) -> list[str]:
    """Each listed file that is missing or not at its listed size, described; empty when the image is whole."""
    problems = []
    for entry in manifest["files"]:
        path = dest / entry["path"]
        if not path.is_file():
            problems.append(f"{entry['path']} is missing")
        elif path.stat().st_size != entry["size"]:
            problems.append(f"{entry['path']} is {path.stat().st_size} bytes, want {entry['size']}")
    return problems


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[0] not in ("fetch", "check"):
        print(__doc__, file=sys.stderr)
        return 2
    manifest, dest = load_manifest(), Path(argv[1])
    try:
        if argv[0] == "fetch":
            for entry in select(manifest, argv[2:] or [""]):
                fetch_one(manifest, entry, dest)
            return 0
        problems = check(manifest, dest)
    except WeightsError as exc:
        print(f"WEIGHTS FAILED: {exc}", file=sys.stderr)
        return 1
    if problems:
        print("WEIGHTS FAILED: " + "; ".join(problems), file=sys.stderr)
        return 1
    total = sum(entry["size"] for entry in manifest["files"])
    print(f"weights ok: {len(manifest['files'])} files, {total} bytes, revision {manifest['revision']}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
