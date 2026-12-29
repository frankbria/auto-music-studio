import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { afterEach, describe, expect, it, vi } from "vitest"

import { SignupSourcesReport } from "@/components/admin/SignupSourcesReport"

afterEach(() => vi.unstubAllGlobals())

function backend(rows: unknown[]) {
  const fetchMock = vi.fn(
    async () =>
      new Response(JSON.stringify({ days: 30, rows }), { status: 200 })
  )
  vi.stubGlobal("fetch", fetchMock)
  return fetchMock
}

describe("SignupSourcesReport", () => {
  it("shows each source with its sign-ups, songs and payments", async () => {
    backend([
      {
        source: "youtube",
        medium: "paid",
        campaign: "launch-dec",
        signups: 4,
        made_a_song: 3,
        paid: 1,
      },
      {
        source: "direct",
        medium: null,
        campaign: null,
        signups: 2,
        made_a_song: 0,
        paid: 0,
      },
    ])
    render(<SignupSourcesReport token="t" />)

    const row = (await screen.findByText("youtube")).closest("tr")!
    expect(row).toHaveTextContent("launch-dec")
    expect(row).toHaveTextContent("3 (75%)")
    expect(row).toHaveTextContent("1 (25%)")
    expect(screen.getByText("direct").closest("tr")).toHaveTextContent("0 (0%)")
  })

  it("loads another period on request", async () => {
    const fetchMock = backend([])
    render(<SignupSourcesReport token="t" />)
    expect(
      await screen.findByText("No accounts were opened in this period.")
    ).toBeInTheDocument()

    await userEvent
      .setup()
      .click(screen.getByRole("button", { name: "90 days" }))

    expect(fetchMock).toHaveBeenLastCalledWith(
      "/api/admin/reports/signup-sources?days=90",
      expect.objectContaining({
        headers: expect.objectContaining({ authorization: "Bearer t" }),
      })
    )
  })

  it("says so when the report can't load", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response("{}", { status: 403 }))
    )
    render(<SignupSourcesReport token="t" />)
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Couldn't load the report."
    )
  })
})
