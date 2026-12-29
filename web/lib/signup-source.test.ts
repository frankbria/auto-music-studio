import { afterEach, describe, expect, it } from "vitest"

import {
  SIGNUP_SOURCE_COOKIE,
  captureSignupSource,
  isSourceValue,
  sourceFromQuery,
} from "@/lib/signup-source"

function clearCookie() {
  document.cookie = `${SIGNUP_SOURCE_COOKIE}=; Path=/; Max-Age=0`
}

describe("signup source", () => {
  afterEach(() => {
    clearCookie()
    window.history.replaceState(null, "", "/")
  })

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

  it("forwards only well-formed values", () => {
    expect(isSourceValue("youtube|paid|launch-dec")).toBe(true)
    expect(isSourceValue("reddit||spring")).toBe(true)
    expect(isSourceValue(undefined)).toBe(false)
    expect(isSourceValue("a|b|c|d")).toBe(false)
    expect(isSourceValue("ok|<b>")).toBe(false)
  })

  it("keeps the first link's source and doesn't replace it", () => {
    window.history.replaceState(
      null,
      "",
      "/?utm_source=youtube&utm_medium=paid"
    )
    captureSignupSource()
    expect(document.cookie).toContain(`${SIGNUP_SOURCE_COOKIE}=youtube|paid`)

    window.history.replaceState(null, "", "/?utm_source=newsletter")
    captureSignupSource()
    expect(document.cookie).toContain(`${SIGNUP_SOURCE_COOKIE}=youtube|paid`)
    expect(document.cookie).not.toContain("newsletter")
  })

  it("keeps nothing for a page without a source", () => {
    captureSignupSource()
    expect(document.cookie).not.toContain(SIGNUP_SOURCE_COOKIE)
  })
})
