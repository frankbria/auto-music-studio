"use client"

import { useCallback, useEffect, useRef, useState } from "react"
import { useRouter } from "next/navigation"

import { useCredits } from "@/contexts/credits-context"
import { fetchJobStatus } from "@/lib/job-status"
import type { EditSubmitResult } from "@/lib/editing"

const POLL_INTERVAL_MS = 2000
// Cap polling so a stuck/vanished job surfaces an error instead of spinning
// forever. 150 × 2s ≈ 5 min — past the slowest edit's estimate. Mirrors
// use-generation's cap.
const MAX_POLLS = 150

/** A single editing modal's lifecycle: idle → submitting → polling → success|error. */
export type ClipEditState =
  | { phase: "idle" }
  | { phase: "submitting" }
  | { phase: "polling"; estimatedSeconds: number; progress?: string }
  | { phase: "success"; clipIds: string[] }
  /** `jobFailed`: the job ran and failed (and was refunded), as opposed to a refused request. */
  | { phase: "error"; message: string; jobFailed?: boolean }

/** A per-modal closure that builds + submits the request, returning the result. */
export type ClipEditSubmitFn = () => Promise<EditSubmitResult>

export type UseClipEdit = {
  state: ClipEditState
  /** Submit an editing request and drive it to completion; `token` is reused for polling. */
  submit: (makeRequest: ClipEditSubmitFn, accessToken: string) => Promise<void>
  /** Clear back to idle (reset after success / dismiss an error). */
  reset: () => void
}

/**
 * Owns one editing operation's lifecycle for a workflow modal (US-17.3). After a
 * 202 it polls the job through the BFF proxy until completed/failed, exposing
 * progress so the modal can show a spinner, and surfacing the resulting
 * `clipIds` on success so the modal can offer a "View" link. Distinct from
 * `useGeneration` (which is coupled to the creation page's navigation): this is
 * self-contained so any modal can drop it in.
 */
export function useClipEdit(): UseClipEdit {
  const router = useRouter()
  const { refresh: refreshCredits } = useCredits()
  // poll() is memoised and must not be re-created when the credits context
  // re-renders, so the refresher is reached through a ref.
  const refreshCreditsRef = useRef(refreshCredits)
  useEffect(() => {
    refreshCreditsRef.current = refreshCredits
  }, [refreshCredits])
  const [state, setState] = useState<ClipEditState>({ phase: "idle" })

  // The active job, in a ref so the poll loop reads the latest without
  // re-subscribing; cleared the moment the job is superseded or terminal.
  const jobRef = useRef<{ id: string; token: string; polls: number } | null>(
    null
  )
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  // Monotonic epoch bumped on every submit, reset, and unmount. A submit
  // captures its epoch and, after the async `makeRequest()` resolves, drops the
  // result if the epoch moved — so a request in flight when the modal closes
  // (reset/unmount) or is superseded by a newer submit can't resurrect polling
  // or clobber a newer job.
  const epochRef = useRef(0)
  // Holds the latest `poll` so a scheduled timeout can call it without `poll`
  // referencing itself (hook-immutability lint forbids the self-reference).
  const pollRef = useRef<() => void>(() => {})

  const clearTimer = () => {
    if (timerRef.current) {
      clearTimeout(timerRef.current)
      timerRef.current = null
    }
  }

  // Clean up if the modal unmounts mid-edit: clear the pending timer AND drop the
  // active job, so a fetchJobStatus already in flight can't pass the staleness
  // guard and reschedule another poll after the component is gone.
  useEffect(
    () => () => {
      epochRef.current += 1
      clearTimer()
      jobRef.current = null
    },
    []
  )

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
        setState({ phase: "success", clipIds: result.clipIds })
        return
      case "failed":
        jobRef.current = null
        clearTimer()
        // The worker refunds a failed job (US-26.1), so the balance the sidebar is
        // showing is now too low. Without this the musician keeps seeing the
        // deduction for work they were not charged for, until something else
        // happens to refresh.
        refreshCreditsRef.current()
        setState({ phase: "error", message: result.error, jobFailed: true })
        return
      case "unauthorized":
        jobRef.current = null
        clearTimer()
        router.push("/login")
        return
      case "pending":
      case "transient":
        job.polls += 1
        if (job.polls >= MAX_POLLS) {
          jobRef.current = null
          clearTimer()
          setState({
            phase: "error",
            message: "This is taking longer than expected. Please try again.",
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
    async (makeRequest: ClipEditSubmitFn, accessToken: string) => {
      const epoch = (epochRef.current += 1)
      clearTimer()
      jobRef.current = null
      setState({ phase: "submitting" })

      const result = await makeRequest()
      // Dropped if a reset/unmount/newer submit happened during the request.
      if (epochRef.current !== epoch) return
      switch (result.status) {
        case "accepted":
          jobRef.current = { id: result.jobId, token: accessToken, polls: 0 }
          // The charge lands at enqueue (US-26.1), so the sidebar balance is stale
          // the moment this returns.
          refreshCredits()
          setState({
            phase: "polling",
            estimatedSeconds: result.estimatedSeconds,
          })
          // Poll immediately so a fast job doesn't idle through the first interval.
          void poll()
          return
        case "done":
          setState({ phase: "success", clipIds: result.clipIds })
          return
        case "unauthorized":
          router.push("/login")
          return
        case "insufficientCredits":
          // The balance the server just reported may be news to us.
          refreshCredits()
          // The server's own sentence, not a re-worded one — it is the copy that also
          // knows about upgrading, and two places phrasing this differently is how they
          // drift (US-26.1).
          setState({ phase: "error", message: result.message })
          return
        case "invalid":
        case "error":
          setState({ phase: "error", message: result.detail })
          return
      }
    },
    [poll, refreshCredits, router]
  )

  const reset = useCallback(() => {
    epochRef.current += 1
    clearTimer()
    jobRef.current = null
    setState({ phase: "idle" })
  }, [])

  return { state, submit, reset }
}
