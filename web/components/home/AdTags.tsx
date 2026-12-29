"use client"

import { Suspense, type ComponentProps } from "react"
import Link from "next/link"
import { useSearchParams } from "next/navigation"

import { withUtm } from "@/lib/signup-source"

// A link's ad tags go on to Create and sign-in in the URL, so a new account can record them. Nothing is stored.
const AD_TAGS = ["utm_source", "utm_medium", "utm_campaign"] as const

function useAdTags(): [string, string][] {
  const search = useSearchParams()
  return AD_TAGS.flatMap((key) => {
    const value = search.get(key)
    return value ? [[key, value] as [string, string]] : []
  })
}

function Fields() {
  return useAdTags().map(([name, value]) => (
    <input key={name} type="hidden" name={name} value={value} />
  ))
}

/** Hidden fields that send this page's ad tags with a GET form. */
export function AdTagFields() {
  return (
    <Suspense fallback={null}>
      <Fields />
    </Suspense>
  )
}

type LinkProps = Omit<ComponentProps<typeof Link>, "href"> & { href: string }

function TaggedLink({ href, ...props }: LinkProps) {
  const search = useSearchParams()
  return <Link href={withUtm(href, search.toString())} {...props} />
}

/**
 * A link that carries this page's ad tags, added to any query the link already has. Every link from a landing page
 * on towards Create or sign-in uses it (Create, Pricing, Explore, and Pricing's plan buttons), so a visitor who looks
 * around first still brings the tags to sign-in. Other props (a Button's class, for one) reach the link itself.
 */
export function AdTagLink(props: LinkProps) {
  return (
    <Suspense fallback={<Link {...props} />}>
      <TaggedLink {...props} />
    </Suspense>
  )
}
