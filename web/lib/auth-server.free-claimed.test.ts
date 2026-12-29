import { NextRequest, NextResponse } from "next/server"
import { afterEach, describe, expect, it, vi } from "vitest"

import { freeClaimedCookie, markFreeClaimed } from "@/lib/auth-server"

const NOW = 1_800_000_000 // Unix seconds

function requestWith(cookie?: string): NextRequest {
  return new NextRequest(
    new URL("http://localhost:3000/api/auth/email/verify"),
    {
      headers: cookie ? { cookie } : {},
    }
  )
}

function markSet(response: NextResponse): string | undefined {
  return response.cookies.get("ams_free_claimed")?.value
}

describe("the per-browser free-credit mark", () => {
  afterEach(() => vi.useRealTimers())

  function at(seconds: number) {
    vi.useFakeTimers({ toFake: ["Date"] })
    vi.setSystemTime(seconds * 1000)
  }

  it("is set to when it runs out when the browser has none", () => {
    at(NOW)
    const response = NextResponse.json({})
    markFreeClaimed(requestWith(), response, 3600)
    expect(markSet(response)).toBe(String(NOW + 3600))
  })

  it("is never shortened by signing in to an older account", () => {
    at(NOW)
    const response = NextResponse.json({})
    markFreeClaimed(
      requestWith(`ams_free_claimed=${NOW + 30 * 86400}`),
      response,
      5 * 86400
    )
    expect(markSet(response)).toBeUndefined()
  })

  it("is lengthened by a newer account", () => {
    at(NOW)
    const response = NextResponse.json({})
    markFreeClaimed(
      requestWith(`ams_free_claimed=${NOW + 60}`),
      response,
      86400
    )
    expect(markSet(response)).toBe(String(NOW + 86400))
  })

  it("replaces an unreadable value", () => {
    at(NOW)
    const response = NextResponse.json({})
    markFreeClaimed(requestWith("ams_free_claimed=1"), response, 86400)
    expect(markSet(response)).toBe(String(NOW + 86400))
  })

  it("reaches the backend as =1 only while it runs", () => {
    at(NOW)
    expect(freeClaimedCookie(requestWith(`ams_free_claimed=${NOW + 1}`))).toBe(
      "ams_free_claimed=1"
    )
    expect(freeClaimedCookie(requestWith(`ams_free_claimed=${NOW}`))).toBe("")
    expect(freeClaimedCookie(requestWith("ams_free_claimed=1"))).toBe("")
    expect(freeClaimedCookie(requestWith())).toBe("")
  })
})
