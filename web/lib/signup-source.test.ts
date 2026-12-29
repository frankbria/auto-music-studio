import { describe, expect, it } from "vitest"

import {
  isSourceValue,
  sourceFromPath,
  sourceFromQuery,
  utmParams,
  withUtm,
} from "@/lib/signup-source"

describe("signup source", () => {
  it("reads source, medium and campaign from a link, plainly", () => {
    expect(
      sourceFromQuery(
        "?utm_source=YouTube&utm_medium=paid&utm_campaign=Launch Dec"
      )
    ).toBe("youtube|paid|launch-dec")
    expect(sourceFromQuery("?utm_source=newsletter")).toBe("newsletter")
    expect(sourceFromQuery("?utm_source=reddit&utm_campaign=spring")).toBe(
      "reddit||spring"
    )
  })

  it("ignores a link without a usable source", () => {
    expect(sourceFromQuery("")).toBeNull()
    expect(sourceFromQuery("?utm_medium=paid")).toBeNull()
    expect(sourceFromQuery("?utm_source=%3Cb%3E")).toBeNull()
    expect(sourceFromQuery(`?utm_source=${"x".repeat(65)}`)).toBeNull()
  })

  it("reads the source from a return path's query", () => {
    expect(
      sourceFromPath("/create?prompt=lofi&utm_source=tiktok&utm_medium=paid")
    ).toBe("tiktok|paid")
    expect(sourceFromPath("/create?prompt=lofi")).toBeNull()
    expect(sourceFromPath("/create")).toBeNull()
    expect(sourceFromPath(null)).toBeNull()
  })

  it("carries only the ad tags on to the next page", () => {
    const search = "?utm_source=tiktok&from=%2Fx&utm_campaign=dec&other=1"
    expect(utmParams(search)).toEqual([
      ["utm_source", "tiktok"],
      ["utm_campaign", "dec"],
    ])
    expect(withUtm("/login", search)).toBe(
      "/login?utm_source=tiktok&utm_campaign=dec"
    )
    expect(withUtm("/create?prompt=hi", search)).toBe(
      "/create?prompt=hi&utm_source=tiktok&utm_campaign=dec"
    )
    expect(withUtm("/login", "?q=jazz")).toBe("/login")
  })

  it("sends on only well-formed values", () => {
    expect(isSourceValue("youtube|paid|launch-dec")).toBe(true)
    expect(isSourceValue("reddit||spring")).toBe(true)
    expect(isSourceValue(undefined)).toBe(false)
    expect(isSourceValue(42)).toBe(false)
    expect(isSourceValue("a|b|c|d")).toBe(false)
    expect(isSourceValue("ok|<b>")).toBe(false)
  })
})
