import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { beforeEach, describe, expect, it, vi } from "vitest"

import { MobileNav } from "@/components/layout/MobileNav"
import { mainNav } from "@/config/navigation"
import { AuthProvider } from "@/contexts/auth-context"
import { routerMock } from "@/test/router-mock"
import { SignedIn } from "@/test/signed-in"

const links = () =>
  screen
    .getAllByRole("link")
    .map((link) => [link.textContent, link.getAttribute("href")])

beforeEach(() => {
  routerMock.pathname = "/"
  window.history.replaceState(null, "", "/")
  vi.stubGlobal(
    "fetch",
    vi
      .fn()
      .mockResolvedValue({ ok: false, status: 401, json: async () => ({}) })
  )
})

describe("Phone tab bar (#810)", () => {
  it("has the main destinations as labelled tabs and marks the current one", () => {
    routerMock.pathname = "/create"
    render(
      <SignedIn>
        <MobileNav />
      </SignedIn>
    )
    expect(links()).toEqual([
      ["Home", "/"],
      ["Explore", "/explore"],
      ["Create", "/create"],
      ["Library", "/me"],
    ])
    expect(screen.getByRole("link", { current: "page" })).toHaveTextContent(
      "Create"
    )
  })

  it("reaches every other sidebar destination and the account menu from Account", async () => {
    render(
      <SignedIn>
        <MobileNav />
      </SignedIn>
    )
    const tabs = links().map(([, href]) => href)
    await userEvent.click(screen.getByRole("button", { name: "Account" }))

    const items = (await screen.findAllByRole("menuitem")).map((item) =>
      item.getAttribute("href")
    )
    for (const item of mainNav) {
      expect([...tabs, ...items]).toContain(item.href)
    }
    expect(items).toEqual(
      expect.arrayContaining(["/labs", "/settings", "/settings/billing"])
    )
    expect(screen.getByRole("menuitem", { name: "Log out" })).toBeVisible()
  })

  it.each(["/settings/billing", "/playlists"])(
    "marks Account as current on %s, which has no tab of its own",
    (pathname) => {
      routerMock.pathname = pathname
      render(
        <SignedIn>
          <MobileNav />
        </SignedIn>
      )
      expect(screen.getByRole("button", { name: "Account" })).toHaveClass(
        "font-medium"
      )
    }
  )

  it("gives a signed-out visitor Pricing and Sign in, and no Log out", async () => {
    routerMock.pathname = "/search"
    window.history.replaceState(null, "", "/search?q=jazz")
    render(
      <AuthProvider>
        <MobileNav />
      </AuthProvider>
    )
    await screen.findByRole("link", { name: "Sign in" })
    expect(links()).toEqual([
      ["Home", "/"],
      ["Explore", "/explore"],
      ["Pricing", "/pricing"],
      ["Sign in", "/login?from=%2Fsearch%3Fq%3Djazz"],
    ])

    await userEvent.click(screen.getByRole("button", { name: "More" }))
    expect(
      (await screen.findAllByRole("menuitem")).map((item) => item.textContent)
    ).toEqual(["Search", "Feed", "Sign in", "Help"])
  })

  it("carries a signed-out visitor's ad tags on every tab and menu link (#909)", async () => {
    routerMock.pathname = "/explore"
    window.history.replaceState(null, "", "/explore?utm_source=youtube&ref=x")
    render(
      <AuthProvider>
        <MobileNav />
      </AuthProvider>
    )
    await screen.findByRole("link", { name: "Sign in" })
    expect(links()).toEqual([
      ["Home", "/?utm_source=youtube"],
      ["Explore", "/explore?utm_source=youtube"],
      ["Pricing", "/pricing?utm_source=youtube"],
      ["Sign in", "/login?from=%2Fexplore%3Futm_source%3Dyoutube%26ref%3Dx"],
    ])

    await userEvent.click(screen.getByRole("button", { name: "More" }))
    const menu = await screen.findAllByRole("menuitem")
    expect(menu.slice(0, 2).map((item) => item.getAttribute("href"))).toEqual([
      "/search?utm_source=youtube",
      "/feed?utm_source=youtube",
    ])
  })

  it("adds no tags once signed in", () => {
    window.history.replaceState(null, "", "/explore?utm_source=youtube")
    render(
      <SignedIn>
        <MobileNav />
      </SignedIn>
    )
    expect(screen.getByRole("link", { name: "Explore" })).toHaveAttribute(
      "href",
      "/explore"
    )
  })
})
