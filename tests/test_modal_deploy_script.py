"""scripts/modal-deploy.sh reads the Modal token file and passes the token to the deploy command only.

A stand-in ``uvx`` on PATH records what it was given, so nothing reaches Modal. The token values are fakes.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "modal-deploy.sh"
FAKE_ID = "ak-fake-id-123"
FAKE_SECRET = "as-fake-secret-456"


def _run(tmp_path: Path, token_text: str) -> tuple[subprocess.CompletedProcess, Path]:
    token_file = tmp_path / "modal-agents.env"
    token_file.write_text(token_text)
    token_file.chmod(0o600)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    record = tmp_path / "uvx-got.txt"
    uvx = bin_dir / "uvx"
    uvx.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "id=$MODAL_TOKEN_ID" "secret=$MODAL_TOKEN_SECRET" "image=$AMS_SONGS_IMAGE" "args=$*" > {record}\n'
    )
    uvx.chmod(0o755)
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "MODAL_TOKEN_FILE": str(token_file),
    }
    done = subprocess.run(
        ["bash", str(SCRIPT), "frankbria18/ace-step:sha-test123"], env=env, capture_output=True, text=True
    )
    return done, record


@pytest.mark.parametrize(
    "token_text",
    [
        f"MODAL_TOKEN_ID={FAKE_ID}\nMODAL_TOKEN_SECRET={FAKE_SECRET}\n",
        f"export MODAL_TOKEN_ID={FAKE_ID}\nexport MODAL_TOKEN_SECRET={FAKE_SECRET}\n",  # the owner's file has this
        f"# Modal\nexport MODAL_TOKEN_ID=\"{FAKE_ID}\"\nexport  MODAL_TOKEN_SECRET='{FAKE_SECRET}'\n",
    ],
)
def test_the_token_reaches_the_deploy_command_and_is_never_printed(tmp_path, token_text):
    done, record = _run(tmp_path, token_text)
    assert done.returncode == 0, done.stderr
    got = record.read_text().splitlines()
    assert got[:3] == [f"id={FAKE_ID}", f"secret={FAKE_SECRET}", "image=frankbria18/ace-step:sha-test123"]
    assert "modal deploy deploy/modal/ams_songs.py" in got[3]
    for value in (FAKE_ID, FAKE_SECRET):
        assert value not in done.stdout + done.stderr


def test_a_file_without_both_names_stops_before_deploying(tmp_path):
    done, record = _run(tmp_path, f"export MODAL_TOKEN_ID={FAKE_ID}\n")
    assert done.returncode == 1
    assert "needs both MODAL_TOKEN_ID and MODAL_TOKEN_SECRET" in done.stderr
    assert not record.exists()
    assert FAKE_ID not in done.stdout + done.stderr
