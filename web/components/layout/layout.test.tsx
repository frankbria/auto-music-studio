import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { describe, expect, it } from "vitest"

import { LAYOUT } from "@/lib/constants/layout"
import {
  AppShell,
  BottomPlaybar,
  RightPanel,
  Sidebar,
} from "@/components/layout"
import { PlayerProvider } from "@/contexts/player-context"

describe("layout constants", () => {
  it("define the shell dimensions and a layered z-index scale", () => {
    expect(LAYOUT.sidebarWidth).toBe(64)
    expect(LAYOUT.playbarHeight).toBe(72)
    expect(LAYOUT.rightPanelWidth).toBe(320)
    // playbar must sit above the sidebar, which sits above the right panel
    expect(LAYOUT.z.playbar).toBeGreaterThan(LAYOUT.z.sidebar)
    expect(LAYOUT.z.sidebar).toBeGreaterThan(LAYOUT.z.rightPanel)
  })
})

describe("AppShell", () => {
  it("renders children inside the main region on every route", () => {
    render(
      <AppShell>
        <p>route content</p>
      </AppShell>
    )
    const main = screen.getByRole("main")
    expect(main).toHaveTextContent("route content")
  })

  it("offers Skip to content as the first stop, landing in the main region (#340)", async () => {
    render(
      <AppShell>
        <p>route content</p>
      </AppShell>
    )

    await userEvent.tab()

    const skip = screen.getByRole("link", { name: "Skip to content" })
    expect(skip).toHaveFocus()
    expect(skip).toHaveAttribute("href", "#main-content")
    const main = screen.getByRole("main")
    expect(main).toHaveAttribute("id", "main-content")
    expect(main).toHaveAttribute("tabindex", "-1")
  })

  it("puts the Sound peak mark and name in a top bar on phones only", () => {
    render(<AppShell>x</AppShell>)
    const bar = screen.getByTestId("mobile-brand-bar")
    expect(bar).toHaveClass("md:hidden")
    expect(bar).toHaveTextContent("Auto Music Studio")
    expect(bar.querySelector('a[href="/"]')).not.toBeNull()
  })

  it("always renders the sidebar", () => {
    render(<AppShell>x</AppShell>)
    expect(screen.getByTestId("app-sidebar")).toBeInTheDocument()
  })

  it("does not render the playbar itself (root layout renders it as a sibling)", () => {
    render(<AppShell>x</AppShell>)
    expect(screen.queryByTestId("app-playbar")).not.toBeInTheDocument()
  })

  it("reserves bottom space for the fixed playbar so content is not hidden", () => {
    render(<AppShell>x</AppShell>)
    // Inline style, not toHaveStyle: jsdom 31's getComputedStyle resolves var(), and the
    // tests never define the variable, so the computed value is the property's initial one.
    expect(screen.getByTestId("app-shell").style.paddingBottom).toBe(
      "var(--bottom-bars-height)"
    )
  })

  it("only renders the right panel when rightPanel content is provided", () => {
    const { rerender } = render(<AppShell>x</AppShell>)
    expect(screen.queryByTestId("app-right-panel")).not.toBeInTheDocument()

    rerender(<AppShell rightPanel={<span>context</span>}>x</AppShell>)
    expect(screen.getByTestId("app-right-panel")).toBeInTheDocument()
  })
})

describe("Sidebar", () => {
  it("is a fixed-width icon bar above main content", () => {
    render(<Sidebar />)
    const el = screen.getByTestId("app-sidebar")
    expect(el).toHaveStyle({ width: `${LAYOUT.sidebarWidth}px` })
    expect(el.className).toContain(`z-${LAYOUT.z.sidebar}`)
  })
})

describe("RightPanel", () => {
  it("renders its children and hides below the lg breakpoint", () => {
    render(<RightPanel>contextual content area</RightPanel>)
    const el = screen.getByTestId("app-right-panel")
    expect(el).toHaveTextContent("contextual content area")
    // hidden by default, shown only at lg and up
    expect(el.className).toContain("hidden")
    expect(el.className).toContain("lg:flex")
  })
})

describe("BottomPlaybar", () => {
  it("is fixed to the viewport bottom above all other zones", () => {
    render(
      <PlayerProvider>
        <BottomPlaybar />
      </PlayerProvider>
    )
    const el = screen.getByTestId("app-playbar")
    expect(el.className).toContain("fixed")
    // On a phone it sits on the tab bar, whose height is 0 from md up (#810).
    expect(el.style.bottom).toBe("var(--tabbar-height)")
    expect(el.className).toContain(`z-${LAYOUT.z.playbar}`)
    expect(el.style.height).toBe("var(--playbar-height)")
  })
})
