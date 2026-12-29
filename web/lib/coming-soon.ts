import type { SongActionId } from "@/lib/song-actions"

/**
 * The editing tools and custom voices hand the engine a file on its own disk, so they only work where the engine runs
 * beside the API. Until the API's `editing_tools_enabled` is on, they show "Coming soon" and can't be picked, and the
 * API refuses them before charging. To bring them back, set this to false (and the API setting to true).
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
  "download-stems",
  "send-mastering",
  "create-video",
])

let comingSoon = EDITING_TOOLS_COMING_SOON
let paidExtrasComingSoon = PAID_EXTRAS_COMING_SOON

export function isSongActionComingSoon(id: SongActionId): boolean {
  return (
    (comingSoon && COMING_SOON_ACTIONS.has(id)) ||
    (paidExtrasComingSoon && PAID_EXTRA_ACTIONS.has(id))
  )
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
