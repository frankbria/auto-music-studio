import { render, screen, within } from "@testing-library/react"
import { describe, expect, it, vi } from "vitest"

import HomePage from "@/app/page"
import { SIGNED_IN, SignedIn } from "@/test/signed-in"

vi.mock("@/components/explore/FeaturedSongs", () => ({
  FeaturedSongs: () => <div>featured songs</div>,
}))

describe("home page (#722)", () => {
  it("leads with the offer and a prompt box that carries the idea to Create", () => {
    render(<HomePage />)

    expect(
      screen.getByRole("heading", {
        level: 1,
        name: "Original music you own. Make your first song free.",
      })
    ).toBeInTheDocument()
    const prompt = screen.getByLabelText("Describe your song")
    expect(prompt).toHaveAttribute("name", "prompt")
    const form = prompt.closest("form")!
    expect(form).toHaveAttribute("action", "/create")
    expect(form).toHaveAttribute("method", "get")
    expect(
      screen.getByRole("button", { name: "Make a song free" })
    ).toHaveAttribute("type", "submit")
    expect(screen.getByText("featured songs")).toBeInTheDocument() // #802
  })

  it("says under the prompt that the free songs renew while the account is used", () => {
    render(<HomePage />)
    expect(
      screen.getByText(
        "Free to start, no card. 10 songs a month while you keep using it, 2 versions each."
      )
    ).toBeInTheDocument()
  })

  it("carries a link's ad tags on to Create, and nothing else", () => {
    window.history.replaceState(
      null,
      "",
      "/?utm_source=tiktok&utm_medium=paid&ref=x"
    )
    try {
      render(<HomePage />)
      const form = screen.getByLabelText("Describe your song").closest("form")!
      const hidden = Array.from(
        form.querySelectorAll<HTMLInputElement>('input[type="hidden"]')
      ).map((i) => [i.name, i.value])
      expect(hidden).toEqual([
        ["utm_source", "tiktok"],
        ["utm_medium", "paid"],
      ])
      expect(
        screen.getAllByRole("link", { name: "Make a song free" })[0]
      ).toHaveAttribute("href", "/create?utm_source=tiktok&utm_medium=paid")
      // A visitor who looks around first keeps them too: Pricing and Explore carry them on.
      expect(
        screen.getByRole("link", { name: "See plans and prices" })
      ).toHaveAttribute("href", "/pricing?utm_source=tiktok&utm_medium=paid")
      expect(
        screen.getByRole("link", { name: "Explore music" })
      ).toHaveAttribute("href", "/explore?utm_source=tiktok&utm_medium=paid")
    } finally {
      window.history.replaceState(null, "", "/")
    }
  })

  it("renders the Plans call to action as a button, and the sign-in link in readable text", () => {
    render(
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
    const links = screen.getAllByRole("link", { name: "Make a song free" })
    expect(links[0]).toHaveAttribute("data-slot", "button")
    expect(
      screen.getByRole("link", { name: "Sign in" }).parentElement
    ).toHaveClass("text-foreground")
  })

  it("adds no fields when the visitor came without ad tags", () => {
    render(<HomePage />)
    const form = screen.getByLabelText("Describe your song").closest("form")!
    expect(form.querySelectorAll('input[type="hidden"]')).toHaveLength(0)
    expect(
      screen.getAllByRole("link", { name: "Make a song free" })[0]
    ).toHaveAttribute("href", "/create")
  })

  it("keeps Explore, Pricing and the legal pages one tap away", () => {
    render(<HomePage />)
    expect(screen.getByRole("link", { name: "Explore music" })).toHaveAttribute(
      "href",
      "/explore"
    )
    expect(
      screen.getByRole("link", { name: "See plans and prices" })
    ).toHaveAttribute("href", "/pricing")
    expect(screen.getByRole("link", { name: "Terms" })).toBeInTheDocument() // #805
    expect(screen.getByRole("link", { name: "Privacy" })).toBeInTheDocument()
    expect(screen.queryByText(/placeholder|scaffold/i)).not.toBeInTheDocument()
  })

  it("marks Pro tools and tools that are coming soon, and promises only what works today", () => {
    render(<HomePage />)
    const titles = screen
      .getAllByRole("heading", { level: 3 })
      .map((h) => h.textContent)
    expect(titles).toContain("Master itPro")
    expect(titles).toContain("Mix it in the StudioPro")
    expect(titles).toContain("Rework it")
    expect(titles).toContain("StemsPro")
    expect(screen.queryByText(/MIDI/)).toBeNull()
    expect(screen.queryByText(/SoundCloud|cover art|mobile app/i)).toBeNull()
  })

  it("compares honestly, losses included, with its date and sources", () => {
    render(<HomePage />)
    const table = screen.getByRole("table")
    expect(table).toHaveTextContent("Lowest paid plan")
    expect(table).toHaveTextContent("24 USD a month")
    expect(table).toHaveTextContent(
      "From 6 USD a month billed yearly (10 USD monthly)"
    )
    expect(table).toHaveTextContent("10 songs a month, 2 versions each")
    expect(within(table).getAllByLabelText("Not compared")).toHaveLength(1)
    expect(screen.getByText(/Compared on 29 Dec 2026/)).toHaveTextContent(
      "checked in the Mozart app on 30 Dec 2026"
    )
    expect(
      screen.getByRole("link", { name: "suno.com/pricing" })
    ).toHaveAttribute("href", "https://suno.com/pricing")
  })

  it("shows Mozart AI's free plan as checked in its app", () => {
    render(<HomePage />)
    const table = screen.getByRole("table")
    for (const row of [
      "Commercial use on the free plan",
      "Buy extra credits without a subscription",
    ]) {
      const cells = within(
        within(table).getByRole("rowheader", { name: row }).closest("tr")!
      ).getAllByRole("cell")
      expect(within(cells[0]).getByLabelText("Yes")).toBeInTheDocument()
      expect(within(cells[2]).getByLabelText("No")).toBeInTheDocument()
    }
  })

  it("stacks the comparison into one card per row on phones", () => {
    render(<HomePage />)
    const cards = within(screen.getByRole("list", { name: "Comparison" }))
    const card = cards
      .getByRole("heading", { level: 3, name: "Lowest paid plan" })
      .closest("li")!
    expect(card).toHaveClass("rounded-lg")
    expect(within(card).getByText("Auto Music Studio")).toBeInTheDocument()
    expect(card).toHaveTextContent("24 USD a month")
    expect(card).toHaveTextContent("Suno")
    expect(screen.getByRole("list", { name: "Comparison" })).toHaveClass(
      "sm:hidden"
    )
    expect(screen.getByRole("table").parentElement).toHaveClass(
      "hidden",
      "sm:block"
    )
    expect(screen.getByRole("table")).not.toHaveClass("min-w-[34rem]")
  })

  it("says how the free credits work, as the plans do", () => {
    render(<HomePage />)
    expect(
      screen.getByText(
        /Your free credits start with your first creation and renew each month while you keep using your account./
      )
    ).toBeInTheDocument()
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
