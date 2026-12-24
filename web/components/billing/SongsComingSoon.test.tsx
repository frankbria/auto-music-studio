import { render, screen, waitFor } from "@testing-library/react"
import { afterEach, describe, expect, it, vi } from "vitest"

import { SongsComingSoon } from "@/components/billing/SongsComingSoon"

const NOTICE = "Song making is coming soon. Upgrades open when it's live."

afterEach(() => vi.unstubAllGlobals())

describe("SongsComingSoon (Create's notice while sales are paused)", () => {
  it("shows the notice when the API says sales are paused", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => Response.json({ plans: [], sales_paused: true }))
    )
    render(<SongsComingSoon />)
    expect(await screen.findByRole("status")).toHaveTextContent(NOTICE)
  })

  it("shows nothing when sales are open", async () => {
    const fetchMock = vi.fn(async () =>
      Response.json({ plans: [], sales_paused: false })
    )
    vi.stubGlobal("fetch", fetchMock)
    render(<SongsComingSoon />)
    await waitFor(() => expect(fetchMock).toHaveBeenCalled())
    expect(screen.queryByRole("status")).toBeNull()
  })

  it("shows nothing if the check fails: the API still refuses on its own", async () => {
    const fetchMock = vi.fn(async () => new Response("{}", { status: 502 }))
    vi.stubGlobal("fetch", fetchMock)
    render(<SongsComingSoon />)
    await waitFor(() => expect(fetchMock).toHaveBeenCalled())
    expect(screen.queryByRole("status")).toBeNull()
  })
})
