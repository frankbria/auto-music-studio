"use client"

import { useEffect, useState } from "react"

import { SALES_PAUSED_NOTICE, fetchPlanCatalogue } from "@/lib/billing"

/** The notice itself, for pages that already know sales are paused (ACEMUSIC_API_SALES_PAUSED). */
export function SongsComingSoonNotice({ className = "" }: { className?: string }) {
  return (
    <p
      role="status"
      className={`max-w-2xl rounded-lg border border-border bg-muted px-3 py-2 text-sm ${className}`}
    >
      {SALES_PAUSED_NOTICE}
    </p>
  )
}

/**
 * Asks the API whether sales are paused and shows the notice if so. Nothing shows while it loads or if the request
 * fails: the API refuses checkout and generation on its own, so this notice explains rather than guards.
 */
export function SongsComingSoon({ className = "" }: { className?: string }) {
  const [paused, setPaused] = useState(false)
  useEffect(() => {
    let active = true
    fetchPlanCatalogue().then(
      (catalogue) => {
        if (active) setPaused(catalogue.salesPaused)
      },
      () => {}
    )
    return () => {
      active = false
    }
  }, [])
  return paused ? <SongsComingSoonNotice className={className} /> : null
}
