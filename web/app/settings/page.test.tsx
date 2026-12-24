import { render, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { afterEach, describe, expect, it, vi } from "vitest"
import type { ReactNode } from "react"

import SettingsPage from "@/app/settings/page"
import { AuthContext } from "@/contexts/auth-context"

const authValue = {
  user: { id: "u1", email: "a@b.co" },
  accessToken: "tok",
  isAuthenticated: true,
  isLoading: false,
  login: vi.fn(),
  completeLogin: vi.fn(),
  logout: vi.fn(),
}

function renderPage() {
  function wrapper({ children }: { children: ReactNode }) {
    return (
      <AuthContext.Provider value={authValue}>{children}</AuthContext.Provider>
    )
  }
  return render(<SettingsPage />, { wrapper })
}

const PROFILE = {
  id: "u1",
  email: "a@b.co",
  name: "Ada",
  display_name: "Ada",
  handle: "ada",
  bio: "hello",
  style_tags: ["cello"],
  avatar_url: null,
  subscription_tier: "free",
  created_at: "2026-01-01T00:00:00Z",
  updated_at: null,
}

function jsonRes(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status })
}

const MODELS = [
  {
    key: "base",
    display_name: "Standard Model",
    category: "Standard",
    description: "Balanced quality/speed",
    pro_only: false,
    vram: "~2.4GB",
    steps: "32-64",
    dit_size: "2B",
  },
  {
    key: "xl-base",
    display_name: "Latest Model (XL)",
    category: "XL",
    description: "Highest quality",
    pro_only: true,
    vram: "~8GB",
    steps: "32-64",
    dit_size: "4B",
  },
]

// fetch mock that routes /api/models (the default-model dropdown, US-16.4) and
// /api/auth/plugin-tokens (the plugin token list, #515) to fixed responses and
// serves the given responses, in order, for /api/users/me. This keeps those two
// background loads from disturbing the profile load/save sequence.
function meFetch(...meResponses: Response[]) {
  let i = 0
  return vi.fn((url: unknown) => {
    if (typeof url === "string" && url.includes("/api/models")) {
      return Promise.resolve(jsonRes({ models: MODELS }))
    }
    if (typeof url === "string" && url.includes("/api/auth/plugin-tokens")) {
      return Promise.resolve(jsonRes([]))
    }
    const res = meResponses[Math.min(i, meResponses.length - 1)]
    i += 1
    return Promise.resolve(res)
  })
}

// The PATCH/GET calls to /api/users/me, filtered out from the models call.
function meCalls(mock: ReturnType<typeof vi.fn>) {
  return mock.mock.calls.filter(
    ([url]) => typeof url === "string" && url.includes("/api/users/me")
  )
}

afterEach(() => vi.restoreAllMocks())

describe("SettingsPage", () => {
  it("loads and populates the form from the profile", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(jsonRes(PROFILE)))
    renderPage()

    const nameInput = await screen.findByLabelText("Display name")
    expect(nameInput).toHaveValue("Ada")
    expect(screen.getByLabelText("Handle")).toHaveValue("ada")
    expect(screen.getByText("cello")).toBeInTheDocument()
  })

  it("saves changed fields and shows a success message", async () => {
    const fetchMock = meFetch(
      jsonRes(PROFILE),
      jsonRes({ ...PROFILE, display_name: "Ada L" })
    )
    vi.stubGlobal("fetch", fetchMock)
    const user = userEvent.setup()
    renderPage()

    const nameInput = await screen.findByLabelText("Display name")
    await user.clear(nameInput)
    await user.type(nameInput, "Ada L")
    await user.click(screen.getByRole("button", { name: /Save changes/ }))

    await waitFor(() =>
      expect(screen.getByRole("status")).toHaveTextContent("Saved.")
    )
    const patch = meCalls(fetchMock)[1]
    expect(patch[1].method).toBe("PATCH")
    expect(JSON.parse(patch[1].body)).toEqual({ display_name: "Ada L" })
  })

  it("saves the chosen default model (US-16.4)", async () => {
    const fetchMock = meFetch(
      jsonRes({ ...PROFILE, subscription_tier: "pro" }),
      jsonRes({
        ...PROFILE,
        subscription_tier: "pro",
        default_model: "xl-base",
      })
    )
    vi.stubGlobal("fetch", fetchMock)
    const user = userEvent.setup()
    renderPage()

    const select = await screen.findByLabelText("Default model")
    // The options populate after fetchModels() resolves.
    await screen.findByRole("option", { name: /Latest Model \(XL\)/ })
    await user.selectOptions(select, "xl-base")
    await user.click(screen.getByRole("button", { name: /Save changes/ }))

    await waitFor(() =>
      expect(screen.getByRole("status")).toHaveTextContent("Saved.")
    )
    const patch = meCalls(fetchMock)[1]
    expect(patch[1].method).toBe("PATCH")
    expect(JSON.parse(patch[1].body)).toEqual({ default_model: "xl-base" })
  })

  it("doesn't offer a free account a Pro model as its default (#807)", async () => {
    vi.stubGlobal(
      "fetch",
      meFetch(jsonRes({ ...PROFILE, subscription_tier: "free" }))
    )
    renderPage()

    expect(
      await screen.findByRole("option", { name: "Latest Model (XL) (Pro)" })
    ).toBeDisabled()
    expect(screen.getByRole("option", { name: "Standard Model" })).toBeEnabled()
  })

  it("marks a model the engine can't run as coming soon, even when it's the saved default", async () => {
    // /api/v1/models says base isn't loaded on RunPod; a Pro account had saved it as its default.
    const unavailable = MODELS.map((m) =>
      m.key === "base" ? { ...m, available: false } : m
    )
    const inner = meFetch(
      jsonRes({ ...PROFILE, subscription_tier: "pro", default_model: "base" })
    )
    vi.stubGlobal(
      "fetch",
      vi.fn((url: unknown) =>
        typeof url === "string" && url.includes("/api/models")
          ? Promise.resolve(jsonRes({ models: unavailable }))
          : inner(url)
      )
    )
    renderPage()

    const option = await screen.findByRole("option", {
      name: "Standard Model (coming soon)",
    })
    expect(option).toBeDisabled()
    // The saved value stays shown; Create resolves it to a model that runs.
    expect(screen.getByLabelText("Default model")).toHaveValue("base")
    // Availability, not the Pro badge, decides: the Pro model stays offered to a Pro account.
    expect(
      screen.getByRole("option", { name: "Latest Model (XL) (Pro)" })
    ).toBeEnabled()
  })

  it("disables the default-model select when the models list fails to load", async () => {
    // Route /api/models to a 500 so the dropdown can't populate; the select must
    // disable rather than show "No preference" over a still-set saved value.
    const fetchMock = vi.fn((url: unknown) =>
      Promise.resolve(
        typeof url === "string" && url.includes("/api/models")
          ? jsonRes({}, 500)
          : jsonRes(PROFILE)
      )
    )
    vi.stubGlobal("fetch", fetchMock)
    renderPage()

    const select = await screen.findByLabelText("Default model")
    expect(select).toBeDisabled()
  })

  it("gives real-time format feedback on the handle as you type", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(jsonRes(PROFILE)))
    const user = userEvent.setup()
    renderPage()

    const handleInput = await screen.findByLabelText("Handle")
    await user.clear(handleInput)
    await user.type(handleInput, "ab") // too short
    await waitFor(() =>
      expect(screen.getByText(/3-30 characters/)).toBeInTheDocument()
    )

    await user.type(handleInput, "cde") // now "abcde" — valid
    await waitFor(() =>
      expect(screen.getByText("Looks good")).toBeInTheDocument()
    )
  })

  it("does not flash 'Looks good' while typing an invalid handle", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(jsonRes(PROFILE)))
    const user = userEvent.setup()
    renderPage()

    const handleInput = await screen.findByLabelText("Handle")
    await user.clear(handleInput)
    await user.type(handleInput, "ab") // too short → never valid
    // Synchronous validity gate means the hint never appears, even pre-debounce.
    expect(screen.queryByText("Looks good")).not.toBeInTheDocument()
    await waitFor(() =>
      expect(screen.getByText(/3-30 characters/)).toBeInTheDocument()
    )
    expect(screen.queryByText("Looks good")).not.toBeInTheDocument()
  })

  it("hides 'Looks good' when a save fails with a form-level error", async () => {
    const fetchMock = meFetch(jsonRes(PROFILE), jsonRes({}, 500))
    vi.stubGlobal("fetch", fetchMock)
    const user = userEvent.setup()
    renderPage()

    const handleInput = await screen.findByLabelText("Handle")
    await user.clear(handleInput)
    await user.type(handleInput, "new-handle") // valid format
    await waitFor(() =>
      expect(screen.getByText("Looks good")).toBeInTheDocument()
    )
    await user.click(screen.getByRole("button", { name: /Save changes/ }))

    await waitFor(() =>
      expect(screen.getByText(/Could not save changes/i)).toBeInTheDocument()
    )
    expect(screen.queryByText("Looks good")).not.toBeInTheDocument()
  })

  it("shows an inline error when the handle is already taken (409)", async () => {
    const fetchMock = meFetch(
      jsonRes(PROFILE),
      jsonRes({ detail: "taken" }, 409)
    )
    vi.stubGlobal("fetch", fetchMock)
    const user = userEvent.setup()
    renderPage()

    const handleInput = await screen.findByLabelText("Handle")
    await user.clear(handleInput)
    await user.type(handleInput, "taken-one")
    await user.click(screen.getByRole("button", { name: /Save changes/ }))

    await waitFor(() =>
      expect(screen.getByText(/already taken/i)).toBeInTheDocument()
    )
  })

  it("blocks save and shows a required error when display name is empty", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(jsonRes(PROFILE)))
    const user = userEvent.setup()
    renderPage()

    const nameInput = await screen.findByLabelText("Display name")
    await user.clear(nameInput)
    // dirty the form so the save button enables
    await user.type(screen.getByLabelText("Handle"), "x")
    await user.click(screen.getByRole("button", { name: /Save changes/ }))

    expect(screen.getByText(/required/i)).toBeInTheDocument()
    // The error is associated with the field for assistive tech.
    const nameField = screen.getByLabelText("Display name")
    expect(nameField).toHaveAttribute("aria-describedby", "display_name-error")
    expect(screen.getByText(/required/i)).toHaveAttribute(
      "id",
      "display_name-error"
    )
  })

  it("shows an error state when the profile fails to load", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(jsonRes({}, 500)))
    renderPage()
    await waitFor(() =>
      expect(
        screen.getByText(/Could not load your profile/i)
      ).toBeInTheDocument()
    )
  })

  it("surfaces a session-expired message on a 401 load", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(jsonRes({ detail: "x" }, 401))
    )
    renderPage()
    await waitFor(() =>
      expect(screen.getByText(/session expired/i)).toBeInTheDocument()
    )
  })

  it("skips the network round-trip when only trailing whitespace changed", async () => {
    const fetchMock = meFetch(jsonRes(PROFILE))
    vi.stubGlobal("fetch", fetchMock)
    const user = userEvent.setup()
    renderPage()

    const nameInput = await screen.findByLabelText("Display name")
    await user.type(nameInput, "  ") // "Ada  " trims back to "Ada"
    await user.click(screen.getByRole("button", { name: /Save changes/ }))

    await waitFor(() =>
      expect(screen.getByRole("status")).toHaveTextContent("Saved.")
    )
    // Only the mount GET fired against /api/users/me — no PATCH.
    expect(meCalls(fetchMock)).toHaveLength(1)
  })
})
