import { render, screen, waitFor, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

import { SimpleCreationForm } from "@/components/create/SimpleCreationForm"

vi.mock("@/hooks/use-auth", () => ({
  useAuth: () => ({ accessToken: "tok" }),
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

// The selected model; an ACE Music test sets it and the next test starts from "base" again.
let selectedModel = "base"
vi.mock("@/contexts/model-selection-context", () => ({
  useModelSelection: () => ({
    models: [
      { key: "base", display_name: "Base" },
      { key: "ace-music-v1.1", display_name: "ACE Music v1.1 Preview" },
    ],
    selectedModel,
    soundModel: "base",
    isLoading: false,
  }),
  useSelectedModelCredits: () => null,
}))

const submitGeneration = vi.fn()
vi.mock("@/lib/generate", () => ({
  submitGeneration: (...args: unknown[]) => submitGeneration(...args),
}))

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

describe("SimpleCreationForm", () => {
  it("says why Create is off once the description is left empty (#339)", async () => {
    const user = userEvent.setup()
    render(<SimpleCreationForm />)
    const description = screen.getByLabelText("Song description")

    await user.click(description)
    await user.tab()

    expect(description).toHaveAttribute("aria-invalid", "true")
    expect(description).toHaveAccessibleDescription(
      "Describe the song, or add lyrics, to create it."
    )
    expect(
      screen.getByRole("button", { name: /^create$/i })
    ).toHaveAccessibleDescription(
      "Describe the song, or add lyrics, to create it."
    )

    await user.type(description, "dreamy synthpop")
    expect(screen.queryByText(/Describe the song, or add lyrics/)).toBeNull()
  })

  it("starts with a prompt carried in from the home page, ready to create", () => {
    render(
      <SimpleCreationForm initialDescription="rainy lo-fi with soft piano" />
    )
    expect(screen.getByLabelText("Song description")).toHaveValue(
      "rainy lo-fi with soft piano"
    )
    expect(screen.getByRole("button", { name: /^create$/i })).toBeEnabled()
  })

  it("fills the box from an example, ready to edit and create (#811)", async () => {
    const user = userEvent.setup()
    render(<SimpleCreationForm />)
    const description = screen.getByLabelText("Song description")
    const examples = screen.getByRole("group", { name: "Example descriptions" })
    const [example] = within(examples).getAllByRole("button")
    const text = example.textContent

    await user.click(description)
    await user.click(example)

    expect(description).toHaveValue(text)
    expect(description).toHaveFocus()
    expect(createButton()).toBeEnabled()
    expect(examples).not.toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Clear all" }))
    expect(
      screen.getByRole("group", { name: "Example descriptions" })
    ).toBeInTheDocument()
  })

  it("keeps focus in the empty box while an example is being pressed (#811)", async () => {
    const user = userEvent.setup()
    render(<SimpleCreationForm />)
    const description = screen.getByLabelText("Song description")
    await user.click(description)
    const [example] = within(
      screen.getByRole("group", { name: "Example descriptions" })
    ).getAllByRole("button")

    await user.pointer({ keys: "[MouseLeft>]", target: example })

    expect(screen.queryByText(/Describe the song, or add lyrics/)).toBeNull()
  })

  function createButton() {
    return screen.getByRole("button", { name: /^creat/i })
  }

  it("disables Create when description and lyrics are both empty", () => {
    render(<SimpleCreationForm />)
    expect(createButton()).toBeDisabled()
  })

  it("enables Create once the description has content", async () => {
    const user = userEvent.setup()
    render(<SimpleCreationForm />)
    await user.type(
      screen.getByLabelText("Song description"),
      "a calm piano piece"
    )
    expect(createButton()).toBeEnabled()
  })

  it("reveals the lyrics textarea and enables Create from lyrics alone", async () => {
    const user = userEvent.setup()
    render(<SimpleCreationForm />)
    expect(screen.queryByLabelText("Lyrics")).not.toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: /lyrics/i }))
    const lyrics = screen.getByLabelText("Lyrics")
    expect(lyrics).toBeInTheDocument()

    await user.type(lyrics, "la la la")
    expect(createButton()).toBeEnabled()
  })

  it("disables Create again when lyrics are hidden after being the only input", async () => {
    const user = userEvent.setup()
    render(<SimpleCreationForm />)

    await user.click(screen.getByRole("button", { name: /lyrics/i }))
    await user.type(screen.getByLabelText("Lyrics"), "la la la")
    expect(createButton()).toBeEnabled()

    // Hiding the lyrics field must not leave Create enabled on hidden text.
    await user.click(screen.getByRole("button", { name: /lyrics/i }))
    expect(createButton()).toBeDisabled()
  })

  it("toggles the instrumental switch", async () => {
    const user = userEvent.setup()
    render(<SimpleCreationForm />)
    const toggle = screen.getByRole("switch", { name: "Instrumental" })
    expect(toggle).toHaveAttribute("aria-checked", "false")
    await user.click(toggle)
    expect(toggle).toHaveAttribute("aria-checked", "true")
  })

  it("submits, polls, and surfaces the completed clips", async () => {
    submitGeneration.mockResolvedValue({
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
    render(<SimpleCreationForm onGenerated={onGenerated} />)

    await user.type(screen.getByLabelText("Song description"), "dreamy")
    await user.click(screen.getByRole("switch", { name: "Instrumental" }))
    await user.click(createButton())

    expect(submitGeneration).toHaveBeenCalledWith(
      expect.objectContaining({ description: "dreamy", instrumental: true }),
      "tok",
      "base"
    )
    expect(
      await screen.findByText(/your 2 new clips are below/i)
    ).toBeInTheDocument()
    expect(onGenerated).toHaveBeenCalledOnce()
  })

  it("shows a model-aware time estimate while generating", async () => {
    submitGeneration.mockResolvedValue({
      status: "accepted",
      jobId: "job-1",
      estimatedSeconds: 30,
    })
    fetchJobStatus.mockResolvedValue({ kind: "pending" })
    const user = userEvent.setup()
    render(<SimpleCreationForm />)

    await user.type(screen.getByLabelText("Song description"), "dreamy")
    await user.click(createButton())

    const status = await screen.findByRole("status")
    expect(status).toHaveTextContent(/Base/)
    expect(status).toHaveTextContent(/~30s/)
  })

  it("shows an error with a working Retry when the job fails", async () => {
    submitGeneration.mockResolvedValue({
      status: "accepted",
      jobId: "job-1",
      estimatedSeconds: 5,
    })
    fetchJobStatus.mockResolvedValue({
      kind: "failed",
      error: "Generation failed.",
    })
    const user = userEvent.setup()
    render(<SimpleCreationForm />)

    await user.type(screen.getByLabelText("Song description"), "dreamy")
    await user.click(createButton())

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Generation failed."
    )
    await user.click(screen.getByRole("button", { name: /retry/i }))
    await waitFor(() => expect(submitGeneration).toHaveBeenCalledTimes(2))
  })

  it("Clear all resets the form fields", async () => {
    const user = userEvent.setup()
    render(<SimpleCreationForm />)
    const description = screen.getByLabelText("Song description")
    await user.type(description, "dreamy")
    expect(description).toHaveValue("dreamy")

    await user.click(screen.getByRole("button", { name: /clear all/i }))
    expect(screen.getByLabelText("Song description")).toHaveValue("")
    expect(createButton()).toBeDisabled()
  })

  it("opens the Add audio modal from the +Audio button", async () => {
    const user = userEvent.setup()
    render(<SimpleCreationForm />)
    await user.click(screen.getByRole("button", { name: /audio/i }))
    expect(
      await screen.findByRole("dialog", { name: /add audio/i })
    ).toBeInTheDocument()
  })

  it("attaches a voice as a removable chip and Clear all wipes it", async () => {
    const user = userEvent.setup()
    render(<SimpleCreationForm />)

    await user.click(screen.getByRole("button", { name: /voice/i }))
    await user.click(screen.getByRole("button", { name: /aria/i }))
    expect(screen.getByLabelText("Attached inputs")).toHaveTextContent("Aria")

    await user.click(screen.getByRole("button", { name: /clear all/i }))
    expect(screen.queryByLabelText("Attached inputs")).not.toBeInTheDocument()
  })

  it("sends the attached voice with the generation (US-25.4)", async () => {
    submitGeneration.mockResolvedValue({
      status: "accepted",
      jobId: "j1",
      estimatedSeconds: 30,
    })
    fetchJobStatus.mockResolvedValue({ status: "completed", clipIds: [] })
    const user = userEvent.setup()
    render(<SimpleCreationForm />)

    await user.type(screen.getByLabelText("Song description"), "a warm ballad")
    await user.click(screen.getByRole("button", { name: /voice/i }))
    await user.click(screen.getByRole("button", { name: /aria/i }))
    await user.click(createButton())

    await waitFor(() => expect(submitGeneration).toHaveBeenCalled())
    expect(submitGeneration.mock.calls[0][0]).toMatchObject({
      voiceModelId: "v1",
    })
  })

  it("reverts to the default voice once the chip is removed", async () => {
    submitGeneration.mockResolvedValue({
      status: "accepted",
      jobId: "j1",
      estimatedSeconds: 30,
    })
    fetchJobStatus.mockResolvedValue({ status: "completed", clipIds: [] })
    const user = userEvent.setup()
    render(<SimpleCreationForm />)

    await user.type(screen.getByLabelText("Song description"), "a warm ballad")
    await user.click(screen.getByRole("button", { name: /voice/i }))
    await user.click(screen.getByRole("button", { name: /aria/i }))
    await user.click(screen.getByRole("button", { name: /remove aria/i }))
    await user.click(createButton())

    await waitFor(() => expect(submitGeneration).toHaveBeenCalled())
    expect(submitGeneration.mock.calls[0][0].voiceModelId).toBeUndefined()
  })

  describe("with ACE Music picked (it writes no lyrics)", () => {
    beforeEach(() => {
      selectedModel = "ace-music-v1.1"
    })
    afterEach(() => {
      selectedModel = "base"
    })

    it("opens the lyrics field and asks for lyrics or Instrumental before Create", async () => {
      const user = userEvent.setup()
      render(<SimpleCreationForm />)
      expect(screen.getByLabelText("Lyrics")).toBeInTheDocument()
      expect(
        screen.queryByRole("button", { name: /^lyrics$/i })
      ).not.toBeInTheDocument()

      await user.type(
        screen.getByLabelText("Song description"),
        "a calm piano piece"
      )
      expect(createButton()).toBeDisabled()
      expect(
        screen.getByText(
          "ACE Music needs lyrics for a song with vocals. Add lyrics, choose Instrumental, or choose another model to have lyrics written for you."
        )
      ).toBeInTheDocument()
      expect(createButton()).toHaveAttribute(
        "aria-describedby",
        "song-lyrics-needed"
      )

      await user.type(screen.getByLabelText("Lyrics"), "la la la")
      expect(createButton()).toBeEnabled()
      expect(screen.queryByText(/needs lyrics/)).not.toBeInTheDocument()
    })

    it("creates an instrumental without lyrics", async () => {
      const user = userEvent.setup()
      render(<SimpleCreationForm />)
      await user.type(
        screen.getByLabelText("Song description"),
        "a calm piano piece"
      )
      await user.click(screen.getByRole("switch", { name: "Instrumental" }))
      expect(createButton()).toBeEnabled()
      expect(screen.queryByText(/needs lyrics/)).not.toBeInTheDocument()
    })
  })
})
