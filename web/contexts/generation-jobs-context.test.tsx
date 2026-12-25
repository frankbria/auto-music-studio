import { act, render } from "@testing-library/react"
import { useEffect } from "react"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

import {
  GenerationJobsProvider,
  useGenerationJobs,
} from "@/contexts/generation-jobs-context"
import { fetchJobStatus } from "@/lib/job-status"

const notify = vi.fn()

vi.mock("@/hooks/use-auth", () => ({
  useAuth: () => ({ accessToken: "tok" }),
}))
vi.mock("@/contexts/notifications-context", () => ({
  useNotify: () => notify,
}))
vi.mock("@/lib/job-status", () => ({
  fetchJobStatus: vi.fn(),
}))

const statusMock = vi.mocked(fetchJobStatus)
const STORAGE_KEY = "ams.pendingSongJobs"

function Tracker({ jobId }: { jobId: string }) {
  const { track } = useGenerationJobs()
  useEffect(() => {
    track(jobId)
  }, [track, jobId])
  return null
}

beforeEach(() => {
  vi.useFakeTimers()
  window.localStorage.clear()
})
afterEach(() => {
  vi.runOnlyPendingTimers()
  vi.useRealTimers()
  vi.clearAllMocks()
})

async function tick(ms = 5000) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms)
  })
}

const READY = {
  type: "generation_complete",
  message: "Your song is ready.",
  href: "/create",
}

describe("GenerationJobsProvider", () => {
  it("notifies once a tracked song is ready, then stops polling it", async () => {
    statusMock.mockResolvedValue({ kind: "completed", clipIds: ["c1"] })
    render(
      <GenerationJobsProvider>
        <Tracker jobId="j1" />
      </GenerationJobsProvider>
    )

    await tick()
    expect(statusMock).toHaveBeenCalledWith("j1", "tok")
    expect(notify).toHaveBeenCalledWith(READY)

    statusMock.mockClear()
    await tick()
    expect(statusMock).not.toHaveBeenCalled()
  })

  it("keeps polling while the song is still being made", async () => {
    statusMock.mockResolvedValue({ kind: "pending" })
    render(
      <GenerationJobsProvider>
        <Tracker jobId="j2" />
      </GenerationJobsProvider>
    )
    await tick()
    await tick()
    expect(statusMock).toHaveBeenCalledTimes(2)
    expect(notify).not.toHaveBeenCalled()
  })

  it("drops a failed song without a notification", async () => {
    statusMock.mockResolvedValue({ kind: "failed", error: "boom" })
    render(
      <GenerationJobsProvider>
        <Tracker jobId="j3" />
      </GenerationJobsProvider>
    )
    await tick()
    expect(notify).not.toHaveBeenCalled()
    statusMock.mockClear()
    await tick()
    expect(statusMock).not.toHaveBeenCalled()
  })

  it("survives a reload: a song tracked before it is still watched", async () => {
    window.localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify([{ jobId: "j4", trackedAt: Date.now() }])
    )
    statusMock.mockResolvedValue({ kind: "completed", clipIds: ["c4"] })
    render(<GenerationJobsProvider>{null}</GenerationJobsProvider>)
    await tick()
    expect(statusMock).toHaveBeenCalledWith("j4", "tok")
    expect(notify).toHaveBeenCalledWith(READY)
    expect(JSON.parse(window.localStorage.getItem(STORAGE_KEY) ?? "[]")).toEqual([])
  })

  it("forgets a song tracked too long ago, so a lost job isn't polled forever", async () => {
    window.localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify([{ jobId: "old", trackedAt: Date.now() - 41 * 60 * 1000 }])
    )
    render(<GenerationJobsProvider>{null}</GenerationJobsProvider>)
    await tick()
    expect(statusMock).not.toHaveBeenCalled()
  })

  it("tracking the same song twice watches it once", async () => {
    statusMock.mockResolvedValue({ kind: "pending" })
    render(
      <GenerationJobsProvider>
        <Tracker jobId="j5" />
        <Tracker jobId="j5" />
      </GenerationJobsProvider>
    )
    await tick()
    expect(statusMock).toHaveBeenCalledTimes(1)
  })
})
