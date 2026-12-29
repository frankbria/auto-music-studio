import { AdTagLink } from "@/components/home/AdTags"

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
          <AdTagLink href="/create" className="underline">
            Make one yourself
          </AdTagLink>{" "}
          and set it to public to see it here.
        </>
      }
    />
  )
}
