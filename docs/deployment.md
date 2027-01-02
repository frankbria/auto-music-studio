# Deployment

The platform ships as two images plus MongoDB, described by one `compose.yaml` that is
both the local stack and the production topology. Merging to `main` publishes SHA-tagged
images and rolls them out; nobody SSHes anywhere.

## Run the whole stack locally

```bash
cp .env.docker.example .env.docker
sed -i "s|^ACEMUSIC_API_JWT_SECRET_KEY=.*|ACEMUSIC_API_JWT_SECRET_KEY=$(openssl rand -hex 32)|" .env.docker
docker compose --env-file .env.docker up --build
```

Web on <http://localhost:3000>, API on <http://localhost:8000>, Swagger at <http://localhost:8000/docs>.
The web's own `/docs` shows the same reference, but its "Try it out" needs the nginx `/api/v1/` route below.
Ports come from `WEB_PORT` / `API_PORT` — the host is shared, so a conflict is a variable
to change, not a file to edit.

`docker compose up` is the supported way to run the platform. The `uv run uvicorn` and
`npm run dev` commands in the README are development conveniences: they skip the image, so
they also skip the guarantees the image makes (ffmpeg present, absolute data paths).

## Deploy from scratch on a VPS (#342)

What a new developer needs to stand the platform up on one Ubuntu server. Host names, users and addresses for this
project's own servers are in the operator's runbook, not here. Replace `example.com` with your domain throughout.

1. **Server.** Ubuntu 22.04 or later with Docker Engine and the Compose plugin **v2.24+** (`docker compose version`),
   nginx and certbot (`apt install nginx certbot python3-certbot-nginx`). If other stacks share the box, pick free
   ports (`ss -ltn`) for the API, web and Mongo.
2. **DNS.** An `A` record for your domain pointing at the server's public address.
3. **Stack directory.** On the server:
   ```bash
   install -d -m 750 /opt/acemusic && cd /opt/acemusic
   # copy compose.yaml and scripts/deploy.sh from the repository into this directory
   cp .env.docker.example .env.docker   # from the repository
   chmod 600 .env.docker
   ```
   In `.env.docker` set at least: `ACEMUSIC_API_JWT_SECRET_KEY` (`openssl rand -hex 32`), `API_PORT`, `WEB_PORT` and
   `MONGO_PORT` bound to loopback (`127.0.0.1:8030` and so on), `ACEMUSIC_API_CORS_ALLOW_ORIGINS=https://example.com`,
   at least one sign-in provider ([Google or Discord](#sign-in-providers-803-813)), and the Stripe
   keys and prices if billing is on (success/cancel URLs on your domain). Every `ACEMUSIC_API_*` setting in the file
   reaches the API (#702).
4. **First deploy.** Images are published to GHCR by CD on every green `main`; deploy one commit:
   ```bash
   API_IMAGE=ghcr.io/<owner>/<repo>-api WEB_IMAGE=ghcr.io/<owner>/<repo>-web DEPLOY_DIR=/opt/acemusic \
     HEALTH_URL=http://127.0.0.1:8030/api/v1/health ./deploy.sh <commit sha>
   ```
   It pulls, starts the stack and waits until the API reports that SHA, rolling back if it doesn't.
5. **nginx and TLS.** A site that sends `/api/v1/` to the API and everything else to the web app, replacing
   `X-Forwarded-For` with the real client (the rate limiters trust it):
   ```nginx
   server {
       server_name example.com;
       listen 80;
       client_max_body_size 200m;
       proxy_http_version 1.1;
       proxy_set_header Host $host;
       proxy_set_header X-Forwarded-For $remote_addr;
       proxy_set_header X-Forwarded-Proto $scheme;
       location /api/v1/ { proxy_pass http://127.0.0.1:8030; proxy_read_timeout 300s; }
       location / { proxy_pass http://127.0.0.1:3030; }
   }
   ```
   Enable it, then `certbot --nginx -d example.com --redirect`. Set `ACEMUSIC_API_TRUSTED_PROXIES` to the Docker
   network's subnet (`docker network inspect acemusic_default --format '{{range .IPAM.Config}}{{.Subnet}}{{end}}'`,
   e.g. `172.18.0.0/16`) and recreate the API, so rate limits key on real clients. Trust the subnet, not single
   addresses: containers get a new address when a deploy recreates them. Every container on that network can then set
   its own `X-Forwarded-For`, so keep only this stack on it, and never list a broad range such as `0.0.0.0/0`. Left unset, every client shares the proxy's bucket.
6. **Check it.** `curl https://example.com/api/v1/health` reports the deployed `build_sha`; `/docs` shows the API
   reference; signing in with Google reaches `/create`.
7. **Keep it running.**
   - *Automatic deploys:* see [Enabling it](#enabling-it), [Staging](#staging-699) and [Production](#production-700).
   - *Error tracking:* set `ACEMUSIC_API_SENTRY_DSN` in `.env.docker` for the API, and `WEB_SENTRY_DSN` (plus
     `WEB_SENTRY_ENVIRONMENT`, e.g. `staging`) for the web server. Browser errors need the DSN at image build time:
     set the repository variables `SENTRY_WEB_DSN`, `SENTRY_ORG` and `SENTRY_WEB_PROJECT`, and the secret
     `SENTRY_AUTH_TOKEN` so CD uploads source maps for readable stack traces. Browser events are tagged with the
     page's host, which tells staging from production.
   - *Uptime:* `scripts/uptime-monitor.sh` checks the health URL and posts to a webhook after three failed checks
     in a row (over two minutes down), and again on recovery. Copy it to `/usr/local/bin/acemusic-uptime-monitor`
     on the machine that runs it, put `HEALTH_URL=https://example.com/api/v1/health` and the webhook
     (`ALERT_WEBHOOK_URL=https://hooks.slack.com/services/...`, or `https://ntfy.sh/<topic>` with `ALERT_FORMAT=ntfy`)
     in `/etc/acemusic-uptime.env` with `chmod 600`, since the webhook URL is a secret, and run it every minute with
     a systemd timer:
     ```ini
     # /etc/systemd/system/acemusic-uptime.service
     [Service]
     Type=oneshot
     EnvironmentFile=/etc/acemusic-uptime.env
     StateDirectory=acemusic-uptime
     ExecStart=/usr/local/bin/acemusic-uptime-monitor

     # /etc/systemd/system/acemusic-uptime.timer
     [Timer]
     OnBootSec=1min
     OnUnitActiveSec=1min
     [Install]
     WantedBy=timers.target
     ```
     then `systemctl enable --now acemusic-uptime.timer`. `ALERT_FORMAT=discord` changes the payload for a Discord webhook.
     Run it from a different machine than the one it watches, or a whole-server outage takes the monitor with it.

## What the images guarantee

- **ffmpeg is installed.** Free-tier video watermarking (#401), flac/mp3 conversion, batch
  transcode and Studio mixdowns all shell out to it. CI installed it and production ran on
  trust; now it is a layer.
- **Data paths are absolute.** `ACEMUSIC_API_VOICE_TRAINING_ROOT=/data/voice-training` and
  `ACEMUSIC_STORAGE_LOCAL_ROOT=/data/storage`, both mounted as named volumes. Their code
  defaults are CWD-relative (`./acemusic-voice-training`, `Path.cwd()/"storage"`), which in
  a container means "inside the writable layer, gone on the next deploy".

  These are set as environment, not by changing the defaults. `voice_training_root` is
  deliberately relative so the API and ACE-Step share a filesystem, and the value is sent
  verbatim to ACE-Step (`api/tasks/voice_training.py`) — changing the default would change
  what ACE-Step receives.
- **The API runs as a non-root user** and answers `GET /api/v1/health`, which now reports
  `build_sha`: the commit the image was built from.

## The pipeline

```
push to main ──► CI (3.11, 3.12) ──► CD: publish ──► deploy to staging ──► deploy to production
                    required           ghcr.io/…-api      ./deploy.sh <sha>     ./deploy.sh <same sha>
                    checks             ghcr.io/…-web      health gate,          health gate,
                                       :<sha> + :latest   rollback on failure   rollback on failure
```

CD triggers on `workflow_run` when CI **completes successfully** on `main`, rather than on
`push`. It keys off CI's verdict instead of re-deciding it.

Images go to **GHCR**, authenticated with the built-in `GITHUB_TOKEN`. That is the point:
`docker-publish.yml` never published anything for want of Docker Hub credentials, and a
pipeline that needs no new secrets cannot fail that way. Docker Hub remains correct for the
ACE-Step worker image, which RunPod pulls.

### Rollout, health gate, rollback

`scripts/deploy.sh` runs on the host and owns all of it, so the same rollout can be run by
hand and — more importantly — can be tested (`tests/test_deploy_script.py`).

The gate is **not** "does something answer 200". It is "does the API report the SHA we
just deployed". Those differ in exactly the case worth engineering for: a new image that
crash-loops leaves the previous container serving happily, and a liveness check calls that
a successful deploy. On timeout the script re-pins the previous SHA, waits for it to come
back, and exits non-zero — a deploy that leaves the site down must not report green.

Re-running the same SHA is a no-op, gated on what is actually serving rather than on the
recorded tag alone, so a stack that has since fallen over is still brought back.

### The public check runs on the host

After the rollout, each deploy job asks the public health URL which commit it serves ("Confirm the deployed
commit"). It fetches the URL **on the host**, over the same ssh login the rollout used, so the request still goes
through DNS, the public address, TLS and nginx to the new container. It doesn't fetch it from the runner, because
GitHub runs some jobs on AWS. From 24 Dec, every AWS runner's connection to both hosts' port 443 timed out while every
Azure runner's passed, so a runner-side check failed live deploys depending on where the job happened to run.

The step then tries the URL from the runner too, for information only. If that fails, it adds a warning with the
runner's public address, to match against the host's firewall or blocklist. A site that outside clients can't reach
matters beyond CD, since Stripe's webhooks also come from outside.

### Enabling it

The deploy job is skipped until it is configured — *skipped*, not green having done
nothing, which is the failure mode this work exists to remove.

Each environment's settings are in [Staging](#staging-699) and [Production](#production-700).
`DOCKERHUB_PUBLISH_ENABLED=true` (a repository variable) re-enables the ACE-Step publish.

On each host: install Docker, create `DEPLOY_PATH`, and put a `.env.docker` there built
from `.env.docker.example` with production values. (Named `.env.docker`, not `.env`,
because a checkout already carries a `.env` holding the development configuration — a
different schema entirely — and compose would silently load that one.) The API container loads that file whole (`env_file`), so any `ACEMUSIC_API_*` setting
you put there takes effect without being listed in `compose.yaml` (#702). The workflow ships
`compose.yaml` and `deploy.sh` on every deploy, so those are never edited in place.

### Applying a change to .env.docker

A container reads `.env.docker` when it is created, so `docker compose restart` keeps the old values. Recreate the one
service, `api` or `web`, on the images that are already deployed. Without the three variables compose would look for a
locally built image instead:

```bash
cd /opt/auto-music-studio   # your stack directory
API_IMAGE=ghcr.io/<owner>/<repo>-api WEB_IMAGE=ghcr.io/<owner>/<repo>-web IMAGE_TAG="$(cat .deployed-tag)" \
  docker compose --env-file .env.docker up -d --no-build --no-deps api
```

### RunPod waits: change them together

A song on RunPod passes three limits, and each must be longer than the one before it:

1. The worker waits up to `ACESTEP_STARTUP_TIMEOUT` (endpoint env, default 480 s) for ACE-Step to load its models on
   a cold start. The worker starts ACE-Step with `ACESTEP_NO_INIT=false`, so every model loads before the server
   answers, and the worker then checks `/health` that the model and the configured language model are loaded. Loading
   the image onto the machine (3-5 minutes on a machine that hasn't run it recently) happens before the container
   starts, so no limit here covers it.
2. The endpoint's own execution timeout (900 s) stops a job that runs on, and RunPod reports it as timed out. It
   counts from when a worker takes the job, so it doesn't include waiting in RunPod's queue for a free GPU.
3. The API waits up to `ACEMUSIC_API_RUNPOD_TIMEOUT` (`.env.docker`, default 1200 s) from submission, queue included,
   then fails the job itself and **cancels it at RunPod**, so a job still queued there never starts later for a
   song that has already failed and been refunded. If the cancel fails, the API logs "Could not cancel RunPod job".
4. A job RunPod won't take fails sooner, with "Song making is temporarily unavailable. Your credits have been
   refunded.", is refunded, and is cancelled at RunPod:
   - **Refused:** `/run` answers 401, 402, 403, 429 or a 5xx that outlived the retries, as an empty balance or a bad
     key would. A 400 or 422 is a request the app built wrongly. It keeps the generic message and logs "rejected job
     ... as a bad request" as an error.
   - **No worker can start:** the job is still IN_QUEUE and `/health` shows no worker idle, initializing, ready or
     running on three checks in a row, a minute apart and at least 3 minutes from first to last. Throttled workers
     (no GPU to be had) don't count; a cold start's worker shows as initializing, so it keeps waiting.
   - **Queued too long:** still IN_QUEUE after `ACEMUSIC_API_RUNPOD_QUEUE_TIMEOUT` (default 900 s), whatever
     `/health` says. Keep it above a cold start's longest wait (the image, then up to 480 s for the models) and below
     `ACEMUSIC_API_RUNPOD_TIMEOUT`.

Keep the endpoint's limit above the model load plus a song (900 s against 480 s plus a minute or two), and the API's
wait above the endpoint's limit plus time in RunPod's queue: 1200 s leaves about five minutes for a GPU to come free and
the image to load. Lowering one
without the others fails songs that would have finished: the API gives up while the worker is still working, and the
GPU time is billed anyway.

### RunPod endpoint: volume and worker count

- **The start command is `python /app/handler.py`**: the `python` on the image's PATH, which has the handler's
  packages (`runpod`, `httpx`, `boto3`). ACE-Step's own `.venv` python doesn't have them. The image's default CMD
  starts the ACE-Step API, not the RunPod worker, so the endpoint must override it.

- **The endpoint needs its network volume.** A serverless worker with nothing mounted at `/runpod-volume` (and no
  `HF_HOME` of its own) fails every job with "no network volume is mounted". Otherwise it would download the models to
  container disk on every cold start, billed each time.
- **Several workers can share the volume, except on the first start after an image change.**
  - The worker links ACE-Step's checkpoints folder to the volume. The image ships no checkpoints folder (the fork has
    none), so there is nothing to move: the link is made inside the container.
  - Before ACE-Step starts, the worker checks that every weight file it loads is on the volume (`required_weight_files`
    in `docker/handler.py`): every model slot, and the language model when `ACESTEP_LM_MODEL_PATH` names one. If one is
    missing or empty, the job fails and names it. ACE-Step would otherwise download it onto the shared volume, possibly
    from two workers at once.
  - Always set `ACESTEP_LM_MODEL_PATH` (or `ACESTEP_INIT_LLM=false`). Left unset, ACE-Step picks a language model for
    the GPU itself, which the check can't know, and downloads it if it isn't there.
  - ACE-Step does write one thing at start-up: when the image's model code differs from the copy beside the weights,
    it copies its code files over that copy (`_sync_model_code_if_needed` in the fork's
    `acestep/core/generation/handler/init_service_downloads.py`). The copy is not atomic. So **after every image
    change, keep max workers at 1, run one song, and only then raise it.** Later starts find the code the same and
    write nothing.
  - Run `scripts/runpod-setup.py` again after changing the model or the language model.
  - If a future image ships files in `checkpoints/`, `link_checkpoints` moves them onto the volume on first start, which
    the same one-worker first song covers.

### Sign-in providers (#803, #813)

The sign-in page shows a button for each provider whose three settings are all in `.env.docker`. `/auth/callback/...`
is a page of the web app, so the redirect has no `/api/` in it. It must be the same, character for character, at the
provider and in the file.

**Google.** In the Google Cloud console, create an OAuth client of type *Web application* with the authorized redirect
URI `https://example.com/auth/callback/google`, and set `ACEMUSIC_API_GOOGLE_CLIENT_ID`,
`ACEMUSIC_API_GOOGLE_CLIENT_SECRET` and `ACEMUSIC_API_GOOGLE_REDIRECT_URI`.

**Discord.**

1. In the [Discord Developer Portal](https://discord.com/developers/applications), press *New Application* and name it
   what users should see on the consent screen.
2. Open *OAuth2*. Under *Redirects* add `https://example.com/auth/callback/discord` and save. For production that is
   `https://www.automusicstudio.com/auth/callback/discord`.
3. Copy the *Client ID*, and press *Reset Secret* to get the *Client Secret*.
4. Put them in `.env.docker` in the stack directory (production: `/opt/auto-music-studio/.env.docker`):
   ```
   ACEMUSIC_API_DISCORD_CLIENT_ID=<client id>
   ACEMUSIC_API_DISCORD_CLIENT_SECRET=<client secret>
   ACEMUSIC_API_DISCORD_REDIRECT_URI=https://www.automusicstudio.com/auth/callback/discord
   ```
5. [Apply the change](#applying-a-change-to-envdocker) to the `api` service.

To check, the API logs `OAuth sign-in providers configured: google, discord` at start (names only), and
`/api/v1/auth/providers` lists the same names. The app asks Discord for `identify email`; an account with no verified
email is refused with a message saying so.

### Switching "coming soon" features on

Some features are switched off while the song engine runs on RunPod, and show "Coming soon" in the web app. Each has an
API setting, read when the container is created, and some also have a web constant that is fixed at build time and so
needs a pull request.

| Feature | API, in `.env.docker` | Web, in `web/lib/coming-soon.ts` |
|---|---|---|
| Editing tools (extend, cover, remix, repaint, mashup, sample, add vocal, full song) and custom voices | `ACEMUSIC_API_EDITING_TOOLS_ENABLED=true`, with a co-located engine and `local_first`: under `remote_first` the picker still offers only RunPod's models, though a custom voice's song runs locally | `EDITING_TOOLS_COMING_SOON = false` |
| A model in the picker (XL, or base and sft while RunPod has only turbo) | add it to `ACEMUSIC_API_RUNPOD_MODELS`, e.g. `turbo,xl-turbo` | XL only: `XL_MODELS_COMING_SOON = false`, which drops "(coming soon)" from the plan lists |
| Buying plans and credit packs | `ACEMUSIC_API_SALES_PAUSED=false` | none |

To switch one on:
1. Set the API setting and [recreate](#applying-a-change-to-envdocker) the `api` service.
2. Where the table names a web constant, merge a pull request that flips it. It ships with the next deploy.

The model picker needs no web change, and picks up a change within a minute (the web caches the list that long): it
reads `available` from `/api/v1/models`, which follows
`ACEMUSIC_API_RUNPOD_MODELS` wherever RunPod is the preferred engine (`remote_only` or `remote_first`). Elsewhere every
model is available. The models must already be loaded on the endpoint (`scripts/runpod-setup.py --models`, and the
endpoint's `ACESTEP_CONFIG_PATH*`; see `docs/development.md`). XL can't be set up that way yet, because ACE-Step's
download map has no XL entries.

### Support contact (#339)

`SUPPORT_CONTACT` is what `/support` shows, and every error page links there: an email address becomes a `mailto:`
link, an `https://` URL a link. `compose.yaml` sets it to support@automusicstudio.com, so every deploy carries it. A
value in `.env.docker` overrides it on that host, and a blank one keeps the default. The web container reads it per
request, so changing it needs the container [recreated](#applying-a-change-to-envdocker), not a rebuild. Outside
compose (the dev server, tests), unset, the page still explains how to get help.

### Terms and Privacy Policy (#805)

`/terms` and `/privacy` render `web/content/legal/*.md`. The details of who runs the site are set in `compose.yaml`
(Noatak Enterprises, LLC; its business address in Phoenix; support@automusicstudio.com; the State of Arizona, USA;
January 2, 2027), so every deploy carries them. A value in `.env.docker` overrides one on that host, read per request
like the support contact ([apply a change](#applying-a-change-to-envdocker) to the `web` service). When the text
changes, update `LEGAL_EFFECTIVE_DATE` in `compose.yaml` in the same PR:

| Variable | Shown as | Example |
| --- | --- | --- |
| `LEGAL_OPERATOR_NAME` | the operator; "Auto Music Studio" when unset | `Example Music LLC` |
| `LEGAL_POSTAL_ADDRESS` | the postal address under the operator's name in both Contact sections, one line per `;` | `2501 W Happy Valley Rd Suite 4; #1054; Phoenix, AZ 85085; United States` |
| `LEGAL_CONTACT_EMAIL` | the contact for legal, copyright and privacy requests | `legal@example.com` |
| `LEGAL_GOVERNING_LAW` | "governed by the laws of ..." | `the State of Arizona, USA` |
| `LEGAL_EFFECTIVE_DATE` | "Last updated" on both pages | `January 1, 2027` |

To override `LEGAL_POSTAL_ADDRESS` in `.env.docker`, put the value in double quotes: unquoted, everything from ` #`
on is read as a comment.

**Have the text checked before launch**: the sign-in page links to both pages as binding. Outside compose (the dev
server, tests), unset values show as "[to be confirmed]" and the operator as "Auto Music Studio". To change the text itself, edit the Markdown and deploy. The renderer knows
headings (`#`, `##`), `-` lists, `**bold**` and one-line paragraphs only (`web/components/legal/LegalText.tsx`).

### Staging (#699)

Every green `main` also deploys to staging (`https://dev.automusicstudio.com`), with no approval, through the
`deploy-staging` job. The host is on a shared box reachable only over Tailscale; its details are in the operator's
local runbook. Both deploy jobs run `scripts/ci-deploy.sh`, so staging and production roll out the same way.

| Kind | Name | Purpose |
| --- | --- | --- |
| Variable (repository) | `STAGING_DEPLOY_ENABLED` | `true` turns the staging job on; until then it is skipped |
| Variable (`staging` env) | `DEPLOY_PATH` | Host directory holding `compose.yaml` and `.env.docker` |
| Variable (`staging` env) | `DEPLOY_HEALTH_URL` | Host-local health URL `deploy.sh` gates on (the stack's own API port, not the shared box's 8000) |
| Variable (`staging` env) | `STAGING_HEALTH_URL` | Public health URL, checked from the host after the rollout ([why](#the-public-check-runs-on-the-host)) |
| Secret (`staging` env) | `DEPLOY_HOST`, `DEPLOY_USER` | SSH target over Tailscale |
| Secret (`staging` env) | `TS_OAUTH_CLIENT_ID`, `TS_OAUTH_SECRET` | Tailscale OAuth client (scope `auth_keys`, tag `tag:ci`) the runner joins the tailnet with |

`DEPLOY_SSH_KEY` is optional and unset for staging: the box runs Tailscale SSH, so the tailnet policy authorizes the
runner, and no key with access to the host is provisioned. The policy therefore needs an `ssh` rule letting `tag:ci`
reach the staging tag as the deploy user, alongside the network grant. The runner's node is ephemeral.

The staging stack binds its ports to loopback, and nginx on the box terminates TLS and routes `/api/v1/` to the API
and everything else to the web app. nginx replaces `X-Forwarded-For` with the client address, and
`ACEMUSIC_API_TRUSTED_PROXIES` is the Docker network's subnet (host nginx arrives from its gateway, the web BFF from
its container), so the rate limiters key on real
clients.

### Production (#700)

Production promotes what staging proved: the `deploy` job needs `deploy-staging`, so it runs only in a CD run whose
staging rollout passed its health gate and whose public staging URL served the SHA. It deploys that same SHA's images;
nothing is rebuilt. There is no manual approval: a SHA that passes CI and staging's health gate goes straight to
production. Production deploys one at a time, and of the runs queued behind one, only the newest is kept. The
`production` environment
accepts deployments from protected branches only, so a dispatched run from a feature branch stops at staging.

The site is `https://www.automusicstudio.com`, on a shared production box reachable only over Tailscale (details in
the operator's local runbook). Like staging, it runs Tailscale SSH, so no key is provisioned, and its stack binds
loopback ports behind host nginx and certbot.

| Kind | Name | Purpose |
| --- | --- | --- |
| Variable (repository) | `DEPLOY_ENABLED` | `true` turns the production job on; until then it is skipped. It also needs staging on, since it waits for staging |
| Protection rule (`production` env) | Deployment branches: protected only | A dispatched feature-branch run stops at staging |
| Variable (`production` env) | `PRODUCTION_HEALTH_URL` | Public health URL, checked from the host after the rollout ([why](#the-public-check-runs-on-the-host)) |
| Variable (repository) | `DEPLOY_USER` | SSH login on the production box: `deploy`, not root (the staging job still reads its own `DEPLOY_USER` secret) |
| Secret (`production` env) | `DEPLOY_HOST` | SSH target over Tailscale |

The Tailscale OAuth client (`TS_OAUTH_CLIENT_ID` / `TS_OAUTH_SECRET`) is a pair of repository secrets, so both jobs see it. The tailnet policy needs
an `ssh` rule letting `tag:ci` reach the production tag as `deploy`.

**The production login is unprivileged.** `deploy` is not root and not in the docker group. The job sets
`DEPLOY_WRAPPER`, so `scripts/ci-deploy.sh` only uploads `compose.yaml` and `scripts/deploy.sh` into
`/var/lib/prod-deploy/auto-music-studio/incoming/`, writes the SHA to `/var/lib/prod-deploy/auto-music-studio/tag`
and runs `sudo -n /usr/local/sbin/prod-deploy-auto-music-studio` with no arguments, passing the GHCR login on stdin.
That root-owned wrapper:

- accepts only a full 40-hex SHA;
- refuses the deploy if either uploaded file differs from the reviewed copies root keeps in
  `/usr/local/lib/prod-deploy/auto-music-studio/approved/`;
- installs those copies into `/opt/auto-music-studio` and runs that `deploy.sh`, with the health URL and image names
  fixed;
- logs in to GHCR in a root-only temporary config directory.

The production job sets no `DEPLOY_PATH` or `DEPLOY_HEALTH_URL`; the `production` environment's variables of those names are no longer read.

So **a merged change to `compose.yaml` or `scripts/deploy.sh` fails the next production deploy** (staging is
unaffected) until an operator, as root on the box, reviews and approves the merged commit:

```bash
prod-deploy-approve auto-music-studio <40-hex commit on main>          # shows the diff
prod-deploy-approve auto-music-studio <40-hex commit on main> --yes    # installs it; then re-run the production job
```

The approve tool fetches the files from GitHub at that commit and checks that the commit is on `main`. It never
takes them from CI's upload.

Production's `.env.docker` differs from staging's in what it talks to: Stripe **live** keys and the signing secret of a
live webhook endpoint at `https://www.automusicstudio.com/api/v1/billing/webhook`, a Google OAuth redirect of
`https://www.automusicstudio.com/auth/callback/google`, and CORS and Stripe return URLs on that origin.

**Rollback.**

- *A failed health gate* rolls back by itself: `deploy.sh` re-pins the previous SHA and the job fails, as on staging.
- *A healthy release you want to undo:* open the CD run that shipped the previous release and re-run its
  **Deploy to production** job, that job only: *Re-run all jobs* would rebuild and redeploy staging too. It redeploys
  that run's SHA (the images are still in GHCR) through the same health gate. Runs can be
  re-run for 30 days.
- *By hand, or older than that:* on the host as root, `./deploy.sh <sha>` in `/opt/auto-music-studio`, with the same
  `API_IMAGE`, `WEB_IMAGE` and `HEALTH_URL` as in [Deploy from scratch](#deploy-from-scratch-on-a-vps-342). Re-running an
  older CD run fails at the wrapper if that commit's `compose.yaml` or `deploy.sh` differs from the approved copies.

As on staging, a rollback restores images, not data.

Three things that are easy to get wrong the first time:

- **GHCR packages are private by default**, independent of whether the repository is
  public. The deploy therefore logs the host into `ghcr.io` with the job's own
  `GITHUB_TOKEN` before pulling — scoped to the run, so there is no long-lived PAT to
  provision or rotate. If you would rather the host not authenticate at all, make the two
  packages public once under *Packages → Package settings*.
- **Compose version: v2.24+.** The API loads `.env.docker` through `env_file` with
  `required: false`, which older Compose rejects, so the stack will not even parse there (#702).
  The nested default (`${ACEMUSIC_BASE_URL:-${ACEMUSIC_API_LOCAL_URL:-…}}`) also needs v2.20+.
- **`build images` is not a required check yet.** Branch protection on `main` requires
  `ci (3.11)` and `ci (3.12)` only, so a Dockerfile that fails to build shows red without
  blocking the merge. Add `build images` to the required checks to close that.

## Decisions

### Single container, not a split API and worker

The job processor runs in-process inside the API's lifespan. Splitting it is nearly free —
`job_processor_enabled` already exists — and since **#427** it is safe: a worker heartbeats
each job it is running, and the startup stale sweep re-queues only jobs whose heartbeat has
stopped, so a sibling process starting mid-render never reclaims a live job (and the
`videos` collection rejects a second document for one job regardless). Still a single
container: nothing needs more than one worker yet. Splitting is a compose service and a flag.

The first deploy carrying #427 builds a unique index on `videos.job_id` at startup. A
database that already holds two `Video` documents for one job (only possible if the race
above ever ran) would refuse to start; run `uv run python scripts/dedupe_videos.py --apply`
against it first (dry run without the flag).

### Every green `main` ships (#699, #700)

Neither staging nor production waits for a person: CI is a hard gate, and each host's health gate plus automatic
rollback carry the safety. Production only ever receives a SHA that is already healthy on staging. Production
used to require a reviewer's approval; that was an environment protection rule, removed on 2026-11-07. To bring it
back, add a required reviewer to the `production` environment; the workflow needs no change.

### Known gaps

- **A restart is a short outage.** Single VPS, single compose stack; `up -d` recreates the
  containers. Blue/green or a proxy in front would remove it. Accepted deliberately rather
  than discovered later.
- **Index changes land at rollout.** Beanie creates indexes during `init_db` at startup, so
  there is no separate migration step to gate on — schema work happens as a side effect of
  the new container booting.
- **The rollback restores images, not data.** It re-pins the previous SHA. Anything the bad
  release wrote to MongoDB stays written.
- **`/data/voice-training` is a named volume, which a host-side ACE-Step cannot see.**
  `voice_training_root` exists because the API and ACE-Step are supposed to share a
  filesystem — the API writes reference audio there and hands ACE-Step the *path*. Inside
  this stack that path is a Docker volume, so it is shared only with containers on this
  host. Voice training therefore needs that volume bound to a path ACE-Step also mounts
  (a bind mount to a shared directory, or a network filesystem) before it works against a
  remote GPU host. Everything else in the stack is unaffected.
