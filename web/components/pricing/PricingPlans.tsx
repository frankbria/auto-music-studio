"use client"

import { useCallback, useEffect, useState } from "react"

import { AdTagLink } from "@/components/home/AdTags"
import {
  FREE_MONTHLY_CREDITS,
  IntervalToggle,
  PAID_PLAN_FEATURES,
  PlanPrice,
  PlanTile,
  offeredIntervals,
} from "@/components/settings/PlanTiles"
import { SongsComingSoonNotice } from "@/components/billing/SongsComingSoon"
import { Button } from "@/components/ui/button"
import {
  fetchPlanCatalogue,
  formatAmount,
  type BillingInterval,
  type Plan,
} from "@/lib/billing"
import { FREE_FEATURES, TIER_LABELS, UPGRADE_URL } from "@/lib/tiers"

/**
 * The public plan comparison (#804), from the same data the billing page charges from. The buttons lead to the app's
 * own pages, which send a signed-out visitor through sign-in and back.
 */
export function PricingPlans() {
  const [plans, setPlans] = useState<Plan[] | "failed" | null>(null)
  // While song making isn't live, the prices stay visible but nobody is offered a way to pay.
  const [salesPaused, setSalesPaused] = useState(false)
  const [chosen, setChosen] = useState<BillingInterval>("month")

  const load = useCallback(() => {
    fetchPlanCatalogue().then(
      (catalogue) => {
        setPlans(catalogue.plans)
        setSalesPaused(catalogue.salesPaused)
      },
      () => setPlans("failed")
    )
  }, [])
  useEffect(load, [load])

  const paid = Array.isArray(plans) ? plans : []
  const { intervals, activeInterval } = offeredIntervals(paid, chosen)

  return (
    <div className="flex flex-col gap-4">
      {salesPaused && <SongsComingSoonNotice />}
      <IntervalToggle
        intervals={intervals}
        active={activeInterval}
        onChange={setChosen}
      />
      <div className="grid gap-3 sm:grid-cols-3">
        <PlanTile
          name={TIER_LABELS.free}
          price={
            <p className="text-lg font-semibold tabular-nums">
              {formatAmount(0, "usd")}
            </p>
          }
          monthlyCredits={FREE_MONTHLY_CREDITS}
          features={FREE_FEATURES}
          action={
            <Button asChild variant="outline">
              <AdTagLink href="/create">Start free</AdTagLink>
            </Button>
          }
        />
        {plans === null &&
          [0, 1].map((n) => (
            <div
              key={n}
              data-testid="plan-loading"
              className="min-h-48 animate-pulse rounded-lg bg-muted"
            />
          ))}
        {paid.map((plan) => (
          <PlanTile
            key={plan.plan}
            name={TIER_LABELS[plan.plan]}
            price={<PlanPrice plan={plan} interval={activeInterval} />}
            monthlyCredits={plan.monthly_credits}
            features={PAID_PLAN_FEATURES[plan.plan]}
            action={
              !salesPaused &&
              plan.available[activeInterval] && (
                <Button asChild>
                  <AdTagLink href={`${UPGRADE_URL}?interval=${activeInterval}`}>
                    Get {TIER_LABELS[plan.plan]}
                  </AdTagLink>
                </Button>
              )
            }
          />
        ))}
      </div>
      {plans === "failed" && (
        <div role="alert" className="flex items-center gap-3 text-sm">
          <span className="text-muted-foreground">
            Couldn&apos;t load the paid plans.
          </span>
          <Button
            variant="outline"
            size="sm"
            onClick={() => {
              setPlans(null)
              load()
            }}
          >
            Try again
          </Button>
        </div>
      )}
    </div>
  )
}
