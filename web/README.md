# Auto Music Studio — Web UI (Layer 3)

Next.js 16 app built on the Shadcn Nova template (gray palette, Hugeicons, Nunito Sans). See the root [README](../README.md) for the full project.

## Toolchain

**Node 24, npm 10.9.8.** CI pins both — the npm version is the workflow-level
`NPM_VERSION` in `.github/workflows/ci.yml`, used by the `web` and `web npm audit` jobs
alike. The `web/Dockerfile` builds on `node:24-slim`, whose bundled npm is 11, so it pins
the same npm through its own `NPM_VERSION` build arg — change the two together.

The npm version matters specifically when you **regenerate `package-lock.json`**. npm 11
drops the bundled nested `@emnapi/*` entries that npm 10 writes, which leaves declared
dependencies with no corresponding package entry:

```
npm error missing: @emnapi/core@^1.11.1, required by @tailwindcss/oxide-wasm32-wasi@4.3.2
npm error missing: @emnapi/runtime@^1.7.1, required by @napi-rs/wasm-runtime@1.1.4
```

That fails the lockfile check (`npm ls --package-lock-only --all`) in the `web npm audit`
job, on a diff that otherwise looks fine. Before touching the lockfile:

```bash
npm install -g npm@10.9.8   # or: nvm use 24 && npm i -g npm@10.9.8
npm -v                      # expect 10.9.8
```

Plain `npm ci` / `npm install` against the committed lockfile are unaffected — only
regeneration is.

### What CI runs

The `web` job runs `npm ci`, then `typecheck`, `lint`, `test`, `build`, and `test:phone`. Run
the same five locally before pushing:

```bash
npm run typecheck && npm run lint && npm test && npm run build && npm run test:phone
```

`npm run test:phone` (`e2e/phone-layout.mjs`, #810) opens the built app at 375px in the installed Chrome (or
`CHROME_PATH`) and checks `/`, `/login` and `/create` for horizontal scroll and an on-screen Create button.

`npm test` is the load-bearing one. A mismatched `react` / `react-dom` pair (both are
pinned exactly) passes typecheck, lint, *and* `next build`, and fails only under vitest —
that regression shipped once already, as PR #417.

Coverage (#592): `npx vitest run --coverage` writes `coverage/lcov.info` (and prints a summary).
To check only the lines a branch changed, the way the Python gate does:

```bash
npx vitest run --coverage
cd .. && uvx diff-cover web/coverage/lcov.info --compare-branch=origin/main --fail-under=85
```

The lcov paths are written relative to the repo root (`web/app/...`), as git names them, so run
`diff-cover` from there.

## Application shell (US-15.2)

The four-zone shell lives in `components/layout/` and wraps every route via
`app/layout.tsx`:

- `AppShell` — flex container: `Sidebar` + `<main>` (route content) + optional
  `RightPanel`. Reserves bottom space for the playbar.
- `Sidebar` — 64px collapsed icon bar (nav icons arrive in US-15.3). Hidden below `md`.
- `MobileNav` — the phone navigation below `md` (#810): a bottom tab bar under the playbar, with the remaining
  destinations and the account menu in its last tab. `--tabbar-height` in `app/globals.css` is 0 from `md` up.
- `RightPanel` — 320px contextual panel, hidden below `lg` (1024px). Render
  content into it by passing `rightPanel` to `AppShell`.
- `BottomPlaybar` — fixed bottom bar; rendered in `app/layout.tsx` as a sibling
  of `AppShell` so it stays viewport-anchored. Wraps the player (US-15.6).

Shared dimensions and the z-index scale live in `lib/constants/layout.ts`.

Run the layout smoke tests with `npm run test`.

## Global player (US-15.6)

A persistent bottom player that keeps playing across client-side navigation.

- `contexts/player-context.tsx` — `PlayerProvider` + `usePlayer`: a reducer
  store for transport, queue/history, volume, repeat/shuffle, and likes/dislikes
  (mutually exclusive per clip); durable preferences persist to `localStorage`.
- `hooks/use-audio-engine.ts` — owns the single `<audio>` element (mounted once
  at the shell level) and syncs it to the store both ways.
- `hooks/use-player-shortcuts.ts` — space / arrows / `m`, ignored while typing.
- `components/player/` — `Playbar` and its controls (transport, scrubber,
  volume, mini-waveform, song info, queue panel, mode toggles, like).
- `lib/clips.ts` builds the backend media URLs. The queue starts empty; clip
  cards and the song page load tracks into it.

## Song Detail Page (US-17.1)

The `/song/[id]` route renders a full-page view of a single clip.

- `app/song/[id]/page.tsx` — thin route shim: extracts `id` from params and
  delegates to `SongDetail`.
- `components/song/SongDetail.tsx` — top-level component; owns auth guard, data
  fetching, and the three-column layout (header + player + metadata / lyrics /
  related songs).
- `components/song/SongHeader.tsx` — title, artist placeholder, style/version/
  mode badges, and the inline like/dislike/share/publish row.
- `components/song/SongPlayer.tsx` — play/pause + `SongWaveform` + time readout,
  driven through the global `usePlayer` store.
- `components/song/SongWaveform.tsx` — canvas waveform (deterministic bars
  seeded by clip id via `lib/waveform.ts`); click-to-seek when the clip is the
  current player track.
- `components/song/SongMetadata.tsx` — model/BPM/key/duration/created/visibility
  grid (null fields omitted).
- `components/song/SongLyrics.tsx` — scrollable lyrics with structure tags
  (`[Verse]`/`[Chorus]`) formatted as section labels.
- `components/song/RelatedSongs.tsx` — "Related songs" panel fed by
  `useSimilarClips`.
- `hooks/use-clip.ts` — fetches a single clip from the same-origin BFF; tags
  results with the requested id to prevent stale renders across `/song/:id`
  navigations.
- `hooks/use-similar-clips.ts` — fetches similar clips from the BFF.
- `app/api/clips/[id]/route.ts` — same-origin BFF proxy for
  `GET`/`DELETE /api/v1/clips/{id}`; forwards the Bearer token, keeps the
  backend URL server-side.
- `app/api/clips/[id]/similar/route.ts` — same-origin BFF proxy for
  `GET /api/v1/clips/{id}/similar`; whitelists and bounds `scope`/`limit`
  before forwarding.
- `lib/waveform.ts` — `barHeights`, the seeded waveform bar generator (shared
  with the player `MiniWaveform`).
- `lib/clip-labels.ts` — display-label maps for clip model/generation_mode.
- `lib/proxy-fetch.ts` — `fetchWithTimeout` used by BFF routes.

## Full Action Menu (US-17.2)

The song detail page's primary action button opens the full action menu — every
edit, remix, audio, export, and manage operation on a song in one place.

- `lib/song-actions.ts` — the shared action registry: grouped definitions
  (label, icon, workflow, Pro-gating) that both `SongActionsMenu` and
  `ClipCard`'s menus draw from, so the two surfaces can't drift apart.
- `hooks/use-song-actions.ts` — dispatches a selected action to its workflow:
  navigation (studio, or the waveform editor via `open-editor` — US-18.1), a
  workflow modal, a file download, or an inline operation (publish toggle —
  optimistic with a
  title/style-tag guard and rollback, persisted via `PATCH /clips/{id}`
  (US-17.6) — and delete with confirmation).
- `hooks/use-subscription-tier.ts` — lightweight subscription-tier lookup used
  to lock Pro-only menu items for free-tier users, without mounting the full
  model-selection context.
- `components/song/SongActionsMenu.tsx` — the grouped dropdown menu, purely
  presentational; renders the registry and emits the chosen action id.
- `components/song/SongActionModal.tsx` — placeholder container for
  modal-workflow actions; each item already opens a modal, with real workflow
  content landing story by story in US-17.3+.
- `components/song/DeleteSongDialog.tsx` — delete confirmation; keeps the
  dialog open with an error on failure so the user can retry or cancel.
- `app/api/clips/[id]/audio/route.ts` — same-origin BFF proxy for
  `GET /api/v1/clips/{id}/audio`; forwards the Bearer token and an optional
  `format` query (mp3/wav/flac) for the menu's Download items.
- `lib/clips.ts` — `downloadClipAudio` fetches the audio proxy with the
  in-memory token and hands the blob to the browser via a temporary
  object-URL anchor.

## Editing Workflow Modals (US-17.3)

Modal-based UIs for every editing/iterative operation reachable from the full
action menu, plus a one-click inline remaster.

- `lib/editing.ts` — typed client: one `submit*` function per operation
  (crop, speed, remaster, extend, cover, remix, repaint, sample, add-vocal,
  mashup), each posting a payload to its BFF route and classifying the
  response into an `EditSubmitResult` (accepted/unauthorized/invalid/
  insufficient-credits/error).
- `hooks/use-clip-edit.ts` — `useClipEdit`, a self-contained state machine
  (idle → submitting → polling → success/error) any modal can drop in; polls
  the job-status endpoint after a 202 and exposes the resulting clip ids.
- `components/song/SongActionModal.tsx` — dispatches the selected action id
  to its modal (`repaint` and `replace-section` both open Replace Section);
  actions whose workflows land in later stories still show the "not
  available yet" placeholder.
- `components/song/modals/` — one modal per operation (`CropModal`,
  `SpeedModal`, `ExtendModal`, `CoverModal`, `RemixModal`,
  `ReplaceSectionModal`, `SampleModal`, `AddVocalModal`, `MashupModal`), built
  on shared pieces: `EditModalShell` (phase-driven chrome: form → spinner →
  success-with-link → error-with-retry), `RangeSelector` (waveform range
  picker), `TimeDurationInput`, `StyleTextarea`, and `ClipMultiSelector`
  (mashup's 2+ clip picker).
- `components/song/RemasterStatus.tsx` — inline progress/success/error for
  the one-click Remaster action, which has no modal of its own.
- `lib/editing-validation.ts` / `lib/constants/editing.ts` — per-modal form
  validation and shared option lists (blend modes, sample roles).
- `lib/edit-proxy.ts` — `forwardEdit` / `clipEditRoute`, the shared same-origin
  proxy powering `app/api/clips/[id]/{crop,speed,remaster,extend,cover,remix,
  repaint,sample,add-vocal}/route.ts` and `app/api/mashup/route.ts`; forwards
  the Bearer token and passes backend status/body through unchanged.

## Waveform Editor (US-18.1)

The `/editor/[id]` route is the waveform editor — the foundation of Stage 18.
Reached from the song menu's Pro-only "Open in Editor" action (`open-editor`,
now a `navigation` workflow in `lib/song-actions.ts`).

- `app/editor/[id]/page.tsx` — thin route shim; delegates to `ClipEditor`.
- `components/editor/ClipEditor.tsx` — owns the auth guard, the **Pro-tier gate**
  (`useSubscriptionTier`, enforced before any audio is fetched — direct
  navigation can't bypass the menu lock), clip fetch, and audio-decode states.
- `components/editor/WaveformEditor.tsx` — owns the viewport (zoom + scroll),
  loads the clip into the global `usePlayer` store so the playhead + click-to-seek
  reuse the real audio engine, and composes the ruler / canvas / controls / scrollbar.
- `components/editor/WaveformCanvas.tsx` — virtual-scrolled canvas (viewport-sized,
  re-buckets only the visible window) with click-seek, drag-pan, Ctrl+wheel zoom,
  and pinch. Unlike `SongWaveform`, it draws **real** peaks.
- `components/editor/TimeRuler.tsx` / `ZoomControls.tsx` / `WaveformScrollbar.tsx`.
- `lib/audio-peaks.ts` — `decodeClipAudio` (fetches the authed `/api/clips/{id}/audio`
  proxy and decodes via Web Audio) + `columnPeaks` (per-pixel amplitude peaks;
  accurate at any zoom). This is the real waveform; `lib/waveform.ts`'s seeded
  bars still back the mini-player / song page.
- `lib/waveform-viewport.ts` — pure zoom/scroll/tick math (fit, anchor-preserving
  zoom, scroll clamp, adaptive `chooseTickInterval`).
- `hooks/use-clip-audio.ts` — id-tagged decode hook (mirrors `useClip`).

## Studio Timeline and Track Lanes (US-19.1)

The `/studio` route is the in-browser multi-track arrangement canvas — a
horizontal timeline of stacked track lanes with drag-and-drop clip placement.
Reached from the song menu's "Open in Studio" action (`open-studio` in
`lib/song-actions.ts`), which preloads the clip via `?song={id}`.

- `app/studio/page.tsx` — thin auth-gated route (mirrors `app/create/page.tsx`);
  `useSongPreload` adds the `?song=` clip to a fresh track at 0s once per clip
  id per session. Composes the header (transport, bars-beats/mm:ss toggle,
  zoom buttons + Ctrl/Cmd+wheel zoom), the scrollable timeline, and the
  workspace panel as a drag source (hidden below `lg`, like the app shell's
  `RightPanel`).
- `contexts/studio-context.tsx` — `StudioProvider` + `useStudio`: a reducer
  store for tracks/clip placements, playhead, play state, zoom, display mode,
  and a `seekEpoch` that the playback engine watches to reschedule audio after
  a user seek instead of a stale rAF tick stomping it.
- `hooks/use-studio-playback.ts` — `useStudioPlayback`, a dedicated
  `AudioContext` + master gain node that schedules every track's placements
  and drives the playhead from `ctx.currentTime` via `requestAnimationFrame`.
  Starting studio playback pauses the global player (the two never sound at
  once) rather than routing through it.
- `components/studio/TimeRuler.tsx` — bars+beats or mm:ss ticks over the
  timeline; click/drag to seek.
- `components/studio/TrackLane.tsx` / `AddTrackButton` — one lane per track
  with a name/color control strip (`lib/timeline.ts`'s `TRACK_STRIP_PX`) and a
  drop target for clips.
- `components/studio/ClipBlock.tsx` — a placed clip rendered as a block with
  title and waveform thumbnail; draggable to reposition within/between lanes.
- `components/studio/Playhead.tsx` / `TransportControls.tsx` — the timeline
  playhead line and play/pause/stop/return-to-start controls.
- `lib/timeline.ts` — pure timeline math (zoom↔px/sec, ruler ticks, playback
  scheduling), free of React/canvas, mirroring `lib/waveform-viewport.ts`.
- `lib/clip-audio-cache.ts` — decodes a clip's audio once, caching both the
  `AudioBuffer` (for playback) and a fixed-resolution peak downsample (for
  `ClipBlock`'s thumbnail).
- `lib/clip-drag.ts` — the shared `dataTransfer` JSON contract for dragging a
  clip onto the timeline: an "add" payload from `ClipCard` (workspace panel)
  or a "move" payload from `ClipBlock` repositioning an existing placement;
  centralizes the wire shape so drag sources and the lane's drop handler can't
  drift apart.

## Track Types and Clip Import (US-19.2)

Tracks are typed — AI-Generated, Audio, Sound/Loop, Vocal — each with its own
color and icon; the Add Track button opens a type selector dropdown.

- `lib/track-types.ts` — the type config (label/description/color/icon),
  `inferTrackType(generation_mode)` (`"upload"` → audio, `"stems"` → vocal,
  `"sound"` → loop, everything else → ai — matching what the API persists),
  and `placementPlaybackRate` (loop-track clips stretch to the project tempo:
  `projectBpm / clipBpm`, 1x elsewhere or without BPM metadata).
- Strict type matching is enforced authoritatively in the reducer (`ADD_CLIP`
  re-infers from the payload's `generationMode`; `MOVE_CLIP` rejects
  cross-type track moves). During dragover, lanes show valid/invalid feedback
  from a `dataTransfer` *type* entry (`setDragTrackType`/`readDragTrackType`
  in `lib/clip-drag.ts`) because `getData()` is unavailable until drop; an
  invalid lane skips `preventDefault`, so the browser itself disallows the
  drop.
- Project tempo lives in studio state (`bpm`, default 120, clamped 60–180 to
  mirror the backend's bounds) behind the header's BPM input. Placements store
  `clipBpm` and the playback rate is derived at render/schedule time, so a
  tempo change re-stretches placed loops — including mid-playback, where an
  effective `SET_BPM` bumps `seekEpoch` to reschedule the running sources.

## Snap-to-Grid, Loop Regions, and Markers (US-19.3)

Timeline precision tools, all client-side studio state (persisted later via
DAW export, US-19.6):

- **Snap-to-grid** — `snapStepSec`/`snapSec` in `lib/timeline.ts` quantize
  seconds to a beat fraction (`1bar`/`1beat`/`1/2beat`/`1/4beat`, tempo-aware).
  On by default at 1 beat via `components/studio/SnapControls.tsx` (magnet
  toggle + resolution dropdown in the header). `TrackLane.onDrop` snaps the
  clip's landing edge; lanes draw grid lines with a CSS repeating gradient
  sized to the snap step (hidden below 8px spacing).
- **Loop region** — `loopEnabled`/`loopStartSec`/`loopEndSec` in studio state
  (`SET_LOOP_REGION` normalizes crossed handles). The transport's repeat
  button toggles it; `components/studio/RulerArea.tsx` draws the band over the
  ruler with draggable, keyboard-adjustable ARIA-slider handles. During
  playback the rAF tick dispatches `SEEK loopStart` when it crosses the loop
  end — the seekEpoch bump reschedules audio, so the wrap is seamless; loop
  state is read through a ref so mid-play edits never restart the run.
- **Markers** — `markers: {id, sec, label}[]` with add/rename/move/delete
  actions. The marker strip above the ruler (also `RulerArea.tsx`): double-
  click adds a snapped flag, dragging moves it (clamped to the timeline),
  clicking opens a popover to rename or delete.

## Per-Track Controls (US-19.4)

Each track strip (`components/studio/TrackLane.tsx`, now `TRACK_STRIP_PX`
208px) carries a fader, pan, mute/solo, a color swatch, and an AI regenerate
action, on top of the name edit from US-19.1:

- **Volume / pan** — `volumeDb` (`[-60, +6]`, -60 renders as -∞/silence) and
  `pan` (`[-100, +100]`, labeled `L`/`C`/`R`) live on `StudioTrack` in
  `contexts/studio-context.tsx`, set via `SET_TRACK_VOLUME` / `SET_TRACK_PAN`
  (clamped in the reducer) from a `Slider` inside the strip's popover.
- **Mute / solo** — `TOGGLE_TRACK_MUTE` / `TOGGLE_TRACK_SOLO`. Solo is a
  filter, not a radio button — any number of tracks can be soloed at once.
  `lib/track-audio.ts`'s `isTrackSilenced`/`effectiveTrackGain` are the single
  source of truth for whether a track is silenced, shared by the lane's dimmed
  styling and the audio engine so sight and sound can't diverge.
- **Color** — `SET_TRACK_COLOR` from a swatch picker in the strip popover,
  overriding the track type's default color.
- **Audio graph** — `hooks/use-studio-playback.ts` gives each track its own
  `GainNode` → `StereoPannerNode` chain (built per schedule run, retuned live
  on control changes via a ref so a fader move never tears down and
  reschedules the running audio) before fanning into the shared master gain.
- **AI regenerate** — `components/studio/TrackRegenerateDialog.tsx` submits a
  prompt through the existing `/api/generate` (or sounds) pipeline and appends
  the finished clip to the end of the track once generation completes;
  regeneration is additive, never a replacement.

## Master Bus Controls (US-19.5)

The studio's right aside is now tabbed **Workspace | Master**
(`app/studio/page.tsx`); the Master tab holds `MasterBusPanel` with a live
`StereoMeter` on top. The playback engine is owned by `StudioView` (called
once) so both the timeline and the panel observe the same `AudioContext`.

- **Audio chain** — `hooks/use-studio-playback.ts` splices the bus between
  the track sum and the destination: sum → low shelf → mid peak → high shelf
  (BiquadFilters) → compressor → master volume → limiter
  (`DynamicsCompressorNode`, fixed 20:1 / 1ms attack / 50ms release / hard
  knee) → destination, with a `ChannelSplitter` → dual `AnalyserNode` (L/R)
  metering tap on the final output. Built once per `AudioContext`; survives
  play/stop. Master volume sits *before* the limiter so the configured
  ceiling stays a real output cap, and *after* the compressor so fader moves
  don't change compression amount.
- **State** — `masterBus: MasterBusState` on `StudioState`
  (`lib/master-bus.ts` has the types, defaults, and ranges), set via
  `SET_MASTER_VOLUME` / `SET_MASTER_EQ` / `SET_MASTER_COMPRESSOR` /
  `SET_MASTER_LIMITER_CEILING` (clamped + NaN-guarded in the reducer). A
  dedicated effect retunes the live nodes on change — same
  never-restart-the-run ref pattern as the per-track controls.
- **Metering** — `lib/metering.ts` (pure peak/RMS dBFS math + peak-hold
  decay) drives `components/studio/StereoMeter.tsx`'s rAF loop: peak + RMS
  bars, 1.5s peak-hold, clip indicators, -60 dBFS floor.
- **Limiter caveat** — the ceiling is a soft limiter built on
  `DynamicsCompressorNode`; Chromium's fixed internal makeup gain means a
  -6 dB ceiling caps a near-0 dBFS tone at ≈ -2 dBFS rather than exactly -6.
  Exact adherence needs an AudioWorklet limiter (deferred by design).

## Video Creation Page (US-22.2)

The `/video/[songId]` route configures and submits a music-video render over
the US-22.1 backend. Reached from the song menu's Pro-only "Create Music
Video" action (`create-video` in `lib/song-actions.ts`, `workflow:
"navigation"`).

- `app/video/[songId]/page.tsx` — thin route shim; delegates to `VideoCreator`.
- `components/video/VideoCreator.tsx` — auth guard, `useClip` load/not-found,
  and the form ⇄ progress swap (the form unmounts the moment a job submits).
- `components/video/VideoForm.tsx` — style prompt + preset chips that seed it,
  reference-image picker (local previews only — the backend takes hosted
  http(s) URLs and no hosting endpoint exists yet, so submissions omit them),
  lyrics-sync switch, RadioGroup-fieldset pickers (aspect ratio, resolution,
  frame rate, transitions), live credit estimate, and UI Pro-gating on
  1080p/4K (lock badge + upgrade copy; server enforcement is Stage 26).
- `components/video/VideoProgress.tsx` — minimal progress view (state label,
  bar, ETA, error/retry); the rich delivery UX is US-22.3.
- `components/video/SourceSongCard.tsx` — title/duration/style tags with
  play/pause through the cookie-authed `/api/clips/{id}/stream` proxy.
- `hooks/use-video-job.ts` — submit → poll state machine (mirrors
  `use-mastering-job`); `lib/video.ts` — typed client + option tables +
  `estimateVideoCost` (client mirror of `credits.get_video_cost`); BFF proxies
  under `app/api/videos/`.

## Adding components

To add components to your app, run the following command:

```bash
npx shadcn@latest add button
```

This will place the ui components in the `components` directory.

## Using components

To use the components in your app, import them as follows:

```tsx
import { Button } from "@/components/ui/button"
```
