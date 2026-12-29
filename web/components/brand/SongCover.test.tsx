import { render } from "@testing-library/react"
import { describe, expect, it } from "vitest"

import { SongCover } from "@/components/brand/SongCover"

describe("SongCover", () => {
  it("is the same for the same song and differs between songs", () => {
    const first = render(<SongCover seed="clip-1" />).container.innerHTML
    const again = render(<SongCover seed="clip-1" />).container.innerHTML
    const other = render(<SongCover seed="clip-2" />).container.innerHTML
    expect(again).toBe(first)
    expect(other).not.toBe(first)
  })

  it("is decoration only", () => {
    const { container } = render(<SongCover seed="clip-1" />)
    expect(container.querySelector("svg")).toHaveAttribute("aria-hidden")
  })
})
