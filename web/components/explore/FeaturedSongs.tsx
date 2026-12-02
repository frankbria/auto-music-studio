"use client"

import { useEffect, useState } from "react"
import Link from "next/link"
import { HugeiconsIcon } from "@hugeicons/react"
import { PlayIcon } from "@hugeicons/core-free-icons"

import { Button } from "@/components/ui/button"
import { usePlayer } from "@/contexts/player-context"
import { formatTime, trackFromClip } from "@/lib/clips"
import { fetchPublicClips } from "@/lib/discover"
import type { Clip } from "@/lib/workspace-clips"

const FEATURED_LIMIT = 4

/**
 * The newest staff picks on the landing page, playable signed out, each with the prompt its admin published (#802).
 * Nothing renders until there are picks: the page reads complete without them.
 */
export function FeaturedSongs() {
  const { dispatch } = usePlayer()
  const [clips, setClips] = useState<Clip[]>([])

  useEffect(() => {
    let active = true
    fetchPublicClips({ sort: "staff_picks", limit: FEATURED_LIMIT }).then(
      (page) =>
        active && setClips(page.clips.filter((c) => !c.content_warning)),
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
                      {formatTime(clip.duration)}
                    </span>
                  )}
                </div>
                {clip.staff_pick_prompt ? (
                  <p className="text-sm text-muted-foreground">
                    Prompt: &ldquo;{clip.staff_pick_prompt}&rdquo;
                  </p>
                ) : (
                  clip.style_tags.length > 0 && (
                    <p className="text-sm text-muted-foreground">
                      {clip.style_tags.join(", ")}
                    </p>
                  )
                )}
              </div>
            </li>
          )
        })}
      </ul>
    </section>
  )
}
