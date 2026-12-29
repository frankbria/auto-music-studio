import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { describe, expect, it, vi } from "vitest"

import { SongActionsMenu } from "@/components/song/SongActionsMenu"
import {
  setComingSoonForTests,
  setEditingModesForTests,
} from "@/lib/coming-soon"

function renderMenu(
  props: Partial<React.ComponentProps<typeof SongActionsMenu>> = {}
) {
  const onAction = vi.fn()
  render(
    <SongActionsMenu
      isPublic={false}
      isFreeTier={false}
      onAction={onAction}
      {...props}
    />
  )
  return { onAction }
}

async function openMenu() {
  await userEvent.click(
    screen.getByRole("button", { name: /song actions menu/i })
  )
  return screen.getByRole("menu")
}

describe("SongActionsMenu", () => {
  it("renders every operation grouped under its category header", async () => {
    renderMenu()
    await openMenu()

    for (const category of ["Edit", "Create", "Audio", "Export", "Manage"]) {
      expect(screen.getByText(category)).toBeInTheDocument()
    }
    for (const label of [
      "Remix",
      "Edit (Repaint)",
      "Open in Editor",
      "Open in Studio",
      "Cover",
      "Extend",
      "Mashup",
      "Sample from Song",
      "Use as Inspiration",
      "Add Vocal",
      "Remaster",
      "Replace Section",
      "Crop",
      "Adjust Speed",
      "Send to Mastering",
      "Export to DAW",
      "Create Music Video",
      "Download",
      "Publish",
      "Delete",
    ]) {
      expect(screen.getByText(label)).toBeInTheDocument()
    }
  })

  it("hides actions listed in hiddenActionIds (e.g. Get Full Song on a long clip)", async () => {
    renderMenu({ hiddenActionIds: ["get-full-song"] })
    await openMenu()
    expect(screen.getByText("Cover")).toBeInTheDocument()
    expect(screen.queryByText("Get Full Song")).not.toBeInTheDocument()
  })

  it("shows Get Full Song when it isn't hidden", async () => {
    renderMenu()
    await openMenu()
    expect(screen.getByText("Get Full Song")).toBeInTheDocument()
  })

  it("emits the action id when an item is selected", async () => {
    const { onAction } = renderMenu()
    await openMenu()

    await userEvent.click(screen.getByRole("menuitem", { name: /remaster/i }))
    expect(onAction).toHaveBeenCalledWith("remaster")
  })

  it("offers download formats in a submenu and emits their ids", async () => {
    const { onAction } = renderMenu()
    await openMenu()

    await userEvent.click(screen.getByRole("menuitem", { name: "Download" }))
    for (const label of ["MP3", "WAV", "FLAC", "Stems"]) {
      expect(
        screen.getByRole("menuitem", { name: new RegExp(label) })
      ).toBeInTheDocument()
    }
    await userEvent.click(screen.getByRole("menuitem", { name: /WAV/ }))
    expect(onAction).toHaveBeenCalledWith("download-wav")
  })

  it("labels the publish item from the current visibility", async () => {
    renderMenu({ isPublic: true })
    await openMenu()
    expect(screen.getByText("Unpublish")).toBeInTheDocument()
    expect(screen.queryByText(/^Publish$/)).not.toBeInTheDocument()
  })

  it("marks Pro-only actions as locked for free-tier users", async () => {
    renderMenu({ isFreeTier: true })
    await openMenu()

    const editor = screen.getByRole("menuitem", { name: /open in editor/i })
    expect(editor).toHaveAttribute("data-locked", "true")
    // Exactly the four top-level gated actions carry a badge: Open in Editor, Remaster,
    // Send to Mastering, Export to DAW. Remaster joined them in #403 — it is loudness
    // mastering by another route, gated on the same capability. Create Music Video is
    // deliberately not among them (US-26.2 — the free tier gets 720p, so the form stays
    // reachable), and the gated downloads live in a submenu that is not open here.
    expect(screen.getAllByText("Pro")).toHaveLength(4)
    expect(screen.getByRole("menuitem", { name: /remaster/i })).toHaveAttribute(
      "data-locked",
      "true"
    )
  })

  it("still emits a locked action so the parent can prompt (US-26.2 AC2)", async () => {
    // These used to render `disabled`, so clicking a Pro feature did nothing at all —
    // which reads as a broken menu rather than a boundary. The parent turns this into
    // an upgrade modal; see hooks/use-song-actions.test.tsx.
    const { onAction } = renderMenu({ isFreeTier: true })
    await openMenu()

    await userEvent.click(
      screen.getByRole("menuitem", { name: /open in editor/i })
    )

    expect(onAction).toHaveBeenCalledWith("open-editor")
  })

  it("keeps Pro badges but no lock for pro users", async () => {
    renderMenu({ isFreeTier: false })
    await openMenu()

    const editor = screen.getByRole("menuitem", { name: /open in editor/i })
    expect(editor).not.toHaveAttribute("data-locked")
    expect(screen.getAllByText("Pro")).toHaveLength(4)
  })

  it("offers only the editing tools the API lists", async () => {
    setComingSoonForTests(true)
    setEditingModesForTests(["extend", "repaint"])
    const { onAction } = renderMenu({ isFreeTier: false })
    await openMenu()

    for (const name of [
      /^extend/i,
      /^edit \(repaint\)/i,
      /^replace section/i,
    ]) {
      expect(screen.getByRole("menuitem", { name })).not.toHaveAttribute(
        "aria-disabled"
      )
    }
    for (const name of [
      /^remix/i,
      /^cover/i,
      /^mashup/i,
      /^sample from song/i,
      /^get full song/i,
      /^add vocal/i,
    ]) {
      expect(screen.getByRole("menuitem", { name })).toHaveAttribute(
        "aria-disabled",
        "true"
      )
    }
    await userEvent.click(screen.getByRole("menuitem", { name: /^extend/i }))
    expect(onAction).toHaveBeenCalledWith("extend")
  })

  it("marks the editing tools coming soon and won't start them", async () => {
    setComingSoonForTests(true)
    const { onAction } = renderMenu({ isFreeTier: false })
    await openMenu()

    for (const name of [
      /^remix/i,
      /^edit \(repaint\)/i,
      /^cover/i,
      /^extend/i,
      /^mashup/i,
      /^sample from song/i,
      /^get full song/i,
      /^add vocal/i,
      /^replace section/i,
    ]) {
      const item = screen.getByRole("menuitem", { name })
      expect(item).toHaveAttribute("aria-disabled", "true")
      expect(item).toHaveTextContent("Coming soon")
    }
    await userEvent.click(screen.getByRole("menuitem", { name: /^extend/i }))
    expect(onAction).not.toHaveBeenCalled()

    // Tools that don't need the engine stay as they were.
    expect(
      screen.getByRole("menuitem", { name: /^crop/i })
    ).not.toHaveAttribute("aria-disabled")
  })

  it("supports keyboard navigation: arrows move focus, Escape closes", async () => {
    renderMenu()
    const trigger = screen.getByRole("button", { name: /song actions menu/i })
    trigger.focus()
    await userEvent.keyboard("{Enter}")
    expect(screen.getByRole("menu")).toBeInTheDocument()

    // Keyboard open focuses the first item; ArrowDown moves to the next.
    expect(screen.getByRole("menuitem", { name: "Remix" })).toHaveFocus()
    await userEvent.keyboard("{ArrowDown}")
    expect(
      screen.getByRole("menuitem", { name: "Edit (Repaint)" })
    ).toHaveFocus()

    await userEvent.keyboard("{Escape}")
    expect(screen.queryByRole("menu")).not.toBeInTheDocument()
  })
})
