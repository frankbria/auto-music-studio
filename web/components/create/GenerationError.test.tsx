import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { describe, expect, it, vi } from "vitest"

import { GenerationError } from "@/components/create/GenerationError"

describe("GenerationError", () => {
  it("shows the message and wires Retry / Dismiss", async () => {
    const user = userEvent.setup()
    const onRetry = vi.fn()
    const onDismiss = vi.fn()
    render(
      <GenerationError
        message="Not enough credits."
        onRetry={onRetry}
        onDismiss={onDismiss}
      />
    )

    expect(screen.getByRole("alert")).toHaveTextContent("Not enough credits.")
    await user.click(screen.getByRole("button", { name: /retry/i }))
    expect(onRetry).toHaveBeenCalledOnce()
    await user.click(screen.getByRole("button", { name: /dismiss/i }))
    expect(onDismiss).toHaveBeenCalledOnce()
  })

  it("a song still running offers Check again, never Retry, and isn't shown as an error", async () => {
    const user = userEvent.setup()
    const onRetry = vi.fn()
    render(
      <GenerationError
        message="Still going."
        onRetry={onRetry}
        onDismiss={vi.fn()}
        stillRunning
      />
    )
    expect(screen.queryByRole("alert")).toBeNull()
    expect(screen.getByRole("status")).toHaveTextContent("Still going.")
    expect(screen.queryByRole("button", { name: /retry/i })).toBeNull()
    await user.click(screen.getByRole("button", { name: /check again/i }))
    expect(onRetry).toHaveBeenCalledOnce()
  })
})
