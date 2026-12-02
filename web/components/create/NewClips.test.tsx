import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { beforeEach, describe, expect, it, vi } from "vitest"

import { NewClips } from "@/components/create/NewClips"

const dispatch = vi.fn()
vi.mock("@/contexts/player-context", () => ({
  usePlayer: () => ({ dispatch }),
}))
vi.mock("@/hooks/use-clip", () => ({
  useClip: (id: string) =>
    id === "broken"
      ? { clip: null, loading: false, error: true }
      : {
          clip: { id, title: `Song ${id}`, duration: 65 },
          loading: false,
          error: false,
        },
}))

beforeEach(() => dispatch.mockClear())

describe("NewClips (#801)", () => {
  it("plays each new clip and links to its song and the Library", async () => {
    render(<NewClips clipIds={["c1", "c2"]} />)

    expect(screen.getByRole("status")).toHaveTextContent(
      "Your 2 new clips are below and in your Library."
    )
    expect(screen.getByRole("link", { name: "Library" })).toHaveAttribute(
      "href",
      "/me"
    )
    expect(
      screen.getByRole("link", { name: "Open song: Song c2" })
    ).toHaveAttribute("href", "/song/c2")

    await userEvent.click(screen.getByRole("button", { name: "Play Song c1" }))
    expect(dispatch).toHaveBeenCalledWith({
      type: "play/track",
      track: expect.objectContaining({
        id: "c1",
        audioUrl: "/api/clips/c1/stream",
      }),
    })
  })

  it("is not hidden at any width", () => {
    render(<NewClips clipIds={["c1"]} />)
    const play = screen.getByRole("button", { name: "Play Song c1" })
    for (let el: HTMLElement | null = play; el; el = el.parentElement) {
      expect(el).not.toHaveClass("hidden")
    }
  })

  it("keeps the song link when a clip fails to load, and points at the Library with none", () => {
    const { rerender } = render(<NewClips clipIds={["broken"]} />)
    expect(
      screen.getByRole("link", { name: "Open song: Untitled clip" })
    ).toHaveAttribute("href", "/song/broken")
    expect(screen.queryByRole("button")).toBeNull()

    rerender(<NewClips clipIds={[]} />)
    expect(screen.getByRole("status")).toHaveTextContent(
      "Your new clips are in your Library."
    )
  })
})
