"""Guards for .github/workflows/cd.yml: production is a promotion of what staging proved healthy (#700)."""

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
