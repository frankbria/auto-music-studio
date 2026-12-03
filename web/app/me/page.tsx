import { Suspense } from "react"

import { RequireAuth } from "@/components/workspace/RequireAuth"

import { LibraryTabs } from "./LibraryTabs"

export default function MePage() {
  return (
    <RequireAuth>
      <div className="p-4 sm:p-8">
        <h1 className="text-2xl font-semibold">Library</h1>
        <Suspense>
          <LibraryTabs />
        </Suspense>
      </div>
    </RequireAuth>
  )
}
