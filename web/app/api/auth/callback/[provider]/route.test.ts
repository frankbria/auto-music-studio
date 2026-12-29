import { NextRequest } from "next/server"
import { afterEach, describe, expect, it, vi } from "vitest"

import { ACCESS_COOKIE, REFRESH_COOKIE } from "@/lib/auth"
import { POST } from "./route"

function request(body: unknown): NextRequest {
  return new NextRequest(
    new URL("http://localhost:3000/api/auth/callback/google"),
    {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body),
    }
  )
}

const ctx = { params: Promise.resolve({ provider: "google" }) }

afterEach(() => vi.unstubAllGlobals())

describe("callback route", () => {
  it("sets both the refresh and clip-scoped access cookie on success", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => ({
        ok: true,
        status: 200,
        json: async () => ({
          access_token: "a",
          refresh_token: "r",
          expires_in: 900,
        }),
      }))
    )

    const res = await POST(request({ code: "c", state: "s" }), ctx)
    expect(res.status).toBe(200)
    const setCookie = res.headers.get("set-cookie") ?? ""
    expect(setCookie).toContain(`${REFRESH_COOKIE}=r`)
    expect(setCookie).toContain(`${ACCESS_COOKIE}=a`)
    expect(setCookie).toContain("Path=/api/clips")
    expect(await res.json()).toEqual({ access_token: "a", expires_in: 900 })
  })

  it("forwards the visitor's IP so the backend counts new accounts per visitor", async () => {
    const fetchMock = vi.fn(async () => ({
      ok: true,
      status: 200,
      json: async () => ({
        access_token: "a",
        refresh_token: "r",
        expires_in: 900,
      }),
    }))
    vi.stubGlobal("fetch", fetchMock)
    const req = new NextRequest(
      new URL("http://localhost:3000/api/auth/callback/google"),
      {
        method: "POST",
        headers: {
          "content-type": "application/json",
          "x-forwarded-for": "198.51.100.9, 10.0.0.1",
        },
        body: JSON.stringify({ code: "c", state: "s" }),
      }
    )

    await POST(req, ctx)
    const [, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit]
    expect((init.headers as Record<string, string>)["x-forwarded-for"]).toBe(
      "198.51.100.9"
    )
  })

  it("forwards the free-credit mark and never shortens it", async () => {
    const fetchMock = vi.fn(async () => ({
      ok: true,
      status: 200,
      json: async () => ({
        access_token: "a",
        refresh_token: "r",
        expires_in: 900,
        free_credits_browser_mark: 3600,
      }),
    }))
    vi.stubGlobal("fetch", fetchMock)
    const req = new NextRequest(
      new URL("http://localhost:3000/api/auth/callback/google"),
      {
        method: "POST",
        headers: {
          "content-type": "application/json",
          // A fresh mark with ten days left, from a newer account; this older one has an hour left.
          cookie: `ams_free_claimed=${Math.floor(Date.now() / 1000) + 10 * 86400}`,
        },
        body: JSON.stringify({ code: "c", state: "s" }),
      }
    )

    const res = await POST(req, ctx)
    const [, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit]
    expect((init.headers as Record<string, string>).cookie).toBe(
      "ams_free_claimed=1"
    )
    expect(res.headers.get("set-cookie") ?? "").not.toContain(
      "ams_free_claimed"
    )
  })

  it("sends on a well-formed signup source and drops anything else", async () => {
    const fetchMock = vi.fn(async () => ({
      ok: true,
      status: 200,
      json: async () => ({
        access_token: "a",
        refresh_token: "r",
        expires_in: 900,
      }),
    }))
    vi.stubGlobal("fetch", fetchMock)

    await POST(request({ code: "c", state: "s", source: "tiktok|paid" }), ctx)
    await POST(request({ code: "c", state: "s", source: "<b>" }), ctx)

    const bodies = fetchMock.mock.calls.map((call) =>
      JSON.parse((call as unknown as [string, RequestInit])[1].body as string)
    )
    expect(bodies).toEqual([
      { code: "c", state: "s", source: "tiktok|paid" },
      { code: "c", state: "s" },
    ])
  })

  it("400s for an unknown provider without calling the backend", async () => {
    const fetchMock = vi.fn()
    vi.stubGlobal("fetch", fetchMock)
    const res = await POST(request({ code: "c", state: "s" }), {
      params: Promise.resolve({ provider: "nope" }),
    })
    expect(res.status).toBe(400)
    expect(fetchMock).not.toHaveBeenCalled()
  })
})

describe("auth callback body cap (#567)", () => {
  it("413s an over-limit body and never reaches the backend", async () => {
    const fetchMock = vi.fn()
    vi.stubGlobal("fetch", fetchMock)

    const res = await POST(
      request({ code: "x".repeat(1024 * 1024), state: "s" }),
      ctx
    )

    expect(res.status).toBe(413)
    expect(fetchMock).not.toHaveBeenCalled()
  })
})
