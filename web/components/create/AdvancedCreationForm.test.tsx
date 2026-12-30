import { render, screen, waitFor, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

import { AdvancedCreationForm } from "@/components/create/AdvancedCreationForm"
import { STYLE_SUGGESTIONS } from "@/lib/profile"

vi.mock("@/hooks/use-auth", () => ({
  useAuth: () => ({ accessToken: "tok" }),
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

const submitAdvancedGeneration = vi.fn()
vi.mock("@/lib/generate", async (importActual) => {
  const actual = await importActual<typeof import("@/lib/generate")>()
  return {
    ...actual,
    submitAdvancedGeneration: (...args: unknown[]) =>
      submitAdvancedGeneration(...args),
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

afterEach(() => vi.clearAllMocks())

function createButton() {
  return screen.getByRole("button", { name: /^create$/i })
}

describe("AdvancedCreationForm", () => {
  it("puts an out-of-range BPM beside the BPM field, opening More Options to show it (#339)", async () => {
    const user = userEvent.setup()
    render(<AdvancedCreationForm />)
    await user.type(screen.getByLabelText("Styles"), "rock")
    await user.click(screen.getByRole("button", { name: "More Options" }))
    await user.click(screen.getAllByLabelText("Auto")[0])
    await user.type(screen.getByLabelText("BPM"), "999")
    await user.click(screen.getByRole("button", { name: "More Options" }))

    await user.click(screen.getByRole("button", { name: /^create$/i }))

    const bpm = screen.getByLabelText("BPM")
    expect(bpm).toBeVisible()
    expect(bpm).toHaveAttribute("aria-invalid", "true")
    expect(bpm).toHaveAccessibleDescription(/BPM must be between/)
    expect(submitAdvancedGeneration).not.toHaveBeenCalled()
    expect(
      screen.getByRole("button", { name: "More Options" })
    ).toHaveAttribute("aria-expanded", "true")

    await user.clear(bpm)
    await user.type(bpm, "120")
    expect(bpm).toHaveAttribute("aria-invalid", "false")
    expect(screen.queryByText(/BPM must be between/)).toBeNull()
  })

  it("says a style or lyrics is needed once Styles is left empty (#339)", async () => {
    const user = userEvent.setup()
    render(<AdvancedCreationForm />)
    const styles = screen.getByLabelText("Styles")

    await user.click(styles)
    await user.tab()

    expect(styles).toHaveAccessibleDescription(
      "Add a style or lyrics to create."
    )
  })

  it("renders the lyrics panel with structure-tag placeholder and a vocal language selector", () => {
    render(<AdvancedCreationForm />)
    expect(screen.getByPlaceholderText(/\[Verse 1\]/)).toBeInTheDocument()
    expect(
      screen.getByRole("combobox", { name: /vocal language/i })
    ).toBeInTheDocument()
  })

  it("keeps Create disabled until there is a style or lyrics", async () => {
    const user = userEvent.setup()
    render(<AdvancedCreationForm />)
    expect(createButton()).toBeDisabled()
    await user.type(screen.getByLabelText("Styles"), "rock")
    expect(createButton()).toBeEnabled()
  })

  it("lets style pills and the styles textarea both contribute", async () => {
    const user = userEvent.setup()
    render(<AdvancedCreationForm />)
    await user.type(screen.getByLabelText("Styles"), "cinematic")

    const pill = screen
      .getAllByRole("button")
      .find((b) =>
        (STYLE_SUGGESTIONS as readonly string[]).includes(
          b.textContent?.trim() ?? ""
        )
      )
    expect(pill).toBeDefined()
    await user.click(pill!)
    expect(screen.getByLabelText("Selected tags")).toBeInTheDocument()
  })

  it("expands and collapses the More Options section", async () => {
    const user = userEvent.setup()
    render(<AdvancedCreationForm />)
    const toggle = screen.getByRole("button", { name: /more options/i })
    // The panel is always in the DOM (so aria-controls resolves) but hidden when
    // collapsed; assert visibility rather than presence.
    expect(screen.getByLabelText("BPM")).not.toBeVisible()
    await user.click(toggle)
    expect(screen.getByLabelText("BPM")).toBeVisible()
    expect(screen.getByLabelText(/weirdness/i)).toBeVisible()
    await user.click(toggle)
    expect(screen.getByLabelText("BPM")).not.toBeVisible()
  })

  it("restores the styles field after Clear via Undo", async () => {
    const user = userEvent.setup()
    render(<AdvancedCreationForm />)
    const styles = screen.getByLabelText("Styles")
    await user.type(styles, "rock")

    const stylesSection = screen.getByRole("region", { name: "Styles panel" })
    await user.click(
      within(stylesSection).getByRole("button", { name: /clear/i })
    )
    expect(styles).toHaveValue("")

    // Undo pops the empty entry pushed by Clear, restoring the prior text.
    await user.click(
      within(stylesSection).getByRole("button", { name: /undo/i })
    )
    expect(screen.getByLabelText("Styles")).toHaveValue("rock")
  })

  it("validates BPM range before submitting", async () => {
    const user = userEvent.setup()
    render(<AdvancedCreationForm />)
    await user.type(screen.getByLabelText("Styles"), "rock")
    await user.click(screen.getByRole("button", { name: /more options/i }))
    await user.click(screen.getByRole("switch", { name: "Auto" })) // turn Auto off
    await user.type(screen.getByLabelText("BPM"), "300")
    await user.click(createButton())

    expect(screen.getByRole("alert")).toHaveTextContent(/bpm/i)
    expect(submitAdvancedGeneration).not.toHaveBeenCalled()
  })

  it("submits a valid form, polls, and surfaces the completed clips", async () => {
    submitAdvancedGeneration.mockResolvedValue({
      status: "accepted",
      jobId: "job-1",
      estimatedSeconds: 20,
    })
    fetchJobStatus.mockResolvedValue({
      kind: "completed",
      clipIds: ["c1", "c2"],
    })
    const onGenerated = vi.fn()
    const user = userEvent.setup()
    render(<AdvancedCreationForm onGenerated={onGenerated} />)
    await user.type(screen.getByLabelText("Styles"), "orchestral")
    await user.click(createButton())

    expect(submitAdvancedGeneration).toHaveBeenCalledWith(
      expect.objectContaining({ styles: "orchestral" }),
      "tok",
      "base"
    )
    expect(
      await screen.findByText(/your 2 new clips are below/i)
    ).toBeInTheDocument()
    expect(onGenerated).toHaveBeenCalledOnce()
  })

  it("shows a model-aware estimate while polling and recovers via Retry", async () => {
    submitAdvancedGeneration.mockResolvedValue({
      status: "accepted",
      jobId: "job-1",
      estimatedSeconds: 45,
    })
    fetchJobStatus.mockResolvedValueOnce({
      kind: "failed",
      error: "Generation failed.",
    })
    const user = userEvent.setup()
    render(<AdvancedCreationForm />)
    await user.type(screen.getByLabelText("Styles"), "orchestral")
    await user.click(createButton())

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Generation failed."
    )
    fetchJobStatus.mockResolvedValue({ kind: "pending" })
    await user.click(screen.getByRole("button", { name: /retry/i }))
    const status = await screen.findByRole("status")
    expect(status).toHaveTextContent(/Base/)
    expect(status).toHaveTextContent(/~45s/)
  })

  it("Clear all resets the styles field", async () => {
    const user = userEvent.setup()
    render(<AdvancedCreationForm />)
    const styles = screen.getByLabelText("Styles")
    await user.type(styles, "orchestral")
    await user.click(screen.getByRole("button", { name: /clear all/i }))
    expect(screen.getByLabelText("Styles")).toHaveValue("")
    expect(createButton()).toBeDisabled()
  })

  it("shows the enhance input and a coming-soon notice on apply", async () => {
    const user = userEvent.setup()
    render(<AdvancedCreationForm />)
    await user.click(screen.getByRole("button", { name: /enhance/i }))
    await user.type(
      screen.getByLabelText(/enhancement prompt/i),
      "make it darker"
    )
    await user.click(screen.getByRole("button", { name: /apply/i }))
    expect(screen.getByRole("status")).toHaveTextContent(/coming soon/i)
  })

  it("sends the attached voice with the generation (US-25.4)", async () => {
    submitAdvancedGeneration.mockResolvedValue({
      status: "accepted",
      jobId: "j1",
      estimatedSeconds: 30,
    })
    const user = userEvent.setup()
    render(<AdvancedCreationForm />)

    await user.type(screen.getByLabelText("Styles"), "orchestral")
    await user.click(screen.getByRole("button", { name: /voice/i }))
    await user.click(screen.getByRole("button", { name: /aria/i }))
    await user.click(createButton())

    await waitFor(() => expect(submitAdvancedGeneration).toHaveBeenCalled())
    expect(submitAdvancedGeneration.mock.calls[0][0]).toMatchObject({
      voiceModelId: "v1",
    })
  })

  it("sends the Song title with the generation (#734)", async () => {
    submitAdvancedGeneration.mockResolvedValue({
      status: "accepted",
      jobId: "j1",
      estimatedSeconds: 30,
    })
    const user = userEvent.setup()
    render(<AdvancedCreationForm />)

    await user.type(screen.getByLabelText("Styles"), "orchestral")
    await user.click(screen.getByRole("button", { name: "More Options" }))
    await user.type(screen.getByLabelText("Song title"), "Night Drive")
    await user.click(createButton())

    await waitFor(() => expect(submitAdvancedGeneration).toHaveBeenCalled())
    expect(submitAdvancedGeneration.mock.calls[0][0]).toMatchObject({
      title: "Night Drive",
    })
  })

  describe("with ACE Music picked", () => {
    beforeEach(() => {
      selectedModel = "ace-music-v1.1"
    })
    afterEach(() => {
      selectedModel = "base"
    })

    it("has no Auto lyrics and asks for lyrics or Instrumental before Create", async () => {
      const user = userEvent.setup()
      render(<AdvancedCreationForm />)
      expect(
        screen.queryByRole("button", { name: /^auto$/i })
      ).not.toBeInTheDocument()
      await user.type(screen.getByLabelText("Styles"), "orchestral")
      expect(createButton()).toBeDisabled()
      expect(
        screen.getByText(
          "ACE Music needs lyrics for a song with vocals. Add lyrics, choose Instrumental, or choose another model to have lyrics written for you."
        )
      ).toBeInTheDocument()

      await user.click(screen.getByRole("switch", { name: "Instrumental" }))
      expect(createButton()).toBeEnabled()
    })

    it("hides vocal language, tempo, key, time signature and seed, and never sends them", async () => {
      submitAdvancedGeneration.mockResolvedValue({
        status: "accepted",
        jobId: "job-1",
        estimatedSeconds: 20,
      })
      fetchJobStatus.mockResolvedValue({ kind: "completed", clipIds: ["c1"] })
      const user = userEvent.setup()
      render(<AdvancedCreationForm />)
      await user.click(screen.getByRole("button", { name: /more options/i }))
      expect(screen.queryByLabelText("Vocal language")).not.toBeInTheDocument()
      for (const label of ["BPM", "Key", "Time signature", "Seed"]) {
        expect(screen.queryByLabelText(label)).not.toBeInTheDocument()
      }
      expect(screen.getByLabelText("Duration (seconds)")).toBeInTheDocument()

      await user.type(screen.getByLabelText("Styles"), "orchestral")
      await user.type(screen.getByLabelText("Lyrics"), "la la la")
      await user.click(createButton())

      await waitFor(() => expect(submitAdvancedGeneration).toHaveBeenCalled())
      const [data, , model] = submitAdvancedGeneration.mock.calls.at(-1)!
      expect(model).toBe("ace-music-v1.1")
      expect(data).toMatchObject({
        lyricsMode: "manual",
        vocalLanguage: "",
        bpmAuto: true,
        bpm: "",
        key: "",
        timeSignature: "",
        seedRandom: true,
        seed: "",
      })
    })

    it("does not send controls set before switching to ACE Music", async () => {
      selectedModel = "base"
      submitAdvancedGeneration.mockResolvedValue({
        status: "accepted",
        jobId: "job-1",
        estimatedSeconds: 20,
      })
      fetchJobStatus.mockResolvedValue({ kind: "completed", clipIds: ["c1"] })
      const user = userEvent.setup()
      const view = render(<AdvancedCreationForm />)
      await user.click(screen.getByRole("button", { name: /more options/i }))
      await user.selectOptions(
        screen.getByLabelText("Key"),
        screen.getAllByRole("option", { name: /major|minor/i })[0]
      )
      await user.selectOptions(
        screen.getByLabelText("Vocal language"),
        screen.getAllByRole("option")[1]
      )

      selectedModel = "ace-music-v1.1"
      view.rerender(<AdvancedCreationForm />)
      await user.type(screen.getByLabelText("Styles"), "orchestral")
      await user.click(screen.getByRole("switch", { name: "Instrumental" }))
      await user.click(createButton())

      await waitFor(() => expect(submitAdvancedGeneration).toHaveBeenCalled())
      expect(submitAdvancedGeneration.mock.calls.at(-1)![0]).toMatchObject({
        key: "",
        vocalLanguage: "",
      })
    })
  })
})
