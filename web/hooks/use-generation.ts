"use client"

import { useCallback, useEffect, useRef, useState } from "react"
import { useRouter } from "next/navigation"

import { useCredits } from "@/contexts/credits-context"
import { useGenerationJobs } from "@/contexts/generation-jobs-context"
import { fetchJobStatus } from "@/lib/job-status"
import type { SubmitResult } from "@/lib/generate"

const POLL_INTERVAL_MS = 2000
// How long the page keeps watching one job, by the clock. The API is the judge of a song: it marks
// the job failed (and refunds it) when it gives up, at most 20 minutes after submission on the
// remote engine, which includes waiting for a GPU and a cold start. The page waits longer than
// that, so it never quits on a song that is still being made; an earlier version quit after 5 minutes.
export const WAIT_CAP_MS = 25 * 60 * 1000

/** Shown when the page stops watching a job the API hasn't finished or failed. Never "try again":
 *  a resubmit would spend a second credit while the first song may still arrive. */
export const STILL_RUNNING_MESSAGE =
  "This song is taking much longer than usual. It may still finish: it will appear in your clips, and you'll get a notification when it's ready."

/** The creation flow's state machine: idle → submitting → polling → success|error. */
export type GenerationState =
  | { phase: "idle" }
  | { phase: "submitting" }
  | {
      phase: "polling"
      estimatedSeconds: number
      progress?: string
      /** When this job was accepted (ms since the epoch), so the UI can tell a slow start. */
      startedAt: number
    }
  | { phase: "success"; clipIds: string[] }
  /** `stillRunning`: the page stopped watching, but the job hasn't failed. Retry then checks
   *  the same job again instead of resubmitting. */
  | { phase: "error"; message: string; stillRunning?: boolean }

/** A per-form closure that builds + submits the request, returning the 202 result. */
export type SubmitFn = () => Promise<SubmitResult>

export type UseGeneration = {
  state: GenerationState
  /** Submit a request and drive it to completion. `accessToken` is reused for polling. */
  submit: (makeRequest: SubmitFn, accessToken: string) => Promise<void>
  /** Re-run the last submit (for the error state's Retry), or, when the job is still running,
   *  go back to watching it. No-op if nothing was submitted. */
  retry: () => void
  /** Clear back to idle (dismiss an error / reset after success). */
  reset: () => void
}

/**
 * Owns one creation's lifecycle (US-16.7). After the 202 it polls the job through
 * the BFF proxy until completed/failed, exposing progress + the backend's
 * model-aware time estimate, and calls `onComplete` once clips exist so the
 * caller can refresh the workspace. Each of the three creation forms uses its own
 * instance; the form supplies the request builder so per-tab payloads stay local.
 */
export function useGeneration({
  onComplete,
}: { onComplete?: () => void } = {}): UseGeneration {
  const router = useRouter()
  const { refresh: refreshCredits } = useCredits()
  const { track, untrack } = useGenerationJobs()
  // The page shows this job's result itself, so the app-wide watcher needn't announce it too.
  const untrackRef = useRef(untrack)
  useEffect(() => {
    untrackRef.current = untrack
  }, [untrack])
  // poll() is memoised and must not be re-created when the credits context
  // re-renders, so the refresher is reached through a ref.
  const refreshCreditsRef = useRef(refreshCredits)
  useEffect(() => {
    refreshCreditsRef.current = refreshCredits
  }, [refreshCredits])
  const [state, setState] = useState<GenerationState>({ phase: "idle" })

  // The active job. A ref (not state) so the poll loop reads the latest without
  // re-subscribing; cleared the moment the job is superseded or terminal.
  const jobRef = useRef<{
    id: string
    token: string
    deadline: number
    startedAt: number
  } | null>(null)
  // A job the page stopped watching at the cap without a final status, so Retry can resume it.
  const stalledRef = useRef<{
    id: string
    token: string
    estimatedSeconds: number
    startedAt: number
  } | null>(null)
  const estimateRef = useRef(0)
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  // The last submission's args, stored so Retry can replay it verbatim.
  const lastArgsRef = useRef<{
    makeRequest: SubmitFn
    accessToken: string
  } | null>(null)
  // Held in a ref so the poll loop's identity doesn't churn with the callback.
  const onCompleteRef = useRef(onComplete)
  useEffect(() => {
    onCompleteRef.current = onComplete
  })

  // Holds the latest `poll` so the scheduled timeout can call it without `poll`
  // referencing itself (which the hook-immutability lint forbids).
  const pollRef = useRef<() => void>(() => {})

  const clearTimer = () => {
    if (timerRef.current) {
      clearTimeout(timerRef.current)
      timerRef.current = null
    }
  }

  // Clean up a pending poll if the component unmounts mid-generation.
  useEffect(() => clearTimer, [])

  const poll = useCallback(async () => {
    const job = jobRef.current
    if (!job) return
    const result = await fetchJobStatus(job.id, job.token)
    // A reset/retry between the request and its response supersedes this job.
    if (jobRef.current?.id !== job.id) return

    switch (result.kind) {
      case "completed":
        jobRef.current = null
        clearTimer()
        untrackRef.current(job.id)
        setState({ phase: "success", clipIds: result.clipIds })
        onCompleteRef.current?.()
        return
      case "failed":
        jobRef.current = null
        clearTimer()
        untrackRef.current(job.id)
        // The worker refunds a failed job (US-26.1), so the balance the sidebar is
        // showing is now too low. Without this the musician keeps seeing the
        // deduction for work they were not charged for, until something else
        // happens to refresh.
        refreshCreditsRef.current()
        setState({ phase: "error", message: result.error })
        return
      case "unauthorized":
        jobRef.current = null
        clearTimer()
        router.push("/login")
        return
      case "pending":
      case "transient":
        if (Date.now() >= job.deadline) {
          jobRef.current = null
          clearTimer()
          stalledRef.current = {
            id: job.id,
            token: job.token,
            estimatedSeconds: estimateRef.current,
            startedAt: job.startedAt,
          }
          setState({
            phase: "error",
            message: STILL_RUNNING_MESSAGE,
            stillRunning: true,
          })
          return
        }
        if (result.kind === "pending" && result.progress) {
          const { progress } = result
          setState((s) => (s.phase === "polling" ? { ...s, progress } : s))
        }
        timerRef.current = setTimeout(
          () => void pollRef.current(),
          POLL_INTERVAL_MS
        )
        return
    }
  }, [router])

  useEffect(() => {
    pollRef.current = poll
  })

  const submit = useCallback(
    async (makeRequest: SubmitFn, accessToken: string) => {
      lastArgsRef.current = { makeRequest, accessToken }
      clearTimer()
      jobRef.current = null
      stalledRef.current = null
      setState({ phase: "submitting" })

      const result = await makeRequest()
      switch (result.status) {
        case "accepted":
          const startedAt = Date.now()
          jobRef.current = {
            id: result.jobId,
            token: accessToken,
            deadline: startedAt + WAIT_CAP_MS,
            startedAt,
          }
          estimateRef.current = result.estimatedSeconds
          // Watched app-wide too, so the song appears and notifies even if this page goes away.
          track(result.jobId)
          // Credits are deducted at enqueue (US-26.1), so the sidebar balance is
          // stale from here on.
          refreshCredits()
          setState({
            phase: "polling",
            estimatedSeconds: result.estimatedSeconds,
            startedAt,
          })
          // Poll immediately so a fast job doesn't sit idle for the first interval.
          void poll()
          return
        case "unauthorized":
          router.push("/login")
          return
        case "invalid":
        case "error":
          setState({ phase: "error", message: result.detail })
          return
      }
    },
    [poll, refreshCredits, router, track]
  )

  const retry = useCallback(() => {
    const stalled = stalledRef.current
    if (stalled) {
      // The job never failed: watch it again rather than paying for a second one.
      stalledRef.current = null
      // The new deadline counts from now; the start time stays the job's own, so the page keeps
      // saying why it is slow instead of looking freshly started.
      jobRef.current = {
        id: stalled.id,
        token: stalled.token,
        deadline: Date.now() + WAIT_CAP_MS,
        startedAt: stalled.startedAt,
      }
      setState({
        phase: "polling",
        estimatedSeconds: stalled.estimatedSeconds,
        startedAt: stalled.startedAt,
      })
      void poll()
      return
    }
    const args = lastArgsRef.current
    if (args) void submit(args.makeRequest, args.accessToken)
  }, [poll, submit])

  const reset = useCallback(() => {
    clearTimer()
    jobRef.current = null
    stalledRef.current = null
    setState({ phase: "idle" })
  }, [])

  return { state, submit, retry, reset }
}
