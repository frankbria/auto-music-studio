import Link from "next/link"

import { DiscoverSection } from "./DiscoverSection"

// Explore's New Releases row (US-20.1, #651). Any public song fills it, so it is the row that says when there are none.
export function NewReleasesSection() {
  return (
    <DiscoverSection
      title="New Releases"
      sort="newest"
      emptyText={
        <>
          The first songs are on their way.{" "}
          <Link href="/create" className="underline">
            Make one yourself
          </Link>{" "}
          and set it to public to see it here.
        </>
      }
    />
  )
}
