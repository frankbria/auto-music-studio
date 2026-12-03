import { afterEach, describe, expect, it, vi } from "vitest"
import type { NextRequest } from "next/server"

import { GET } from "@/app/api/auth/providers/route"

const req = () =>
  new Request("http://localhost/api/auth/providers") as unknown as NextRequest

afterEach(() => vi.unstubAllGlobals())

describe("GET /api/auth/providers (#803)", () => {
  it("passes the configured providers through", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValue(new Response('{"providers":["google"]}'))
    vi.stubGlobal("fetch", fetchMock)

    const res = await GET(req())

    expect(fetchMock.mock.calls[0][0]).toMatch(/\/api\/v1\/auth\/providers$/)
    await expect(res.json()).resolves.toEqual({ providers: ["google"] })
  })

  it("502s when the backend is unreachable", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("boom")))
    expect((await GET(req())).status).toBe(502)
  })

  it("keeps the status of an error that isn't JSON", async () => {
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValue(
          new Response("<html>Bad Gateway</html>", { status: 503 })
        )
    )

    const res = await GET(req())

    expect(res.status).toBe(503)
    await expect(res.json()).resolves.toEqual({})
  })
})
