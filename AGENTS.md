# AGENTS.md — Auto Music Studio

## Project Overview

AI-powered music generation platform built on **ACE-Step-1.5** (fork: `github.com/frankbria/ACE-Step-1.5`). The platform follows a 4-layer architecture, building outward from a runnable CLI core:

1. **Layer 1 — CLI Foundation** (Stages 1–7): `acemusic` CLI for generation, workspace management, audio processing, and DAW export
2. **Layer 2 — Platform API** (Stages 8–14): FastAPI backend with auth, async jobs, remote compute, mastering, and distribution
3. **Layer 3 — Web UI** (Stages 15–21): Next.js frontend
4. **Layer 4 — Advanced Integrations** (Stages 22–28): VST3 plugin, music video, voice models, credits, moderation

**Current progress:** Stages 1–22 complete on `main`; Stage 23 in progress (VST3 plugin core — US-23.1 JUCE setup and US-23.2 connection panel done). Layer 1 CLI (Stages 1–7): generation, workspace management, audio processing, DAW export. Layer 2 API (Stages 8–14): FastAPI with OAuth2 auth, async jobs, clip streaming, workspace/clip/preset CRUD, credits, compute routing (RunPod), mastering pipeline (Dolby/LANDR/Bakuage), cover art, SoundCloud distribution, release management, DAW export endpoint, playback queue, range-request streaming, similar-clips discovery. Layer 3 Web UI (Stages 15–16): Next.js Nova scaffold, app shell, OAuth login, sidebar nav, global playbar, profile settings, creation flow (simple/advanced/sounds), model selector, workspace panel, clip cards, audio input modals.

## Commands

```bash
# Setup
uv venv
uv sync --extra dev

# Run tests (unit only, excludes integration)
uv run pytest

# Run integration tests (requires live ACE-Step server)
uv run pytest -m integration

# Run all tests
uv run pytest --run-integration

# Lint
uv run ruff check .

# Format check
uv run black --check .

# Format fix
uv run black .

# Smoke test
uv run python -c "import acemusic"

# VST3 plugin (Layer 4, Stage 23) — C++/CMake, independent of the Python build
cd plugin && cmake -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build --target AceMusicPlugin_VST3 --parallel     # also: _Standalone, _AU (macOS)
cmake --build build --target AceMusicPluginTests --parallel
ctest --test-dir build -C Release --output-on-failure           # prefix with xvfb-run -a if headless

# CLI usage
uv run acemusic --help
uv run acemusic health
uv run acemusic generate "upbeat pop" --output ./output --name demo
uv run acemusic generate "dark electro" --bpm 128 --key "C minor" --time-signature "4/4" --seed 42 --duration 60
uv run acemusic generate "ambient pad" --backend elevenlabs --instrumental

# Composition plans (#96) — structured multi-section generation via ElevenLabs
uv run acemusic compose "uplifting indie-pop song" --duration 120 --seed 42   # plan (intro/verse/chorus/…) → one-shot MP3
uv run acemusic compose "cinematic theme" --instrumental --name main-theme

# Short samples via ElevenLabs (#96) — sounds also accepts --backend
uv run acemusic sounds "deep kick drum" --type one-shot --backend elevenlabs

# Iterative generation (US-6.1) — extend an existing clip with AI-generated continuation
uv run acemusic extend 42 --duration 60s                          # extend clip 42 by 60s from its end
uv run acemusic extend 42 --duration 30s --from 45s               # extend from a mid-clip timestamp
uv run acemusic extend 42 --duration 30s --style "add a bridge feel" --lyrics "[Bridge]\nWe cross the river"

# Cover mode (US-6.2) — restyle an existing clip in a different genre
uv run acemusic cover 42 --style "jazz piano trio"                # cover clip 42 in a new style
uv run acemusic cover 42 --style "lo-fi hip hop" --lyrics "[Verse]\nNew words"   # cover with lyric override

# Repaint (US-6.3) — regenerate a section of a clip with crossfade-blended boundaries
uv run acemusic repaint 42 --start 10s --end 20s --prompt "add a guitar solo"   # regenerate 10s–20s
uv run acemusic repaint 42 --start 30s --end 45s --prompt "soft strings" --style "ambient" --crossfade-ms 100

# Mashup (US-6.4) — combine elements from two clips with BPM alignment
uv run acemusic mashup 42 43                                                    # layered blend (default), BPM aligned
uv run acemusic mashup 42 43 --blend sequential                                 # section-by-section blend
uv run acemusic mashup 42 43 --blend ai-guided --style "lo-fi hip hop"          # model chooses; unifying style applied

# Add vocal (US-6.6) — layer vocals onto an instrumental clip
uv run acemusic add-vocal 42 --lyrics "[Verse]\nSing this line"                                    # default voice
uv run acemusic add-vocal 42 --lyrics "[Chorus]\nLouder now" --voice soulful --style "breathy"     # styled vocal

# Replace section (US-6.6) — regenerate a specific time range with new instructions
uv run acemusic replace 42 --start 30s --end 45s --prompt "make this section more energetic"      # locks context (default)
uv run acemusic replace 42 --start 1m --end 1m30s --prompt "soft strings" --no-lock-context        # use model output as-is

# Full song auto-extend (US-6.7) — grow a short seed clip into a complete song
uv run acemusic full-song 42 --auto                                       # build a ~3.5min song from clip 42 without prompts
uv run acemusic full-song 42                                              # interactive: confirm after each of 7 sections
uv run acemusic full-song 42 --target-duration 180 --style "indie folk"   # custom length + base style override

# Workspace management (US-4.1)
uv run acemusic workspace list                        # list all workspaces (auto-creates Default)
uv run acemusic workspace create "My Album"           # create a new workspace
uv run acemusic workspace switch "My Album"           # set active workspace
uv run acemusic workspace rename "My Album" "Debut"   # rename a workspace
uv run acemusic workspace delete "Debut"              # delete (prompts if clips exist)
uv run acemusic workspace delete "Debut" --force      # delete without confirmation

# Export (US-7.1) — export a clip to disk in the chosen audio format
uv run acemusic export 42                                              # default: WAV 48kHz/24-bit → ./<slug>.wav
uv run acemusic export 42 --format wav32                               # 48kHz / 32-bit float WAV
uv run acemusic export 42 --format flac                                # lossless FLAC
uv run acemusic export 42 --format mp3                                 # 320 kbps MP3
uv run acemusic export 42 --format flac --output /path/to/out.flac     # explicit destination path
```

## Architecture

### Source Layout

```
src/acemusic/
  __init__.py       # Package metadata (__version__)
  api/              # FastAPI platform API (Layer 2)
    main.py         # create_app() factory + ASGI app (uvicorn target); DB lifespan
    settings.py     # ApiSettings (pydantic-settings, ACEMUSIC_API_ prefix)
    database.py     # MongoDB connect/close (Beanie + pymongo async), fail-fast ping
    models/         # Beanie ODM documents: User, Workspace, Clip, Job, Preset, CreditTransaction, ScreeningRulesDocument, ClipReport, ModerationLogEntry, ClipAppeal, FeatureFlagSetting
    routers/        # Versioned routers mounted under /api/v1 (health, auth, users, generation, jobs, clips, discover, editing, extraction, workspaces, presets, iterative, labs, admin)
  backends.py       # Backend selector: resolve_backend (auto|ace-step|elevenlabs) + capability map
  cli.py            # Typer CLI app (health, generate, compose, sounds, models, workspace commands)
  client.py         # AceStepClient — HTTP client for ACE-Step REST API
  dolby_client.py   # Dolby.io Music Mastering client (US-12.2); conforms to MasteringService
  landr_client.py   # LANDR B2B Music Mastering client (US-12.3); fallback backend
  bakuage_client.py # Bakuage AI Mastering client (US-12.3); fallback backend
  mastering_protocol.py  # Shared MasteringService Protocol + MasteringOutput + MasteringError
  mastering_orchestrator.py  # MasteringOrchestrator: service selection + Dolby->LANDR->Bakuage fallback
  config.py         # Config loading: env > .env > ~/.acemusic/config.yaml
  db.py             # SQLite connection and schema init (~/.acemusic/metadata.db)
  utils.py          # Filename helpers (make_slug, make_filename, get_duration)
  workspace.py      # Workspace CRUD — create, list, switch, rename, delete

tests/
  conftest.py       # Fixtures: ace_server, integration_url, mongo_settings/mongo_db (throwaway DB), free_user/pro_user
  test_cli.py       # CLI entry point tests
  test_client.py    # AceStepClient unit tests (mocked HTTP)
  test_generate.py  # Generate command tests (unit + integration)
  test_health.py    # Health command tests
  test_utils.py     # Utility function tests
  test_package.py   # Package import/version tests
  test_smoke.py     # Test runner smoke test
  test_workspace.py # Workspace command tests
  features/         # pytest-bdd feature files (not yet populated)

web/                # Next.js frontend (Layer 3) — Stages 15–16 complete; Stage 17 in progress (US-17.1)
plugin/             # JUCE VST3/AU plugin (Layer 4) — Stage 23; see plugin/README.md
  CMakeLists.txt    # JUCE 8.0.14 via FetchContent; VST3 + Standalone (+ AU on macOS)
  source/           # PluginProcessor, PluginEditor, BackgroundTaskQueue,
                    #   AceStepClient, ConnectionManager/Settings/Panel
  tests/            # juce::UnitTest suites (category "acemusic") + ctest runner;
                    #   StubAceStepServer.h is a real loopback HTTP server, not a mock
docs/               # Guides (deployment, development, accessibility, performance, voice models) and README assets; demo evidence stays local (docs/demos/ is gitignored)
```

### Key Modules

- **`client.py`** — The core integration with ACE-Step-1.5. Understands the API envelope (`{"data": ..., "code": 200}`), integer status codes (0=pending, 1=completed, 2=failed), and the `/release_task` → `/query_result` → `/v1/audio` workflow.
- **`cli.py`** — Typer-based CLI. Commands: `health`, `generate`, `models`, `extend`, `cover`, `repaint`, `mashup`, `sample`, `add-vocal`, `replace`, `full-song`, and the `workspace` subcommand group (`create`, `list`, `switch`, `rename`, `delete`). Uses `AceStepClient` for generation and `workspace.py` for workspace ops.
- **`song_structure.py`** — Pure planning module for the `full-song` command (US-6.7). Defines the canonical `SONG_STRUCTURE` (intro → outro), per-section weights and style hints, and `plan_sections(seed_duration, target_duration)` which distributes the remaining time across seven sections without ever overshooting the target.
- **`config.py`** — Returns `AceConfig(api_url, api_key, output_dir)`. Priority: env vars > `.env` > `~/.acemusic/config.yaml`.
- **`db.py`** — Opens (and schema-inits on first use) the SQLite metadata database at `~/.acemusic/metadata.db`. All workspace state is persisted here.
- **`workspace.py`** — CRUD operations on workspaces. Audio clips are stored under `~/.acemusic/workspaces/{id}/clips/`. A "Default" workspace is auto-created on first access. `generate` falls back to the active workspace's clips directory when `--output` and `config.output_dir` are both unset.

### ACE-Step API Contract

| Endpoint | Method | Purpose |
|---|---|---|
| `/v1/stats` | GET | Server stats (models, jobs, avg time). Doubles as the availability probe — there is **no** `/health`. Used by `compute_status`, and by the VST3 plugin's connection panel |
| `/release_task` | POST | Submit generation job → returns `task_id` |
| `/query_result` | POST | Poll status (body: `{"task_id_list": [id]}`) |
| `/v1/audio?path=...` | GET | Download generated audio |

Response envelope: `{"data": {...}, "code": 200, "error": null}`
Status integers: `0` = queued/running, `1` = succeeded, `2` = failed
Result field: JSON string `[{"file": "/v1/audio?path=..."}]`

## Configuration

Environment variables (see `.env.example`):

| Variable | Purpose |
|---|---|
| `ACEMUSIC_BASE_URL` | ACE-Step API URL (required for CLI) |
| `ACEMUSIC_API_KEY` | API key for platform auth |
| `ACESTEP_LOCAL_URL` | Local ACE-Step server (default `http://localhost:8001`) |
| `ACESTEP_API_KEY` | Key securing the ACE-Step server process |
| `RUNPOD_API_KEY` | RunPod management API key (remote GPU) |
| `RUNPOD_ENDPOINT_ID` | RunPod serverless endpoint ID |
| `SECRET_KEY` | App secret for sessions/CSRF |
| `DATABASE_URL` | DB connection (SQLite for dev, PostgreSQL for prod) |
| `ACEMUSIC_POLL_TIMEOUT` | Generation poll timeout in seconds (default 600) |
| `SUPPORT_CONTACT` | Web: email or URL shown on `/support`, which every error page links to (#339); `compose.yaml` defaults it to support@automusicstudio.com |
| `LEGAL_OPERATOR_NAME`, `LEGAL_POSTAL_ADDRESS`, `LEGAL_CONTACT_EMAIL`, `LEGAL_GOVERNING_LAW`, `LEGAL_EFFECTIVE_DATE` | Web: who runs the site, filled into `/terms` and `/privacy` (text in `web/content/legal/`) by `web/lib/legal.ts` (#805) |

## Code Style

- **Python 3.11+**, line length 120
- **black** owns all formatting; **ruff** handles lint only (`E7`, `E9`, `F`, `I`)
- No comments unless requested
- Imports sorted with `isort` (ruff rule `I`), first-party: `acemusic`

## Testing

- **pytest** with `pytest-bdd` and `pytest-cov`
- Tests in `tests/`, features in `tests/features/`
- Coverage target: >85%
- Integration tests marked `@pytest.mark.integration` (excluded by default)
- Integration tests require a live ACE-Step server (auto-started via `ACESTEP_API_CMD` env var, or skipped)
- Mongo-backed integration tests share one database per session (#599): Beanie builds its collections and
  indexes once, and `mongo_settings` deletes every document after each test, so no test sees another's rows.
  A test that changes indexes or collection options would leak into the next one; give it its own database.
  A throwaway Mongo on tmpfs still helps (`docker run --rm --tmpfs /data/db:size=2g -p 27017:27017 mongo:7`),
  and CI's mongo service runs that way (#590)
- Test config: `testpaths = ["tests"]`, `bdd_features_base_dir = "tests/features"`
- **`tests/conftest.py` pops `FORCE_COLOR`/`CLICOLOR_FORCE` at import time (#520)**, so CLI
  substring assertions never see Rich's ANSI escapes. It has to happen at import, not in a
  fixture: `acemusic.cli` builds its `Console` at module import and latches the setting.
  `tests/test_force_color_isolation.py` guards it by re-running an affected test in a
  subprocess with `FORCE_COLOR` set — an in-process env assertion would pass in CI either way
- **Test users (#423)**: create them with the `free_user` / `pro_user` fixtures (`tests/conftest.py`), or
  `tests.users.make_user(email, tier=..., **fields)` when a test needs several accounts. Never write a
  per-file `_make_user`; `tests/test_user_fixtures.py` fails if any test file calls
  `get_or_create_user` directly, except the allow-listed files that test the user service itself (#495).
  - **Free is the default** because it is what a real signup gets. A Pro-by-default helper keeps passing
    when an ungated endpoint is accidentally gated, so it proves nothing about the gate.
  - Say `tier=PRO` at the call site that needs it, never as a file-level default. Tests parametrized by
    capability derive it from the parameter (`_tier_for(operation)` in `tests/test_clips_edit_api.py`).
  - Use `pro_user` only for behaviour *behind* a gate; the gate itself is tested as free in
    `tests/test_tier_enforcement_api.py`.

## Pre-commit Hooks

Configured in `.pre-commit-config.yaml`:
1. `trailing-whitespace` + `end-of-file-fixer`
2. `black` (owns formatting)
3. `ruff` with `--no-fix` (lint only, runs after black)

## CI

`.github/workflows/ci.yml` — four jobs:
- Triggers on PR to `main`, push to `main`, and `workflow_dispatch` (branches without a PR). A newer push to a PR cancels its in-flight run; `main` runs are never cancelled (#481)
- `ci` — matrix Python 3.11, 3.12, with a `mongo:7` service container (data dir on tmpfs, #590). Steps: install
  ffmpeg → `uv sync --extra dev` → `black --check` → `ruff check` → `pytest --cov` →
  `pytest -m integration` against the service Mongo. **These two are required checks
  on `main`** (`ci (3.11)`, `ci (3.12)`).
- `web npm audit` — `npm audit --audit-level=high` plus a lockfile-consistency check.
  Installs nothing, so it still reports when `npm ci` is broken.
- `web` — `npm ci` → `typecheck` → `lint` → `test` → `build` → `test:phone` (375px layout, #810) for `web/` (#426). **Required
  check on `main`** alongside `ci (3.11)` / `ci (3.12)`, so a red `web` blocks the merge.
  `test` is the load-bearing step: PR #417 shipped a
  `react`/`react-dom` mismatch that passed typecheck, lint *and* `next build`, and failed
  only under vitest — so it runs even when typecheck or lint failed.
- Both Node jobs pin npm via the workflow-level `NPM_VERSION` (10.9.8). Regenerating
  `web/package-lock.json` on npm 11 drops bundled nested `@emnapi/*` entries and fails the
  lockfile check; see `web/README.md`.
- `build images` — builds the API and web images without pushing (#429), so a Dockerfile
  that does not build fails the PR rather than the deploy. The web image build runs
  `npm run typecheck` and `next build` as a side effect.
- **ffmpeg is installed in CI** (#401). It is a runtime requirement for free-tier video
  watermarking, and its absence used to silently skip every ffmpeg-gated test — roughly ten
  of them across audio export, clip conversion, batch transcode and studio mixdown. Assume
  those now run: a test that only passes because ffmpeg is missing will fail CI.

`.github/workflows/cd.yml` — deploy (#429):
- Triggered by `workflow_run` when CI completes successfully on `main`, so it keys off
  CI's verdict rather than re-deciding it
- Publishes `ghcr.io/<repo>-api` and `-web`, tagged with the commit SHA and `latest`
- Rolls out over SSH by handing `scripts/deploy.sh` a SHA; that script owns the health
  gate, the automatic rollback and the idempotence check, and is tested in
  `tests/test_deploy_script.py`
- Every green `main` deploys to staging (#699), then to production with no manual approval: the production job needs
  the staging job, so it promotes only the SHA staging proved healthy (#700, guarded by `tests/test_cd_workflow.py`). Each job is **skipped** until `STAGING_DEPLOY_ENABLED` / `DEPLOY_ENABLED` is `true`.
  See `docs/deployment.md`.

`.github/workflows/docker-publish.yml` — ACE-Step worker image to Docker Hub. Gated on the
`DOCKERHUB_PUBLISH_ENABLED` variable, so an unconfigured repo shows it as *skipped* rather
than green having published nothing.

Conventions across every workflow (#425), enforced by `tests/test_workflow_pins.py`:
- Every `uses:` is pinned to a 40-hex commit SHA with a trailing `# vX.Y.Z` comment — never
  a tag or branch, which can be repointed after review. Resolve a new pin with
  `gh api repos/<owner>/<action>/git/ref/tags/<tag> --jq .object.sha`, and if
  `.object.type` is `tag` (annotated), dereference it via `git/tags/<sha>` to get the
  commit. Dependabot keeps this form on bumps.
- Every job runs with an explicit `permissions:` block, at workflow level (`contents: read`
  for the read-only CI/plugin/docker-publish workflows) or per job where a job needs
  write scope (CD, review bots).

`.github/workflows/audio-ml.yml` — the `audio-ml` extra (#640):
- Path-filtered to `pyproject.toml`, `uv.lock`, `stems_client.py` and its test, so only dependency
  and stems changes pay for a torch install. Not a required check, since a path-filtered job is absent
  from most PRs and a required check would block them
- Installs the locked versions with torch from the CPU wheel index, filtering out the lock's CUDA
  wheels (`nvidia-*`, `cuda-*`, `triton`), then smoke-imports torch and demucs and runs `test_stems_client.py`,
  which every other job skips

`.github/workflows/plugin.yml` — VST3 plugin (C++):
- Path-filtered to `plugin/**`, so Python-only changes don't trigger a 3-OS C++ build
- Matrix: ubuntu-latest (GCC), macos-latest (clang), windows-latest (MSVC)
- Steps: cmake configure → build VST3 (+ AU on macOS) → `ctest` → VST3 size gate
  (<25MB) → pluginval strictness 10

## Key References

- `ai-music-spec.md` — Full platform specification (49 sections across 8 parts)
- `model-deployment.md` — ACE-Step deployment guide (local + RunPod)
- `user-stories/00-overview.md` — Story index and development methodology
- `user-stories/01-layer-1-cli-foundation.md` — CLI user stories (Stages 1–7)
- `user-stories/02-layer-2-platform-api.md` — API user stories (Stages 8–14)
- `user-stories/03-layer-3-web-ui.md` — Web UI user stories (Stages 15–21)
- `user-stories/04-layer-4-advanced-integrations.md` — Advanced stories (Stages 22–28)

## Dependencies

Runtime: `typer`, `httpx`, `python-dotenv`, `PyYAML`, `mutagen`
Dev: `pytest`, `pytest-bdd`, `pytest-cov`, `ruff`, `black`
Package manager: `uv` with `hatchling` build backend

## Agent Notes

- `plugin/` is a JUCE C++ plugin, not Python — it has its own CMake build, its own
  `juce::UnitTest` suites, and its own CI workflow. `black`/`ruff`/`pytest` don't touch it.
  Build steps are in `plugin/README.md`
- Plugin tests need a display: run `xvfb-run -a ctest --test-dir build -C Release` on a
  headless box. They talk to a real loopback HTTP server (`tests/StubAceStepServer.h`),
  never a mock — a mocked client would pass even with JUCE's curl-free
  `WebInputStream` broken
- Plugin user-facing strings must stay **ASCII**. A non-ASCII literal renders as
  mojibake in the plugin UI, and a test comparing it to another literal written the
  same way will not notice (see `isAsciiOnly` in `ConnectionManagerTests.cpp`)
- The plugin stores connection settings in `~/.config/AutoMusicStudio/` (Linux). It
  holds an optional API key in plaintext, chmod 0600
- `web/` is the Next.js app (Stages 15–16 complete, Stage 17 in progress); `docker compose up`
  runs the whole platform, or `cd web && npm install && npm run dev` for the dev server alone
- The platform runs as containers (#429): `Dockerfile` (API), `web/Dockerfile`, `compose.yaml`.
  Data paths are absolute *in the image only* (`/data/storage`, `/data/voice-training`) —
  the code defaults stay CWD-relative because `voice_training_root` is sent verbatim to
  ACE-Step, which shares the filesystem
- The editing tools (`routers/iterative.py`: extend, cover, remix, repaint, sample, add vocal, full song, mashup) and
  custom voices (training, and `voice_model_id` on a generation) hand the engine a file on the worker's disk, so they
  only work with ACE-Step beside the API. `ACEMUSIC_API_EDITING_TOOLS_ENABLED` (off by default) gates them: off, the API
  answers 503 "coming soon" before charging, and the web shows them disabled with a "Coming soon" label
  (`web/lib/coming-soon.ts`, whose `EDITING_TOOLS_COMING_SOON` must be flipped with it). The test suites run with them
  on (`mongo_settings`, `vitest.setup.ts`)
- Where RunPod is the preferred engine, `/api/v1/models` marks each model `available` only if it is in
  `ACEMUSIC_API_RUNPOD_MODELS`. The picker shows the rest as "Coming soon", and Create falls back to a model the
  account can use (`usableModelKey` in `web/lib/models.ts`). Without a RunPod preference every model stays available.
  The plan lists' "(coming soon)" on XL follows `XL_MODELS_COMING_SOON`. How to switch each of these on is in
  `docs/deployment.md`, "Switching coming soon features on"
- User stories are numbered `US-{stage}.{sequence}` (e.g., US-2.1 = Stage 2, first story)
- Integration tests are gated behind `@pytest.mark.integration` and skip gracefully without a server
- API demos run on `scripts/demo_api_stack.py`: one process holds a throwaway `acemusic_demo_*` database, a seeded
  Pro user with clips and a linked SoundCloud account, and a local SoundCloud stand-in. Source its `env.sh` for
  `TOKEN`, `api` and `M`, and stop it with `kill $(cat <dir>/pid)`. Its docstring has the usage
- **Plans and pricing (#693–#695)**: tiers are `free` (10 credits/month), `pro` ($24/month or $228/year, 500)
  and `enterprise` ($99/month or $998/year, 2,500); `tiers.normalise` fails closed to free for anything else, and
  `tiers.is_paid` is the "Pro or better" check. Enterprise has every Pro capability plus `VIDEO_4K` and a priority
  job queue (`Job.priority`, set from the owner's tier by a `before_event(Insert)` hook; the processor claims by
  priority, then age). Checkout takes `{plan, interval}`; the webhook grants the plan in the session's metadata, and
  a subscription update reads the tier from its Price (`ApiSettings.stripe_price_tiers`), so a portal plan change
  lands. `ACEMUSIC_API_STRIPE_MANAGED_PAYMENTS=true` sets `managed_payments[enabled]` on every Checkout session.
  `ACEMUSIC_API_SALES_PAUSED=true` (off by default) refuses checkout and top-ups with "Song making is coming soon"
  while no song engine is live; `/billing/plans`, `/packs` and `/subscription` report `sales_paused` so Pricing,
  Billing and Create show the notice instead of buy buttons. Webhooks and the portal are unaffected, and generation is
  not gated: free and existing credits still work wherever an engine answers (Create's no-engine 503 says "coming soon").
  Credit costs are priced above vendor cost at the worst-case revenue per credit (Enterprise annual, about $0.032):
  see `services/credits.py` before changing one.
- **Content screening (US-27.1)**: every generation entry point calls `services/screening.enforce(...)`
  on its free text *before* `charge_and_create`, so a blocked request (422, string `detail`) never
  charges. Borderline matches ride in `job.input_params["moderation_flags"]` and are copied to
  `Clip.moderation_flags` by the clip builders. A new generative endpoint must screen its text too.
  Display metadata is screened as well (#531): clip upload and title PATCH screen what they store, and any
  path that makes a clip public/unlisted (clip PATCH, release visibility) re-screens everything the clip
  displays through `services/clips.screened_update`, which only re-queues a clip for a *new* flag category.
  Voice-model name/description are screened on train and rename (`VoiceModel.moderation_flags`).
  Text that leaves the platform is screened too (#555): release create/update screen their free text, and prepare,
  confirm-submission and SoundCloud upload re-screen the release, the source clip and every metadata string sent,
  through `services/clips.screen_outgoing`. A flag there re-queues the source clip. A new outbound path must call it.
  Until an admin saves rules, `screening.DEFAULT_RULES` applies: an English-only list (#559) that blocks unambiguous
  content and flags the rest. Matching is whole-word with no stemming, so a plural needs its own rule. A deployment
  with saved rules keeps them; to adopt new defaults, an admin `PUT`s them (or the `screening_rules` document is deleted).
  Rules live in the `screening_rules` singleton, editable via `GET/PUT /api/v1/admin/screening-rules`, or `PATCH`
  to change only the fields sent (#561: an unknown field is a 422, and only sent fields are written, so saves don't race).
  A term hiding an invisible character is a 422 on save. Admins are `User.is_admin=True`, set in the database only.
  Matching folds case, accents, homoglyphs (Cyrillic/Greek, plus confusables.txt lookalikes from Armenian, Cherokee
  and Latin small capitals, #561), fullwidth letters and invisible format characters
  (#532), both in the text and in the rule terms, so a rule matches across scripts. Leetspeak folding
  (`ScreeningRules.fold_leetspeak`) is off by default: turning it on catches `h3il`, at the cost of more false positives.
  Under it, a term with letters only matches text with a letter, so `to` never matches `70`
- **User reporting (US-27.2)**: `POST /api/v1/clips/{id}/report` writes a `ClipReport`; the unique
  `(clip_id, reporter_id)` index is the duplicate check (409), not a pre-read. Submissions are capped per user by
  `app.state.report_limiter` (`ACEMUSIC_API_REPORT_RATE_LIMIT_PER_HOUR`, default 20, 429 over it; failed attempts count too) (#534). Admins list reports via
  `GET /api/v1/admin/moderation/reports`. On the web, `ReportClipButton` reads `AuthContext` directly (not
  `useAuth`, which throws) so it renders nothing outside an `AuthProvider`, signed out, or on your own clip
- **Moderation dashboard (US-27.3)**: `/admin/moderation` on the web; API in `services/moderation.py` behind
  `/api/v1/admin/moderation/{queue,clips,users,log}`. Queue and log are paged by keyset cursor (#540): a
  response's `next_cursor` goes back as `?cursor=`, and a malformed one or one minted under another sort is a 422. The queue sorts
  (`reports|severity|newest`) and filters (`source`, `category`) on the server, and log entries carry `actor_name`
  and `target_label`. Remove and flag notify the owner (`moderation_clip_removed|flagged`, #589), and the web clip
  lists (`useClips`) refetch on any new moderation notice. Removal stamps `Clip.removed_at`, and
  `services/clips.ensure_not_removed` is the single rule that refuses re-publishing (owner PATCH, releases,
  SoundCloud upload). A new path that can make a clip public must call it too. Bans set `User.banned_at`;
  `services/users.reject_banned` guards login, refresh, plugin-token, `require_existing_user`,
  `require_admin` and `charge_and_create` (so a live access token can't spend after a ban). The 403 says how to contest
  it (`ACEMUSIC_API_SUSPENSION_CONTACT`, #581). The ban sweep stamps each clip's `removed_at` with the ban's own
  `banned_at` and records `Clip.visibility_before_ban`, so `unban` (`/admin/moderation/users`, or Unban on the activity
  log's ban rows) restores exactly those clips and lifts the ban's video stamps. A removal since restamps the clip and
  stays. Videos and releases stay unpublished for the owner to re-publish. Every admin action writes a `ModerationLogEntry`. Moderation writes are atomic `$set`s:
  never whole-document `save()` a `Clip`, `User` or `Release` fetched before a moderation action could land.
  Remove and ban also make the releases private and queue their SoundCloud tracks for un-share
  (`services/releases.unshare_releases`, #538/#569); dropping an artwork option that was the cover queues them too,
  and an upload whose cover was dropped while it was in flight queues its own track.
  Every upload records its track id on `Clip.soundcloud_track_ids`, with or without a release, so bare uploads are
  covered. Nothing calls SoundCloud inside the admin request: the SoundCloud poller drains `SoundCloudUnshare`
  each cycle, with backoff (interval·2^n, capped 1h), until the track is private or gone, or the owner's grant is gone.
  Its outcomes are log entries with `actor_id=None` (the platform wrote them): `soundcloud_unshared`,
  `soundcloud_unshare_failed` (first failure only) and `soundcloud_unshare_abandoned`. A route that shares a release
  or track out must call `unshare_if_source_removed` after the external call, because a removal or ban can land while
  that call is in flight. A ban counts as a takedown there even for a clip that was still private, which the ban's
  own sweep skips. Bulk moderation routes isolate each target: an unexpected error is that target's `ok=false`
- **Flagged non-clip content (#539)**: `Video` and `ArtworkOption` copy `moderation_flags` from their job at creation
  (a new generative output must too), and they and `VoiceModel` carry `moderation_reviewed_at`. The queue lists them with
  `target_type`/`target_id`; `POST /api/v1/admin/moderation/content` acts on them under `moderation.CONTENT_ACTIONS`
  (video approve|unpublish|restore, artwork approve|drop, voice_model approve). Unpublish stamps `Video.removed_at`, which
  `publish_video` refuses in the same conditional write, and a ban and a video edit carry it too. Restore (#571, from a
  Restore button on the activity log's unpublish rows) clears only the `removed_at` it read (on the video and on edits that inherited that stamp), never for a banned owner, and
  leaves the video unpublished for the owner to republish. Unpublish, restore and drop notify the owner
  (`moderation_video_unpublished|restored`, `moderation_artwork_dropped`), written after the log entry. Voice rename re-screens
  the whole name + description. `VoiceModel`, `Video` and the artwork `Clip` writers are `$set`-only, pinned by
  `test_moderated_documents_are_never_whole_document_saved`
- **Appeals (US-27.4)**: `services/appeals.py`. An appeal targets the `ModerationLogEntry` in force on the clip
  (its latest `remove`, else its latest `flag`), and the unique `ClipAppeal.action_id` is the one-appeal-per-decision
  rule (409). A removal's log entry records `details.previous_visibility`, and reversing it restores that
  visibility. An appeal whose decision a newer one replaced is `superseded` in the admin queue (#543): `reverse` and
  `request_info` are a 409, and `uphold` closes it. Owner routes are `POST/PATCH /clips/{id}/appeal` and
  `GET /users/me/appeals`; admin routes are `/admin/moderation/appeals`. Both lists are keyset-paged like the
  moderation log (`limit`/`cursor`/`next_cursor`, #543). The web Library `ClipCard` shows appeal UI
  only when passed an `appeal` prop. It compares the appeal's `created_at` with `Clip.removed_at`/`Clip.flagged_at`
  (restamped by each removal or flag) to tell a new decision from the appealed one. `useMyAppeals` refetches when a
  new `moderation` notice reaches the inbox store. Outcomes are `NotificationEvent(moderation_appeal_*)`.
  Video takedowns are appealable too (#623): `POST/PATCH /videos/{id}/appeal` file a `ClipAppeal` with `video_id` set and
  `action="unpublish"` against the unpublish in force (`moderation.unpublishes_in_force`, the rule Restore uses).
  `clip_id` is then the video's song, so clip-scoped appeal reads exclude `video_id` appeals. Reversal runs the admin
  restore (`moderation.restore_video`). On the web, the takedown notice opens `/video/{song}?appeal={video}`, and a
  Publish refused for a takedown shows the same `VideoAppealPanel`
- **Notification inbox (#537)**: `services/notifications.py` behind `GET /api/v1/users/me/notifications`
  (newest first, `limit`/`offset`, global `unread_count`) and `POST /api/v1/users/me/notifications/read`
  (`ids`, or all). Reading a notice sets `NotificationEvent.delivered_at`. Every writer (moderation, appeals,
  voice training, distribution) shows up there, so a new `event_type` needs a case in the web
  `lib/notifications.toAppNotification`, or it renders as a generic *System* row. The web
  `NotificationsProvider` loads the inbox on sign-in. `notify()` rows are session-only
- **Rate limits (#341)**: `utils/user_rate_limit.py`. A middleware counts each signed-in request against the user's
  `read` (GET/HEAD) or `write` limit, from the access token, with no database read. Billed jobs count against
  `generation` inside `credits.charge_and_create`, before charging; free actions (cost 0) don't. Free gets
  `ACEMUSIC_API_RATE_LIMIT_{READS,WRITES,GENERATIONS}_PER_MINUTE` (300/60/10), Pro 3x, Enterprise 10x; over is a 429
  with `Retry-After`. Batch mastering calls `check_generation(n)` itself: a new path that queues billed jobs without
  `charge_and_create` must too. `GET /admin/rate-limits` shows the limits and recent rejections. Per process, like
  the other limiters. Test settings (`mongo_settings`) raise them to 100k
- **Public discovery (#651)**: Feed, Explore and Search read `GET /api/v1/discover/clips` (keyset-paged, `newest` |
  `relevance`) and `/discover/facets` through the web BFF at `/api/discover/*`; they need no sign-in. A signed-in
  viewer's token is forwarded so `/discover/clips` marks their own clips `is_owner` (#653); the web reads it through
  `useDiscoveryAuth`, which waits for the session and doesn't refetch when the token rotates. Every public listing
  filters through `services/clips.public_clip_filter` (`is_public`, not removed, owner not banned), which similar-clips
  uses too. A new public listing must use it. Filter on `is_public`, never `visibility`: pre-US-20.7 clips have no
  `visibility` key in Mongo. Free text uses the `clip_text_search` index (#655): stemmed whole words (English), any word matching, ranked
  by the index score (title 5, tags 2, lyrics 1). A partial word finds nothing. `total` is counted on the first page
  only (null after it), queries carry `maxTimeMS` (503 past it), facets are cached per process for 45 s, and a banned
  owner's clips are excluded by `Clip.owner_banned_at`, which ban and unban set and clear. Trending, Staff Picks and Charts rank by
  recorded plays, likes, shares and admin picks (#656); an Explore row with nothing in it is left out, and New Releases says
  so instead. An admin features a song with "Make staff pick" on its page: every public pick shows on Explore, and one
  saved with a prompt also plays on the landing page (`Clip.staff_pick_prompt`, newest four, #802). Profiles read `GET /api/v1/discover/profiles/{handle}`
  (the owner's public clips through `public_clip_filter`, #654), and the playlist add-songs picker searches
  `/api/discover/clips`; the mock clip pool is gone
- **Docs, help and uptime (#342)**: the web serves the API's Swagger UI and schema at `/docs` and `/openapi.json`
  (`web/lib/api-docs-proxy.ts`); its "Try it out" calls `/api/v1/...` on the web origin, so it works only where
  nginx routes `/api/v1/` to the API. `/help` is the in-app user guide. `scripts/uptime-monitor.sh` runs each minute
  from a systemd timer and posts one alert after three failed health checks and one on recovery; setup is in `docs/deployment.md`
- **Labs feature flags (#342)**: `services/feature_flags.py`. `CATALOG` lists the experimental features. One is on for a user
  only when an admin made it available (`FeatureFlagSetting.enabled_for_everyone`, or the user in `user_ids`) and the user
  switched it on (`User.labs_opt_ins`). A revoke keeps the user's switch, so a re-grant turns the feature back on. Users use
  `GET/PUT /api/v1/labs`, and admins use `/api/v1/admin/feature-flags` (web `/admin/feature-flags`, in the admin account
  menu), which writes to the moderation log. Gate a new experimental feature on `feature_flags.is_enabled(user, key)`.
  Nothing calls it yet, so today the switches only affect what `/labs` shows.
- Story references in code comments map to user stories (e.g., `US-2.1`, `US-2.3`)
