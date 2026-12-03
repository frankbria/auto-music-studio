import type { ReactNode } from "react"

import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  formatAmount,
  type BillingInterval,
  type PaidPlan,
  type Plan,
} from "@/lib/billing"
import { ENTERPRISE_FEATURES, PRO_FEATURES } from "@/lib/tiers"

// The plan comparison shared by the billing page (#695) and the public pricing page (#804).

/** Mirrors `MONTHLY_CREDITS` in the API's services/tiers.py. */
export const FREE_MONTHLY_CREDITS = 50
const BILLING_INTERVALS: BillingInterval[] = ["month", "year"]
const INTERVAL_LABELS: Record<BillingInterval, string> = {
  month: "Monthly",
  year: "Annual",
}

export function PlanPrice({
  plan,
  interval,
}: {
  plan: Plan
  interval: BillingInterval
}) {
  const price = plan.prices[interval]
  if (!plan.available[interval] || price === null) {
    return (
      <p className="text-sm text-muted-foreground">
        Not available {interval === "year" ? "annually" : "monthly"}
      </p>
    )
  }
  if (interval === "month") {
    return (
      <p className="text-lg font-semibold tabular-nums">
        {formatAmount(price, plan.currency)} / month
      </p>
    )
  }
  const monthly = plan.prices.month
  const discount = monthly ? Math.round((1 - price / (monthly * 12)) * 100) : 0
  return (
    <div>
      <p className="text-lg font-semibold tabular-nums">
        {formatAmount(price, plan.currency)} / year
      </p>
      <p className="text-xs text-muted-foreground tabular-nums">
        {formatAmount(price / 12, plan.currency)}/mo
        {discount > 0 && `, save ${discount}%`}
      </p>
    </div>
  )
}

export function PlanTile({
  name,
  isCurrent = false,
  price,
  monthlyCredits,
  features,
  action,
}: {
  name: string
  isCurrent?: boolean
  price: ReactNode
  monthlyCredits: number
  features: string[]
  action: ReactNode
}) {
  return (
    <section
      aria-label={`${name} plan`}
      data-current={isCurrent || undefined}
      className="flex flex-col gap-3 rounded-lg border border-border p-4 data-[current]:border-primary"
    >
      <h3 className="flex items-center gap-2 font-medium">
        {name}
        {isCurrent && <Badge>Current plan</Badge>}
      </h3>
      {price}
      <p className="text-sm">
        {monthlyCredits.toLocaleString()} credits / month
      </p>
      <ul className="flex flex-1 flex-col gap-1 text-sm text-muted-foreground">
        {features.map((feature) => (
          <li key={feature}>{feature}</li>
        ))}
      </ul>
      {action}
    </section>
  )
}

export const PAID_PLAN_FEATURES: Record<PaidPlan, string[]> = {
  pro: PRO_FEATURES,
  enterprise: ENTERPRISE_FEATURES,
}

/** The intervals some plan can be bought at, and the one to show: the chosen one when it is on offer. */
export function offeredIntervals(plans: Plan[], chosen: BillingInterval) {
  const intervals = BILLING_INTERVALS.filter((i) =>
    plans.some((plan) => plan.available[i])
  )
  return {
    intervals,
    activeInterval: intervals.includes(chosen)
      ? chosen
      : (intervals[0] ?? "month"),
  }
}

export function IntervalToggle({
  intervals,
  active,
  onChange,
}: {
  intervals: BillingInterval[]
  active: BillingInterval
  onChange: (interval: BillingInterval) => void
}) {
  if (intervals.length < 2) return null
  return (
    <div
      role="group"
      aria-label="Billing interval"
      className="inline-flex w-fit gap-1 rounded-md border border-border p-0.5"
    >
      {intervals.map((option) => (
        <Button
          key={option}
          size="sm"
          variant={option === active ? "secondary" : "ghost"}
          aria-pressed={option === active}
          onClick={() => onChange(option)}
        >
          {INTERVAL_LABELS[option]}
        </Button>
      ))}
    </div>
  )
}
