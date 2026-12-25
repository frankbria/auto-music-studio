"use client"

import { Button } from "@/components/ui/button"

/**
 * Failed-generation state (US-16.7): a meaningful message plus Retry (resubmit the
 * same request) and Dismiss (clear back to idle). Used by all three creation forms.
 *
 * `stillRunning`: the page stopped watching a job that hasn't failed. The button
 * then reads "Check again" and goes back to watching the same job: offering a
 * resubmit there would spend a second credit on a song that may still arrive.
 */
export function GenerationError({
  message,
  onRetry,
  onDismiss,
  stillRunning = false,
}: {
  message: string
  onRetry: () => void
  onDismiss: () => void
  stillRunning?: boolean
}) {
  return (
    <div
      role={stillRunning ? "status" : "alert"}
      className={`flex flex-col gap-2 text-sm ${stillRunning ? "text-muted-foreground" : "text-destructive"}`}
    >
      <p>{message}</p>
      <div className="flex gap-2">
        <Button type="button" size="sm" variant="outline" onClick={onRetry}>
          {stillRunning ? "Check again" : "Retry"}
        </Button>
        <Button type="button" size="sm" variant="ghost" onClick={onDismiss}>
          Dismiss
        </Button>
      </div>
    </div>
  )
}
