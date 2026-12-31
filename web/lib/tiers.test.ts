import { describe, expect, it } from "vitest"

import {
  isSongActionComingSoon,
  setComingSoonForTests,
  setEditingModesForTests,
} from "@/lib/coming-soon"
import {
  ENTERPRISE_FEATURES,
  FREE_FEATURES,
  LOCKED_FEATURES,
  PRO_FEATURES,
} from "@/lib/tiers"

describe("plan lists sell only what runs live", () => {
  it("mark MIDI, distribution and video coming soon", () => {
    expect(PRO_FEATURES).toContain("MIDI export (coming soon)")
    expect(PRO_FEATURES).toContain(
      "Distribution to streaming platforms (coming soon)"
    )
    expect(PRO_FEATURES).toContain(
      "1080p video, without a watermark (coming soon)"
    )
    expect(FREE_FEATURES).toContain("720p video with a watermark (coming soon)")
    expect(ENTERPRISE_FEATURES).toContain("4K video (coming soon)")
    expect(LOCKED_FEATURES.midi.benefit).toMatch(/\(coming soon\)$/)
  })

  it("keep what works without a mark", () => {
    expect(PRO_FEATURES).toContain(
      "Stems: split a song into vocals, drums, bass and other (1 credit per song)"
    )
    expect(LOCKED_FEATURES.stems.benefit).toBe(
      "split a track into vocals, drums, bass and other"
    )
    expect(PRO_FEATURES).toContain(
      "Mastering to a professional loudness target"
    )
    expect(PRO_FEATURES).toContain("Lossless WAV and FLAC export")
    expect(LOCKED_FEATURES.mastering.benefit).not.toMatch(/coming soon/)
    expect(FREE_FEATURES[0]).toBe(
      "Free credits start with your first creation and renew each month while you keep using your account"
    )
    expect(FREE_FEATURES).toContain(
      "Song generation, trimming and speed changes"
    )
  })

  it("show stems (until the API lists it), Send to Mastering and video as coming soon in the song menus, but not Remaster", () => {
    setComingSoonForTests(true)
    setEditingModesForTests([])
    expect(isSongActionComingSoon("download-stems")).toBe(true)
    expect(isSongActionComingSoon("send-mastering")).toBe(true)
    expect(isSongActionComingSoon("create-video")).toBe(true)
    expect(isSongActionComingSoon("remaster")).toBe(false)
    expect(isSongActionComingSoon("crop")).toBe(false)
  })
})
