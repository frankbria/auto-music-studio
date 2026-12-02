"use client"

import type { ReactNode } from "react"

import { useRequireAuth } from "@/hooks/use-require-auth"

/** Renders its children once signed in, for a server page; a signed-out visitor is sent to /login. */
export function RequireAuth({ children }: { children: ReactNode }) {
  const { isLoading, isAuthenticated } = useRequireAuth()
  return isLoading || !isAuthenticated ? null : children
}
