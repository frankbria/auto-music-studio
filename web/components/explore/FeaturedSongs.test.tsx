import { render, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { afterEach, describe, expect, it, vi } from "vitest"

import { FeaturedSongs } from "@/components/explore/FeaturedSongs"
import { makeClip } from "@/test/clip-factory"
import { clipRequests, discoverPage } from "@/test/discover-api"

const dispatch = vi.fn()
vi.mock("@/contexts/player-context", () => ({
  usePlayer: () => ({ dispatch }),
}))

afterEach(() => {
  vi.clearAllMocks()
  vi.unstubAllGlobals()
})

function stub(answer: () => Promise<Response>) {
  const fetchMock = vi.fn(answer)
  vi.stubGlobal("fetch", fetchMock)
  return fetchMock
}

describe("FeaturedSongs (#802)", () => {
  it("plays staff picks in the playbar, each with its published prompt", async () => {
    const fetchMock = stub(async () =>
      discoverPage([
        makeClip({ id: "a", title: "Dusk", staff_pick_prompt: "surf rock" }),
        makeClip({ id: "b", title: "Rain", style_tags: ["lofi", "piano"] }),
        makeClip({ id: "c", title: "Loud", content_warning: true }),
      ])
    )
    render(<FeaturedSongs />)

    await userEvent.click(
      await screen.findByRole("button", { name: "Play Dusk" })
    )
    expect(dispatch).toHaveBeenCalledWith({
      type: "play/track",
      track: expect.objectContaining({ id: "a" }),
    })
    expect(screen.getByText(/surf rock/)).toBeInTheDocument()
    expect(screen.getByText("lofi, piano")).toBeInTheDocument()
    expect(screen.getByRole("link", { name: "Rain" })).toHaveAttribute(
      "href",
      "/song/b"
    )
    expect(screen.queryByText("Loud")).toBeNull()
    expect(clipRequests(fetchMock)).toEqual([
      { sort: "staff_picks", limit: "4" },
    ])
  })

  it.each([
    ["there are no picks", async () => discoverPage([])],
    ["the read fails", async () => new Response("{}", { status: 502 })],
  ])("renders nothing when %s", async (_why, answer) => {
    const fetchMock = stub(answer)
    const { container } = render(<FeaturedSongs />)
    await waitFor(() => expect(fetchMock).toHaveBeenCalled())
    expect(container).toBeEmptyDOMElement()
  })
})
