import { fireEvent, render, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { afterEach, describe, expect, it, vi } from "vitest"
import type { ReactNode } from "react"

import { SongActionsMenu } from "@/components/song/SongActionsMenu"
import { ClipCard, type ClipCardProps } from "@/components/workspace/ClipCard"
import { AuthContext } from "@/contexts/auth-context"
import { PlayerProvider, usePlayer } from "@/contexts/player-context"
import { parseClipDragData, readDragTrackType } from "@/lib/clip-drag"
import { setComingSoonForTests } from "@/lib/coming-soon"
import type { Clip } from "@/lib/workspace-clips"

// The ⋯ menu now dispatches through useSongActions (US-17.5): navigation uses the
// router, downloads call downloadClipAudio, delete hits the DELETE proxy. Capture
// the router push and stub the download so those effects are observable/inert.
const push = vi.fn()
// US-26.2: useSongActions now reads the tier, which would otherwise fetch
// /api/users/me and land ahead of the call each test asserts on. Pro by default —
// these cases are about the card, not the gate; the free-tier case sets it.
const tier = vi.hoisted(() => ({ isFreeTier: false }))
vi.mock("@/hooks/use-subscription-tier", () => ({
  useSubscriptionTier: () => ({
    tier: tier.isFreeTier ? "free" : "pro",
    isFreeTier: tier.isFreeTier,
    isLoading: false,
  }),
}))

vi.mock("next/navigation", () => ({ useRouter: () => ({ push }) }))

const downloadClipAudio = vi.fn<(...args: unknown[]) => Promise<boolean>>(() =>
  Promise.resolve(true)
)
vi.mock("@/lib/clips", async (importActual) => ({
  ...(await importActual<typeof import("@/lib/clips")>()),
  downloadClipAudio: (...args: unknown[]) => downloadClipAudio(...args),
}))

const authValue = {
  user: { id: "u1", email: "a@b.co" },
  accessToken: "tok",
  isAuthenticated: true,
  isLoading: false,
  login: vi.fn(),
  completeLogin: vi.fn(),
  logout: vi.fn(),
}

/** Auth + player context every card needs now that the menu is wired. */
function AllProviders({ children }: { children: ReactNode }) {
  return (
    <AuthContext.Provider value={authValue}>
      <PlayerProvider>{children}</PlayerProvider>
    </AuthContext.Provider>
  )
}

function clip(overrides: Partial<Clip> = {}): Clip {
  return {
    id: "c1",
    workspace_id: "w1",
    title: "Midnight",
    format: "wav",
    duration: 95,
    bpm: 120,
    key: "C",
    style_tags: ["lofi", "chill"],
    lyrics: null,
    vocal_language: null,
    model: null,
    seed: null,
    inference_steps: null,
    parent_clip_ids: [],
    generation_mode: "generate",
    is_public: false,
    created_at: "2026-01-01T00:00:00Z",
    ...overrides,
  }
}

/** Surfaces the global player's current track so play wiring is observable. */
function PlayerProbe() {
  const { state } = usePlayer()
  return (
    <>
      <div data-testid="current-track">{state.current?.id ?? "none"}</div>
      <div data-testid="current-title">{state.current?.title ?? "none"}</div>
    </>
  )
}

function renderCard(props: Partial<ClipCardProps> = {}) {
  return render(
    <AllProviders>
      <ClipCard clip={clip()} {...props} />
      <PlayerProbe />
    </AllProviders>
  )
}

afterEach(() => {
  vi.unstubAllGlobals()
})

describe("ClipCard", () => {
  it("renders title, duration, and style tags", () => {
    renderCard()
    expect(screen.getByText("Midnight")).toBeInTheDocument()
    expect(screen.getByText("1:35")).toBeInTheDocument()
    expect(screen.getByText("lofi, chill")).toBeInTheDocument()
  })

  it("links the title to the song page, where every edit lives", () => {
    renderCard()
    expect(screen.getByRole("link", { name: "Midnight" })).toHaveAttribute(
      "href",
      "/song/c1"
    )
  })

  it("keeps renaming on its own button beside the title link", async () => {
    renderCard()
    await userEvent.click(
      screen.getByRole("button", { name: "Edit title: Midnight" })
    )
    expect(screen.getByRole("textbox", { name: /title/i })).toHaveValue(
      "Midnight"
    )
    expect(
      screen.queryByRole("link", { name: "Midnight" })
    ).not.toBeInTheDocument()
  })

  it("falls back to a placeholder title for untitled clips", () => {
    render(
      <AllProviders>
        <ClipCard clip={clip({ title: null })} />
      </AllProviders>
    )
    expect(screen.getByText("Untitled clip")).toBeInTheDocument()
  })

  it("renders version and metadata badges from model/generation_mode", () => {
    render(
      <AllProviders>
        <ClipCard
          clip={clip({ model: "ace-step-v1", generation_mode: "extend" })}
        />
      </AllProviders>
    )
    expect(screen.getByText("XL")).toBeInTheDocument()
    expect(screen.getByText("Extend")).toBeInTheDocument()
  })

  it("sends the clip to the global player when Play is clicked", async () => {
    renderCard()
    expect(screen.getByTestId("current-track")).toHaveTextContent("none")
    await userEvent.click(screen.getByRole("button", { name: /play/i }))
    expect(screen.getByTestId("current-track")).toHaveTextContent("c1")
  })

  it("sends the optimistic title to the player after a rename", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response("{}"))
    )
    const onTitleChange = vi.fn()
    renderCard({ onTitleChange })
    await userEvent.click(screen.getByRole("button", { name: /edit title/i }))
    const input = screen.getByRole("textbox", { name: /title/i })
    await userEvent.clear(input)
    await userEvent.type(input, "New Name{Enter}")
    await userEvent.click(screen.getByRole("button", { name: /play/i }))
    expect(screen.getByTestId("current-title")).toHaveTextContent("New Name")
  })

  it("saves an inline title edit on Enter", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response("{}"))
    )
    const onTitleChange = vi.fn()
    renderCard({ onTitleChange })
    await userEvent.click(screen.getByRole("button", { name: /edit title/i }))
    const input = screen.getByRole("textbox", { name: /title/i })
    await userEvent.clear(input)
    await userEvent.type(input, "New Name{Enter}")
    expect(onTitleChange).toHaveBeenCalledWith("c1", "New Name")
    expect(screen.getByText("New Name")).toBeInTheDocument()
  })

  it("persists a rename through the PATCH proxy with no parent handler (#736)", async () => {
    const fetchMock = vi.fn(async () => new Response("{}"))
    vi.stubGlobal("fetch", fetchMock)
    renderCard()
    await userEvent.click(screen.getByRole("button", { name: /edit title/i }))
    const input = screen.getByRole("textbox", { name: /title/i })
    await userEvent.clear(input)
    await userEvent.type(input, "New Name{Enter}")

    expect(fetchMock).toHaveBeenCalledWith(
      "/api/clips/c1",
      expect.objectContaining({
        method: "PATCH",
        body: JSON.stringify({ title: "New Name" }),
      })
    )
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1))
    expect(screen.getByText("New Name")).toBeInTheDocument()
    expect(screen.queryByRole("alert")).not.toBeInTheDocument()
  })

  it("restores the old title and shows the server's reason when a rename is refused (#736)", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async () =>
          new Response(
            JSON.stringify({ detail: "That title isn't allowed." }),
            { status: 422 }
          )
      )
    )
    renderCard()
    await userEvent.click(screen.getByRole("button", { name: /edit title/i }))
    const input = screen.getByRole("textbox", { name: /title/i })
    await userEvent.clear(input)
    await userEvent.type(input, "Bad Name{Enter}")

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "That title isn't allowed."
    )
    expect(screen.getByText("Midnight")).toBeInTheDocument()
    expect(screen.queryByText("Bad Name")).not.toBeInTheDocument()
  })

  async function renameTwice() {
    for (const name of ["First Name", "Second Name"]) {
      await userEvent.click(screen.getByRole("button", { name: /edit title/i }))
      const input = screen.getByRole("textbox", { name: /title/i })
      await userEvent.clear(input)
      await userEvent.type(input, `${name}{Enter}`)
    }
  }

  const refused = () =>
    new Response(JSON.stringify({ detail: "Refused." }), { status: 422 })

  it("sends a second rename only after the first finishes (#736)", async () => {
    let finishFirst: (response: Response) => void = () => {}
    const fetchMock = vi
      .fn()
      .mockImplementationOnce(
        () => new Promise<Response>((resolve) => (finishFirst = resolve))
      )
      .mockImplementationOnce(async () => new Response("{}", { status: 200 }))
    vi.stubGlobal("fetch", fetchMock)
    renderCard()
    await renameTwice()
    expect(fetchMock).toHaveBeenCalledTimes(1)

    finishFirst(refused())

    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2))
    expect(JSON.parse(fetchMock.mock.calls[1][1].body)).toEqual({
      title: "Second Name",
    })
    await waitFor(() =>
      expect(screen.getByText("Second Name")).toBeInTheDocument()
    )
    expect(screen.queryByRole("alert")).not.toBeInTheDocument()
  })

  it("restores the last saved title when every pending rename fails (#736)", async () => {
    let finishFirst: (response: Response) => void = () => {}
    const fetchMock = vi
      .fn()
      .mockImplementationOnce(
        () => new Promise<Response>((resolve) => (finishFirst = resolve))
      )
      .mockImplementationOnce(async () => refused())
    vi.stubGlobal("fetch", fetchMock)
    renderCard()
    await renameTwice()

    finishFirst(refused())

    expect(await screen.findByRole("alert")).toHaveTextContent("Refused.")
    expect(screen.getByText("Midnight")).toBeInTheDocument()
    expect(screen.queryByText("First Name")).not.toBeInTheDocument()
  })

  it("rolls back to a rename that saved, not past it (#736)", async () => {
    const fetchMock = vi
      .fn()
      .mockImplementationOnce(async () => new Response("{}", { status: 200 }))
      .mockImplementationOnce(async () => refused())
    vi.stubGlobal("fetch", fetchMock)
    renderCard()
    await renameTwice()

    expect(await screen.findByRole("alert")).toHaveTextContent("Refused.")
    expect(screen.getByText("First Name")).toBeInTheDocument()
  })

  it("restores the old title when the rename can't reach the server (#736)", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        throw new TypeError("offline")
      })
    )
    renderCard()
    await userEvent.click(screen.getByRole("button", { name: /edit title/i }))
    const input = screen.getByRole("textbox", { name: /title/i })
    await userEvent.clear(input)
    await userEvent.type(input, "New Name{Enter}")

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Couldn't reach the server"
    )
    expect(screen.getByText("Midnight")).toBeInTheDocument()
  })

  it("reverts an inline title edit on Escape", async () => {
    const onTitleChange = vi.fn()
    renderCard({ onTitleChange })
    await userEvent.click(screen.getByRole("button", { name: /edit title/i }))
    const input = screen.getByRole("textbox", { name: /title/i })
    await userEvent.clear(input)
    await userEvent.type(input, "Throwaway{Escape}")
    expect(onTitleChange).not.toHaveBeenCalled()
    expect(screen.getByText("Midnight")).toBeInTheDocument()
  })

  it("likes on the server for a signed-in user (#656)", async () => {
    const fetchMock = vi.fn(
      async () =>
        new Response(JSON.stringify({ liked: true, like_count: 1 }), {
          status: 200,
        })
    )
    vi.stubGlobal("fetch", fetchMock)
    try {
      renderCard()
      const like = screen.getByRole("button", { name: "Like" })
      expect(like).toHaveAttribute("aria-pressed", "false")
      await userEvent.click(like)
      expect(screen.getByRole("button", { name: "Unlike" })).toHaveAttribute(
        "aria-pressed",
        "true"
      )
      expect(fetchMock).toHaveBeenCalledWith(
        "/api/clips/c1/like",
        expect.objectContaining({ method: "PUT" })
      )
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it("puts the heart back when the like doesn't save (#656)", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response("{}", { status: 503 }))
    )
    try {
      renderCard()
      await userEvent.click(screen.getByRole("button", { name: "Like" }))
      await waitFor(() =>
        expect(screen.getByRole("button", { name: "Like" })).toHaveAttribute(
          "aria-pressed",
          "false"
        )
      )
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it("fires dislike and share callbacks", async () => {
    const onDislike = vi.fn()
    const onShare = vi.fn()
    renderCard({ onDislike, onShare })
    await userEvent.click(screen.getByRole("button", { name: /dislike/i }))
    await userEvent.click(screen.getByRole("button", { name: /share/i }))
    expect(onDislike).toHaveBeenCalledWith("c1")
    expect(onShare).toHaveBeenCalledWith("c1")
  })

  it("shows the current visibility as a badge", () => {
    renderCard()
    expect(screen.getByText("Private")).toBeInTheDocument()
  })

  it("changes visibility to public for a ready clip, persisting via the PATCH proxy", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ id: "c1", visibility: "public" }), {
        status: 200,
      })
    )
    vi.stubGlobal("fetch", fetchMock)
    const onVisibilityChange = vi.fn()
    renderCard({ onVisibilityChange })

    await userEvent.click(
      screen.getByRole("button", { name: "Visibility: Private" })
    )
    await userEvent.click(screen.getByRole("menuitemradio", { name: "Public" }))

    expect(onVisibilityChange).toHaveBeenCalledWith("c1", "public")
    await waitFor(() => expect(screen.getByText("Public")).toBeInTheDocument())
    const [url, opts] = fetchMock.mock.calls[0]
    expect(url).toBe("/api/clips/c1")
    expect(opts.method).toBe("PATCH")
    expect(JSON.parse(opts.body as string)).toEqual({
      visibility: "public",
    })
    vi.unstubAllGlobals()
  })

  it("publishes straight after renaming an untitled clip, without the guard asking for a title (#750)", async () => {
    const fetchMock = vi.fn(async (_url: string, init?: RequestInit) => {
      const body = JSON.parse(String(init?.body ?? "{}"))
      return new Response(JSON.stringify({ id: "c1", ...body }), {
        status: 200,
      })
    })
    vi.stubGlobal("fetch", fetchMock)
    render(
      <AllProviders>
        <ClipCard clip={clip({ title: null, style_tags: ["synthwave"] })} />
      </AllProviders>
    )

    await userEvent.click(screen.getByRole("button", { name: /edit title/i }))
    await userEvent.type(
      screen.getByRole("textbox", { name: /title/i }),
      "Night Drive{Enter}"
    )
    await userEvent.click(
      screen.getByRole("button", { name: "Visibility: Private" })
    )
    await userEvent.click(screen.getByRole("menuitemradio", { name: "Public" }))

    await waitFor(() => expect(screen.getByText("Public")).toBeInTheDocument())
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument()
    const bodies = fetchMock.mock.calls.map(([, init]) =>
      JSON.parse(String(init?.body))
    )
    expect(bodies).toEqual([{ title: "Night Drive" }, { visibility: "public" }])
    vi.unstubAllGlobals()
  })

  it("changes visibility to unlisted without a guard, even on an incomplete clip", async () => {
    const fetchMock = vi.fn(() =>
      Promise.resolve(
        new Response(JSON.stringify({ id: "c1", visibility: "unlisted" }), {
          status: 200,
        })
      )
    )
    vi.stubGlobal("fetch", fetchMock)
    render(
      <AllProviders>
        <ClipCard clip={clip({ title: null, style_tags: [] })} />
      </AllProviders>
    )

    await userEvent.click(
      screen.getByRole("button", { name: "Visibility: Private" })
    )
    await userEvent.click(
      screen.getByRole("menuitemradio", { name: "Unlisted" })
    )

    await waitFor(() =>
      expect(screen.getByText("Unlisted")).toBeInTheDocument()
    )
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument()
    expect(fetchMock).toHaveBeenCalled()
    vi.unstubAllGlobals()
  })

  it("prompts instead of publishing an incomplete clip, without a PATCH", async () => {
    const fetchMock = vi.fn()
    vi.stubGlobal("fetch", fetchMock)
    render(
      <AllProviders>
        <ClipCard clip={clip({ style_tags: [] })} />
      </AllProviders>
    )
    await userEvent.click(
      screen.getByRole("button", { name: "Visibility: Private" })
    )
    await userEvent.click(screen.getByRole("menuitemradio", { name: "Public" }))

    expect(await screen.findByRole("dialog")).toHaveTextContent(
      /before publishing/i
    )
    expect(fetchMock).not.toHaveBeenCalled()
    vi.unstubAllGlobals()
  })

  it("persists dislike via the player store", async () => {
    renderCard()
    const dislike = screen.getByRole("button", { name: /dislike/i })
    expect(dislike).toHaveAttribute("aria-pressed", "false")
    await userEvent.click(dislike)
    expect(dislike).toHaveAttribute("aria-pressed", "true")
  })

  it("opens the share modal with a copyable link", async () => {
    renderCard()
    await userEvent.click(screen.getByRole("button", { name: /share/i }))
    const dialog = await screen.findByRole("dialog")
    expect(dialog).toHaveTextContent(/share/i)
    expect(screen.getByLabelText("Share link")).toBeInTheDocument()
  })

  it("shows Get Full Song only for clips under 60s", async () => {
    const onGetFullSong = vi.fn()
    const { unmount } = render(
      <AllProviders>
        <ClipCard clip={clip({ duration: 30 })} onGetFullSong={onGetFullSong} />
      </AllProviders>
    )
    await userEvent.click(
      screen.getByRole("button", { name: /get full song/i })
    )
    expect(onGetFullSong).toHaveBeenCalledWith("c1")
    unmount()

    render(
      <AllProviders>
        <ClipCard
          clip={clip({ duration: 120 })}
          onGetFullSong={onGetFullSong}
        />
      </AllProviders>
    )
    expect(
      screen.queryByRole("button", { name: /get full song/i })
    ).not.toBeInTheDocument()
  })

  it("shows Get Full Song as coming soon, and does nothing on click", async () => {
    setComingSoonForTests(true)
    const onGetFullSong = vi.fn()
    render(
      <AllProviders>
        <ClipCard clip={clip({ duration: 30 })} onGetFullSong={onGetFullSong} />
      </AllProviders>
    )
    const button = screen.getByRole("button", { name: /get full song/i })
    expect(button).toBeDisabled()
    expect(button).toHaveTextContent("Coming soon")
    await userEvent.click(button)
    expect(onGetFullSong).not.toHaveBeenCalled()
  })

  it("hides Get Full Song when the caller can't handle it (#616)", () => {
    render(
      <AllProviders>
        <ClipCard clip={clip({ duration: 30 })} />
      </AllProviders>
    )
    expect(
      screen.queryByRole("button", { name: /get full song/i })
    ).not.toBeInTheDocument()
  })

  it("renders all spec 9.2 actions in the more-options menu", async () => {
    renderCard()
    await userEvent.click(screen.getByRole("button", { name: /more options/i }))
    const menu = screen.getByRole("menu")
    for (const label of [
      "Open in Studio",
      "Open in Editor",
      "Cover",
      "Extend",
      "Mashup",
      "Sample from Song",
      "Use as Inspiration",
      "Send to Mastering",
      "Export to DAW",
      "Create Music Video",
      "Delete",
    ]) {
      expect(screen.getByText(label)).toBeInTheDocument()
    }
    // Remix/Edit and Download are submenus.
    expect(screen.getByText("Remix / Edit")).toBeInTheDocument()
    expect(screen.getByText("Download")).toBeInTheDocument()
    expect(menu).toBeInTheDocument()
  })

  it("does not duplicate generation actions in the more-options menu", async () => {
    renderCard()
    await userEvent.click(screen.getByRole("button", { name: /more options/i }))
    // Each §9.2 item appears exactly once (no submenu re-listing the flat items).
    expect(screen.getAllByText("Cover")).toHaveLength(1)
    expect(screen.getAllByText("Open in Studio")).toHaveLength(1)
    expect(screen.getAllByText("Sample from Song")).toHaveLength(1)
  })

  it("dispatches remix-edit from the more-options menu", async () => {
    const onMenuAction = vi.fn()
    renderCard({ onMenuAction })
    await userEvent.click(screen.getByRole("button", { name: /more options/i }))
    await userEvent.click(
      screen.getByRole("menuitem", { name: "Remix / Edit" })
    )
    expect(onMenuAction).toHaveBeenCalledWith("remix-edit", "c1")
  })

  it("dispatches a menu action from the Remix/Edit primary CTA", async () => {
    const onMenuAction = vi.fn()
    renderCard({ onMenuAction })
    await userEvent.click(
      screen.getByRole("button", { name: /remix or edit/i })
    )
    await userEvent.click(screen.getByRole("menuitem", { name: "Cover" }))
    expect(onMenuAction).toHaveBeenCalledWith("cover", "c1")
  })

  it("dispatches a download action with its format", async () => {
    const onMenuAction = vi.fn()
    renderCard({ onMenuAction })
    await userEvent.click(screen.getByRole("button", { name: /more options/i }))
    await userEvent.click(screen.getByRole("menuitem", { name: "Download" }))
    // "WAV Pro" now — the item carries its registry badge (#404).
    await userEvent.click(screen.getByRole("menuitem", { name: /^WAV/ }))
    expect(onMenuAction).toHaveBeenCalledWith("download-wav", "c1")
  })

  // US-17.5: the ⋯ menu is now wired to real workflows, not just an observer.
  it("navigates to the studio for Open in Studio", async () => {
    renderCard()
    await userEvent.click(screen.getByRole("button", { name: /more options/i }))
    await userEvent.click(
      screen.getByRole("menuitem", { name: "Open in Studio" })
    )
    expect(push).toHaveBeenCalledWith("/studio?song=c1")
  })

  it("opens a workflow modal for an editing action", async () => {
    renderCard()
    await userEvent.click(screen.getByRole("button", { name: /more options/i }))
    await userEvent.click(
      screen.getByRole("menuitem", { name: "Use as Inspiration" })
    )
    // Placeholder modal until the workflow ships — proves modal dispatch is wired.
    expect(await screen.findByRole("dialog")).toHaveTextContent(
      /Use as Inspiration/i
    )
  })

  it("downloads the clip's audio in the chosen format", async () => {
    renderCard()
    await userEvent.click(screen.getByRole("button", { name: /more options/i }))
    await userEvent.click(screen.getByRole("menuitem", { name: "Download" }))
    await userEvent.click(screen.getByRole("menuitem", { name: "MP3" }))
    expect(downloadClipAudio).toHaveBeenCalledWith(
      "c1",
      "mp3",
      "tok",
      "Midnight"
    )
  })

  it("confirms before deleting, then calls the proxy and drops the card", async () => {
    const fetchMock = vi.fn(() => Promise.resolve({ status: 204 } as Response))
    vi.stubGlobal("fetch", fetchMock)
    const onDeleted = vi.fn()
    renderCard({ onDeleted })

    await userEvent.click(screen.getByRole("button", { name: /more options/i }))
    await userEvent.click(screen.getByRole("menuitem", { name: "Delete" }))
    // A confirmation dialog gates the delete — nothing is called yet.
    expect(await screen.findByRole("dialog")).toHaveTextContent(
      /Delete this song\?/i
    )
    expect(fetchMock).not.toHaveBeenCalled()

    await userEvent.click(screen.getByRole("button", { name: "Delete" }))
    await waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith(
        "/api/clips/c1",
        expect.objectContaining({ method: "DELETE" })
      )
    )
    expect(onDeleted).toHaveBeenCalledWith("c1")
    vi.unstubAllGlobals()
  })

  it("locks Pro-only items and flags Beta for free-tier users", async () => {
    renderCard({ isFreeTier: true })
    await userEvent.click(screen.getByRole("button", { name: /more options/i }))
    expect(screen.getByText("Beta")).toBeInTheDocument()
    // US-26.2 AC2: Pro-gated, and marked so — but NOT `disabled`. It used to be, which
    // made the click do nothing at all; the prompt below is what replaced that silence.
    const item = screen.getByRole("menuitem", { name: /Open in Editor/i })
    expect(item).toHaveAttribute("data-locked", "true")
    expect(item).not.toHaveAttribute("aria-disabled", "true")
  })

  // #404: the ⋯ menu used to hardcode its items, so only Open in Editor carried a
  // badge — Send to Mastering, Export to DAW and the whole Download submenu are
  // `proOnly` in the registry but rendered bare. Both menus render from the registry
  // now, so these are the items other than Open in Editor.
  it.each(["Send to Mastering", "Export to DAW"])(
    "badges %s as Pro in the more-options menu",
    async (label) => {
      renderCard({ isFreeTier: true })
      await userEvent.click(
        screen.getByRole("button", { name: /more options/i })
      )
      const item = screen.getByRole("menuitem", {
        name: new RegExp(label, "i"),
      })
      expect(item).toHaveTextContent("Pro")
      expect(item).toHaveAttribute("data-locked", "true")
    }
  )

  it("badges the Pro download formats, honouring the native-format carve-out", async () => {
    // The clip is stored as WAV, so serving it back is not a conversion and the API
    // permits it — the item is still Pro-marked, but must not read as locked.
    renderCard({ isFreeTier: true })
    await userEvent.click(screen.getByRole("button", { name: /more options/i }))
    await userEvent.click(screen.getByRole("menuitem", { name: "Download" }))

    for (const label of ["WAV", "FLAC", "Stems"]) {
      expect(
        screen.getByRole("menuitem", { name: new RegExp(`^${label}`) })
      ).toHaveTextContent("Pro")
    }
    expect(screen.getByRole("menuitem", { name: /^WAV/ })).not.toHaveAttribute(
      "data-locked"
    )
    expect(screen.getByRole("menuitem", { name: /^FLAC/ })).toHaveAttribute(
      "data-locked",
      "true"
    )
    // MP3 is free at every tier.
    expect(
      screen.getByRole("menuitem", { name: /^MP3/ })
    ).not.toHaveTextContent("Pro")
  })

  it("leaves Pro items unlocked for a Pro musician", async () => {
    renderCard({ isFreeTier: false })
    await userEvent.click(screen.getByRole("button", { name: /more options/i }))
    const item = screen.getByRole("menuitem", { name: /Send to Mastering/i })
    expect(item).toHaveTextContent("Pro")
    expect(item).not.toHaveAttribute("data-locked")
  })

  it("marks the same actions as song detail for the same clip and tier", async () => {
    // AC3. The two surfaces disagreed because the card hardcoded its items; assert the
    // agreement directly rather than trusting that they share a component.
    const c = clip()
    const { unmount } = renderCard({ isFreeTier: true })
    await userEvent.click(screen.getByRole("button", { name: /more options/i }))
    await userEvent.click(screen.getByRole("menuitem", { name: "Download" }))
    const card = markedItems()
    unmount()

    render(
      <SongActionsMenu
        isPublic={false}
        isFreeTier
        nativeFormat={c.format}
        onAction={vi.fn()}
      />
    )
    await userEvent.click(screen.getByRole("button", { name: /song actions/i }))
    await userEvent.click(screen.getByRole("menuitem", { name: "Download" }))
    const detail = markedItems()

    // Only the actions both menus offer — song detail carries extras (Repaint, Crop…).
    for (const [label, mark] of card) {
      if (detail.has(label))
        expect([label, mark]).toEqual([label, detail.get(label)])
    }
    // …and the shared list is not trivially empty.
    expect(
      [...card.keys()].filter((l) => detail.has(l)).length
    ).toBeGreaterThan(5)
  })

  /** Every open menu item, mapped to how it is marked ("pro" / "pro-locked" / "beta" / ""). */
  function markedItems() {
    return new Map(
      screen.getAllByRole("menuitem").map((el) => {
        const text = el.textContent ?? ""
        const pro = text.includes("Pro")
        const locked = el.getAttribute("data-locked") === "true"
        return [
          text.replace(/Pro|Beta/g, "").trim(),
          [pro && "pro", locked && "locked", text.includes("Beta") && "beta"]
            .filter(Boolean)
            .join("+"),
        ] as const
      })
    )
  }

  it("badges the Remix CTA's Pro items from the same registry", async () => {
    renderCard({ isFreeTier: true })
    await userEvent.click(
      screen.getByRole("button", { name: /remix or edit/i })
    )
    expect(
      screen.getByRole("menuitem", { name: /Open in Editor/i })
    ).toHaveAttribute("data-locked", "true")
    expect(
      screen.getByRole("menuitem", { name: /Sample from Song/i })
    ).toHaveTextContent("Beta")
  })

  it("opens the upgrade prompt when a free-tier user clicks a Pro action (US-26.2 AC2)", async () => {
    // The card dispatches through the same useSongActions as song detail, but it did
    // not render the modal that interception drives — so on this entry point the click
    // went silent again, which is the exact failure AC2 names.
    tier.isFreeTier = true
    try {
      renderCard({ isFreeTier: true })
      await userEvent.click(
        screen.getByRole("button", { name: /more options/i })
      )
      await userEvent.click(
        screen.getByRole("menuitem", { name: /Open in Editor/i })
      )

      expect(
        await screen.findByText(/Studio editing is a Pro feature/i)
      ).toBeInTheDocument()
      // Not an error, and not silence: the action must not also run.
      expect(push).not.toHaveBeenCalled()
    } finally {
      tier.isFreeTier = false
    }
  })

  it("is draggable, carrying an 'add' payload for the Studio timeline (US-19.1)", () => {
    renderCard({
      clip: clip({
        id: "c1",
        title: "Midnight",
        duration: 95,
        generation_mode: "sound",
        bpm: 90,
      }),
    })
    const card = screen.getByTestId("clip-card")
    expect(card).toHaveAttribute("draggable", "true")

    const store = new Map<string, string>()
    const dataTransfer = {
      setData: (type: string, value: string) => store.set(type, value),
      getData: (type: string) => store.get(type) ?? "",
      get types() {
        return [...store.keys()]
      },
    } as unknown as DataTransfer
    fireEvent.dragStart(card, { dataTransfer })

    expect(parseClipDragData(dataTransfer)).toEqual({
      kind: "add",
      clipId: "c1",
      title: "Midnight",
      duration: 95,
      generationMode: "sound",
      bpm: 90,
    })
    // Track type entry, readable during dragover for drop-target validation
    // (US-19.2): a "sound" clip belongs on Sound/Loop tracks.
    expect(readDragTrackType(dataTransfer)).toBe("loop")
  })
})

describe("ClipCard moderation appeal (US-27.4)", () => {
  it("shows no moderation status for a normal clip", () => {
    renderCard()
    expect(screen.queryByText("Removed by moderation")).not.toBeInTheDocument()
    expect(screen.queryByText("Content warning")).not.toBeInTheDocument()
    expect(
      screen.queryByRole("button", { name: "Appeal" })
    ).not.toBeInTheDocument()
  })

  it("shows a removed badge and an Appeal entry for a removed clip", () => {
    render(
      <AllProviders>
        <ClipCard
          clip={clip({ removed_at: "2026-01-01T00:00:00Z" })}
          appeal={null}
        />
      </AllProviders>
    )
    expect(screen.getByText("Removed by moderation")).toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Appeal" })).toBeInTheDocument()
  })

  it("shows no appeal controls outside the owner's library (no appeal prop)", () => {
    render(
      <AllProviders>
        <ClipCard clip={clip({ removed_at: "2026-01-01T00:00:00Z" })} />
      </AllProviders>
    )
    expect(
      screen.queryByRole("button", { name: "Appeal" })
    ).not.toBeInTheDocument()
    expect(screen.queryByText("Removed by moderation")).not.toBeInTheDocument()
  })

  it("shows a content warning badge for a flagged clip", () => {
    render(
      <AllProviders>
        <ClipCard clip={clip({ content_warning: true })} appeal={null} />
      </AllProviders>
    )
    expect(screen.getByText("Content warning")).toBeInTheDocument()
  })

  it("shows the pending status and hides the Appeal entry when passed a pending appeal", () => {
    render(
      <AllProviders>
        <ClipCard
          clip={clip({ removed_at: "2026-01-01T00:00:00Z" })}
          appeal={{
            id: "a1",
            clip_id: "c1",
            action: "remove",
            reason: "not spam",
            context: null,
            status: "pending",
            admin_note: null,
            created_at: "2026-01-01T00:00:00Z",
            decided_at: null,
          }}
        />
      </AllProviders>
    )
    expect(screen.getByText("Appeal pending")).toBeInTheDocument()
    expect(
      screen.queryByRole("button", { name: "Appeal" })
    ).not.toBeInTheDocument()
  })
})

describe("ClipCard accessible names (#340)", () => {
  it("names the play button by the song alone, with the duration beside it", () => {
    renderCard({ clip: clip({ duration: 95 }) })

    const play = screen.getByRole("button", { name: "Play Midnight" })
    expect(play).not.toHaveTextContent("1:35")
    expect(screen.getByText("1:35")).toBeInTheDocument()
  })
})

describe("ClipCard for a visitor (#564)", () => {
  // Every owner-only control: the API refuses all of them on someone else's clip.
  const OWNER_CONTROLS = [
    /^Edit title/,
    /^Visibility:/,
    "Remix or edit clip",
    "More options",
    /get full song/i,
  ]

  it("hides every owner-only control on someone else's clip", () => {
    renderCard({
      clip: clip({ duration: 30, is_public: true }),
      isOwner: false,
      onGetFullSong: vi.fn(),
    })
    for (const name of OWNER_CONTROLS) {
      expect(screen.queryByRole("button", { name })).not.toBeInTheDocument()
    }
    expect(screen.queryByText("Public")).not.toBeInTheDocument()
    expect(screen.getByText("Midnight")).toBeInTheDocument()
  })

  it("keeps play, like, dislike and share, which anyone may use", async () => {
    renderCard({ isOwner: false })
    for (const name of [/^Play /, "Like", "Dislike", "Share"]) {
      expect(screen.getByRole("button", { name })).toBeInTheDocument()
    }
    await userEvent.click(screen.getByRole("button", { name: "Play Midnight" }))
    expect(screen.getByTestId("current-track")).toHaveTextContent("c1")
  })

  it("still links a visitor to the song page", () => {
    renderCard({ isOwner: false })
    expect(screen.getByRole("link", { name: "Midnight" })).toHaveAttribute(
      "href",
      "/song/c1"
    )
  })

  it("is not a Studio drag source, since Studio only mixes the viewer's own clips", () => {
    renderCard({ isOwner: false })
    expect(screen.getByTestId("clip-card")).toHaveAttribute(
      "draggable",
      "false"
    )
  })

  it("shows the owner controls by default", () => {
    renderCard({ clip: clip({ duration: 30 }), onGetFullSong: vi.fn() })
    for (const name of OWNER_CONTROLS) {
      expect(screen.getByRole("button", { name })).toBeInTheDocument()
    }
  })
})
