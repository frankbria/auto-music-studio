import { act, render, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { afterEach, describe, expect, it, vi } from "vitest"

import { StaffPickControl } from "@/components/song/StaffPickControl"
import { SIGNED_IN, SignedIn } from "@/test/signed-in"

afterEach(() => {
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

const engagement = (
  staffPickedAt: string | null,
  prompt: string | null = null
) =>
  new Response(
    JSON.stringify({
      play_count: 12,
      like_count: 4,
      share_count: 2,
      staff_picked_at: staffPickedAt,
      staff_pick_prompt: prompt,
    })
  )

function renderControl() {
  return render(
    <SignedIn>
      <StaffPickControl clipId="c1" />
    </SignedIn>
  )
}

describe("StaffPickControl (#656)", () => {
  it("shows every count, shares included, and picks the song", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(engagement(null))
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({ staff_picked_at: "2026-11-02T00:00:00Z" })
        )
      )
    vi.stubGlobal("fetch", fetchMock)
    renderControl()

    expect(
      await screen.findByText(/12 plays · 4 likes · 2 shares/)
    ).toBeInTheDocument()
    await userEvent.click(
      screen.getByRole("button", { name: "Make staff pick" })
    )

    expect(
      await screen.findByRole("button", { name: "Staff pick" })
    ).toHaveAttribute("aria-pressed", "true")
    expect(fetchMock.mock.calls[1][0]).toBe("/api/admin/clips/c1/staff-pick")
    expect(fetchMock.mock.calls[1][1].method).toBe("PUT")
    expect(fetchMock.mock.calls[1][1].headers.authorization).toBe("Bearer tok")
  })

  it("starts from the admin's own prompt and publishes what they leave in it (#802)", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(engagement(null, "surf rock"))
      .mockImplementation(
        async () =>
          new Response(
            JSON.stringify({ staff_picked_at: "2026-11-02T00:00:00Z" })
          )
      )
    vi.stubGlobal("fetch", fetchMock)
    renderControl()
    const prompt = await screen.findByLabelText(/prompt to show/i)
    expect(prompt).toHaveValue("surf rock")
    expect(screen.queryByRole("button", { name: "Save prompt" })).toBeNull()

    await userEvent.type(prompt, " at dusk")
    await userEvent.click(
      screen.getByRole("button", { name: "Make staff pick" })
    )
    expect(JSON.parse(fetchMock.mock.calls[1][1].body)).toEqual({
      prompt: "surf rock at dusk",
    })

    await userEvent.type(prompt, "!")
    await userEvent.click(
      await screen.findByRole("button", { name: "Save prompt" })
    )
    expect(fetchMock.mock.calls[2][1].method).toBe("PUT")
    expect(JSON.parse(fetchMock.mock.calls[2][1].body)).toEqual({
      prompt: "surf rock at dusk!",
    })
  })

  it("keeps what the admin is typing when the session renews itself (#802)", async () => {
    const fetchMock = vi.fn(async () => engagement(null, "surf rock"))
    vi.stubGlobal("fetch", fetchMock)
    const { rerender } = renderControl()
    const prompt = await screen.findByLabelText(/prompt to show/i)
    await userEvent.type(prompt, " at dusk")

    rerender(
      <SignedIn value={{ ...SIGNED_IN, accessToken: "renewed" }}>
        <StaffPickControl clipId="c1" />
      </SignedIn>
    )
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2))
    await act(async () => {})

    expect(prompt).toHaveValue("surf rock at dusk")
  })

  it("ignores a slow reload that started before a save (#802)", async () => {
    let finishReload: (reload: Response) => void = () => {}
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(engagement(null, "surf rock"))
      .mockReturnValueOnce(
        new Promise<Response>((resolve) => (finishReload = resolve))
      )
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({ staff_picked_at: "2026-11-02T00:00:00Z" })
        )
      )
    vi.stubGlobal("fetch", fetchMock)
    const { rerender } = renderControl()
    await userEvent.type(
      await screen.findByLabelText(/prompt to show/i),
      " at dusk"
    )
    rerender(
      <SignedIn value={{ ...SIGNED_IN, accessToken: "renewed" }}>
        <StaffPickControl clipId="c1" />
      </SignedIn>
    )
    await userEvent.click(
      screen.getByRole("button", { name: "Make staff pick" })
    )
    await screen.findByRole("button", { name: "Staff pick" })

    await act(async () => finishReload(engagement(null, "surf rock")))

    expect(screen.getByRole("button", { name: "Staff pick" })).toBeVisible()
    expect(screen.getByLabelText(/prompt to show/i)).toHaveValue(
      "surf rock at dusk"
    )
  })

  it("keeps the pick as it was and says so when saving fails", async () => {
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValueOnce(engagement("2026-11-01T00:00:00Z"))
        .mockResolvedValueOnce(new Response("{}", { status: 503 }))
    )
    renderControl()

    await userEvent.click(
      await screen.findByRole("button", { name: "Staff pick" })
    )

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Couldn't update the staff pick."
    )
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Staff pick" })).toBeEnabled()
    )
  })

  it("renders nothing when the counts can't be read for a non-admin", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValue(new Response("{}", { status: 403 }))
    vi.stubGlobal("fetch", fetchMock)
    const { container } = renderControl()

    await waitFor(() => expect(fetchMock).toHaveBeenCalled())
    expect(
      container.querySelector("[data-slot=staff-pick-control] button")
    ).toBeNull()
  })
})
