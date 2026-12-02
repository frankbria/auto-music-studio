import { act, render, screen, waitFor, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { afterEach, describe, expect, it, vi } from "vitest"

import ExplorePage from "@/app/explore/page"
import { makeClip } from "@/test/clip-factory"
import { clipRequests, discoverPage } from "@/test/discover-api"

afterEach(() => {
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

type Responder = () => Response

/** Answer each discovery read by its sort; a sort with a queue answers in order, then repeats its last answer. */
function stubBySort(answers: Partial<Record<string, Responder[]>> = {}) {
  const fetchMock = vi.fn(async (url: string) => {
    const sort = new URL(url, "http://localhost").searchParams.get("sort") ?? ""
    const queue = answers[sort]
    if (!queue?.length) return discoverPage([])
    return (queue.length > 1 ? queue.shift()! : queue[0])()
  })
  vi.stubGlobal("fetch", fetchMock)
  return fetchMock
}

function section(title: string): HTMLElement {
  return screen
    .getByRole("heading", { level: 2, name: title })
    .closest("section")!
}

describe("ExplorePage", () => {
  const oneEach = () => [() => discoverPage([makeClip()])]

  it("shows Trending, Genre Channels, Staff Picks, New Releases and Charts, in that order (AC1, #656)", async () => {
    stubBySort({
      trending_7d: oneEach(),
      staff_picks: oneEach(),
      newest: oneEach(),
      popular: oneEach(),
    })
    render(<ExplorePage />)
    await waitFor(() =>
      expect(screen.getAllByTestId("explore-clip-card")).toHaveLength(4)
    )
    expect(
      screen.getAllByRole("heading", { level: 2 }).map((h) => h.textContent)
    ).toEqual([
      "Trending",
      "Genre Channels",
      "Staff Picks",
      "New Releases",
      "Charts",
    ])
  })

  it("leaves out the rows with no songs and says what comes next when there are none at all (#802)", async () => {
    const fetchMock = stubBySort()
    render(<ExplorePage />)
    expect(
      await screen.findByText(/the first songs are on their way/i)
    ).toBeInTheDocument()
    await waitFor(() =>
      expect(
        screen.getAllByRole("heading", { level: 2 }).map((h) => h.textContent)
      ).toEqual(["Genre Channels", "New Releases"])
    )
    expect(
      clipRequests(fetchMock)
        .map((query) => query.sort)
        .sort()
    ).toEqual(["newest", "popular", "staff_picks", "trending_7d"])
  })

  it("genre tiles link to genre-filtered search views (AC3)", async () => {
    stubBySort()
    render(<ExplorePage />)
    const tiles = screen.getAllByTestId("genre-tile")
    expect(tiles[0]).toHaveAttribute("href", "/search?style=rock")
    expect(
      tiles.every((t) => t.getAttribute("href")?.startsWith("/search?style="))
    ).toBe(true)
    await screen.findByText(/the first songs are on their way/i)
  })

  it("loads the newest public clips into New Releases, each linking to its song (AC5)", async () => {
    stubBySort({
      newest: [
        () =>
          discoverPage([
            makeClip({ id: "n1", title: "Fresh" }),
            makeClip({ id: "n2" }),
          ]),
      ],
    })
    render(<ExplorePage />)
    expect(screen.getByText("Loading new releases…")).toBeInTheDocument()

    const cards = await within(section("New Releases")).findAllByTestId(
      "explore-clip-card"
    )
    expect(cards.map((c) => c.getAttribute("href"))).toEqual([
      "/song/n1",
      "/song/n2",
    ])
  })

  it("numbers the Charts by position (#656)", async () => {
    stubBySort({
      popular: [
        () =>
          discoverPage([
            makeClip({ id: "top", play_count: 90 }),
            makeClip({ id: "next", play_count: 40 }),
          ]),
      ],
    })
    render(<ExplorePage />)
    const charts = section("Charts")
    await within(charts).findAllByTestId("explore-clip-card")
    expect(
      within(charts)
        .getAllByTestId("clip-rank")
        .map((rank) => rank.textContent)
    ).toEqual(["1", "2"])
    expect(
      within(section("New Releases")).queryByTestId("clip-rank")
    ).toBeNull()
  })

  it("switches Trending between 7d and 24h, and keeps the toggle on an empty day (AC2, #656, #802)", async () => {
    stubBySort({
      trending_7d: [() => discoverPage([makeClip({ id: "this-week" })])],
    })
    render(<ExplorePage />)
    const trending = () => section("Trending")
    expect(
      (await within(trending()).findAllByTestId("explore-clip-card"))[0]
    ).toHaveAttribute("href", "/song/this-week")

    await userEvent.click(
      within(trending()).getByRole("button", { name: "24h" })
    )

    expect(
      await within(trending()).findByText(
        "Nothing trending in the last 24 hours."
      )
    ).toBeInTheDocument()
    expect(
      within(trending()).getByRole("button", { name: "24h" })
    ).toHaveAttribute("aria-pressed", "true")

    await userEvent.click(
      within(trending()).getByRole("button", { name: "7d" })
    )
    expect(
      await within(trending()).findAllByTestId("explore-clip-card")
    ).toHaveLength(1)
  })

  it("retries a row that failed while offline when the connection is back (#339)", async () => {
    stubBySort({
      newest: [
        () => new Response("{}", { status: 502 }),
        () => discoverPage([makeClip({ id: "n1" })]),
      ],
    })
    render(<ExplorePage />)
    // Every row loads at once here, which a busy CI runner can take past the default 1 s.
    const slow = { timeout: 5000 }
    await within(section("New Releases")).findByRole("alert", {}, slow)

    act(() => {
      window.dispatchEvent(new Event("online"))
    })

    expect(
      await within(section("New Releases")).findAllByTestId(
        "explore-clip-card",
        {},
        slow
      )
    ).toHaveLength(1)
    // The test needs room for both waits above; the 5 s default is no more than one of them.
  }, 15000)

  it("shows an error with a retry that refetches", async () => {
    stubBySort({
      newest: [
        () => new Response("{}", { status: 502 }),
        () => discoverPage([makeClip({ id: "n1" })]),
      ],
    })
    render(<ExplorePage />)
    expect(
      await within(section("New Releases")).findByRole("alert")
    ).toHaveTextContent("Couldn't load new releases.")

    await userEvent.click(
      within(section("New Releases")).getByRole("button", { name: "Retry" })
    )
    expect(
      await within(section("New Releases")).findAllByTestId("explore-clip-card")
    ).toHaveLength(1)
  })
})
