"use client"

import type { ReactNode } from "react"

import { Button } from "@/components/ui/button"
import { useProGate } from "@/hooks/use-pro-gate"

/**
 * Tells a free user what on this page needs Pro before they try it (#809). The page itself stays open: the plan locks
 * its actions, not the view. Renders nothing for a paid plan, or until the plan is known.
 */
export function ProNotice({
  capability,
  children,
}: {
  /** The capability the upgrade prompt leads with, as in `LOCKED_FEATURES`. */
  capability: string
  children: ReactNode
}) {
  const { locked, guard, modal } = useProGate(capability)
  if (!locked) return null

  return (
    <div
      role="note"
      data-slot="pro-notice"
      className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-border bg-muted/50 p-3 text-sm"
    >
      <p className="min-w-48 flex-1">{children}</p>
      <Button size="sm" onClick={() => guard(() => {})}>
        See what Pro adds
      </Button>
      {modal}
    </div>
  )
}
