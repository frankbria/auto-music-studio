"use client"

import { useClips } from "@/hooks/use-clips"

/** One line on what to do and how long it takes, until the account has its first clip (#811). */
export function FirstRunHint({ refreshKey }: { refreshKey: number }) {
  const { data } = useClips({ per_page: 1 }, { refreshKey })
  if (data?.total !== 0) return null
  return (
    <p className="mb-4 max-w-2xl rounded-lg bg-muted px-3 py-2 text-sm">
      {/* The API's estimate for a song at the default length is 40 seconds (estimate_seconds in routers/generation.py). */}
      New here? Describe a song in a sentence and press Create. Your first track
      is usually ready in about a minute.
    </p>
  )
}
