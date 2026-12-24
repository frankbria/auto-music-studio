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


def _confirm_env(job: dict) -> dict:
    return next(step["env"] for step in job["steps"] if step.get("name") == "Confirm the deployed commit")


def test_each_confirm_logs_in_where_its_own_rollout_did() -> None:
    # The public URL is fetched on the host, over the login the rollout step used, so the check does not depend on
    # which cloud GitHub runs the job in (AWS runners could not reach either host's port 443).
    for job in (PRODUCTION, STAGING):
        confirm, rollout = _confirm_env(job), _deploy_env(job)
        assert confirm["DEPLOY_HOST"] == rollout["DEPLOY_HOST"]
        assert confirm["DEPLOY_USER"] == rollout["DEPLOY_USER"]


def _run_confirm(
    tmp_path: Path, answers: list[str], image_tag: str = "abc123", outside: bool = True, key: bool = False
) -> subprocess.CompletedProcess:
    """Run the real confirm step under bash, with ssh, curl and sleep replaced by stubs on PATH.

    Each ssh call (the fetch on the host) takes the next answer: a JSON body, or "" for a timeout (exit 28, as curl
    --max-time exits and ssh passes on). The runner's own curl is only the outside probe: it answers when `outside`
    is true, and otherwise times out, and the address lookup returns 203.0.113.7.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for i, answer in enumerate(answers):
        (tmp_path / f"answer{i}").write_text(answer)
    (bin_dir / "ssh").write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{tmp_path}/ssh_args"\n'
        f'n=$(cat "{tmp_path}/calls" 2>/dev/null || echo 0); echo $((n + 1)) > "{tmp_path}/calls"\n'
        f'f="{tmp_path}/answer$n"; [ -s "$f" ] || exit 28; cat "$f"\n'
    )
    (bin_dir / "curl").write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{tmp_path}/curl_args"\n'
        'case "$*" in *checkip*) echo 203.0.113.7; exit 0;; esac\n'
        f"{'exit 0' if outside else 'exit 28'}\n"
    )
    (bin_dir / "sleep").write_text(f'#!/usr/bin/env bash\necho "$1" >> "{tmp_path}/sleeps"\n')
    for stub in ("ssh", "curl", "sleep"):
        (bin_dir / stub).chmod(0o755)
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    if key:
        (home / ".ssh" / "deploy_key").write_text("not a real key\n")
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "HOME": str(home)}
    env.update(HEALTH_URL="https://x/health", IMAGE_TAG=image_tag, DEPLOY_HOST="box", DEPLOY_USER="deploy")
    return subprocess.run(["bash", "-c", _confirm_script(STAGING)], env=env, capture_output=True, text=True)


def test_confirm_fetches_the_public_url_on_the_host_over_ssh(tmp_path: Path) -> None:
    result = _run_confirm(tmp_path, ['{"build_sha": "abc123"}'])
    assert result.returncode == 0, result.stdout + result.stderr
    ssh_args = (tmp_path / "ssh_args").read_text()
    assert "-n -o BatchMode=yes -o ConnectTimeout=15 deploy@box curl -fsS --max-time 10 https://x/health" in ssh_args
    assert "deploy_key" not in ssh_args
    assert "is serving abc123 (fetched on the host)" in result.stdout


def test_confirm_uses_the_deploy_key_when_the_rollout_wrote_one(tmp_path: Path) -> None:
    result = _run_confirm(tmp_path, ['{"build_sha": "abc123"}'], key=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"-i {tmp_path}/home/.ssh/deploy_key deploy@box" in (tmp_path / "ssh_args").read_text()


def test_an_unreachable_site_from_the_runner_only_warns_and_names_its_address(tmp_path: Path) -> None:
    result = _run_confirm(tmp_path, ['{"build_sha": "abc123"}'], outside=False)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "::warning title=Site unreachable from this runner::https://x/health did not answer this runner" in (
        result.stdout
    )
    assert "(public address 203.0.113.7)" in result.stdout


def test_a_reachable_site_from_the_runner_says_so(tmp_path: Path) -> None:
    result = _run_confirm(tmp_path, ['{"build_sha": "abc123"}'])
    assert "This runner also reached https://x/health from outside." in result.stdout
    assert "::warning" not in result.stdout


def test_a_failed_confirm_skips_the_outside_probe(tmp_path: Path) -> None:
    result = _run_confirm(tmp_path, [""] * 6)
    assert result.returncode == 1
    assert not (tmp_path / "curl_args").exists()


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
