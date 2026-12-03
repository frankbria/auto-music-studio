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
  // Next keeps this in step with history.replaceState; here a rerender does.
  useSearchParams: () => new URLSearchParams(window.location.search),
}))

const page = (search = "") => {
  window.history.replaceState(null, "", `/me${search}`)
  return render(<MePage />)
}

describe("Library page (#801)", () => {
  it("opens on the user's songs, with Voices as the second tab", async () => {
    const { rerender } = page()
    expect(screen.getByText("clips from every workspace")).toBeInTheDocument()

    await userEvent.click(screen.getByRole("tab", { name: "Voices" }))
    expect(window.location.search).toBe("?tab=voices")
    rerender(<MePage />)
    expect(screen.getByText("voice models")).toBeInTheDocument()
  })

  it("sends a signed-out visitor to sign in instead of showing an empty list", async () => {
    auth.isAuthenticated = false
    page()
    auth.isAuthenticated = true
    expect(screen.queryByText(/clips from/)).toBeNull()
    expect(replace).toHaveBeenCalledWith("/login?from=%2Fme")
  })

  it("opens on Voices from a voice-training notice", () => {
    page("?tab=voices")
    expect(screen.getByText("voice models")).toBeInTheDocument()
  })

  it("follows the URL again after the user switched tabs by hand (#810)", async () => {
    const { rerender } = page("?tab=voices")
    await userEvent.click(screen.getByRole("tab", { name: "Songs" }))
    rerender(<MePage />)
    expect(screen.getByText("clips from every workspace")).toBeInTheDocument()

    window.history.replaceState(null, "", "/me?tab=voices")
    rerender(<MePage />)
    expect(screen.getByText("voice models")).toBeInTheDocument()
  })
})
