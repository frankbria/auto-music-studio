#!/usr/bin/env bash
# Deploy the backup song engine to Modal (deploy/modal/ams_songs.py), running the given worker image.
#
#   scripts/modal-deploy.sh frankbria18/ace-step:sha-<commit>
#
# The Modal token is read from MODAL_TOKEN_FILE (default ~/.openrig/secrets/modal-agents.env, which holds
# MODAL_TOKEN_ID and MODAL_TOKEN_SECRET) into the environment of the deploy command only. It is never printed, and
# nothing else in that file is read. Nothing heavy runs here: Modal pulls the image on its side.
set -euo pipefail

tag=${1:?usage: scripts/modal-deploy.sh <worker image tag, e.g. frankbria18/ace-step:sha-abc1234>}
token_file=${MODAL_TOKEN_FILE:-$HOME/.openrig/secrets/modal-agents.env}
# The Modal client, pinned (1.7.1, 16 Dec 2026).
modal_version=1.7.1

if [ ! -r "$token_file" ]; then
  echo "No readable Modal token file at $token_file" >&2
  exit 1
fi

read_key() {
  # The value of one KEY=value line (or "export KEY=value", as a shell env file has it), without quotes; nothing else
  # in the file is read or run.
  local value
  value=$(grep -m1 -E "^(export[[:space:]]+)?$1=" "$token_file" | cut -d= -f2-) || true
  value=${value%\"}; value=${value#\"}; value=${value%\'}; value=${value#\'}
  printf '%s' "$value"
}

token_id=$(read_key MODAL_TOKEN_ID)
token_secret=$(read_key MODAL_TOKEN_SECRET)
if [ -z "$token_id" ] || [ -z "$token_secret" ]; then
  echo "$token_file needs both MODAL_TOKEN_ID and MODAL_TOKEN_SECRET" >&2
  exit 1
fi

repo=$(cd "$(dirname "$0")/.." && pwd)
cd "$repo"
echo "Deploying ams-songs-backup to Modal with $tag"
MODAL_TOKEN_ID=$token_id MODAL_TOKEN_SECRET=$token_secret AMS_SONGS_IMAGE=$tag PYTHONPATH=deploy/modal \
  uvx --from "modal==$modal_version" modal deploy deploy/modal/ams_songs.py
