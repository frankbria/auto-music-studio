"""Guards for .github/workflows/cd.yml: production is a promotion of what staging proved healthy (#700)."""

import os
import subprocess
from pathlib import Path

import yaml

CD = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "cd.yml"
JOBS = yaml.safe_load(CD.read_text())["jobs"]
PRODUCTION = JOBS["deploy"]
STAGING = JOBS["deploy-staging"]


def _image_tag(job: dict) -> str:
    return next(step["env"]["IMAGE_TAG"] for step in job["steps"] if step.get("run") == "scripts/ci-deploy.sh")


def test_production_waits_for_a_green_staging_deploy() -> None:
    assert PRODUCTION["environment"] == "production"
    assert "deploy-staging" in PRODUCTION["needs"]
    # always(), failure(), !cancelled() or a needs.*.result check would run production after staging failed.
    assert not any(override in PRODUCTION["if"] for override in ("always()", "failure()", "cancelled()", "needs."))
    assert "vars.DEPLOY_ENABLED == 'true'" in PRODUCTION["if"]


def test_production_promotes_the_image_staging_ran_rather_than_building_one() -> None:
    assert _image_tag(PRODUCTION) == _image_tag(STAGING) == "${{ needs.publish.outputs.sha }}"
    assert not any("build-push-action" in step.get("uses", "") for step in PRODUCTION["steps"])


def test_production_reaches_its_host_over_the_tailnet_without_a_key() -> None:
    assert any(step.get("uses", "").startswith("tailscale/github-action@") for step in PRODUCTION["steps"])
    deploy_env = next(step["env"] for step in PRODUCTION["steps"] if step.get("run") == "scripts/ci-deploy.sh")
    assert deploy_env["DEPLOY_SSH_KEY_OPTIONAL"] == "true"


def _deploy_env(job: dict) -> dict:
    return next(step["env"] for step in job["steps"] if step.get("run") == "scripts/ci-deploy.sh")


def test_production_logs_in_as_the_unprivileged_deploy_user_through_the_wrapper() -> None:
    # The login user is the repository variable DEPLOY_USER (`deploy`), which is not root and not in the docker group;
    # the host's root-owned wrapper does the rollout.
    env = _deploy_env(PRODUCTION)
    assert env["DEPLOY_USER"] == "${{ vars.DEPLOY_USER }}"
    assert env["DEPLOY_WRAPPER"] == "/var/lib/prod-deploy/auto-music-studio"
    # The host fixes the stack directory and health URL; a value here would be silently ignored.
    assert "DEPLOY_PATH" not in env and "DEPLOY_HEALTH_URL" not in env


def test_production_deploys_one_at_a_time() -> None:
    # The wrapper's inbox and tag file are fixed paths, so two overlapping runs must not interleave. The host
    # wrapper also takes a lock, but this is the first line of defence.
    assert PRODUCTION["concurrency"] == {"group": "production", "cancel-in-progress": False}


def test_staging_is_unchanged_and_does_not_use_the_wrapper() -> None:
    env = _deploy_env(STAGING)
    assert env["DEPLOY_USER"] == "${{ secrets.DEPLOY_USER }}"
    assert "DEPLOY_WRAPPER" not in env


def _confirm_script(job: dict) -> str:
    return next(step["run"] for step in job["steps"] if step.get("name") == "Confirm the deployed commit")


def test_both_environments_confirm_the_deployed_commit_the_same_way() -> None:
    assert _confirm_script(PRODUCTION) == _confirm_script(STAGING)


def _run_confirm(tmp_path: Path, answers: list[str], image_tag: str = "abc123") -> subprocess.CompletedProcess:
    """Run the real confirm step under bash, with curl and sleep replaced by stubs on PATH.

    Each curl call takes the next answer: a JSON body, or "" for a timeout (exit 28, like curl --max-time).
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for i, answer in enumerate(answers):
        (tmp_path / f"answer{i}").write_text(answer)
    (bin_dir / "curl").write_text(
        "#!/usr/bin/env bash\n"
        f'n=$(cat "{tmp_path}/calls" 2>/dev/null || echo 0); echo $((n + 1)) > "{tmp_path}/calls"\n'
        f'f="{tmp_path}/answer$n"; [ -s "$f" ] || exit 28; cat "$f"\n'
    )
    (bin_dir / "sleep").write_text(f'#!/usr/bin/env bash\necho "$1" >> "{tmp_path}/sleeps"\n')
    for stub in ("curl", "sleep"):
        (bin_dir / stub).chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "HEALTH_URL": "https://x/health"}
    env["IMAGE_TAG"] = image_tag
    return subprocess.run(["bash", "-c", _confirm_script(STAGING)], env=env, capture_output=True, text=True)


def _calls(tmp_path: Path) -> int:
    return int((tmp_path / "calls").read_text())


def test_confirm_retries_a_timeout_and_passes_once_the_commit_answers(tmp_path: Path) -> None:
    # Two timeouts, then the old container, then the new commit: live on the fourth try.
    result = _run_confirm(tmp_path, ["", "", '{"build_sha": "old999"}', '{"status":"ok","build_sha": "abc123"}'])
    assert result.returncode == 0, result.stdout + result.stderr
    assert "is serving abc123" in result.stdout
    assert _calls(tmp_path) == 4
    assert (tmp_path / "sleeps").read_text().split() == ["10", "10", "10"]


def test_confirm_fails_loudly_with_the_build_sha_after_six_tries(tmp_path: Path) -> None:
    result = _run_confirm(tmp_path, ['{"build_sha": "old999"}'] * 6)
    assert result.returncode == 1
    assert (
        "::error title=Deploy not live::https://x/health reports build_sha='old999', expected 'abc123'."
        in result.stdout
    )
    assert _calls(tmp_path) == 6
    # No pointless wait after the last try.
    assert (tmp_path / "sleeps").read_text().split() == ["10"] * 5


def test_confirm_fails_loudly_when_the_site_never_answers(tmp_path: Path) -> None:
    result = _run_confirm(tmp_path, [""] * 6)
    assert result.returncode == 1
    assert "reports build_sha='', expected 'abc123'." in result.stdout
    assert _calls(tmp_path) == 6
