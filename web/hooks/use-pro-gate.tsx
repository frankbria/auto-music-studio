"use client"

import { useState, type ReactNode } from "react"

import { UpgradeModal } from "@/components/upgrade/UpgradeModal"
import { useSubscriptionTier } from "@/hooks/use-subscription-tier"
import { lockedFeature } from "@/lib/tiers"

/**
 * Puts the upgrade prompt in front of a Pro action for a free user (#809), so they meet it before the API's refusal.
 * Until the plan is known actions run, and the API decides.
 */
export function useProGate(capability: string): {
  locked: boolean
  /** Runs `action`, or opens the prompt when the plan doesn't include it. */
  guard: (action: () => void) => void
  /** Render once, anywhere in the component. */
  modal: ReactNode
} {
  const { isFreeTier, isLoading } = useSubscriptionTier()
  const [open, setOpen] = useState(false)
  const locked = isFreeTier && !isLoading
  return {
    locked,
    guard: (action) => (locked ? setOpen(true) : action()),
    modal: (
      <UpgradeModal
        feature={lockedFeature(capability)}
        open={open}
        onOpenChange={setOpen}
      />
    ),
  }
}
