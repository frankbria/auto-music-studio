"use client"

import { useState } from "react"
import { useRouter } from "next/navigation"
import { HugeiconsIcon } from "@hugeicons/react"
import { CheckmarkCircle01Icon } from "@hugeicons/core-free-icons"

import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import { MasteringConfig } from "@/components/mastering/mastering-config"
import { MasteringHistory } from "@/components/mastering/mastering-history"
import { MasteringMetrics } from "@/components/mastering/mastering-metrics"
import { MasteringStatus } from "@/components/mastering/mastering-status"
import { PreviewList } from "@/components/mastering/preview-list"
import { PreviewPlayer } from "@/components/mastering/preview-player"
import { useAuth } from "@/hooks/use-auth"
import { useIsAdmin } from "@/hooks/use-is-admin"
import { useNotify } from "@/contexts/notifications-context"
import { useMasteringJob } from "@/hooks/use-mastering-job"
import { useProGate } from "@/hooks/use-pro-gate"
import { useMasteringPreviews } from "@/hooks/use-mastering-previews"
import { approveMasteringPreview } from "@/lib/mastering"
import type { Clip } from "@/lib/workspace-clips"

/** The approval sub-flow's local state. `previewId` is the candidate approved. */
type ApproveState =
  | { phase: "idle" }
  | { phase: "approving" }
  | { phase: "approved"; previewId: string }
  | { phase: "error"; message: string }

/**
 * The mastering tab (US-21.2): the full workflow for one selected song —
 * configure → submit → track progress → audition previews with A/B compare and
 * metrics → approve a master. Composed from small components; the job/preview
 * lifecycle lives in dedicated hooks.
 */
export function MasteringTab({ selectedClip }: { selectedClip: Clip | null }) {
  const router = useRouter()
  const { accessToken } = useAuth()
  const { isAdmin } = useIsAdmin()
  const pro = useProGate("mastering")
  const notify = useNotify()
  // Raise a notification when the job completes (AC5) via the hook's fire-once
  // onComplete seam (kept in a ref there, so this closure sees the latest clip).
  const job = useMasteringJob({
    onComplete: () =>
      notify({
        type: "mastering_complete",
        message: `Mastering complete for "${selectedClip?.title ?? "your song"}"`,
        href: "/release",
      }),
  })
  const jobId =
    job.state.phase === "completed" ? job.state.detail.job_id : undefined
  const previews = useMasteringPreviews(jobId)
  const [approve, setApprove] = useState<ApproveState>({ phase: "idle" })

  async function handleApprove() {
    if (!jobId || !previews.selectedId) return
    const previewId = previews.selectedId
    setApprove({ phase: "approving" })
    const result = await approveMasteringPreview(
      jobId,
      previewId,
      accessToken ?? ""
    )
    if (result.status === "approved") {
      setApprove({ phase: "approved", previewId })
    } else if (result.status === "unauthorized") {
      // Token expired mid-session — send to login like the rest of the tab does.
      router.push("/login")
    } else {
      setApprove({ phase: "error", message: result.detail })
    }
  }

  return (
    <div className="flex flex-col gap-6">
      <Card>
        <CardHeader>
          <CardTitle>Mastering</CardTitle>
          <CardDescription>
            Choose a profile and service, generate previews, A/B against the
            original, and approve your master.
          </CardDescription>
        </CardHeader>
        <CardContent>{renderBody()}</CardContent>
      </Card>

      {/* The song's past jobs + approved master (AC4). US-21.3. Refetches as
          this tab's job or approval moves on, so the new job shows up. */}
      <MasteringHistory
        clipId={selectedClip?.id}
        refreshKey={`${job.state.phase}:${approve.phase}`}
      />
      {pro.modal}
    </div>
  )

  function renderBody() {
    // Configure (idle): needs a selected song first.
    if (job.state.phase === "idle") {
      if (!selectedClip) {
        return (
          <p className="text-sm text-muted-foreground">
            Select a song above to start mastering.
          </p>
        )
      }
      return (
        <MasteringConfig
          onStart={(config) =>
            pro.guard(() => void job.submit(selectedClip.id, config))
          }
          isAdmin={isAdmin}
        />
      )
    }

    if (job.state.phase === "submitting") {
      return <MasteringStatus status="submitting" />
    }

    if (job.state.phase === "polling") {
      const status =
        job.state.detail?.status === "processing" ? "processing" : "queued"
      return <MasteringStatus status={status} />
    }

    if (job.state.phase === "error") {
      return (
        <MasteringStatus
          status="failed"
          error={job.state.message}
          onRetry={job.retry}
        />
      )
    }

    // Completed → previews / A-B / approve.
    return renderPreviews()
  }

  function renderPreviews() {
    if (previews.state.status === "loading") {
      return (
        <p role="status" className="text-sm text-muted-foreground">
          Loading previews…
        </p>
      )
    }
    if (previews.state.status === "error") {
      return (
        <div className="flex flex-col items-start gap-3">
          <p className="text-sm text-destructive">
            Couldn&apos;t load previews.
          </p>
          <Button variant="outline" size="sm" onClick={previews.reload}>
            Try again
          </Button>
        </div>
      )
    }

    const data = previews.state.data
    const selected = data.previews.find(
      (p) => p.preview_id === previews.selectedId
    )
    const originalClipId = data.source_clip_id ?? selectedClip?.id

    return (
      <div className="flex flex-col gap-6">
        {/* Distinct status for the completed job: preview ready vs approved (AC2).
            Gated the same way as the approval banner below — an "approved" phase
            only shows for the still-selected approved preview, so selecting a
            different candidate falls back to "preview ready" (no contradiction). */}
        <MasteringStatus
          status={
            approve.phase === "approved" &&
            approve.previewId === previews.selectedId
              ? "approved"
              : "preview_ready"
          }
        />

        <PreviewList
          previews={data.previews}
          selectedId={previews.selectedId}
          onSelect={previews.select}
        />

        {selected && originalClipId && (
          <>
            <PreviewPlayer
              originalClipId={originalClipId}
              masteredClipId={selected.preview_id}
            />
            <MasteringMetrics
              metrics={selected.metrics}
              loudnessDelta={selected.loudness_delta}
            />
          </>
        )}

        {/* The banner only stands for the *approved* candidate — re-selecting a
            different preview brings the Approve button back for that one. */}
        {approve.phase === "approved" &&
        approve.previewId === previews.selectedId ? (
          <p className="flex items-center gap-2 text-sm text-foreground">
            <HugeiconsIcon
              icon={CheckmarkCircle01Icon}
              size={18}
              className="text-primary"
            />
            Master approved.
            <Badge>Mastered</Badge>
          </p>
        ) : (
          <div className="flex flex-col items-start gap-2">
            <Button
              onClick={handleApprove}
              disabled={!selected || approve.phase === "approving"}
            >
              {approve.phase === "approving" ? "Approving…" : "Approve Master"}
            </Button>
            {approve.phase === "error" && (
              <p className="text-sm text-destructive">{approve.message}</p>
            )}
          </div>
        )}
      </div>
    )
  }
}
