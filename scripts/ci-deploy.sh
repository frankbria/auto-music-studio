#!/usr/bin/env bash
# Roll one environment forward from CI (#429, #699): ship the stack definition to the host, log the host into GHCR
# for this job only, and hand scripts/deploy.sh the SHA. deploy.sh owns the health gate, the rollback and the
# idempotence check, so its exit code is this script's verdict: a rolled-back deploy fails the job.
#
# Required: ENVIRONMENT (named in errors), DEPLOY_HOST, DEPLOY_USER, DEPLOY_PATH, IMAGE_TAG, API_IMAGE, WEB_IMAGE,
#           GHCR_USER, GHCR_TOKEN
#           DEPLOY_SSH_KEY, the private key the host trusts, unless DEPLOY_SSH_KEY_OPTIONAL=true: an environment whose
#           network authorizes SSH itself (Tailscale SSH on the staging box) leaves it unset, so no unused key with
#           access to the host is ever provisioned.
# Optional:
#           DEPLOY_HEALTH_URL, the host-local health URL deploy.sh waits on; its default (localhost:8000) is wrong on a
#           shared host where another stack owns that port.
#           DEPLOY_WRAPPER, set for a host where CI logs in as an unprivileged user (production: `deploy`, which is not
#           in the docker group). Its value is the request directory the host's root-owned wrapper reads, e.g.
#           /var/lib/prod-deploy/auto-music-studio. CI then only uploads compose.yaml and deploy.sh into its
#           incoming/ directory, writes the SHA to its tag file and runs `sudo -n /usr/local/sbin/prod-deploy-<app>`
#           with no arguments, passing the GHCR login on stdin. The wrapper refuses a tag that is not a full 40-hex
#           SHA, refuses an upload that differs from the reviewed copies root keeps on the host, runs only those
#           copies, and logs in to GHCR in a root-only config dir. DEPLOY_PATH and DEPLOY_HEALTH_URL are fixed by the
#           wrapper and ignored in this mode. A change to compose.yaml or deploy.sh therefore fails the production
#           deploy until an operator approves the merged commit on the host (docs/deployment.md, Production).
set -euo pipefail

required=(DEPLOY_HOST DEPLOY_USER)
[[ "${DEPLOY_SSH_KEY_OPTIONAL:-}" == "true" ]] || required+=(DEPLOY_SSH_KEY)
for name in "${required[@]}"; do
  if [[ -z "${!name:-}" ]]; then
    echo "::error title=Deploy misconfigured::$name is not set on the ${ENVIRONMENT:-deploy} environment."
    exit 1
  fi
done

# Wrapper mode: checked before anything, including the host-key scan, reaches the host. The app name is the request
# directory's last component; nothing odd may be interpolated into the remote commands, and the wrapper checks
# everything again on its side.
if [[ -n "${DEPLOY_WRAPPER:-}" ]]; then
  if [[ ! "$DEPLOY_WRAPPER" =~ ^/var/lib/prod-deploy/([a-z0-9][a-z0-9-]*)$ ]]; then
    echo "::error title=Deploy misconfigured::DEPLOY_WRAPPER must be /var/lib/prod-deploy/<app>."
    exit 1
  fi
  app="${BASH_REMATCH[1]}"
  if [[ ! "$IMAGE_TAG" =~ ^[0-9a-f]{40}$ ]]; then
    echo "::error title=Deploy misconfigured::IMAGE_TAG must be a full 40-character commit SHA."
    exit 1
  fi
fi

install -m 700 -d ~/.ssh
# BatchMode: a refused login or an unknown host key fails the job now, rather than waiting on a prompt until it
# times out. The values interpolated into remote commands come from the workflow, not from users.
key=(-o BatchMode=yes)
if [[ -n "${DEPLOY_SSH_KEY:-}" ]]; then
  printf '%s\n' "$DEPLOY_SSH_KEY" > ~/.ssh/deploy_key
  chmod 600 ~/.ssh/deploy_key
  key+=(-i ~/.ssh/deploy_key)
fi
ssh-keyscan -H "$DEPLOY_HOST" >> ~/.ssh/known_hosts 2>/dev/null
remote=(ssh "${key[@]}" "$DEPLOY_USER@$DEPLOY_HOST")

if [[ -n "${DEPLOY_WRAPPER:-}" ]]; then
  scp "${key[@]}" compose.yaml scripts/deploy.sh "$DEPLOY_USER@$DEPLOY_HOST:$DEPLOY_WRAPPER/incoming/"
  printf '%s\n' "$IMAGE_TAG" | "${remote[@]}" "cat > $DEPLOY_WRAPPER/tag"
  printf '%s\n%s\n' "$GHCR_USER" "$GHCR_TOKEN" | "${remote[@]}" "sudo -n /usr/local/sbin/prod-deploy-$app"
  exit 0
fi

scp "${key[@]}" compose.yaml scripts/deploy.sh "$DEPLOY_USER@$DEPLOY_HOST:$DEPLOY_PATH/"

# Packages published with GITHUB_TOKEN are private by default, whatever the repository's visibility, so the host
# needs a login; the job's token expires with the job, so there is no long-lived PAT to provision or rotate.
printf '%s' "$GHCR_TOKEN" | "${remote[@]}" "docker login ghcr.io -u '$GHCR_USER' --password-stdin"

health=""
[[ -n "${DEPLOY_HEALTH_URL:-}" ]] && health="HEALTH_URL='$DEPLOY_HEALTH_URL'"
"${remote[@]}" "cd $DEPLOY_PATH && chmod +x deploy.sh && \
  API_IMAGE='$API_IMAGE' WEB_IMAGE='$WEB_IMAGE' DEPLOY_DIR='$DEPLOY_PATH' $health ./deploy.sh '$IMAGE_TAG'"
