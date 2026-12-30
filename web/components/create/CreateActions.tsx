"use client"

import type { ReactNode } from "react"
import Link from "next/link"

import { useCredits } from "@/contexts/credits-context"
import { useSelectedModelCredits } from "@/contexts/model-selection-context"
import { GENERATION_COST, creditShortfall, formatCredits } from "@/lib/credits"

/** What pressing Create spends and what is left, once the balance is known (#811). */
function CreateCost({ sound }: { sound: boolean }) {
  const { state } = useCredits()
  // A model with its own price (ACE Music) costs that; every other creation costs the standard price. A sound never
  // uses the song model's price: ACE Music makes songs only, so a sound is made with another model.
  const modelCredits = useSelectedModelCredits()
  const cost = (sound ? null : modelCredits) ?? GENERATION_COST
  if (state.phase !== "ready") return null
  const shortfall = creditShortfall(cost, state)
  // A new account's free credits come with its first creation, so "0 left" would mislead: say what happens instead.
  const notice = shortfall ? state.balance.notice : null
  return (
    <p className="text-sm text-muted-foreground tabular-nums">
      {notice ?? (
        <>
          {cost} {cost === 1 ? "credit" : "credits"},{" "}
          {formatCredits(state.balance.balance)} left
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
export function CreateActions({
  children,
  sound = false,
}: {
  children: ReactNode
  sound?: boolean
}) {
  return (
    <div className="flex flex-wrap items-center gap-2 max-md:sticky max-md:-bottom-4 max-md:z-10 max-md:-mx-4 max-md:-mb-4 max-md:border-t max-md:border-border max-md:bg-background max-md:px-4 max-md:py-2">
      {children}
      <CreateCost sound={sound} />
    </div>
  )
}
