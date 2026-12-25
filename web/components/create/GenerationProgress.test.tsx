import { act, render, screen } from "@testing-library/react"
import { afterEach, describe, expect, it, vi } from "vitest"

import {
  GenerationProgress,
  SLOW_START_MESSAGE,
} from "@/components/create/GenerationProgress"

afterEach(() => vi.useRealTimers())

describe("GenerationProgress", () => {
  it("shows the model name and time estimate", () => {
    render(<GenerationProgress estimatedSeconds={30} modelName="Turbo" />)
    const status = screen.getByRole("status")
    expect(status).toHaveTextContent(/Turbo/)
    expect(status).toHaveTextContent(/~30s/)
  })

  it("omits the estimate when zero", () => {
    render(<GenerationProgress estimatedSeconds={0} modelName="Base" />)
    expect(screen.getByRole("status")).not.toHaveTextContent(/~/)
  })

  it("renders per-step progress when provided", () => {
    render(<GenerationProgress estimatedSeconds={10} progress="step 2 of 5" />)
    expect(screen.getByRole("status")).toHaveTextContent("step 2 of 5")
  })

  it("is honest about a slow start once the estimate has clearly passed", () => {
    vi.useFakeTimers()
    vi.setSystemTime(1_000_000)
    render(<GenerationProgress estimatedSeconds={60} startedAt={Date.now()} />)
    const status = screen.getByRole("status")
    expect(status).toHaveTextContent(/~60s/)
    expect(status).not.toHaveTextContent(SLOW_START_MESSAGE)

    act(() => vi.advanceTimersByTime(89_000)) // 1.5 x 60 s = 90 s
    expect(status).not.toHaveTextContent(SLOW_START_MESSAGE)

    act(() => vi.advanceTimersByTime(2_000))
    expect(status).toHaveTextContent(SLOW_START_MESSAGE)
    expect(status).not.toHaveTextContent(/~60s/) // never shown as a promise once passed
  })

  it("waits at least 90 seconds before calling a short song slow", () => {
    vi.useFakeTimers()
    vi.setSystemTime(1_000_000)
    render(<GenerationProgress estimatedSeconds={10} startedAt={Date.now()} />)
    act(() => vi.advanceTimersByTime(60_000))
    expect(screen.getByRole("status")).not.toHaveTextContent(SLOW_START_MESSAGE)
    act(() => vi.advanceTimersByTime(31_000))
    expect(screen.getByRole("status")).toHaveTextContent(SLOW_START_MESSAGE)
  })

  it("a job already past its estimate shows the slow line straight away", () => {
    vi.useFakeTimers()
    vi.setSystemTime(1_000_000)
    render(
      <GenerationProgress estimatedSeconds={60} startedAt={Date.now() - 600_000} />
    )
    act(() => vi.advanceTimersByTime(0))
    expect(screen.getByRole("status")).toHaveTextContent(SLOW_START_MESSAGE)
  })
})
