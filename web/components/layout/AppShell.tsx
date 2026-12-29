import type { ReactNode } from "react"

import { BrandLink } from "@/components/brand/BrandMark"

import { MobileNav } from "./MobileNav"
import { RightPanel } from "./RightPanel"
import { Sidebar } from "./Sidebar"

/**
 * Three top zones of the application shell: sidebar + main + optional right
 * panel. Below `md` a bottom tab bar replaces the sidebar (#810). Reserves bottom
 * space for the playbar and the tab bar; the `BottomPlaybar`
 * itself is rendered as a sibling in the root layout (outside this container)
 * so its `position: fixed` stays viewport-anchored even if a future ancestor
 * here gains a `transform`/`will-change` and becomes a containing block.
 */
export function AppShell({
  children,
  rightPanel,
}: {
  children: ReactNode
  rightPanel?: ReactNode
}) {
  return (
    <div
      data-testid="app-shell"
      style={{ paddingBottom: "var(--bottom-bars-height)" }}
      className="flex h-svh w-full overflow-hidden"
    >
      {/* #340: the first Tab stop on every page skips the sidebar's links. */}
      <a
        href="#main-content"
        className="sr-only focus:not-sr-only focus:fixed focus:top-2 focus:left-2 focus:z-50 focus:rounded-md focus:bg-background focus:px-3 focus:py-2 focus:text-sm focus:font-medium focus:ring-3 focus:ring-ring/50"
      >
        Skip to content
      </a>
      <Sidebar />
      <div className="flex min-w-0 flex-1 flex-col">
        <header
          data-testid="mobile-brand-bar"
          className="flex h-12 shrink-0 items-center border-b border-border bg-sidebar px-4 md:hidden"
        >
          <BrandLink />
        </header>
        <main
          id="main-content"
          tabIndex={-1}
          className="min-h-0 flex-1 overflow-y-auto bg-background outline-none"
        >
          {children}
        </main>
      </div>
      <MobileNav />
      {rightPanel ? <RightPanel>{rightPanel}</RightPanel> : null}
    </div>
  )
}
