import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { describe, expect, it, vi } from "vitest"

import MePage from "@/app/me/page"

vi.mock("@/components/workspace/WorkspacePanel", () => ({
  WorkspacePanel: ({ allWorkspaces }: { allWorkspaces?: boolean }) => (
    <div>clips from {allWorkspaces ? "every workspace" : "one workspace"}</div>
  ),
}))
vi.mock("@/components/voices/VoiceLibrary", () => ({
  VoiceLibrary: () => <div>voice models</div>,
}))

const page = async (tab?: string) =>
  render(await MePage({ searchParams: Promise.resolve({ tab }) }))

describe("Library page (#801)", () => {
  it("opens on the user's songs, with Voices as the second tab", async () => {
    await page()
    expect(screen.getByText("clips from every workspace")).toBeInTheDocument()

    await userEvent.click(screen.getByRole("tab", { name: "Voices" }))
    expect(screen.getByText("voice models")).toBeInTheDocument()
  })

  it("opens on Voices from a voice-training notice", async () => {
    await page("voices")
    expect(screen.getByText("voice models")).toBeInTheDocument()
  })
})
