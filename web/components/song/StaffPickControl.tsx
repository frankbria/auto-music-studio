"use client"

import { useEffect, useState } from "react"
import { HugeiconsIcon } from "@hugeicons/react"
import { StarIcon } from "@hugeicons/core-free-icons"

import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { useAuth } from "@/hooks/use-auth"
import {
  getClipEngagement,
  setStaffPick,
  type ClipEngagement,
} from "@/lib/engagement"
import { cn } from "@/lib/utils"

// Admin-only song page control (#656): mark the song a staff pick for Explore and the landing page, with the prompt
// shown beside it there (#802), and see every count, shares
// included (shares are never shown publicly). Only rendered for an admin; the backend's require_admin guards it.

export function StaffPickControl({ clipId }: { clipId: string }) {
  const { accessToken } = useAuth()
  const [engagement, setEngagement] = useState<ClipEngagement | null>(null)
  const [prompt, setPrompt] = useState("")
  const [saving, setSaving] = useState(false)
  const [failed, setFailed] = useState(false)

  useEffect(() => {
    if (!accessToken) return
    let active = true
    getClipEngagement(clipId, accessToken).then(
      (loaded) => {
        if (!active) return
        setEngagement(loaded)
        setPrompt(loaded.staff_pick_prompt ?? "")
      },
      () => active && setFailed(true)
    )
    return () => {
      active = false
    }
  }, [clipId, accessToken])

  if (!accessToken || (!engagement && !failed)) return null

  const picked = !!engagement?.staff_picked_at

  const save = (pick: boolean) => {
    if (!engagement) return
    setSaving(true)
    setFailed(false)
    setStaffPick(clipId, pick, accessToken, prompt)
      .then((staffPickedAt) =>
        setEngagement({
          ...engagement,
          staff_picked_at: staffPickedAt,
          staff_pick_prompt: prompt,
        })
      )
      .catch(() => setFailed(true))
      .finally(() => setSaving(false))
  }

  return (
    <div
      data-slot="staff-pick-control"
      className="flex flex-wrap items-center gap-3 rounded-lg border border-dashed border-border p-3 text-sm"
    >
      <span className="font-medium">Admin</span>
      {engagement && (
        <>
          <Button
            size="sm"
            variant={picked ? "default" : "outline"}
            aria-pressed={picked}
            disabled={saving}
            onClick={() => save(!picked)}
          >
            <HugeiconsIcon
              icon={StarIcon}
              size={16}
              className={cn(picked && "fill-current")}
            />
            {picked ? "Staff pick" : "Make staff pick"}
          </Button>
          <span className="text-muted-foreground tabular-nums">
            {engagement.play_count} plays · {engagement.like_count} likes ·{" "}
            {engagement.share_count} shares
          </span>
        </>
      )}
      {engagement && (
        <div className="flex basis-full flex-wrap items-end gap-2">
          <div className="flex min-w-48 flex-1 flex-col gap-1">
            <Label htmlFor="staff-pick-prompt">
              Prompt to show on the home page (public; empty keeps the song off
              it)
            </Label>
            <Input
              id="staff-pick-prompt"
              value={prompt}
              maxLength={500}
              disabled={saving}
              onChange={(e) => setPrompt(e.target.value)}
            />
          </div>
          {picked && prompt !== (engagement.staff_pick_prompt ?? "") && (
            <Button
              size="sm"
              variant="outline"
              disabled={saving}
              onClick={() => save(true)}
            >
              Save prompt
            </Button>
          )}
        </div>
      )}
      {failed && (
        <span role="alert" className="text-destructive">
          Couldn&apos;t update the staff pick.
        </span>
      )}
    </div>
  )
}
