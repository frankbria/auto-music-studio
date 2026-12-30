import "@testing-library/jest-dom/vitest"
import { afterEach, beforeEach, vi } from "vitest"
import { cleanup } from "@testing-library/react"

import {
  setComingSoonForTests,
  setEditingModesForTests,
} from "@/lib/coming-soon"

import { routerMock } from "./test/router-mock"

// The editing tools' and voices' own suites exercise them; tests of the "coming soon" state turn it back on.
beforeEach(() => {
  setComingSoonForTests(false)
  // No API in unit tests: list only stems (which follows the list alone), and mark the list loaded so nothing is
  // fetched.
  setEditingModesForTests(["stems"])
})

// One shared router instance so a test capturing `const { push } = useRouter()`
// holds the same spy the component calls.
const mockRouter = {
  push: vi.fn(),
  replace: vi.fn(),
  prefetch: vi.fn(),
  back: vi.fn(),
  forward: vi.fn(),
  refresh: vi.fn(),
}

vi.mock("next/navigation", () => ({
  usePathname: () => routerMock.pathname,
  useRouter: () => mockRouter,
  useSearchParams: () => new URLSearchParams(window.location.search),
}))

// jsdom lacks the pointer-capture / scroll APIs Radix uses when opening menus.
const proto = window.Element.prototype as unknown as Record<string, unknown>
proto.hasPointerCapture ??= () => false
proto.setPointerCapture ??= () => {}
proto.releasePointerCapture ??= () => {}
proto.scrollIntoView ??= () => {}

// jsdom lacks ResizeObserver, which Radix's Slider observes on mount (US-17.3).
globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
}

// jsdom lacks IntersectionObserver too. Tests that drive it stub their own (FeedView); this default is what
// vi.unstubAllGlobals() restores, so a component still mounted after a test's own afterEach (it runs before the
// cleanup below) re-renders against a no-op observer instead of failing with "IntersectionObserver is not defined".
globalThis.IntersectionObserver ??= class {
  readonly root = null
  readonly rootMargin = "0px"
  readonly thresholds: ReadonlyArray<number> = []
  observe() {}
  unobserve() {}
  disconnect() {}
  takeRecords(): IntersectionObserverEntry[] {
    return []
  }
} as unknown as typeof IntersectionObserver

afterEach(() => {
  cleanup()
  routerMock.pathname = "/"
  vi.clearAllMocks()
  // The player store persists likes/dislikes to localStorage; clear it so state
  // doesn't leak between tests (US-17.6 added the dislike slice).
  window.localStorage.clear()
})
