import { afterEach, describe, expect, it, vi } from "vitest"

import { fetchPlanCatalogue, fetchPlans, startCheckout } from "@/lib/billing"

function jsonRes(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status })
}

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe("fetchPlans (#695)", () => {
  it("reads the plan catalogue through the same-origin proxy", async () => {
    const pro = {
      plan: "pro",
      monthly_credits: 500,
      prices: { month: 24, year: 228 },
      currency: "usd",
      available: { month: true, year: true },
    }
    const fetchMock = vi.fn().mockResolvedValue(jsonRes({ plans: [pro] }))
    vi.stubGlobal("fetch", fetchMock)

    expect(await fetchPlans()).toEqual([pro])
    expect(fetchMock.mock.calls[0][0]).toBe("/api/billing/plans")
  })

  it("throws on a failed response", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(jsonRes({}, 500)))
    await expect(fetchPlans()).rejects.toThrow(/plans/i)
  })
})

describe("fetchPlanCatalogue (sales paused)", () => {
  it("reports whether sales are paused alongside the plans", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(jsonRes({ plans: [], sales_paused: true }))
    )
    expect(await fetchPlanCatalogue()).toEqual({
      plans: [],
      salesPaused: true,
    })
  })

  it("treats an API that doesn't say as not paused", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(jsonRes({ plans: [] })))
    expect((await fetchPlanCatalogue()).salesPaused).toBe(false)
  })
})

describe("startCheckout (#695)", () => {
  it("posts the chosen plan and interval and returns the Stripe URL", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValue(jsonRes({ url: "https://checkout.stripe.com/x" }))
    vi.stubGlobal("fetch", fetchMock)

    expect(await startCheckout("tok", "enterprise", "year")).toBe(
      "https://checkout.stripe.com/x"
    )
    const [url, init] = fetchMock.mock.calls[0]
    expect(url).toBe("/api/billing/checkout")
    expect(init.method).toBe("POST")
    expect(JSON.parse(String(init.body))).toEqual({
      plan: "enterprise",
      interval: "year",
    })
  })

  it("surfaces the API's 409 detail for an existing subscriber", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(jsonRes({ detail: "Already subscribed." }, 409))
    )
    await expect(startCheckout("tok", "pro", "month")).rejects.toThrow(
      "Already subscribed."
    )
  })
})
