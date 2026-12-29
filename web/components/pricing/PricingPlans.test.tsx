import { render, screen, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { afterEach, describe, expect, it, vi } from "vitest"

import { PricingPlans } from "@/components/pricing/PricingPlans"

const PLANS = {
  plans: [
    {
      plan: "pro",
      monthly_credits: 500,
      prices: { month: 24, year: 228 },
      currency: "usd",
      available: { month: true, year: true },
    },
    {
      plan: "enterprise",
      monthly_credits: 2500,
      prices: { month: 99, year: 998 },
      currency: "usd",
      available: { month: true, year: false },
    },
  ],
}

const tile = (name: string) =>
  within(screen.getByRole("region", { name: `${name} plan` }))

afterEach(() => vi.unstubAllGlobals())

describe("PricingPlans (#804)", () => {
  it("shows every plan's price, credits and features to a signed-out visitor", async () => {
    const fetchMock = vi.fn(async () => Response.json(PLANS))
    vi.stubGlobal("fetch", fetchMock)
    render(<PricingPlans />)

    await screen.findByRole("region", { name: "Pro plan" })
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/billing/plans",
      expect.not.objectContaining({ headers: expect.anything() })
    )
    expect(tile("Free").getByText("10 credits / month")).toBeInTheDocument()
    expect(tile("Pro").getByText("$24.00 / month")).toBeInTheDocument()
    expect(tile("Pro").getByText("500 credits / month")).toBeInTheDocument()
    expect(tile("Pro").getByText(/Mastering/)).toBeInTheDocument()
    expect(tile("Enterprise").getByText("$99.00 / month")).toBeInTheDocument()

    expect(tile("Free").getByRole("link")).toHaveAttribute("href", "/create")
    expect(tile("Pro").getByRole("link")).toHaveAttribute(
      "href",
      "/settings/billing?interval=month"
    )
  })

  it("carries a visitor's ad tags on every way to start, so a new account still records them", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => Response.json(PLANS))
    )
    window.history.replaceState(
      null,
      "",
      "/pricing?utm_source=youtube&utm_campaign=launch&ref=x"
    )
    try {
      render(<PricingPlans />)
      await screen.findByRole("region", { name: "Pro plan" })
      expect(tile("Free").getByRole("link")).toHaveAttribute(
        "href",
        "/create?utm_source=youtube&utm_campaign=launch"
      )
      expect(tile("Pro").getByRole("link")).toHaveAttribute(
        "href",
        "/settings/billing?interval=month&utm_source=youtube&utm_campaign=launch"
      )
    } finally {
      window.history.replaceState(null, "", "/")
    }
  })

  it("keeps the prices but offers no way to pay while song making isn't live", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => Response.json({ ...PLANS, sales_paused: true }))
    )
    render(<PricingPlans />)

    expect(
      await screen.findByText(
        "Song making is coming soon. Upgrades open when it's live."
      )
    ).toBeInTheDocument()
    expect(tile("Pro").getByText("$24.00 / month")).toBeInTheDocument()
    expect(tile("Pro").queryByRole("link")).toBeNull()
    expect(tile("Enterprise").queryByRole("link")).toBeNull()
    // Signing up free still works: nobody is charged for that.
    expect(tile("Free").getByRole("link")).toHaveAttribute("href", "/create")
  })

  it("switches to annual prices and offers no button for one that can't be bought", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => Response.json(PLANS))
    )
    render(<PricingPlans />)
    await userEvent.click(await screen.findByRole("button", { name: "Annual" }))

    expect(tile("Pro").getByText("$228.00 / year")).toBeInTheDocument()
    expect(tile("Pro").getByRole("link")).toHaveAttribute(
      "href",
      "/settings/billing?interval=year"
    )
    expect(tile("Enterprise").getByText("Not available annually")).toBeVisible()
    expect(tile("Enterprise").queryByRole("link")).toBeNull()
  })

  it("keeps the Free plan and offers a retry when the paid plans can't load", async () => {
    const answers = [new Response("{}", { status: 502 }), Response.json(PLANS)]
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => answers.shift()!)
    )
    render(<PricingPlans />)

    expect(await screen.findByRole("alert")).toBeInTheDocument()
    expect(tile("Free").getByRole("link")).toBeInTheDocument()
    await userEvent.click(screen.getByRole("button", { name: "Try again" }))
    expect(
      await screen.findByRole("region", { name: "Pro plan" })
    ).toBeInTheDocument()
  })
})
