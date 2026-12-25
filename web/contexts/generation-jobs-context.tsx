"use client"

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
} from "react"

import { useAuth } from "@/hooks/use-auth"
import { useNotify } from "@/contexts/notifications-context"
import { fetchJobStatus } from "@/lib/job-status"

// App-level watcher for songs still being made, like VideoJobsProvider for videos. A song on the
// remote engine can take several minutes after a pause (a cold start), and the musician may leave
// the Create page, or reload, before it finishes. This keeps polling every submitted song across
// navigation and reloads (the watch list lives in localStorage), and raises "Your song is ready."
// when one finishes. That notice is what the clip lists (useClips) refetch on, so the song appears
// wherever the musician is, with no reload.
//
// A failed song is dropped quietly: the Create page shows the failure when it's open, and the
// credit is refunded by the API either way.

const POLL_INTERVAL_MS = 5000
const STORAGE_KEY = "ams.pendingSongJobs"
// A song is dropped from the watch list after this long, so a lost job can't be polled forever.
// Well above the API's own 20-minute limit, by which time every job is completed or failed.
const MAX_AGE_MS = 40 * 60 * 1000

type TrackedSong = { jobId: string; trackedAt: number }

type GenerationJobsContextValue = {
  /** Start watching a submitted song so its completion notifies globally. Idempotent. */
  track: (jobId: string) => void
}

const GenerationJobsContext = createContext<GenerationJobsContextValue | null>(null)

function load(now: number): TrackedSong[] {
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY)
    const list = raw ? (JSON.parse(raw) as unknown) : []
    if (!Array.isArray(list)) return []
    return list.filter(
      (j): j is TrackedSong =>
        typeof j?.jobId === "string" &&
        typeof j?.trackedAt === "number" &&
        now - j.trackedAt < MAX_AGE_MS
    )
  } catch {
    return []
  }
}

function save(list: TrackedSong[]) {
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(list))
  } catch {
    // Storage full or blocked: the watch still works for this page's lifetime.
  }
}

export function GenerationJobsProvider({ children }: { children: React.ReactNode }) {
  const { accessToken } = useAuth()
  const notify = useNotify()

  // Refs so the single poll loop reads the latest token and notify without restarting its timer.
  const tokenRef = useRef(accessToken)
  useEffect(() => {
    tokenRef.current = accessToken
  }, [accessToken])
  const notifyRef = useRef(notify)
  useEffect(() => {
    notifyRef.current = notify
  }, [notify])

  const track = useCallback((jobId: string) => {
    const list = load(Date.now())
    if (!list.some((j) => j.jobId === jobId)) save([...list, { jobId, trackedAt: Date.now() }])
  }, [])

  useEffect(() => {
    let cancelled = false
    let timer: ReturnType<typeof setTimeout> | null = null

    const drop = (jobId: string) => save(load(Date.now()).filter((j) => j.jobId !== jobId))

    async function tick() {
      const token = tokenRef.current
      const list = load(Date.now())
      save(list) // forget songs past MAX_AGE_MS
      for (const job of list) {
        if (!token) break
        const result = await fetchJobStatus(job.jobId, token)
        if (cancelled) return
        if (result.kind === "completed") {
          drop(job.jobId)
          notifyRef.current({
            type: "generation_complete",
            message: "Your song is ready.",
            href: "/create",
          })
        } else if (result.kind === "failed") {
          drop(job.jobId)
        }
        // "unauthorized": keep it; it's polled again once the session is back.
      }
      if (!cancelled) timer = setTimeout(tick, POLL_INTERVAL_MS)
    }

    timer = setTimeout(tick, POLL_INTERVAL_MS)
    return () => {
      cancelled = true
      if (timer) clearTimeout(timer)
    }
  }, [])

  const value = useMemo<GenerationJobsContextValue>(() => ({ track }), [track])
  return (
    <GenerationJobsContext.Provider value={value}>{children}</GenerationJobsContext.Provider>
  )
}

/** Register a submitted song for global completion. A no-op outside the provider (component suites). */
export function useGenerationJobs(): GenerationJobsContextValue {
  return useContext(GenerationJobsContext) ?? noopValue
}

const noopValue: GenerationJobsContextValue = { track: () => {} }
