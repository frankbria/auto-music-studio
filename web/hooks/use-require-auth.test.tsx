import { renderHook } from "@testing-library/react"
import { afterEach, expect, it, vi } from "vitest"

import { useRequireAuth } from "@/hooks/use-require-auth"

const replace = vi.fn()
vi.mock("next/navigation", () => ({
  usePathname: () => "/settings/billing",
  useRouter: () => ({ replace }),
}))
vi.mock("@/hooks/use-auth", () => ({
  useAuth: () => ({ isLoading: false, isAuthenticated: false }),
}))

afterEach(() => window.history.replaceState(null, "", "/"))

it("brings a signed-out visitor back to the same page and query (#804)", () => {
  window.history.replaceState(null, "", "/settings/billing?interval=year")
  renderHook(() => useRequireAuth())
  expect(replace).toHaveBeenCalledWith(
    `/login?from=${encodeURIComponent("/settings/billing?interval=year")}`
  )
})
