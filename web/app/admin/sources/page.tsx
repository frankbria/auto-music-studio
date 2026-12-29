"use client"

import { SignupSourcesReport } from "@/components/admin/SignupSourcesReport"
import { useIsAdmin } from "@/hooks/use-is-admin"
import { useRequireAuth } from "@/hooks/use-require-auth"

// The admin check only decides what to render; the backend's require_admin guards the report.
export default function AdminSourcesPage() {
  const { isLoading, isAuthenticated, accessToken } = useRequireAuth()
  const { isAdmin, isLoading: adminLoading } = useIsAdmin()

  if (isLoading || !isAuthenticated || !accessToken) return null
  if (adminLoading) {
    return (
      <p className="p-8 text-sm text-muted-foreground">Checking access...</p>
    )
  }
  if (!isAdmin) {
    return (
      <div className="mx-auto flex w-full max-w-3xl flex-col gap-2 p-8">
        <h1 className="text-2xl font-semibold">Admin access required</h1>
        <p className="text-sm text-muted-foreground">
          The sign-up sources report is only available to administrators.
        </p>
      </div>
    )
  }
  return (
    <div className="mx-auto flex w-full max-w-3xl flex-col gap-6 p-8">
      <div>
        <h1 className="text-2xl font-semibold">Sign-up sources</h1>
        <p className="text-sm text-muted-foreground">
          Accounts opened in the period, by the link that brought them (its
          utm_source, utm_medium and utm_campaign). Accounts with no named link
          show as direct.
        </p>
      </div>
      <SignupSourcesReport token={accessToken} />
    </div>
  )
}
