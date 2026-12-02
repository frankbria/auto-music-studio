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

const auth = { isLoading: false, isAuthenticated: true }
const replace = vi.fn()
vi.mock("@/hooks/use-auth", () => ({ useAuth: () => auth }))
vi.mock("next/navigation", () => ({
  usePathname: () => "/me",
  useRouter: () => ({ replace }),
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

  it("sends a signed-out visitor to sign in instead of showing an empty list", async () => {
    auth.isAuthenticated = false
    await page()
    auth.isAuthenticated = true
    expect(screen.queryByText(/clips from/)).toBeNull()
    expect(replace).toHaveBeenCalledWith("/login?from=%2Fme")
  })

  it("opens on Voices from a voice-training notice", async () => {
    await page("voices")
    expect(screen.getByText("voice models")).toBeInTheDocument()
  })
})
