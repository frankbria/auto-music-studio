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
// navigation and reloads (the watch list lives in localStorage, with an in-memory copy for when
// storage is blocked), and raises "Your song is ready." when one finishes. That notice is what the
// clip lists (useClips) refetch on, so the song appears wherever the musician is, with no reload.
//
// The Create page untracks a song once it has shown the result itself, so a song finished in front
// of the musician isn't announced twice. Each song belongs to the account that made it: another
// account signed in on the same browser neither polls nor drops it. A finished song is announced
// to the other open tabs too (a storage event), since only one tab drops it from the shared list.
//
// A failed song is dropped quietly: the Create page shows the failure when it's open, and the
// credit is refunded by the API either way.

const POLL_INTERVAL_MS = 5000
const STORAGE_KEY = "ams.pendingSongJobs"
const READY_KEY = "ams.songReady"
// A song is dropped from the watch list after this long, so a lost job can't be polled forever.
// Well above the API's own 20-minute limit, by which time every job is completed or failed.
const MAX_AGE_MS = 40 * 60 * 1000

const READY_NOTICE = {
  type: "generation_complete",
  message: "Your song is ready.",
  href: "/create",
} as const

type TrackedSong = { jobId: string; owner: string; trackedAt: number }

type GenerationJobsContextValue = {
  /** Start watching a submitted song so its completion notifies globally. Idempotent. */
  track: (jobId: string) => void
  /** Stop watching a song whose result the page has already shown. */
  untrack: (jobId: string) => void
}

const GenerationJobsContext = createContext<GenerationJobsContextValue | null>(null)

function isTracked(j: unknown): j is TrackedSong {
  const s = j as TrackedSong
  return (
    typeof s?.jobId === "string" &&
    typeof s?.owner === "string" &&
    typeof s?.trackedAt === "number"
  )
}

export function GenerationJobsProvider({ children }: { children: React.ReactNode }) {
  const { accessToken, user } = useAuth()
  const notify = useNotify()

  // Refs so the single poll loop reads the latest values without restarting its timer.
  const tokenRef = useRef(accessToken)
  const ownerRef = useRef(user?.id ?? null)
  const notifyRef = useRef(notify)
  useEffect(() => {
    tokenRef.current = accessToken
    ownerRef.current = user?.id ?? null
    notifyRef.current = notify
  }, [accessToken, user?.id, notify])

  // The in-memory copy: the list itself when storage is blocked or full.
  const memoryRef = useRef<TrackedSong[]>([])
  // Songs this tab has announced, so two tabs (or a poll and a storage event) announce once.
  const announcedRef = useRef(new Set<string>())

  const load = useCallback((): TrackedSong[] => {
    let list: TrackedSong[] = memoryRef.current
    try {
      const raw = window.localStorage.getItem(STORAGE_KEY)
      if (raw !== null) {
        const parsed = JSON.parse(raw) as unknown
        list = Array.isArray(parsed) ? parsed.filter(isTracked) : []
      }
    } catch {
      // Blocked storage or a damaged entry: keep the in-memory copy.
    }
    return list
  }, [])

  const save = useCallback((list: TrackedSong[]) => {
    memoryRef.current = list
    try {
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify(list))
    } catch {
      // Storage full or blocked: the in-memory copy keeps the watch for this page's lifetime.
    }
  }, [])

  const announce = useCallback((jobId: string) => {
    if (announcedRef.current.has(jobId)) return
    announcedRef.current.add(jobId)
    notifyRef.current(READY_NOTICE)
  }, [])

  const track = useCallback(
    (jobId: string) => {
      const owner = ownerRef.current
      if (!owner) return
      const list = load()
      if (!list.some((j) => j.jobId === jobId)) {
        save([...list, { jobId, owner, trackedAt: Date.now() }])
      }
    },
    [load, save]
  )

  const untrack = useCallback(
    (jobId: string) => {
      const list = load()
      if (list.some((j) => j.jobId === jobId)) save(list.filter((j) => j.jobId !== jobId))
    },
    [load, save]
  )

  // Another tab dropped a finished song from the shared list: announce it here too.
  useEffect(() => {
    function onStorage(event: StorageEvent) {
      if (event.key !== READY_KEY || !event.newValue) return
      try {
        const ready = JSON.parse(event.newValue) as { jobId?: unknown; owner?: unknown }
        if (typeof ready.jobId === "string" && ready.owner === ownerRef.current) {
          announce(ready.jobId)
        }
      } catch {
        // Not ours to read.
      }
    }
    window.addEventListener("storage", onStorage)
    return () => window.removeEventListener("storage", onStorage)
  }, [announce])

  useEffect(() => {
    let cancelled = false
    let timer: ReturnType<typeof setTimeout> | null = null

    async function poll() {
      const now = Date.now()
      const all = load()
      const fresh = all.filter((j) => now - j.trackedAt < MAX_AGE_MS)
      if (fresh.length !== all.length) save(fresh) // forget songs past MAX_AGE_MS

      const token = tokenRef.current
      const owner = ownerRef.current
      if (!token || !owner) return
      for (const job of fresh.filter((j) => j.owner === owner)) {
        const result = await fetchJobStatus(job.jobId, token)
        if (cancelled) return
        if (result.kind === "completed") {
          untrack(job.jobId)
          announce(job.jobId)
          try {
            window.localStorage.setItem(
              READY_KEY,
              JSON.stringify({ jobId: job.jobId, owner, at: Date.now() })
            )
          } catch {
            // Other tabs then refresh on their own next poll of the list.
          }
        } else if (result.kind === "failed") {
          untrack(job.jobId)
        }
        // "unauthorized": keep it; it's polled again once the session is back.
      }
    }

    async function tick() {
      try {
        await poll()
      } catch {
        // One bad poll never stops the watch.
      } finally {
        if (!cancelled) timer = setTimeout(tick, POLL_INTERVAL_MS)
      }
    }

    timer = setTimeout(tick, POLL_INTERVAL_MS)
    return () => {
      cancelled = true
      if (timer) clearTimeout(timer)
    }
  }, [load, save, untrack, announce])

  const value = useMemo<GenerationJobsContextValue>(
    () => ({ track, untrack }),
    [track, untrack]
  )
  return (
    <GenerationJobsContext.Provider value={value}>{children}</GenerationJobsContext.Provider>
  )
}

/** Register a submitted song for global completion. A no-op outside the provider (component suites). */
export function useGenerationJobs(): GenerationJobsContextValue {
  return useContext(GenerationJobsContext) ?? noopValue
}

const noopValue: GenerationJobsContextValue = { track: () => {}, untrack: () => {} }
