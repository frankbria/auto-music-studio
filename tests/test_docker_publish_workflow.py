"""Guards for .github/workflows/docker-publish.yml: the worker image goes to the account that logs in."""

from pathlib import Path

import yaml

PUBLISH = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "docker-publish.yml"
STEPS = yaml.safe_load(PUBLISH.read_text())["jobs"]["build-and-push"]["steps"]


def _step(uses_prefix: str) -> dict:
    return next(step for step in STEPS if step.get("uses", "").startswith(uses_prefix))


def test_the_image_namespace_is_the_account_the_token_logs_in_as() -> None:
    # A hard-coded namespace that isn't the token's account is refused with insufficient_scope.
    login_user = _step("docker/login-action@")["with"]["username"]
    images = _step("docker/metadata-action@")["with"]["images"]
    assert login_user == "${{ secrets.DOCKERHUB_USERNAME }}"
    assert images == f"{login_user}/ace-step"


def test_publish_pushes_latest_and_the_full_commit_sha() -> None:
    tags = _step("docker/metadata-action@")["with"]["tags"].split()
    assert tags == ["type=raw,value=latest", "type=sha,format=long"]
