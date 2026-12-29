"use client"

import type { ReactNode } from "react"
import Link from "next/link"

import { useCredits } from "@/contexts/credits-context"
import { GENERATION_COST, creditShortfall, formatCredits } from "@/lib/credits"

/** What pressing Create spends and what is left, once the balance is known (#811). */
function CreateCost() {
  const { state } = useCredits()
  if (state.phase !== "ready") return null
  const shortfall = creditShortfall(GENERATION_COST, state)
  // A new account's free credits come with its first creation, so "0 left" would mislead: say what happens instead.
  const notice = shortfall ? state.balance.notice : null
  return (
    <p className="text-sm text-muted-foreground tabular-nums">
      {notice ?? (
        <>
          {GENERATION_COST} credit, {formatCredits(state.balance.balance)} left
        </>
      )}
      {shortfall && (
        <>
          .{" "}
          <Link href={shortfall.upgradeUrl} className="underline">
            Get more credits
          </Link>
        </>
      )}
    </p>
  )
}

/**
 * A creation form's buttons and what creating costs. On a phone they stay in view at the bottom while the form scrolls
 * under them (#810).
 */
export function CreateActions({ children }: { children: ReactNode }) {
  return (
    <div className="flex flex-wrap items-center gap-2 max-md:sticky max-md:-bottom-4 max-md:z-10 max-md:-mx-4 max-md:-mb-4 max-md:border-t max-md:border-border max-md:bg-background max-md:px-4 max-md:py-2">
      {children}
      <CreateCost />
    </div>
  )
}
