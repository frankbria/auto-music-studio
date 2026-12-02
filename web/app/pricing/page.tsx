import type { Metadata } from "next"

import { PricingPlans } from "@/components/pricing/PricingPlans"

export const metadata: Metadata = {
  title: "Pricing · Auto Music Studio",
  description: "What the Free, Pro and Enterprise plans cost and include.",
}

export default function PricingPage() {
  return (
    <div className="mx-auto flex w-full max-w-4xl flex-col gap-6 p-4 sm:p-8">
      <div className="flex flex-col gap-2">
        <h1 className="text-2xl font-semibold">Pricing</h1>
        <p className="text-muted-foreground">
          Start free, with no card. Making a song or a sound costs 1 credit, and
          a creation that fails gives its credits back.
        </p>
      </div>
      <PricingPlans />
      <p className="text-sm text-muted-foreground">
        Some tools cost more than a song: the app shows the price before you
        start. On any plan you can also buy extra credits, which never expire.
      </p>
    </div>
  )
}
