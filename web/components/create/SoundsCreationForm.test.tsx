import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { afterEach, describe, expect, it, vi } from "vitest"

import { SoundsCreationForm } from "@/components/create/SoundsCreationForm"

vi.mock("@/hooks/use-auth", () => ({
  useAuth: () => ({ accessToken: "tok" }),
}))

// The selected model; an ACE Music test sets it and the next test starts from "base" again.
let selectedModel = "base"
// The model a sound is made with; with ACE Music picked the context gives a song engine's model instead.
let soundModel = "base"
vi.mock("@/contexts/model-selection-context", () => ({
  useModelSelection: () => ({
    models: [
      { key: "base", display_name: "Base" },
      { key: "ace-music-v1.1", display_name: "ACE Music v1.1 Preview" },
    ],
    selectedModel,
    soundModel,
    isLoading: false,
  }),
  useSelectedModelCredits: () => null,
}))

// Stubbed so the unauthorized path's router.push("/login") never throws.
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn() }),
}))

const submitSoundsGeneration = vi.fn()
vi.mock("@/lib/generate", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/generate")>()
  return {
    ...actual,
    submitSoundsGeneration: (...args: unknown[]) =>
      submitSoundsGeneration(...args),
  }
})

const fetchJobStatus = vi.fn()
// The finished clips load by id and play through the global player (#801).
vi.mock("@/hooks/use-clip", () => ({
  useClip: (id: string) => ({
    clip: { id, title: `Song ${id}`, duration: 60 },
    loading: false,
  }),
}))
vi.mock("@/contexts/player-context", () => ({
  usePlayer: () => ({ dispatch: vi.fn() }),
}))

vi.mock("@/lib/job-status", () => ({
  fetchJobStatus: (...args: unknown[]) => fetchJobStatus(...args),
}))

afterEach(() => {
  vi.clearAllMocks()
})

describe("SoundsCreationForm", () => {
  const createButton = () => screen.getByRole("button", { name: /^create$/i })
  const oneShot = () => screen.getByRole("button", { name: "One-Shot" })
  const loop = () => screen.getByRole("button", { name: "Loop" })

  it("says what's missing beside each field, in the order to fix it (#339)", async () => {
    const user = userEvent.setup()
    render(<SoundsCreationForm />)
    const description = screen.getByLabelText("Sound description")
    const typeGroup = () => screen.getByRole("group", { name: "Sound type" })

    await user.click(description)
    await user.tab()

    expect(description).toHaveAttribute("aria-invalid", "true")
    expect(description).toHaveAccessibleDescription(
      "Add a description to create."
    )
    expect(screen.queryByText("Choose a sound type to create.")).toBeNull()

    await user.type(description, "a punchy kick")
    await user.tab()

    expect(description).toHaveAttribute("aria-invalid", "false")
    expect(typeGroup()).toHaveAccessibleDescription(
      "Choose a sound type to create."
    )

    await user.click(oneShot())
    expect(screen.queryByText("Choose a sound type to create.")).toBeNull()
  })

  it("puts an out-of-range loop BPM beside the BPM field (#339)", async () => {
    const user = userEvent.setup()
    render(<SoundsCreationForm />)
    await user.type(screen.getByLabelText("Sound description"), "a drum loop")
    await user.click(loop())
    await user.click(screen.getByLabelText("Auto"))
    await user.type(screen.getByLabelText("BPM"), "999")

    await user.click(createButton())

    const bpm = screen.getByLabelText("BPM")
    expect(bpm).toHaveAttribute("aria-invalid", "true")
    expect(bpm).toHaveAccessibleDescription(/BPM must be between/)
    expect(submitSoundsGeneration).not.toHaveBeenCalled()
    await user.clear(bpm)
    await user.type(bpm, "120")
    expect(bpm).toHaveAttribute("aria-invalid", "false")
    expect(screen.queryByText(/BPM must be between/)).toBeNull()
  })

  it("disables Create until both a description and a type are chosen", async () => {
    const user = userEvent.setup()
    render(<SoundsCreationForm />)
    expect(createButton()).toBeDisabled()

    // Description alone is not enough — the type is required.
    await user.type(screen.getByLabelText("Sound description"), "a punchy kick")
    expect(createButton()).toBeDisabled()

    await user.click(oneShot())
    expect(createButton()).toBeEnabled()
  })

  it("shows BPM and key only for loops, not one-shots", async () => {
    const user = userEvent.setup()
    render(<SoundsCreationForm />)

    await user.click(oneShot())
    expect(screen.queryByLabelText("BPM")).not.toBeInTheDocument()
    expect(screen.queryByLabelText("Key")).not.toBeInTheDocument()

    await user.click(loop())
    expect(screen.getByLabelText("BPM")).toBeInTheDocument()
    expect(screen.getByLabelText("Key")).toBeInTheDocument()
  })

  it("submits a one-shot, polls, and surfaces the completed clips", async () => {
    submitSoundsGeneration.mockResolvedValue({
      status: "accepted",
      jobId: "job-1",
      estimatedSeconds: 5,
    })
    fetchJobStatus.mockResolvedValue({
      kind: "completed",
      clipIds: ["c1", "c2"],
    })
    const onGenerated = vi.fn()
    const user = userEvent.setup()
    render(<SoundsCreationForm onGenerated={onGenerated} />)

    await user.type(screen.getByLabelText("Sound description"), "a punchy kick")
    await user.click(oneShot())
    await user.click(createButton())

    expect(submitSoundsGeneration).toHaveBeenCalledWith(
      expect.objectContaining({
        description: "a punchy kick",
        soundType: "one-shot",
      }),
      "tok",
      "base"
    )
    expect(
      await screen.findByText(/your 2 new clips are below/i)
    ).toBeInTheDocument()
    expect(onGenerated).toHaveBeenCalledOnce()
  })

  it("sends loop tempo and key with the request", async () => {
    submitSoundsGeneration.mockResolvedValue({
      status: "accepted",
      jobId: "job-2",
      estimatedSeconds: 5,
    })
    fetchJobStatus.mockResolvedValue({
      kind: "completed",
      clipIds: ["c1", "c2"],
    })
    const user = userEvent.setup()
    render(<SoundsCreationForm />)

    await user.type(
      screen.getByLabelText("Sound description"),
      "a driving bass loop"
    )
    await user.click(loop())
    await user.click(screen.getByRole("switch", { name: "Auto" })) // turn Auto off
    await user.type(screen.getByLabelText("BPM"), "128")
    await user.selectOptions(screen.getByLabelText("Key"), "A minor")
    await user.click(createButton())

    expect(submitSoundsGeneration).toHaveBeenCalledWith(
      expect.objectContaining({
        soundType: "loop",
        bpm: "128",
        key: "A minor",
      }),
      "tok",
      "base"
    )
    expect(
      await screen.findByText(/your 2 new clips are below/i)
    ).toBeInTheDocument()
  })

  it("surfaces an error notice when generation fails", async () => {
    submitSoundsGeneration.mockResolvedValue({
      status: "error",
      detail: "Server error",
    })
    const user = userEvent.setup()
    render(<SoundsCreationForm />)

    await user.type(screen.getByLabelText("Sound description"), "a punchy kick")
    await user.click(oneShot())
    await user.click(createButton())

    expect(await screen.findByRole("alert")).toHaveTextContent(/server error/i)
  })

  it("Clear all resets the description and type", async () => {
    const user = userEvent.setup()
    render(<SoundsCreationForm />)
    const description = screen.getByLabelText("Sound description")
    await user.type(description, "a punchy kick")
    await user.click(oneShot())
    expect(createButton()).toBeEnabled()

    await user.click(screen.getByRole("button", { name: /clear all/i }))
    expect(screen.getByLabelText("Sound description")).toHaveValue("")
    expect(createButton()).toBeDisabled()
  })

  it("makes a sound with the sound model, not ACE Music, when ACE Music is picked for songs", async () => {
    selectedModel = "ace-music-v1.1"
    soundModel = "base"
    submitSoundsGeneration.mockResolvedValue({
      status: "accepted",
      jobId: "job-1",
      estimatedSeconds: 5,
    })
    fetchJobStatus.mockResolvedValue({ kind: "completed", clipIds: ["c1"] })
    const user = userEvent.setup()
    render(<SoundsCreationForm />)
    await user.type(screen.getByLabelText("Sound description"), "a punchy kick")
    await user.click(oneShot())
    await user.click(createButton())
    expect(submitSoundsGeneration).toHaveBeenCalledWith(
      expect.anything(),
      "tok",
      "base"
    )
    selectedModel = "base"
  })
})
