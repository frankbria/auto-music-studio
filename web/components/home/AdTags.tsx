"use client"

import { Suspense, type ComponentProps } from "react"
import Link from "next/link"
import { useSearchParams } from "next/navigation"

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
  const tags = useAdTags()
  const query = new URLSearchParams(tags).toString()
  return <Link href={query ? `${href}?${query}` : href} {...props} />
}

/** A link that carries this page's ad tags. Other props (a Button's class, for one) reach the link itself. */
export function AdTagLink(props: LinkProps) {
  return (
    <Suspense fallback={<Link {...props} />}>
      <TaggedLink {...props} />
    </Suspense>
  )
}
