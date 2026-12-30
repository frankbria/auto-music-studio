"use client"

import { useEffect, useState } from "react"
import Link from "next/link"
import { HugeiconsIcon } from "@hugeicons/react"
import { PlayIcon } from "@hugeicons/core-free-icons"

import { SongCover } from "@/components/brand/SongCover"
import { Button } from "@/components/ui/button"
import { usePlayer } from "@/contexts/player-context"
import { formatDuration, trackFromClip } from "@/lib/clips"
import { fetchPublicClips } from "@/lib/discover"
import type { Clip } from "@/lib/workspace-clips"

const FEATURED_LIMIT = 4
// shortcut: picks are filtered here, so a suitable one past the newest 50 (the API's page cap) isn't found.
const PICKS_READ = 50

/**
 * The newest staff picks that have a published prompt, playable signed out on the landing page (#802). A pick without
 * a prompt stays on Explore only.
 * Nothing renders until there are picks: the page reads complete without them.
 */
export function FeaturedSongs() {
  const { dispatch } = usePlayer()
  const [clips, setClips] = useState<Clip[]>([])

  useEffect(() => {
    let active = true
    fetchPublicClips({ sort: "staff_picks", limit: PICKS_READ }).then(
      (page) =>
        active &&
        setClips(
          page.clips
            .filter((c) => c.staff_pick_prompt && !c.content_warning)
            .slice(0, FEATURED_LIMIT)
        ),
      () => {} // a marketing extra: the page stands without it
    )
    return () => {
      active = false
    }
  }, [])

  if (clips.length === 0) return null

  return (
    <section aria-labelledby="featured-title" className="flex flex-col gap-3">
      <h2 id="featured-title" className="font-semibold">
        Hear what it makes
      </h2>
      <ul className="grid gap-3 sm:grid-cols-2">
        {clips.map((clip) => {
          const title = clip.title ?? "Untitled clip"
          return (
            <li
              key={clip.id}
              className="flex items-start gap-3 rounded-lg border border-border bg-card p-3"
            >
              <div className="relative size-16 shrink-0">
                <SongCover seed={clip.id} className="size-16" />
                <Button
                  type="button"
                  size="icon"
                  aria-label={`Play ${title}`}
                  className="absolute inset-0 m-auto rounded-full shadow-md"
                  onClick={() =>
                    dispatch({ type: "play/track", track: trackFromClip(clip) })
                  }
                >
                  <HugeiconsIcon icon={PlayIcon} className="fill-current" />
                </Button>
              </div>
              <div className="flex min-w-0 flex-1 flex-col gap-1">
                <div className="flex items-baseline justify-between gap-2">
                  <Link
                    href={`/song/${clip.id}`}
                    className="truncate text-sm font-medium hover:underline"
                  >
                    {title}
                  </Link>
                  {clip.duration != null && (
                    <span className="text-xs text-muted-foreground tabular-nums">
                      {formatDuration(clip.duration)}
                    </span>
                  )}
                </div>
                <p className="text-sm text-muted-foreground">
                  Prompt: &ldquo;{clip.staff_pick_prompt}&rdquo;
                </p>
              </div>
            </li>
          )
        })}
      </ul>
    </section>
  )
}
