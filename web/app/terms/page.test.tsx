import { render, screen } from "@testing-library/react"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

import PrivacyPage from "@/app/privacy/page"
import TermsPage from "@/app/terms/page"

beforeEach(() => {
  for (const name of [
    "LEGAL_OPERATOR_NAME",
    "LEGAL_CONTACT_EMAIL",
    "LEGAL_GOVERNING_LAW",
    "LEGAL_EFFECTIVE_DATE",
  ])
    vi.stubEnv(name, "")
})
afterEach(() => vi.unstubAllEnvs())

describe("legal pages (#805)", () => {
  it("marks every unset detail, and names the product as the operator", async () => {
    const { container } = render(await TermsPage())

    expect(
      screen.getByRole("heading", { level: 1, name: "Terms of Service" })
    ).toBeInTheDocument()
    expect(container).toHaveTextContent("Last updated: [to be confirmed]")
    expect(container).toHaveTextContent("operated by Auto Music Studio (")
    expect(container).toHaveTextContent("the laws of [to be confirmed],")
  })

  it("allows commercial use of output on every plan, without undoing the disclaimer", async () => {
    const { container } = render(await TermsPage())

    expect(container).toHaveTextContent(
      "You may use Your Output commercially, for example in videos, podcasts, games or releases, on every plan, including Free."
    )
    expect(container).toHaveTextContent(
      "we do not promise that any particular output is fit for commercial release"
    )
    expect(container).toHaveTextContent(
      "ACCURATE, ORIGINAL OR FIT FOR COMMERCIAL RELEASE."
    )
  })

  it("says exactly what the free-credit browser cookie holds", async () => {
    const { container } = render(await PrivacyPage())

    expect(container).toHaveTextContent(
      "it holds only the date it runs out (30 days after the account that claimed them was opened), nothing else about you, and is used for nothing else."
    )
  })

  it("fills in what the deployment sets", async () => {
    vi.stubEnv("LEGAL_OPERATOR_NAME", "Example Music LLC")
    vi.stubEnv("LEGAL_CONTACT_EMAIL", "legal@example.com")
    vi.stubEnv("LEGAL_GOVERNING_LAW", "Exampleland")
    vi.stubEnv("LEGAL_EFFECTIVE_DATE", "January 1, 2027")
    const { container } = render(await TermsPage())

    expect(container).toHaveTextContent("operated by Example Music LLC (")
    expect(container).toHaveTextContent("the laws of Exampleland,")
    expect(container).toHaveTextContent("Last updated: January 1, 2027")
    for (const link of screen.getAllByRole("link", {
      name: "legal@example.com",
    }))
      expect(link).toHaveAttribute("href", "mailto:legal@example.com")
    expect(container).not.toHaveTextContent("[to be confirmed]")
  })

  it("names the open-source music model and its licences", async () => {
    const { container } = render(await TermsPage())

    expect(container).toHaveTextContent(
      "Songs are made by ACE-Step 1.5, an open-source music generation model"
    )
    expect(container).toHaveTextContent(
      "released under the MIT License, Copyright (c) 2026 ACEStep"
    )
    expect(container).toHaveTextContent("released under the Apache License 2.0")
    expect(container).toHaveTextContent(
      "We did not train the model and cannot check that statement ourselves."
    )
  })

  it.each([
    ["terms", TermsPage, 13],
    ["privacy", PrivacyPage, 9],
  ])("renders all of %s with no raw Markdown", async (_, Page, sections) => {
    const { container } = render(await Page())

    expect(screen.getAllByRole("heading", { level: 2 })).toHaveLength(sections)
    expect(container.textContent).not.toMatch(/\{\{|\*\*|##|^_|^- /m)
  })
  it("names Modal, what it receives, how long it keeps it, and no training", async () => {
    const { container } = render(await PrivacyPage())
    expect(container).toHaveTextContent(
      "Modal (Modal Labs, Inc.), which makes songs for us when our usual graphics-card provider has none free"
    )
    expect(container).toHaveTextContent("never your name or email address")
    expect(container).toHaveTextContent(
      "Modal keeps the request and the song it makes for up to 7 days, then deletes them, and does not use them to train AI models"
    )
    expect(container).toHaveTextContent("Songs made on Modal are also kept by Modal for up to 7 days after they are made")
  })
})
