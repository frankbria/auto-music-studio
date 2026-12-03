import { render, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { act } from "react"
import { afterEach, describe, expect, it, vi } from "vitest"

import { ProNotice } from "@/components/upgrade/ProNotice"
import { SignedIn } from "@/test/signed-in"

afterEach(() => vi.unstubAllGlobals())

function renderNotice(tier: string) {
  const fetchMock = vi.fn(
    async () => new Response(JSON.stringify({ subscription_tier: tier }))
  )
  vi.stubGlobal("fetch", fetchMock)
  render(
    <SignedIn>
      <ProNotice capability="mastering">Mastering needs Pro.</ProNotice>
    </SignedIn>
  )
  return fetchMock
}

describe("ProNotice (#809)", () => {
  it("tells a free user what is locked, and opens the upgrade prompt", async () => {
    renderNotice("free")
    expect(await screen.findByRole("note")).toHaveTextContent(
      "Mastering needs Pro."
    )

    await userEvent.click(
      screen.getByRole("button", { name: "See what Pro adds" })
    )

    expect(await screen.findByTestId("upgrade-modal")).toHaveTextContent(
      "Mastering is a Pro feature"
    )
  })

  it.each(["pro", "enterprise"])(
    "stays out of a %s user's way",
    async (tier) => {
      const fetchMock = renderNotice(tier)
      expect(screen.queryByRole("note")).toBeNull() // nor while the plan is unknown
      await waitFor(() => expect(fetchMock).toHaveBeenCalled())
      await act(async () => {})
      expect(screen.queryByRole("note")).toBeNull()
    }
  )
})
