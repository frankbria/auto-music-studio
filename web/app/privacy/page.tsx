import type { Metadata } from "next"

import { SiteFooter } from "@/components/layout/SiteFooter"
import { LegalText } from "@/components/legal/LegalText"
import { legalDocument } from "@/lib/legal"

// Read per request: the operator's details are deployment configuration (#805).
export const dynamic = "force-dynamic"

export const metadata: Metadata = {
  title: "Privacy Policy · Auto Music Studio",
}

export default async function PrivacyPage() {
  return (
    <div className="mx-auto flex w-full max-w-3xl flex-col gap-8 p-4 md:p-8">
      <article className="flex flex-col gap-3 leading-relaxed">
        <LegalText source={await legalDocument("privacy")} />
      </article>
      <SiteFooter />
    </div>
  )
}
