import { render, screen } from "@testing-library/react"
import { describe, expect, it, vi } from "vitest"

import HomePage from "@/app/page"
import { SIGNED_IN, SignedIn } from "@/test/signed-in"

vi.mock("@/components/explore/FeaturedSongs", () => ({
  FeaturedSongs: () => <div>featured songs</div>,
}))

describe("home page (#722)", () => {
  it("says what the product is and starts the visitor creating", () => {
    render(<HomePage />)

    expect(
      screen.getByRole("heading", { level: 1, name: "Auto Music Studio" })
    ).toBeInTheDocument()
    // Signed-out visitors reach /login?from=/create through the proxy gate on /create.
    expect(screen.getByRole("link", { name: "Get started" })).toHaveAttribute(
      "href",
      "/create"
    )
    expect(screen.getByRole("link", { name: "Explore music" })).toHaveAttribute(
      "href",
      "/explore"
    )
    expect(screen.getByRole("link", { name: "Pricing" })).toHaveAttribute(
      "href",
      "/pricing"
    )
    expect(screen.getByRole("link", { name: "Terms" })).toBeInTheDocument() // #805
    expect(screen.getByRole("link", { name: "Privacy" })).toBeInTheDocument()
    expect(screen.getByText("featured songs")).toBeInTheDocument() // #802
    expect(screen.queryByText(/placeholder|scaffold/i)).not.toBeInTheDocument()
  })

  it("marks the features that need Pro and says what Free covers (#809)", () => {
    render(<HomePage />)
    expect(
      screen
        .getAllByRole("heading", { level: 2 })
        .map((h) => h.textContent)
        .filter((title) => title?.endsWith("Pro"))
    ).toEqual(["Mix it in the StudioPro", "Master itPro"])
    expect(screen.getByText(/The Free plan covers/)).toBeInTheDocument()
  })

  it("marks the editing tools coming soon and promises only what works today", () => {
    render(<HomePage />)
    expect(
      screen.getByRole("heading", { level: 2, name: /Rework it/ })
    ).toHaveTextContent("Coming soon")
    expect(screen.queryByText(/stems|SoundCloud|cover art/i)).toBeNull()
    expect(screen.queryByText(/making and editing songs/)).toBeNull()
  })

  it("offers Sign in to a signed-out visitor only (#808)", () => {
    const { unmount } = render(
      <SignedIn
        value={{
          ...SIGNED_IN,
          user: null,
          accessToken: null,
          isAuthenticated: false,
        }}
      >
        <HomePage />
      </SignedIn>
    )
    expect(screen.getByRole("link", { name: "Sign in" })).toHaveAttribute(
      "href",
      "/login"
    )
    unmount()

    render(
      <SignedIn>
        <HomePage />
      </SignedIn>
    )
    expect(screen.queryByRole("link", { name: "Sign in" })).toBeNull()
  })
})
