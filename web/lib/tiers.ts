/**
 * Tier vocabulary shared by the UI (US-26.2).
 *
 * The authoritative table is the backend's `services/tiers.py` — this is what the
 * frontend needs to *explain* a lock, not to decide one. The API's 403 carries the same
 * `feature`/`message`/`upgrade_url` fields, so a lock discovered server-side and one
 * predicted client-side read the same way.
 */

import {
  EDITING_TOOLS_COMING_SOON,
  PAID_EXTRA_SUFFIX,
  XL_MODELS_COMING_SOON,
} from "@/lib/coming-soon"

export type Tier = "free" | "pro" | "enterprise"

const TIER_RANK: Record<Tier, number> = { free: 0, pro: 1, enterprise: 2 }

export const TIER_LABELS: Record<Tier, string> = {
  free: "Free",
  pro: "Pro",
  enterprise: "Enterprise",
}

/** Anything the API sends that this build does not know is free: an unknown tier must never unlock a paid feature. */
export function toTier(value: string | null | undefined): Tier {
  return value === "pro" || value === "enterprise" ? value : "free"
}

/** Enterprise has every Pro capability, so a gate asks "at least", never "exactly". */
export function hasTier(tier: Tier, required: Tier): boolean {
  return TIER_RANK[tier] >= TIER_RANK[required]
}

/** Where an upgrade prompt sends someone. Mirrors the API's `upgrade_url`. */
export const UPGRADE_URL = "/settings/billing"

/** What is locked, and what upgrading would let them do. */
export type LockedFeature = {
  name: string
  benefit: string
}

/**
 * Copy for the features the UI can lock before the server is asked.
 *
 * Keyed by the same capability strings the API's 403 uses (`detail.capability`), so a
 * 403 that arrives anyway can be rendered through the same modal.
 */
export const LOCKED_FEATURES: Record<string, LockedFeature> = {
  stems: {
    name: "Stem separation",
    benefit: "split a track into vocals, drums, bass and other",
  },
  midi: {
    name: "MIDI extraction",
    benefit: `export melody, chords, drums and bass as MIDI${PAID_EXTRA_SUFFIX}`,
  },
  mastering: {
    name: "Mastering",
    benefit: "master your tracks to a professional loudness target",
  },
  distribution: {
    name: "Distribution",
    benefit: `publish your releases to streaming platforms${PAID_EXTRA_SUFFIX}`,
  },
  voice_models: {
    name: "Custom voice models",
    benefit: "train a voice and sing your songs in it",
  },
  studio_editing: {
    name: "Studio editing",
    benefit: "arrange and mix in the multi-track Studio",
  },
  high_res_video: {
    name: "High-resolution video",
    benefit: `render videos above 720p, without a watermark${PAID_EXTRA_SUFFIX}`,
  },
  video_4k: {
    name: "4K video",
    benefit: `render videos in 4K (Enterprise)${PAID_EXTRA_SUFFIX}`,
  },
  lossless_export: {
    name: "Lossless export",
    benefit: "download WAV and FLAC as well as MP3",
  },
  xl_models: {
    name: "The XL model family",
    benefit: "create with the largest, highest-quality models",
  },
  ace_music: {
    name: "ACE Music",
    benefit: "a paid plan to create with ACE Music v1.1 Preview",
  },
}

export const FREE_FEATURES = [
  "Free credits start with your first creation and renew each month while you keep using your account",
  "Song generation, trimming and speed changes",
  "MP3 export",
  `720p video with a watermark${PAID_EXTRA_SUFFIX}`,
]

/** Pro's capabilities, without the credit allowance, which the billing page reads from the API. */
export const PRO_FEATURES = [
  "Lossless WAV and FLAC export",
  "Mastering to a professional loudness target",
  "Stems: split a song into vocals, drums, bass and other (1 credit per song)",
  `MIDI export${PAID_EXTRA_SUFFIX}`,
  `Distribution to streaming platforms${PAID_EXTRA_SUFFIX}`,
  `Custom voice models trained on your own recordings${EDITING_TOOLS_COMING_SOON ? " (coming soon)" : ""}`,
  "Full multi-track Studio editing",
  `1080p video, without a watermark${PAID_EXTRA_SUFFIX}`,
  `The larger XL music models${XL_MODELS_COMING_SOON ? " (coming soon)" : ""}`,
]

export const ENTERPRISE_FEATURES = [
  "Everything in Pro",
  "Priority job queue",
  `4K video${PAID_EXTRA_SUFFIX}`,
]

/** What the upgrade modal lists. Deliberately short — a wall of copy sells nothing. */
export const PRO_BENEFITS = [
  "500 credits a month, instead of 10",
  ...PRO_FEATURES,
]

/**
 * The copy for a locked capability, or a generic fallback.
 *
 * Falls back rather than throwing: a capability the server knows about and this build
 * does not should still produce a usable prompt, not a crash in a dropdown.
 */
export function lockedFeature(
  capability: string | null | undefined
): LockedFeature | null {
  if (!capability) return null
  return (
    LOCKED_FEATURES[capability] ?? {
      name: "This feature",
      benefit: "unlock everything Auto Music Studio can do",
    }
  )
}
