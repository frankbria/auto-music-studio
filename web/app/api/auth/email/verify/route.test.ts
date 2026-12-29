import { NextRequest } from "next/server"
import { afterEach, describe, expect, it, vi } from "vitest"

import {
  ACCESS_COOKIE,
  EMAIL_CHALLENGE_COOKIE,
  REFRESH_COOKIE,
} from "@/lib/auth"
import { POST } from "./route"

function request(
  body: unknown,
  headers: Record<string, string> = {}
): NextRequest {
  return new NextRequest(
    new URL("http://localhost:3000/api/auth/email/verify"),
    {
      method: "POST",
      headers: { "content-type": "application/json", ...headers },
      body: JSON.stringify(body),
    }
  )
}

function backend(status: number, body: unknown) {
  const fetchMock = vi.fn(
    async () =>
      new Response(JSON.stringify(body), {
        status,
        headers: { "content-type": "application/json" },
      })
  )
  vi.stubGlobal("fetch", fetchMock)
  return fetchMock
}

afterEach(() => vi.unstubAllGlobals())

describe("email verify route", () => {
  it("sends on a well-formed signup source and drops anything else", async () => {
    const fetchMock = backend(200, {
      access_token: "a",
      refresh_token: "r",
      expires_in: 900,
    })
    await POST(
      request({ email: "a@example.com", code: "1", source: "tiktok|paid" })
    )
    await POST(request({ email: "a@example.com", code: "1", source: "<b>" }))

    const bodies = fetchMock.mock.calls.map((call) =>
      JSON.parse((call as unknown as [string, RequestInit])[1].body as string)
    )
    expect(bodies[0]).toEqual({
      email: "a@example.com",
      code: "1",
      source: "tiktok|paid",
    })
    expect(bodies[1]).toEqual({ email: "a@example.com", code: "1" })
  })

  it("forwards the free-credit mark and sets it for as long as the backend says", async () => {
    const fetchMock = backend(200, {
      access_token: "a",
      refresh_token: "r",
      expires_in: 900,
      free_credits_browser_mark: 86400,
    })
    // A mark with a minute left: the backend sees it, and the new, longer one replaces it.
    const soon = Math.floor(Date.now() / 1000) + 60
    const res = await POST(
      request(
        { email: "a@example.com", code: "1" },
        {
          cookie: `${EMAIL_CHALLENGE_COOKIE}=nonce-1; ams_free_claimed=${soon}`,
        }
      )
    )

    const [, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit]
    expect((init.headers as Record<string, string>).cookie).toBe(
      `${EMAIL_CHALLENGE_COOKIE}=nonce-1; ams_free_claimed=1`
    )
    const setCookie = res.headers.get("set-cookie") ?? ""
    expect(setCookie).toMatch(
      /ams_free_claimed=\d+; Path=\/api\/auth; Expires=[^;]+; Max-Age=86400; HttpOnly/
    )
    expect(await res.json()).toEqual({ access_token: "a", expires_in: 900 })
  })

  it("sets no mark when the backend gives none", async () => {
    backend(200, {
      access_token: "a",
      refresh_token: "r",
      expires_in: 900,
      free_credits_browser_mark: null,
    })
    const res = await POST(request({ email: "a@example.com", code: "1" }))
    expect(res.headers.get("set-cookie") ?? "").not.toContain(
      "ams_free_claimed"
    )
  })

  it("forwards the challenge and IP, keeps the session, and drops the spent challenge", async () => {
    const fetchMock = backend(200, {
      access_token: "a",
      refresh_token: "r",
      expires_in: 900,
    })

    const res = await POST(
      request(
        { email: "a@example.com", code: "123456" },
        {
          cookie: `${EMAIL_CHALLENGE_COOKIE}=nonce-1`,
          "x-forwarded-for": "203.0.113.7",
        }
      )
    )

    expect(res.status).toBe(200)
    // The refresh token stays in its httpOnly cookie: it never reaches the page.
    expect(await res.json()).toEqual({ access_token: "a", expires_in: 900 })
    const [url, init] = fetchMock.mock.calls[0] as unknown as [
      string,
      RequestInit,
    ]
    expect(url).toMatch(/\/api\/v1\/auth\/email\/verify$/)
    expect(JSON.parse(init.body as string)).toEqual({
      email: "a@example.com",
      code: "123456",
    })
    const sent = init.headers as Record<string, string>
    expect(sent.cookie).toBe(`${EMAIL_CHALLENGE_COOKIE}=nonce-1`)
    expect(sent["x-forwarded-for"]).toBe("203.0.113.7")

    const setCookie = res.headers.get("set-cookie") ?? ""
    expect(setCookie).toContain(`${REFRESH_COOKIE}=r`)
    expect(setCookie).toContain(`${ACCESS_COOKIE}=a`)
    expect(setCookie).toContain("Path=/api/clips")
    expect(setCookie).toMatch(
      new RegExp(`${EMAIL_CHALLENGE_COOKIE}=;[^,]*Path=/api/auth/email`)
    )
  })

  it.each([
    [400, "That code didn't work."],
    [403, "This account is suspended."],
    [429, "Too many attempts."],
  ])("passes a %i on and sets no session", async (status, detail) => {
    backend(status, { detail })
    const res = await POST(
      request(
        { email: "a@example.com", code: "000000" },
        { cookie: `${EMAIL_CHALLENGE_COOKIE}=nonce-1` }
      )
    )
    expect(res.status).toBe(status)
    expect(await res.json()).toEqual({ detail })
    expect(res.headers.get("set-cookie")).toBeNull()
  })

  it("502s a success with no tokens", async () => {
    backend(200, { access_token: "a" })
    const res = await POST(request({ email: "a@example.com", code: "123456" }))
    expect(res.status).toBe(502)
    expect(res.headers.get("set-cookie")).toBeNull()
  })

  it.each([
    {},
    { email: "a@example.com" },
    { email: "a@example.com", code: " " },
    { email: 1, code: "123456" },
  ])("400s %j without calling the backend", async (body) => {
    const fetchMock = backend(200, {})
    const res = await POST(request(body))
    expect(res.status).toBe(400)
    expect(fetchMock).not.toHaveBeenCalled()
  })

  it("413s an over-limit body without calling the backend", async () => {
    const fetchMock = backend(200, {})
    const res = await POST(
      request({ email: "a@example.com", code: "x".repeat(1024 * 1024) })
    )
    expect(res.status).toBe(413)
    expect(fetchMock).not.toHaveBeenCalled()
  })
})
