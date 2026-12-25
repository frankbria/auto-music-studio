import { NextRequest } from "next/server"
import { afterEach, describe, expect, it, vi } from "vitest"

import { EMAIL_CHALLENGE_COOKIE } from "@/lib/auth"
import { POST } from "./route"

function request(
  body: unknown,
  headers: Record<string, string> = {}
): NextRequest {
  return new NextRequest(
    new URL("http://localhost:3000/api/auth/email/start"),
    {
      method: "POST",
      headers: { "content-type": "application/json", ...headers },
      body: JSON.stringify(body),
    }
  )
}

function backend(
  status: number,
  body: unknown,
  headers: Record<string, string> = {}
) {
  const fetchMock = vi.fn(
    async () =>
      new Response(JSON.stringify(body), {
        status,
        headers: { "content-type": "application/json", ...headers },
      })
  )
  vi.stubGlobal("fetch", fetchMock)
  return fetchMock
}

afterEach(() => vi.unstubAllGlobals())

describe("email start route", () => {
  it("asks the backend with the visitor IP and keeps the challenge cookie under the email routes", async () => {
    const fetchMock = backend(
      200,
      { expires_in: 600 },
      {
        "set-cookie": `${EMAIL_CHALLENGE_COOKIE}=nonce-1; HttpOnly; Path=/api/v1/auth; SameSite=lax`,
      }
    )

    const res = await POST(
      request(
        { email: "a@example.com" },
        { "x-forwarded-for": "203.0.113.7, 10.0.0.1" }
      )
    )

    expect(res.status).toBe(200)
    expect(await res.json()).toEqual({ expires_in: 600 })
    const [url, init] = fetchMock.mock.calls[0] as unknown as [
      string,
      RequestInit,
    ]
    expect(url).toMatch(/\/api\/v1\/auth\/email\/start$/)
    expect(JSON.parse(init.body as string)).toEqual({ email: "a@example.com" })
    const sent = init.headers as Record<string, string>
    expect(sent["x-forwarded-for"]).toBe("203.0.113.7")
    expect(sent.cookie).toBeUndefined()

    const setCookie = res.headers.get("set-cookie") ?? ""
    expect(setCookie).toContain(`${EMAIL_CHALLENGE_COOKIE}=nonce-1`)
    expect(setCookie).toContain("Path=/api/auth/email")
    expect(setCookie).toContain("HttpOnly")
    expect(setCookie).toContain("Max-Age=600")
  })

  it("passes this browser's earlier challenge on, so asking again retires its earlier code", async () => {
    const fetchMock = backend(
      200,
      { expires_in: 600 },
      { "set-cookie": `${EMAIL_CHALLENGE_COOKIE}=nonce-2; Path=/api/v1/auth` }
    )
    await POST(
      request(
        { email: "a@example.com" },
        { cookie: `${EMAIL_CHALLENGE_COOKIE}=nonce-1` }
      )
    )
    const [, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit]
    expect((init.headers as Record<string, string>).cookie).toBe(
      `${EMAIL_CHALLENGE_COOKIE}=nonce-1`
    )
  })

  it("passes a wait on with its Retry-After", async () => {
    backend(
      429,
      { detail: "Please wait before asking for another." },
      { "retry-after": "60" }
    )
    const res = await POST(request({ email: "a@example.com" }))
    expect(res.status).toBe(429)
    expect(res.headers.get("retry-after")).toBe("60")
    expect(await res.json()).toEqual({
      detail: "Please wait before asking for another.",
    })
    expect(res.headers.get("set-cookie")).toBeNull()
  })

  it("passes 'not configured' on as it is", async () => {
    backend(503, { detail: "Email sign-in is not available." })
    const res = await POST(request({ email: "a@example.com" }))
    expect(res.status).toBe(503)
  })

  it("502s a success that set no challenge cookie", async () => {
    backend(200, { expires_in: 600 })
    const res = await POST(request({ email: "a@example.com" }))
    expect(res.status).toBe(502)
  })

  it("502s when the backend can't be reached", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        throw new Error("down")
      })
    )
    const res = await POST(request({ email: "a@example.com" }))
    expect(res.status).toBe(502)
  })

  it.each([{}, { email: "" }, { email: "  " }, { email: 5 }])(
    "400s %j without calling the backend",
    async (body) => {
      const fetchMock = backend(200, {})
      const res = await POST(request(body))
      expect(res.status).toBe(400)
      expect(fetchMock).not.toHaveBeenCalled()
    }
  )

  it("413s an over-limit body without calling the backend", async () => {
    const fetchMock = backend(200, {})
    const res = await POST(request({ email: "x".repeat(1024 * 1024) }))
    expect(res.status).toBe(413)
    expect(fetchMock).not.toHaveBeenCalled()
  })
})
