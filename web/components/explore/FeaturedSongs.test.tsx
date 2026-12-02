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
    const pick = (id: string) =>
      makeClip({ id, title: `Song ${id}`, staff_pick_prompt: `prompt ${id}` })
    const fetchMock = stub(async () =>
      discoverPage([
        // Neither may use up one of the four places.
        makeClip({ id: "x", title: "No prompt" }),
        { ...pick("y"), title: "Loud", content_warning: true },
        ...["a", "b", "c", "d", "e"].map(pick),
      ])
    )
    render(<FeaturedSongs />)

    await userEvent.click(
      await screen.findByRole("button", { name: "Play Song a" })
    )
    expect(dispatch).toHaveBeenCalledWith({
      type: "play/track",
      track: expect.objectContaining({ id: "a" }),
    })
    expect(screen.getByText(/prompt a/)).toBeInTheDocument()
    expect(
      screen.getAllByRole("link").map((link) => link.getAttribute("href"))
    ).toEqual(["/song/a", "/song/b", "/song/c", "/song/d"])
    expect(clipRequests(fetchMock)).toEqual([
      { sort: "staff_picks", limit: "50" },
    ])
  })

  it.each([
    ["there are no picks", async () => discoverPage([])],
    ["no pick has a prompt", async () => discoverPage([makeClip()])],
    ["the read fails", async () => new Response("{}", { status: 502 })],
  ])("renders nothing when %s", async (_why, answer) => {
    const fetchMock = stub(answer)
    const { container } = render(<FeaturedSongs />)
    await waitFor(() => expect(fetchMock).toHaveBeenCalled())
    expect(container).toBeEmptyDOMElement()
  })
})
