import type { SongActionId } from "@/lib/song-actions"

/**
 * Custom voices hand the engine a file on its own disk, so they only work where the engine runs beside the API; until
 * the API's `editing_tools_enabled` is on they show "Coming soon" (and the plan lists say so). The editing tools
 * themselves no longer follow this flag: each shows as soon as the API lists it (`GET /api/v1/editing/modes`, from
 * `ACEMUSIC_API_EDITING_MODES`), and stays "Coming soon" otherwise.
 */
export const EDITING_TOOLS_COMING_SOON = true

/**
 * The plan lists (Pricing, Billing, the upgrade prompt) mark the XL models "coming soon" while this is true. The model
 * picker itself follows the API's `available` instead (`ACEMUSIC_API_RUNPOD_MODELS`). When XL is loaded on the engine,
 * set this to false too.
 */
export const XL_MODELS_COMING_SOON = true

/**
 * Stem separation, MIDI, cover art, the mastering services, distribution and video need a library or a provider key
 * the live deployment doesn't have yet, and the API refuses them before charging (`services/availability.py`,
 * `video_enabled`). While this is true, the plan lists mark them "coming soon" and the song menus show their actions
 * as coming soon. Remaster, which runs on the API itself, is not one of them. Set this to false once they run live.
 * Stems no longer waits on this: the song menus and the home page's Stems card show it once the API lists `stems`
 * under `extraction` (the home page's Rework it card likewise waits for its editing modes), and the plan lists sell it
 * as live.
 */
export const PAID_EXTRAS_COMING_SOON = true

export const COMING_SOON_LABEL = "Coming soon"

/** " (coming soon)" while the paid extras are, for the plan lists. */
export const PAID_EXTRA_SUFFIX = PAID_EXTRAS_COMING_SOON ? " (coming soon)" : ""

const COMING_SOON_ACTIONS: ReadonlySet<SongActionId> = new Set<SongActionId>([
  "remix",
  "repaint",
  "cover",
  "extend",
  "mashup",
  "sample",
  "get-full-song",
  "add-vocal",
  "replace-section",
])

const PAID_EXTRA_ACTIONS: ReadonlySet<SongActionId> = new Set<SongActionId>([
  "send-mastering",
  "create-video",
])

/**
 * The API's name for each editing action. Replace section is the repaint mode; add vocal and mashup have none, since
 * the GPU worker's model can't run them, so they stay coming soon whatever the API lists.
 */
const ACTION_MODES: Partial<Record<SongActionId, string>> = {
  remix: "remix",
  repaint: "repaint",
  "replace-section": "repaint",
  cover: "cover",
  extend: "extend",
  "get-full-song": "full-song",
  sample: "sample",
}

/** Stems and MIDI: each shows once the API lists it under `extraction` (it runs on the API's host or the worker). */
const EXTRACTION_ACTION_MODES: Partial<Record<SongActionId, string>> = {
  "download-stems": "stems",
}

let comingSoon = EDITING_TOOLS_COMING_SOON
let paidExtrasComingSoon = PAID_EXTRAS_COMING_SOON

// The editing modes the API has switched on. Empty until loaded, and empty if the list can't be read: a tool shows
// only once the API says it runs.
const NO_MODES: ReadonlySet<string> = new Set()
let enabledModes: ReadonlySet<string> = NO_MODES
let modesLoading = false
// When the list may next be fetched: a good list is kept a minute, so a mode switched on or off reaches an open app
// the next time a menu mounts; a failed read is retried after 10 seconds instead of keeping every tool off until a
// reload.
let nextModesLoadAt = 0
const MODES_FRESH_MS = 60_000
const MODES_RETRY_MS = 10_000
const listeners = new Set<() => void>()

function setEnabledModes(modes: ReadonlySet<string>): void {
  enabledModes = modes
  listeners.forEach((listener) => listener())
}

/** Load the API's list through the same-origin proxy, unless a fresh one is in hand or a load is under way. */
export function loadEditingModes(): void {
  if (modesLoading || Date.now() < nextModesLoadAt) return
  modesLoading = true
  fetch("/api/editing-modes", { headers: { accept: "application/json" } })
    .then((res) => {
      if (!res.ok) throw new Error(`editing modes: HTTP ${res.status}`)
      return res.json()
    })
    .then((body: { modes?: unknown; extraction?: unknown }) => {
      const names = (list: unknown) =>
        Array.isArray(list)
          ? list.filter((m): m is string => typeof m === "string")
          : []
      setEnabledModes(
        new Set([...names(body.modes), ...names(body.extraction)])
      )
      nextModesLoadAt = Date.now() + MODES_FRESH_MS
    })
    .catch(() => {
      setEnabledModes(NO_MODES)
      nextModesLoadAt = Date.now() + MODES_RETRY_MS
    })
    .finally(() => {
      modesLoading = false
    })
}

/** Calls `listener` whenever the list changes; returns the unsubscribe. For `useEditingModes`. */
export function subscribeToEditingModes(listener: () => void): () => void {
  listeners.add(listener)
  return () => listeners.delete(listener)
}

/** The editing modes switched on, as last loaded (none until then). */
export function getEditingModes(): ReadonlySet<string> {
  return enabledModes
}

/** What a server render sees: no modes, so every editing tool renders as coming soon until the list loads. */
export function getServerEditingModes(): ReadonlySet<string> {
  return NO_MODES
}

export function isSongActionComingSoon(id: SongActionId): boolean {
  const extraction = EXTRACTION_ACTION_MODES[id]
  if (extraction) return !enabledModes.has(extraction)
  if (paidExtrasComingSoon && PAID_EXTRA_ACTIONS.has(id)) return true
  if (!COMING_SOON_ACTIONS.has(id) || !comingSoon) return false
  const mode = ACTION_MODES[id]
  return !(mode && enabledModes.has(mode))
}

export function areCustomVoicesComingSoon(): boolean {
  return comingSoon
}

/**
 * Tests only. The tools' own suites exercise them, so vitest.setup.ts turns "coming soon" off before each test; the
 * coming-soon tests turn it back on.
 */
export function setComingSoonForTests(value: boolean): void {
  comingSoon = value
  paidExtrasComingSoon = value
}

/**
 * Tests only: the modes the API lists, as `loadEditingModes` would set them. With `requested` (the default) no load
 * follows; without it the next `loadEditingModes` fetches.
 */
export function setEditingModesForTests(
  modes: string[],
  requested = true
): void {
  modesLoading = false
  nextModesLoadAt = requested ? Number.POSITIVE_INFINITY : 0
  setEnabledModes(new Set(modes))
}
