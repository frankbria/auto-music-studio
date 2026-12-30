import { describe, expect, it } from "vitest"

import {
  isModelAvailable,
  soundModelKey,
  usableModelKey,
  type ModelInfo,
} from "@/lib/models"

function model(key: string, extra: Partial<ModelInfo> = {}): ModelInfo {
  return {
    key,
    display_name: key,
    category: "c",
    description: "",
    pro_only: key.startsWith("xl-"),
    vram: "",
    steps: "",
    dit_size: "",
    ...extra,
  }
}

// What the API lists where RunPod runs the songs with only turbo loaded.
const TURBO_ONLY = ["turbo", "base", "sft", "xl-base", "xl-turbo"].map((k) =>
  model(k, { available: k === "turbo" })
)
// What the API lists locally or on staging: no limit, so no `available: false`.
const UNLIMITED = ["turbo", "base", "sft", "xl-base"].map((k) => model(k))

describe("isModelAvailable", () => {
  it("treats a missing flag (an older API) as available", () => {
    expect(isModelAvailable(model("base"))).toBe(true)
    expect(isModelAvailable(model("base", { available: false }))).toBe(false)
  })
})

describe("usableModelKey", () => {
  it("falls back from the standard default to turbo when only turbo is loaded", () => {
    expect(usableModelKey(TURBO_ONLY, "base", false)).toBe("turbo")
    expect(usableModelKey(TURBO_ONLY, "xl-base", true)).toBe("turbo")
  })

  it("keeps every choice where nothing limits the models", () => {
    expect(usableModelKey(UNLIMITED, "base", false)).toBe("base")
    expect(usableModelKey(UNLIMITED, "sft", false)).toBe("sft")
    expect(usableModelKey(UNLIMITED, "xl-base", true)).toBe("xl-base")
  })

  it("gives a free account the standard model instead of a Pro one (#807)", () => {
    expect(usableModelKey(UNLIMITED, "xl-base", false)).toBe("base")
  })

  it("falls back to the default when the saved model is no longer listed (ACE Music hidden while off)", () => {
    expect(usableModelKey(UNLIMITED, "ace-music-v1.1", true)).toBe("base")
    expect(usableModelKey(TURBO_ONLY, "ace-music-v1.1", false)).toBe("turbo")
  })

  it("keeps the selection while the list hasn't loaded", () => {
    expect(usableModelKey([], "base", false)).toBe("base")
  })

  it("keeps the selection when nothing at all can be used, so the API says why", () => {
    const none = TURBO_ONLY.map((m) => ({ ...m, available: false }))
    expect(usableModelKey(none, "base", false)).toBe("base")
  })
})

describe("soundModelKey", () => {
  const ACE = model("ace-music-v1.1", {
    pro_only: true,
    capability: "ace_music",
    credits: 3,
  })

  it("is the selected model when it makes sounds", () => {
    expect(soundModelKey([...UNLIMITED, ACE], "sft", false)).toBe("sft")
  })

  it("is the standard default with ACE Music picked, as ACE makes songs only", () => {
    expect(soundModelKey([...UNLIMITED, ACE], "ace-music-v1.1", true)).toBe(
      "base"
    )
  })

  it("is the model the engine runs with ACE Music picked where only turbo is loaded", () => {
    expect(soundModelKey([...TURBO_ONLY, ACE], "ace-music-v1.1", true)).toBe(
      "turbo"
    )
  })
})
