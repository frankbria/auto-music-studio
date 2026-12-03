import { render, screen, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

// This page uses useSearchParams, which the shared setup mock doesn't provide.
vi.mock("next/navigation", () => ({
  usePathname: () => "/login",
  useRouter: () => ({ replace: vi.fn(), push: vi.fn() }),
  useSearchParams: () => new URLSearchParams(),
}))

import LoginPage from "@/app/login/page"
import { AuthContext } from "@/contexts/auth-context"

const baseAuth = {
  user: null,
  accessToken: null,
  isAuthenticated: false,
  isLoading: false,
  login: vi.fn(),
  completeLogin: vi.fn(),
  logout: vi.fn(),
}

function renderLogin(overrides: Partial<typeof baseAuth> = {}) {
  const value = { ...baseAuth, ...overrides }
  render(
    <AuthContext.Provider value={value}>
      <LoginPage />
    </AuthContext.Provider>
  )
  return value
}

function stubProviders(answer: () => Promise<Response>) {
  vi.stubGlobal("fetch", vi.fn(answer))
}

beforeEach(() =>
  stubProviders(async () => new Response('{"providers":["google","discord"]}'))
)
afterEach(() => vi.unstubAllGlobals())

describe("LoginPage", () => {
  it("says what continuing agrees to, with links (#805)", async () => {
    renderLogin()
    await screen.findByRole("button", { name: /google/i })

    const consent = screen.getByText(/By continuing you agree to the/)
    expect(
      within(consent).getByRole("link", { name: "Terms" })
    ).toHaveAttribute("href", "/terms")
    expect(
      within(consent).getByRole("link", { name: "Privacy Policy" })
    ).toHaveAttribute("href", "/privacy")
  })

  it("renders a button for each configured provider", async () => {
    renderLogin()
    expect(
      await screen.findByRole("button", { name: /Continue with Google/ })
    ).toBeInTheDocument()
    expect(
      screen.getByRole("button", { name: /Continue with Discord/ })
    ).toBeInTheDocument()
  })

  it("leaves out a provider that is not configured (#803)", async () => {
    stubProviders(async () => new Response('{"providers":["google"]}'))
    renderLogin()
    await screen.findByRole("button", { name: /Continue with Google/ })
    expect(
      screen.queryByRole("button", { name: /Continue with Discord/ })
    ).toBeNull()
  })

  it("says so when no provider is configured (#803)", async () => {
    stubProviders(async () => new Response('{"providers":[]}'))
    renderLogin()
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Sign-in is not available right now."
    )
    expect(screen.queryByRole("button")).toBeNull()
  })

  it.each([
    ["an error", 502],
    ["an answer with no list", 200],
  ])("offers a retry, not guesses, on %s (#803)", async (_, status) => {
    const answers = [
      new Response("{}", { status }),
      new Response('{"providers":["google"]}'),
    ]
    stubProviders(async () => answers.shift()!)
    renderLogin()

    await userEvent.click(
      await screen.findByRole("button", { name: "Try again" })
    )

    expect(
      await screen.findByRole("button", { name: /Continue with Google/ })
    ).toBeInTheDocument()
    expect(screen.queryByRole("alert")).toBeNull()
  })

  it("starts the OAuth flow for the chosen provider", async () => {
    const user = userEvent.setup()
    const login = vi.fn().mockResolvedValue(undefined)
    renderLogin({ login })
    await user.click(
      await screen.findByRole("button", { name: /Continue with Google/ })
    )
    expect(login).toHaveBeenCalledWith("google")
  })

  it("stashes the return path for the callback to pick up after the round-trip", async () => {
    const user = userEvent.setup()
    renderLogin({ login: vi.fn().mockResolvedValue(undefined) })
    await user.click(
      await screen.findByRole("button", { name: /Continue with Discord/ })
    )
    // searchParams is empty here, so it defaults to /create.
    expect(sessionStorage.getItem("ams_return_to")).toBe("/create")
  })
})
