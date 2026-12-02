"use client"

import { useContext } from "react"
import Link from "next/link"

import { Button } from "@/components/ui/button"
import { AuthContext } from "@/contexts/auth-context"

/** "Sign in" for a returning visitor on the landing page (#808); nothing once signed in, or while that is unknown. */
export function SignInLink() {
  const auth = useContext(AuthContext)
  if (!auth || auth.isLoading || auth.isAuthenticated) return null
  return (
    <Button asChild variant="outline" className="ml-auto">
      <Link href="/login">Sign in</Link>
    </Button>
  )
}
