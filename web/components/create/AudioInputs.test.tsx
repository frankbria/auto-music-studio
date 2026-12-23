import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { useState } from "react"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

import {
  AudioInputs,
  EMPTY_AUDIO_INPUTS,
  type AudioInputsValue,
} from "@/components/create/AudioInputs"
import { setComingSoonForTests } from "@/lib/coming-soon"

vi.mock("@/hooks/use-clips", () => ({
  useClips: () => ({ data: null, loading: false }),
}))
vi.mock("@/hooks/use-auth", () => ({
  useAuth: () => ({ accessToken: "token-1" }),
}))
// The Add Voice modal reads the musician's real library (US-25.4).
vi.mock("@/hooks/use-voice-models", () => ({
  useVoiceModels: () => ({
    state: {
      phase: "ready",
      models: [
        {
          id: "v1",
          name: "Aria",
          description: "Warm and breathy",
          status: "ready",
          reference_count: 3,
          job_id: null,
          error: null,
          created_at: "2026-01-01T00:00:00Z",
        },
      ],
    },
  }),
}))
vi.mock("@/hooks/use-workspaces", () => ({
  useWorkspaces: () => ({ workspaces: [], defaultWorkspace: null }),
}))

beforeEach(() => {
  URL.createObjectURL = vi.fn(() => "blob:mock")
  URL.revokeObjectURL = vi.fn()
})

afterEach(() => vi.clearAllMocks())

// Stateful harness mirroring how the forms own the selections.
function Harness() {
  const [value, setValue] = useState<AudioInputsValue>(EMPTY_AUDIO_INPUTS)
  return (
    <AudioInputs
      value={value}
      onChange={(patch) => setValue((v) => ({ ...v, ...patch }))}
    />
  )
}

describe("AudioInputs", () => {
  it("renders the three trigger buttons", () => {
    render(<Harness />)
    expect(screen.getByRole("button", { name: /audio/i })).toBeInTheDocument()
    expect(screen.getByRole("button", { name: /voice/i })).toBeInTheDocument()
    expect(
      screen.getByRole("button", { name: /inspiration/i })
    ).toBeInTheDocument()
  })

  it("marks custom voices coming soon and won't open the picker", async () => {
    setComingSoonForTests(true)
    render(<Harness />)
    const voice = screen.getByRole("button", { name: /voice/i })
    expect(voice).toBeDisabled()
    expect(voice).toHaveTextContent("Coming soon")
    // Reference audio and inspiration don't need a custom voice, so they stay.
    expect(screen.getByRole("button", { name: /audio/i })).toBeEnabled()
    expect(screen.getByRole("button", { name: /inspiration/i })).toBeEnabled()
  })

  it("shows a removable chip after selecting a voice", async () => {
    const user = userEvent.setup()
    render(<Harness />)

    await user.click(screen.getByRole("button", { name: /voice/i }))
    await user.click(screen.getByRole("button", { name: /aria/i }))

    // Chip appears with the voice name.
    const chips = screen.getByLabelText("Attached inputs")
    expect(chips).toHaveTextContent("Aria")

    // Removing it clears the chip.
    await user.click(screen.getByRole("button", { name: /remove aria/i }))
    expect(screen.queryByLabelText("Attached inputs")).not.toBeInTheDocument()
  })
})
