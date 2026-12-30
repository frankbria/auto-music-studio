import { render, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { afterEach, describe, expect, it, vi } from "vitest"

import { StemsModal } from "@/components/song/modals/StemsModal"
import { makeClip } from "@/test/clip-factory"

vi.mock("@/hooks/use-auth", () => ({
  useAuth: () => ({
    accessToken: "tok",
    isLoading: false,
    isAuthenticated: true,
  }),
}))

const push = vi.fn()
const router = { push }
vi.mock("next/navigation", () => ({ useRouter: () => router }))

const fetchStems = vi.fn()
const submitStems = vi.fn()
vi.mock("@/lib/stems", () => ({
  fetchStems: (...args: unknown[]) => fetchStems(...args),
  submitStems: (...args: unknown[]) => submitStems(...args),
}))

const fetchJobStatus = vi.fn()
vi.mock("@/lib/job-status", () => ({
  fetchJobStatus: (...args: unknown[]) => fetchJobStatus(...args),
}))

const downloadClipAudio = vi.fn()
vi.mock("@/lib/clips", async (importActual) => ({
  ...(await importActual<typeof import("@/lib/clips")>()),
  downloadClipAudio: (...args: unknown[]) => downloadClipAudio(...args),
}))

const STEMS = [
  { id: "v", label: "vocals" },
  { id: "d", label: "drums" },
  { id: "b", label: "bass" },
  { id: "o", label: "other" },
]

afterEach(() => vi.clearAllMocks())

function renderModal(onClose = vi.fn()) {
  render(
    <StemsModal
      clip={makeClip({ id: "song", title: "Midnight" })}
      open
      onClose={onClose}
    />
  )
  return { onClose }
}

describe("StemsModal", () => {
  it("shows a song's stems at once, with nothing to pay", async () => {
    fetchStems.mockResolvedValue({ status: "found", stems: STEMS })
    renderModal()

    expect(await screen.findByText("Your stems are ready.")).toBeInTheDocument()
    for (const name of ["Vocals", "Drums", "Bass", "Other instruments"]) {
      expect(
        screen.getByRole("button", { name: `Download ${name}` })
      ).toBeInTheDocument()
    }
    expect(screen.queryByText(/Uses 1 credit/)).not.toBeInTheDocument()
    expect(submitStems).not.toHaveBeenCalled()
  })

  it("separates a song without stems for a credit, then lists them", async () => {
    fetchStems
      .mockResolvedValueOnce({ status: "none" })
      .mockResolvedValue({ status: "found", stems: STEMS })
    submitStems.mockResolvedValue({
      status: "accepted",
      jobId: "j1",
      estimatedSeconds: 0,
    })
    fetchJobStatus.mockResolvedValue({
      kind: "completed",
      clipIds: ["v", "d", "b", "o"],
    })
    renderModal()

    expect(
      await screen.findByText("Uses 1 credit. Refunded if it fails.")
    ).toBeInTheDocument()
    await userEvent.click(
      screen.getByRole("button", { name: "Separate stems" })
    )

    expect(await screen.findByText("Your stems are ready.")).toBeInTheDocument()
    expect(submitStems).toHaveBeenCalledWith("song", "tok")
    expect(fetchStems).toHaveBeenCalledTimes(2)
  })

  it("downloads a stem as WAV, named after the song", async () => {
    fetchStems.mockResolvedValue({ status: "found", stems: STEMS })
    downloadClipAudio.mockResolvedValue(true)
    renderModal()

    await userEvent.click(
      await screen.findByRole("button", { name: "Download Drums" })
    )

    expect(downloadClipAudio).toHaveBeenCalledWith(
      "d",
      "wav",
      "tok",
      "Midnight - Drums"
    )
    expect(screen.queryByRole("alert")).not.toBeInTheDocument()
  })

  it("says so when a download fails", async () => {
    fetchStems.mockResolvedValue({ status: "found", stems: STEMS })
    downloadClipAudio.mockResolvedValue(false)
    renderModal()

    await userEvent.click(
      await screen.findByRole("button", { name: "Download Vocals" })
    )

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Couldn't download this stem. Please try again."
    )
  })

  it("shows the server's reason when separation is refused, and offers a retry", async () => {
    fetchStems.mockResolvedValue({ status: "none" })
    submitStems.mockResolvedValue({
      status: "invalid",
      detail:
        "Stems can be made from WAV, MP3 or FLAC songs only. You haven't been charged.",
    })
    renderModal()

    await userEvent.click(
      await screen.findByRole("button", { name: "Separate stems" })
    )

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Stems can be made from WAV, MP3 or FLAC songs only."
    )
    expect(screen.getByRole("button", { name: "Try again" })).toBeEnabled()
  })

  it("says in plain words when separating fails, never the job's own error", async () => {
    fetchStems.mockResolvedValue({ status: "none" })
    submitStems.mockResolvedValue({
      status: "accepted",
      jobId: "j1",
      estimatedSeconds: 0,
    })
    fetchJobStatus.mockResolvedValue({
      kind: "failed",
      error: "The GPU worker returned only drums",
    })
    renderModal()

    await userEvent.click(
      await screen.findByRole("button", { name: "Separate stems" })
    )

    const alert = await screen.findByRole("alert")
    expect(alert).toHaveTextContent(
      "Couldn't separate this song. Your credit has been refunded. Please try again."
    )
    expect(alert).not.toHaveTextContent("GPU")
  })

  it("says so when the stems can't be looked up", async () => {
    fetchStems.mockResolvedValue({ status: "error" })
    renderModal()

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Couldn't load the stems. Please try again."
    )
    expect(
      screen.queryByRole("button", { name: "Separate stems" })
    ).not.toBeInTheDocument()
  })

  it("looks the stems up again from Try again, without separating", async () => {
    fetchStems
      .mockResolvedValueOnce({ status: "error" })
      .mockResolvedValue({ status: "found", stems: STEMS })
    renderModal()

    await screen.findByText("Couldn't load the stems. Please try again.")
    await userEvent.click(screen.getByRole("button", { name: "Try again" }))

    expect(await screen.findByText("Your stems are ready.")).toBeInTheDocument()
    expect(fetchStems).toHaveBeenCalledTimes(2)
    expect(submitStems).not.toHaveBeenCalled()
  })

  it("lets someone reach the stems they paid for when the lookup after separating fails", async () => {
    fetchStems
      .mockResolvedValueOnce({ status: "none" })
      .mockResolvedValueOnce({ status: "error" })
      .mockResolvedValue({ status: "found", stems: STEMS })
    submitStems.mockResolvedValue({
      status: "accepted",
      jobId: "j1",
      estimatedSeconds: 0,
    })
    fetchJobStatus.mockResolvedValue({
      kind: "completed",
      clipIds: ["v", "d", "b", "o"],
    })
    renderModal()

    await userEvent.click(
      await screen.findByRole("button", { name: "Separate stems" })
    )
    await screen.findByText("Couldn't load the stems. Please try again.")
    await userEvent.click(screen.getByRole("button", { name: "Try again" }))

    expect(await screen.findByText("Your stems are ready.")).toBeInTheDocument()
    expect(submitStems).toHaveBeenCalledTimes(1)
  })

  it("closes from Cancel", async () => {
    fetchStems.mockResolvedValue({ status: "none" })
    const { onClose } = renderModal()

    await userEvent.click(await screen.findByRole("button", { name: "Cancel" }))

    await waitFor(() => expect(onClose).toHaveBeenCalled())
  })
})
