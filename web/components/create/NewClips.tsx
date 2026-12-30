"use client"

import Link from "next/link"
import { HugeiconsIcon } from "@hugeicons/react"
import { PlayIcon } from "@hugeicons/core-free-icons"

import { Button } from "@/components/ui/button"
import { usePlayer } from "@/contexts/player-context"
import { useClip } from "@/hooks/use-clip"
import { formatDuration, trackFromClip } from "@/lib/clips"

function NewClipRow({ id }: { id: string }) {
  const { clip, loading } = useClip(id)
  const { dispatch } = usePlayer()

  if (loading) {
    return <li className="h-14 animate-pulse rounded-lg bg-muted" />
  }

  // A failed read still leaves the way to the song, which loads it again.
  const title = clip?.title ?? "Untitled clip"
  return (
    <li className="flex items-center gap-3 rounded-lg border border-border bg-card p-2">
      {clip && (
        <Button
          type="button"
          size="icon"
          aria-label={`Play ${title}`}
          onClick={() =>
            dispatch({ type: "play/track", track: trackFromClip(clip) })
          }
        >
          <HugeiconsIcon icon={PlayIcon} className="fill-current" />
        </Button>
      )}
      <div className="flex min-w-0 flex-1 flex-col">
        <span className="line-clamp-2 text-sm font-medium break-words">
          {title}
        </span>
        {clip?.duration != null && (
          <span className="text-xs text-muted-foreground tabular-nums">
            {formatDuration(clip.duration)}
          </span>
        )}
      </div>
      <Button asChild variant="outline" size="sm">
        <Link href={`/song/${id}`} aria-label={`Open song: ${title}`}>
          Open song
        </Link>
      </Button>
    </li>
  )
}

/** What a finished creation made, playable under the form at every width: the clip panel is hidden below lg (#801). */
export function NewClips({ clipIds }: { clipIds: string[] }) {
  const count = clipIds.length
  return (
    <div className="flex flex-col gap-2">
      <p role="status" className="text-sm text-muted-foreground">
        {count === 0
          ? "Your new clips are in your "
          : count === 1
            ? "Your new clip is below and in your "
            : `Your ${count} new clips are below and in your `}
        <Link href="/me" className="underline">
          Library
        </Link>
        .
      </p>
      {count > 0 && (
        <ul aria-label="New clips" className="flex flex-col gap-2">
          {clipIds.map((id) => (
            <NewClipRow key={id} id={id} />
          ))}
        </ul>
      )}
    </div>
  )
}
