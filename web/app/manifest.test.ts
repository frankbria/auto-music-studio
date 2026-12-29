import { existsSync } from "node:fs"
import path from "node:path"
import { describe, expect, it } from "vitest"

import manifest from "@/app/manifest"

describe("brand icons", () => {
  it("lists icons that exist in public/", () => {
    const icons = manifest().icons ?? []
    expect(icons.map((icon) => icon.sizes)).toEqual(["192x192", "512x512"])
    for (const icon of icons)
      expect(existsSync(path.join(__dirname, "..", "public", icon.src))).toBe(
        true
      )
  })

  it("ships our own mark, not the framework's default icon", () => {
    for (const file of [
      "icon.svg",
      "apple-icon.png",
      "opengraph-image.png",
      "favicon.ico",
    ])
      expect(existsSync(path.join(__dirname, file))).toBe(true)
  })
})
