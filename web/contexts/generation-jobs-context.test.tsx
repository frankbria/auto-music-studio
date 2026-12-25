import { act, render } from "@testing-library/react"
import { useEffect } from "react"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

import {
  GenerationJobsProvider,
  useGenerationJobs,
} from "@/contexts/generation-jobs-context"
import { fetchJobStatus } from "@/lib/job-status"

const notify = vi.fn()
const auth = { accessToken: "tok" as string | null, user: { id: "u1" } as { id: string } | null }

vi.mock("@/hooks/use-auth", () => ({
  useAuth: () => auth,
}))
vi.mock("@/contexts/notifications-context", () => ({
  useNotify: () => notify,
}))
vi.mock("@/lib/job-status", () => ({
  fetchJobStatus: vi.fn(),
}))

const statusMock = vi.mocked(fetchJobStatus)
const STORAGE_KEY = "ams.pendingSongJobs"
const READY_KEY = "ams.songReady"

function Tracker({ jobId, untrackIt = false }: { jobId: string; untrackIt?: boolean }) {
  const { track, untrack } = useGenerationJobs()
  useEffect(() => {
    track(jobId)
    if (untrackIt) untrack(jobId)
  }, [track, untrack, jobId, untrackIt])
  return null
}

function stored(): Array<{ jobId: string; owner: string }> {
  return JSON.parse(window.localStorage.getItem(STORAGE_KEY) ?? "[]")
}

beforeEach(() => {
  vi.useFakeTimers()
  window.localStorage.clear()
  auth.accessToken = "tok"
  auth.user = { id: "u1" }
})
afterEach(() => {
  vi.runOnlyPendingTimers()
  vi.useRealTimers()
  vi.restoreAllMocks()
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
    expect(notify).toHaveBeenCalledTimes(1)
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

  it("a song the page untracked (it showed the result) is not announced", async () => {
    statusMock.mockResolvedValue({ kind: "completed", clipIds: ["c1"] })
    render(
      <GenerationJobsProvider>
        <Tracker jobId="j6" untrackIt />
      </GenerationJobsProvider>
    )
    await tick()
    expect(statusMock).not.toHaveBeenCalled()
    expect(notify).not.toHaveBeenCalled()
  })

  it("survives a reload: a song tracked before it is still watched", async () => {
    window.localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify([{ jobId: "j4", owner: "u1", trackedAt: Date.now() }])
    )
    statusMock.mockResolvedValue({ kind: "completed", clipIds: ["c4"] })
    render(<GenerationJobsProvider>{null}</GenerationJobsProvider>)
    await tick()
    expect(statusMock).toHaveBeenCalledWith("j4", "tok")
    expect(notify).toHaveBeenCalledWith(READY)
    expect(stored()).toEqual([])
  })

  it("leaves another account's song alone: not polled, not dropped", async () => {
    window.localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify([{ jobId: "theirs", owner: "u2", trackedAt: Date.now() }])
    )
    render(<GenerationJobsProvider>{null}</GenerationJobsProvider>)
    await tick()
    expect(statusMock).not.toHaveBeenCalled()
    expect(stored().map((j) => j.jobId)).toEqual(["theirs"])
  })

  it("forgets a song tracked too long ago, so a lost job isn't polled forever", async () => {
    window.localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify([{ jobId: "old", owner: "u1", trackedAt: Date.now() - 41 * 60 * 1000 }])
    )
    render(<GenerationJobsProvider>{null}</GenerationJobsProvider>)
    await tick()
    expect(statusMock).not.toHaveBeenCalled()
    expect(stored()).toEqual([])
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

  it("keeps a song while signed out, and polls it once the session is back", async () => {
    statusMock.mockResolvedValue({ kind: "unauthorized" })
    const { rerender } = render(
      <GenerationJobsProvider>
        <Tracker jobId="j7" />
      </GenerationJobsProvider>
    )
    await tick()
    expect(stored().map((j) => j.jobId)).toEqual(["j7"])

    auth.accessToken = null
    rerender(
      <GenerationJobsProvider>
        <Tracker jobId="j7" />
      </GenerationJobsProvider>
    )
    statusMock.mockClear()
    await tick()
    expect(statusMock).not.toHaveBeenCalled() // no token, no poll

    auth.accessToken = "tok2"
    statusMock.mockResolvedValue({ kind: "completed", clipIds: ["c7"] })
    rerender(
      <GenerationJobsProvider>
        <Tracker jobId="j7" />
      </GenerationJobsProvider>
    )
    await tick()
    expect(statusMock).toHaveBeenCalledWith("j7", "tok2")
    expect(notify).toHaveBeenCalledWith(READY)
  })

  it("one failing poll doesn't stop the watch", async () => {
    statusMock
      .mockRejectedValueOnce(new Error("boom"))
      .mockResolvedValue({ kind: "completed", clipIds: ["c8"] })
    render(
      <GenerationJobsProvider>
        <Tracker jobId="j8" />
      </GenerationJobsProvider>
    )
    await tick()
    expect(notify).not.toHaveBeenCalled()
    await tick()
    expect(notify).toHaveBeenCalledWith(READY)
  })

  it("still watches when storage is blocked", async () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("blocked")
    })
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("blocked")
    })
    statusMock.mockResolvedValue({ kind: "completed", clipIds: ["c9"] })
    render(
      <GenerationJobsProvider>
        <Tracker jobId="j9" />
      </GenerationJobsProvider>
    )
    await tick()
    expect(statusMock).toHaveBeenCalledWith("j9", "tok")
    expect(notify).toHaveBeenCalledWith(READY)
  })

  it("a song finished in another tab is announced here too, once", async () => {
    render(<GenerationJobsProvider>{null}</GenerationJobsProvider>)
    const ready = JSON.stringify({ jobId: "j10", owner: "u1", at: 1 })
    act(() => {
      window.dispatchEvent(new StorageEvent("storage", { key: READY_KEY, newValue: ready }))
      window.dispatchEvent(new StorageEvent("storage", { key: READY_KEY, newValue: ready }))
    })
    expect(notify).toHaveBeenCalledTimes(1)
    expect(notify).toHaveBeenCalledWith(READY)

    const theirs = JSON.stringify({ jobId: "j11", owner: "u2", at: 1 })
    act(() => {
      window.dispatchEvent(new StorageEvent("storage", { key: READY_KEY, newValue: theirs }))
    })
    expect(notify).toHaveBeenCalledTimes(1) // another account's song
  })
})
