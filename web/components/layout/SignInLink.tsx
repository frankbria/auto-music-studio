"use client"

import { Suspense, useContext } from "react"
import Link from "next/link"
import { useSearchParams } from "next/navigation"

import { Button } from "@/components/ui/button"
import { AuthContext } from "@/contexts/auth-context"
import { withUtm } from "@/lib/signup-source"

function SignInButton() {
  // A link's ad tags go on to sign-in, so a new account records them (lib/signup-source).
  const search = useSearchParams()
  return <Link href={withUtm("/login", search.toString())}>Sign in</Link>
}

/** "Sign in" for a returning visitor on the landing page (#808); nothing once signed in, or while that is unknown. */
export function SignInLink() {
  const auth = useContext(AuthContext)
  if (!auth || auth.isLoading || auth.isAuthenticated) return null
  return (
    <Button asChild variant="outline" className="ml-auto">
      <Suspense fallback={<Link href="/login">Sign in</Link>}>
        <SignInButton />
      </Suspense>
    </Button>
  )
}
