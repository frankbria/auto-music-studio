"use client"

import { useEffect } from "react"
import { usePathname, useRouter } from "next/navigation"

import { useAuth } from "./use-auth"

/**
 * Redirect to /login (preserving the intended path and query) once we know the visitor is
 * unauthenticated. Middleware already blocks the no-cookie case; this also
 * covers a present-but-expired session that fails to refresh.
 */
export function useRequireAuth() {
  const auth = useAuth()
  const router = useRouter()
  const pathname = usePathname()

  useEffect(() => {
    if (!auth.isLoading && !auth.isAuthenticated) {
      // Read here rather than through useSearchParams, which would need a Suspense boundary on every guarded page.
      const from = pathname + window.location.search
      router.replace(`/login?from=${encodeURIComponent(from)}`)
    }
  }, [auth.isLoading, auth.isAuthenticated, pathname, router])

  return auth
}
