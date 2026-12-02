import { render, screen } from "@testing-library/react"
import { describe, expect, it, vi } from "vitest"

import { FirstRunHint } from "@/components/create/FirstRunHint"

let data: { total: number } | null
const useClips = vi.fn()
vi.mock("@/hooks/use-clips", () => ({
  useClips: (...args: unknown[]) => {
    useClips(...args)
    return { data }
  },
}))

describe("FirstRunHint (#811)", () => {
  it("shows only to an account with no clips, in any workspace", () => {
    data = { total: 0 }
    const { rerender } = render(<FirstRunHint refreshKey={0} />)
    expect(screen.getByText(/ready in about a minute/)).toBeInTheDocument()
    expect(useClips).toHaveBeenLastCalledWith(
      { per_page: 1 },
      { refreshKey: 0 }
    )

    data = { total: 2 }
    rerender(<FirstRunHint refreshKey={1} />)
    expect(screen.queryByText(/New here/)).toBeNull()
  })

  it("stays hidden until the clip count is known", () => {
    data = null
    const { container } = render(<FirstRunHint refreshKey={0} />)
    expect(container).toBeEmptyDOMElement()
  })
})
