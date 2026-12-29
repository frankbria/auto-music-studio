import { render, screen, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

// This page uses useSearchParams, which the shared setup mock doesn't provide.
const nav = vi.hoisted(() => ({ search: "" }))
vi.mock("next/navigation", () => ({
  usePathname: () => "/login",
  useRouter: () => ({ replace: vi.fn(), push: vi.fn() }),
  useSearchParams: () => new URLSearchParams(nav.search),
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

  it("offers no email form until the deployment can send the email", async () => {
    renderLogin()
    await screen.findByRole("button", { name: /Continue with Google/ })
    expect(screen.queryByLabelText("Email")).toBeNull()
  })

  it("does not say sign-in is unavailable when only email sign-in is configured", async () => {
    stubProviders(async () => new Response('{"providers":["email"]}'))
    renderLogin()
    expect(await screen.findByLabelText("Email")).toBeInTheDocument()
    expect(screen.queryByText(/Sign-in is not available/)).toBeNull()
  })

  describe("email sign-in by code", () => {
    type Answer = { status: number; body: unknown }
    // Route each fetch by URL: the providers list, then the answers queued for start and verify.
    function stubEmail(start: Answer[], verify: Answer[] = []) {
      const calls: { url: string; body: unknown }[] = []
      const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
        calls.push({
          url,
          body: init?.body ? JSON.parse(String(init.body)) : null,
        })
        if (url === "/api/auth/providers") {
          return new Response('{"providers":["google","email"]}')
        }
        const queue = url === "/api/auth/email/start" ? start : verify
        const next = queue.shift()!
        return new Response(JSON.stringify(next.body), { status: next.status })
      })
      vi.stubGlobal("fetch", fetchMock)
      return calls
    }

    const sent = { status: 200, body: { expires_in: 600 } }

    async function askForCode(user: ReturnType<typeof userEvent.setup>) {
      await user.type(await screen.findByLabelText("Email"), " a@example.com ")
      await user.click(
        screen.getByRole("button", { name: /Email me a sign-in code/ })
      )
    }

    it("sends a code, then signs in with it and returns where the visitor was going", async () => {
      const assign = vi.fn()
      vi.stubGlobal("location", { ...window.location, assign })
      const calls = stubEmail(
        [sent],
        [{ status: 200, body: { access_token: "a" } }]
      )
      const user = userEvent.setup()
      renderLogin()

      await askForCode(user)
      expect(
        await screen.findByText(/We sent a 6-digit code to/)
      ).toHaveTextContent("a@example.com")
      await user.type(screen.getByLabelText("Code"), "123456")
      await user.click(screen.getByRole("button", { name: "Sign in" }))

      expect(calls.filter((c) => c.url !== "/api/auth/providers")).toEqual([
        { url: "/api/auth/email/start", body: { email: "a@example.com" } },
        {
          url: "/api/auth/email/verify",
          body: { email: "a@example.com", code: "123456" },
        },
      ])
      await vi.waitFor(() => expect(assign).toHaveBeenCalledWith("/create"))
    })

    it("shows the backend's reason when a code can't be sent yet", async () => {
      stubEmail([
        {
          status: 429,
          body: {
            detail:
              "A code was sent to this address recently. Please wait before asking for another.",
          },
        },
      ])
      const user = userEvent.setup()
      renderLogin()

      await askForCode(user)

      expect(await screen.findByRole("alert")).toHaveTextContent(
        "Please wait before asking for another."
      )
      expect(screen.queryByLabelText("Code")).toBeNull()
    })

    it("says a wrong code didn't work and lets the visitor try again", async () => {
      const assign = vi.fn()
      vi.stubGlobal("location", { ...window.location, assign })
      stubEmail(
        [sent],
        [{ status: 400, body: { detail: "That code didn't work." } }]
      )
      const user = userEvent.setup()
      renderLogin()

      await askForCode(user)
      await user.type(await screen.findByLabelText("Code"), "000000")
      await user.click(screen.getByRole("button", { name: "Sign in" }))

      expect(await screen.findByRole("alert")).toHaveTextContent(
        "That code didn't work."
      )
      expect(screen.getByRole("button", { name: "Sign in" })).toBeEnabled()
      expect(assign).not.toHaveBeenCalled()
    })

    it("falls back to a plain message when the backend gives no reason", async () => {
      stubEmail([{ status: 502, body: {} }])
      const user = userEvent.setup()
      renderLogin()

      await askForCode(user)

      expect(await screen.findByRole("alert")).toHaveTextContent(
        "We couldn't send a code. Please try again."
      )
    })

    it("sends a new code on request and says only the newest works", async () => {
      const calls = stubEmail([sent, sent])
      const user = userEvent.setup()
      renderLogin()

      await askForCode(user)
      await user.click(
        await screen.findByRole("button", { name: "Send a new code" })
      )

      expect(await screen.findByRole("status")).toHaveTextContent(
        "Only the newest one works."
      )
      expect(
        calls.filter((c) => c.url === "/api/auth/email/start")
      ).toHaveLength(2)
    })

    it("goes back to the address to use a different one", async () => {
      stubEmail([sent])
      const user = userEvent.setup()
      renderLogin()

      await askForCode(user)
      await user.click(
        await screen.findByRole("button", { name: "Use a different email" })
      )

      // An email field trims its own value.
      expect(screen.getByLabelText("Email")).toHaveValue("a@example.com")
      expect(screen.queryByLabelText("Code")).toBeNull()
    })
  })

  describe("the link's ad tags", () => {
    afterEach(() => {
      nav.search = ""
    })

    it("ride in the stashed return path for the OAuth callback", async () => {
      nav.search = `from=${encodeURIComponent("/create?prompt=lofi&utm_source=tiktok")}`
      const user = userEvent.setup()
      renderLogin({ login: vi.fn().mockResolvedValue(undefined) })
      await user.click(
        await screen.findByRole("button", { name: /Continue with Discord/ })
      )
      expect(sessionStorage.getItem("ams_return_to")).toBe(
        "/create?prompt=lofi&utm_source=tiktok"
      )
    })

    it("are added to the return path when the visitor came straight to sign-in", async () => {
      nav.search = "utm_source=newsletter&utm_campaign=dec"
      const user = userEvent.setup()
      renderLogin({ login: vi.fn().mockResolvedValue(undefined) })
      await user.click(
        await screen.findByRole("button", { name: /Continue with Discord/ })
      )
      expect(sessionStorage.getItem("ams_return_to")).toBe(
        "/create?utm_source=newsletter&utm_campaign=dec"
      )
    })

    it("go with an email sign-in", async () => {
      nav.search = `from=${encodeURIComponent("/create?utm_source=tiktok&utm_medium=paid")}`
      vi.stubGlobal("location", { ...window.location, assign: vi.fn() })
      const calls: { url: string; body: unknown }[] = []
      vi.stubGlobal(
        "fetch",
        vi.fn(async (url: string, init?: RequestInit) => {
          calls.push({
            url,
            body: init?.body ? JSON.parse(String(init.body)) : null,
          })
          if (url === "/api/auth/providers")
            return new Response('{"providers":["email"]}')
          return new Response(
            JSON.stringify(
              url.endsWith("/start")
                ? { expires_in: 600 }
                : { access_token: "a" }
            )
          )
        })
      )
      const user = userEvent.setup()
      renderLogin()
      await user.type(await screen.findByLabelText("Email"), "a@example.com")
      await user.click(
        screen.getByRole("button", { name: /Email me a sign-in code/ })
      )
      await user.type(await screen.findByLabelText("Code"), "123456")
      await user.click(screen.getByRole("button", { name: "Sign in" }))

      await vi.waitFor(() =>
        expect(
          calls.find((c) => c.url === "/api/auth/email/verify")?.body
        ).toEqual({
          email: "a@example.com",
          code: "123456",
          source: "tiktok|paid",
        })
      )
    })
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
