"use client"

import { useEffect, useState } from "react"
import { HugeiconsIcon } from "@hugeicons/react"
import { Loading03Icon } from "@hugeicons/core-free-icons"

/** Shown once a song runs well past its estimate: the honest reason it is still going. */
export const SLOW_START_MESSAGE =
  "Still working. The first song after a pause can take several minutes while the song engine starts up. You can leave this page: the song will appear in your clips, and you'll get a notification."

// A song counts as slow once it passes 1.5 times its estimate, and never before this.
const MIN_SLOW_SECONDS = 90

/**
 * In-flight generation indicator (US-16.7). Shown while the job is polling, with
 * the backend's model-aware time estimate and (when known) the model name, so the
 * estimate visibly reflects the selected model. `progress` carries optional
 * per-step text for long multi-step jobs.
 *
 * The estimate covers the song itself, not a cold start on the remote engine. Once
 * a job runs well past it (`startedAt` given), the estimate is dropped and the
 * line says why it is taking longer, so "~60s" is never shown as a promise.
 */
export function GenerationProgress({
  estimatedSeconds,
  modelName,
  progress,
  startedAt,
}: {
  estimatedSeconds: number
  modelName?: string
  progress?: string
  startedAt?: number
}) {
  const slowAfterMs = Math.max(estimatedSeconds * 1.5, MIN_SLOW_SECONDS) * 1000
  // The start time the slow timer last fired for: a new job (new startedAt) starts out not slow.
  const [slowFor, setSlowFor] = useState<number | undefined>(undefined)
  useEffect(() => {
    if (startedAt === undefined) return
    const timer = setTimeout(
      () => setSlowFor(startedAt),
      Math.max(0, startedAt + slowAfterMs - Date.now())
    )
    return () => clearTimeout(timer)
  }, [startedAt, slowAfterMs])
  const slow = startedAt !== undefined && slowFor === startedAt

  const withModel = modelName ? ` with ${modelName}` : ""
  const estimate = !slow && estimatedSeconds > 0 ? ` ~${estimatedSeconds}s` : ""
  return (
    <div
      role="status"
      className="flex flex-col gap-1 text-sm text-muted-foreground"
    >
      <span className="flex items-center gap-2">
        <HugeiconsIcon
          icon={Loading03Icon}
          className="animate-spin"
          data-icon="inline-start"
        />
        Generating{withModel}…{estimate}
      </span>
      {progress && <span className="text-xs">{progress}</span>}
      {slow && <span className="text-xs">{SLOW_START_MESSAGE}</span>}
    </div>
  )
}
