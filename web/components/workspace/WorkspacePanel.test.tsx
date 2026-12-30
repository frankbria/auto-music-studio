import { render, screen, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

import type { ReactNode } from "react"

import { WorkspacePanel } from "@/components/workspace/WorkspacePanel"
import { AuthContext } from "@/contexts/auth-context"
import { setEditingModesForTests } from "@/lib/coming-soon"
import type { Clip, Workspace } from "@/lib/workspace-clips"

let clipsResult: { data: unknown; loading: boolean; fetching: boolean; error: boolean }
let wsResult: { defaultWorkspace: Workspace | null; loading: boolean }
let likedIds: string[]

const useClips = vi.fn()
vi.mock("@/hooks/use-clips", () => ({
  useClips: (...args: unknown[]) => {
    useClips(...args)
    return clipsResult
  },
}))
vi.mock("@/hooks/use-workspaces", () => ({ useWorkspaces: () => wsResult }))
vi.mock("@/contexts/player-context", () => ({
  usePlayer: () => ({ state: { likedIds }, dispatch: () => {} }),
}))
// The panel reads the tier once for its cards' Pro gating (US-17.5); stub it so
// no profile fetch runs during these list-focused tests.
vi.mock("@/hooks/use-subscription-tier", () => ({
  useSubscriptionTier: () => ({ tier: "free", isFreeTier: true, isLoading: false }),
}))

vi.mock("@/components/song/full-song/FullSongWizardModal", () => ({
  FullSongWizardModal: ({ onFolded }: { onFolded?: () => void }) => (
    <button type="button" onClick={onFolded}>
      Finish full song
    </button>
  ),
}))

// Cards mount a wired context menu (US-17.5) that needs auth context.
const authValue = {
  user: { id: "u1", email: "a@b.co" },
  accessToken: "tok",
  isAuthenticated: true,
  isLoading: false,
  login: vi.fn(),
  completeLogin: vi.fn(),
  logout: vi.fn(),
}
function renderPanel(ui: ReactNode = <WorkspacePanel />) {
  return render(<AuthContext.Provider value={authValue}>{ui}</AuthContext.Provider>)
}

function clip(id: string, overrides: Partial<Clip> = {}): Clip {
  return {
    id,
    workspace_id: "w1",
    title: id,
    format: "wav",
    duration: 60,
    bpm: null,
    key: null,
    style_tags: [],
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

const workspace: Workspace = {
  id: "w1",
  name: "My Beats",
  clip_count: 3,
  is_default: true,
  created_at: "2026-01-01T00:00:00Z",
  updated_at: null,
}

beforeEach(() => {
  likedIds = []
  wsResult = { defaultWorkspace: workspace, loading: false }
  clipsResult = {
    data: {
      clips: [
        clip("public-one", { is_public: true }),
        clip("private-two", { is_public: false }),
        clip("uploaded-three", { generation_mode: "upload" }),
      ],
      total: 3,
      page: 1,
      per_page: 20,
      total_pages: 1,
    },
    loading: false,
    fetching: false,
    error: false,
  }
})

afterEach(() => vi.clearAllMocks())

describe("WorkspacePanel", () => {
  it("renders the workspace breadcrumb and one card per clip", () => {
    renderPanel()
    expect(screen.getByText("My Beats")).toBeInTheDocument()
    expect(screen.getAllByTestId("clip-card")).toHaveLength(3)
  })

  it("lists every workspace's clips when asked, without waiting on workspaces (#801)", () => {
    wsResult = { defaultWorkspace: null, loading: true }
    renderPanel(<WorkspacePanel allWorkspaces />)
    expect(screen.getAllByTestId("clip-card")).toHaveLength(3)
    expect(screen.queryByLabelText("Workspace breadcrumb")).toBeNull()
    expect(useClips).toHaveBeenLastCalledWith(
      expect.objectContaining({ workspace_id: undefined }),
      expect.objectContaining({ enabled: true })
    )
  })

  it("narrows the list with the client-side Public filter", async () => {
    renderPanel()
    await userEvent.click(screen.getByRole("button", { name: /filters/i }))
    await userEvent.click(screen.getByLabelText("Public"))
    expect(screen.getAllByTestId("clip-card")).toHaveLength(1)
    expect(screen.getByText("public-one")).toBeInTheDocument()
  })

  it("narrows to liked clips using the player's likedIds", async () => {
    likedIds = ["uploaded-three"]
    renderPanel()
    await userEvent.click(screen.getByRole("button", { name: /filters/i }))
    await userEvent.click(screen.getByLabelText("Liked"))
    expect(screen.getAllByTestId("clip-card")).toHaveLength(1)
    expect(screen.getByText("uploaded-three")).toBeInTheDocument()
  })

  it("shows a filtered empty message when nothing matches", async () => {
    renderPanel()
    await userEvent.click(screen.getByRole("button", { name: /filters/i }))
    await userEvent.click(screen.getByLabelText("Liked")) // no liked ids
    expect(
      screen.getByText("No clips on this page match your filters.")
    ).toBeInTheDocument()
  })

  it("surfaces a load error instead of an empty-library message", () => {
    clipsResult = { data: null, loading: false, fetching: false, error: true }
    renderPanel()
    expect(
      screen.getByText("Couldn't load clips. Please try again.")
    ).toBeInTheDocument()
  })

  it("reloads its clips once a full song's sections are folded under it", async () => {
    setEditingModesForTests(["full-song"])
    clipsResult = {
      ...clipsResult,
      data: { ...(clipsResult.data as object), clips: [clip("short-seed", { duration: 20 })] },
    }
    renderPanel()
    const refreshKey = () => useClips.mock.lastCall?.[1]?.refreshKey

    const before = refreshKey()
    await userEvent.click(screen.getByRole("button", { name: "Get Full Song" }))
    await userEvent.click(screen.getByRole("button", { name: "Finish full song" }))

    expect(refreshKey()).toBe(before + 1)
    setEditingModesForTests([])
  })

  it("renders the pagination indicator", () => {
    renderPanel()
    expect(within(screen.getByTestId("workspace-panel")).getByText("Page 1 of 1")).toBeInTheDocument()
  })
})
