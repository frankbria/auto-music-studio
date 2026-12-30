import { render, screen } from "@testing-library/react"
import { beforeEach, describe, expect, it, vi } from "vitest"

import { CreateActions } from "@/components/create/CreateActions"
import type { CreditsState } from "@/contexts/credits-context"

let state: CreditsState
vi.mock("@/contexts/credits-context", () => ({
  useCredits: () => ({ state, refresh: vi.fn() }),
}))
let modelCredits: number | null = null
vi.mock("@/contexts/model-selection-context", () => ({
  useSelectedModelCredits: () => modelCredits,
}))

const withBalance = (balance: number): CreditsState => ({
  phase: "ready",
  balance: { balance, tier: "free", upgrade_url: "/settings/billing" },
})

describe("CreateActions cost (#811)", () => {
  beforeEach(() => {
    state = { phase: "loading" }
    modelCredits = null
  })

  it("says a model's own price when it has one (ACE Music)", () => {
    state = withBalance(9)
    modelCredits = 3
    render(<CreateActions>x</CreateActions>)
    expect(screen.getByText("3 credits, 9 left")).toBeInTheDocument()
  })

  it("points at more credits when the balance is short of a model's own price", () => {
    state = withBalance(2)
    modelCredits = 3
    render(<CreateActions>x</CreateActions>)
    expect(
      screen.getByRole("link", { name: "Get more credits" })
    ).toBeInTheDocument()
  })

  it("says the standard price for a sound, even with a song model of its own price picked", () => {
    state = withBalance(9)
    modelCredits = 3
    render(<CreateActions sound>x</CreateActions>)
    expect(screen.getByText("1 credit, 9 left")).toBeInTheDocument()
  })

  it("says what Create costs and what is left", () => {
    state = withBalance(9)
    render(<CreateActions>x</CreateActions>)
    expect(screen.getByText("1 credit, 9 left")).toBeInTheDocument()
    expect(screen.queryByRole("link")).toBeNull()
  })

  it("points at more credits when the balance is short", () => {
    state = withBalance(0.5)
    render(<CreateActions>x</CreateActions>)
    expect(screen.getByText(/1 credit, 0.5 left/)).toBeInTheDocument()
    expect(
      screen.getByRole("link", { name: "Get more credits" })
    ).toHaveAttribute("href", "/settings/billing")
  })

  it("says when a new account's free credits come instead of 0 left", () => {
    state = {
      phase: "ready",
      balance: {
        balance: 0,
        tier: "free",
        upgrade_url: "/settings/billing",
        notice: "Your free credits arrive when you first create something.",
      },
    }
    render(<CreateActions>x</CreateActions>)
    expect(
      screen.getByText(
        /Your free credits arrive when you first create something./
      )
    ).toBeInTheDocument()
    expect(screen.queryByText(/0 left/)).toBeNull()
  })

  it("shows no number before the balance is known", () => {
    render(<CreateActions>x</CreateActions>)
    expect(screen.queryByText(/credit/)).toBeNull()
  })
})
