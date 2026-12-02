"use client"

import { useState, type ReactNode } from "react"

import { UpgradeModal } from "@/components/upgrade/UpgradeModal"
import { Button } from "@/components/ui/button"
import { useSubscriptionTier } from "@/hooks/use-subscription-tier"
import { lockedFeature } from "@/lib/tiers"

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
  const { isFreeTier, isLoading } = useSubscriptionTier()
  const [open, setOpen] = useState(false)
  if (isLoading || !isFreeTier) return null

  return (
    <div
      role="note"
      data-slot="pro-notice"
      className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-border bg-muted/50 p-3 text-sm"
    >
      <p className="min-w-48 flex-1">{children}</p>
      <Button size="sm" onClick={() => setOpen(true)}>
        See what Pro adds
      </Button>
      <UpgradeModal
        feature={lockedFeature(capability)}
        open={open}
        onOpenChange={setOpen}
      />
    </div>
  )
}
