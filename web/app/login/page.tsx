"use client"

import { Suspense, useCallback, useEffect, useState } from "react"
import Link from "next/link"
import { useRouter, useSearchParams } from "next/navigation"
import { HugeiconsIcon } from "@hugeicons/react"
import {
  DiscordIcon,
  GoogleIcon,
  Loading03Icon,
} from "@hugeicons/core-free-icons"

import { EmailCodeForm } from "@/components/auth/EmailCodeForm"
import { SiteFooter } from "@/components/layout/SiteFooter"
import { Button } from "@/components/ui/button"
import { EMAIL_PROVIDER, RETURN_TO_KEY, safeInternalPath } from "@/lib/auth"
import { useAuth } from "@/hooks/use-auth"
import { sourceFromPath, withUtm } from "@/lib/signup-source"

const PROVIDERS = [
  { id: "google", label: "Continue with Google", icon: GoogleIcon },
  { id: "discord", label: "Continue with Discord", icon: DiscordIcon },
] as const

function LoginForm() {
  const { isAuthenticated, isLoading, login } = useAuth()
  const router = useRouter()
  const searchParams = useSearchParams()
  const from = safeInternalPath(searchParams.get("from"))
  // The ad tags of the link that brought this browser ride in the return path, or in this page's own query when the
  // visitor came straight here; they go with the sign-in request and are never stored apart from it.
  const returnTo = sourceFromPath(from)
    ? from
    : withUtm(from, searchParams.toString())
  const source = sourceFromPath(returnTo)

  const [pending, setPending] = useState<string | null>(null)
  const [failed, setFailed] = useState(false)

  // The providers this deployment has configured (#803); null until known, "failed" when they can't be read.
  const [available, setAvailable] = useState<
    readonly string[] | "failed" | null
  >(null)
  const loadProviders = useCallback(() => {
    fetch("/api/auth/providers")
      .then(async (res) => {
        if (!res.ok) throw new Error("providers unavailable")
        const { providers } = (await res.json()) as { providers?: string[] }
        if (!Array.isArray(providers)) throw new Error("providers unreadable")
        return providers
      })
      .then(setAvailable, () => setAvailable("failed"))
  }, [])
  useEffect(loadProviders, [loadProviders])
  const buttons = Array.isArray(available)
    ? PROVIDERS.filter((p) => available.includes(p.id))
    : []
  // Email sign-in by code, offered only once the deployment can send the email.
  const emailCode =
    Array.isArray(available) && available.includes(EMAIL_PROVIDER)

  // Already signed in? Skip the login screen.
  useEffect(() => {
    if (!isLoading && isAuthenticated) router.replace(from)
  }, [isLoading, isAuthenticated, from, router])

  async function handleLogin(provider: string) {
    setFailed(false)
    setPending(provider)
    try {
      // Providers don't echo app params back on the callback URL, so stash the
      // return path here for the callback page to pick up after the round-trip.
      sessionStorage.setItem(RETURN_TO_KEY, returnTo)
      await login(provider) // navigates away to the provider on success
    } catch {
      setFailed(true)
      setPending(null)
    }
  }

  return (
    <div className="flex min-h-[60vh] flex-col items-center justify-center gap-6 p-8">
      <div className="flex flex-col items-center gap-1 text-center">
        <h1 className="text-2xl font-semibold">Sign in to Auto Music Studio</h1>
        <p className="text-sm text-muted-foreground">
          Free to start, no card needed.{" "}
          <Link href="/pricing" className="underline">
            See pricing
          </Link>
        </p>
      </div>
      <div className="flex w-full max-w-xs flex-col gap-3">
        {available === null && (
          <div
            aria-hidden
            data-testid="providers-loading"
            className="h-10 animate-pulse rounded-md bg-muted"
          />
        )}
        {available === "failed" && (
          <div role="alert" className="flex flex-col items-center gap-3">
            <p className="text-center text-sm text-muted-foreground">
              Couldn&apos;t load the sign-in options.
            </p>
            <Button
              variant="outline"
              onClick={() => {
                setAvailable(null)
                loadProviders()
              }}
            >
              Try again
            </Button>
          </div>
        )}
        {Array.isArray(available) && buttons.length === 0 && !emailCode && (
          <p role="alert" className="text-center text-sm text-muted-foreground">
            Sign-in is not available right now. Please try again later.
          </p>
        )}
        {buttons.map((p) => (
          <Button
            key={p.id}
            variant="outline"
            size="lg"
            className="w-full justify-center"
            disabled={pending !== null}
            onClick={() => handleLogin(p.id)}
          >
            <HugeiconsIcon
              icon={pending === p.id ? Loading03Icon : p.icon}
              size={18}
              className={pending === p.id ? "animate-spin" : undefined}
            />
            {p.label}
          </Button>
        ))}
        {failed && (
          <p role="alert" className="text-center text-sm text-destructive">
            Could not start sign-in. Please try again.
          </p>
        )}
        {emailCode && buttons.length > 0 && (
          <div
            aria-hidden
            className="flex items-center gap-3 text-xs text-muted-foreground"
          >
            <span className="h-px flex-1 bg-border" />
            or
            <span className="h-px flex-1 bg-border" />
          </div>
        )}
        {emailCode && (
          <EmailCodeForm
            disabled={pending !== null}
            // A full load to the return path: the app restores the new session from its cookie on load.
            onSignedIn={() => window.location.assign(from)}
            source={source}
          />
        )}
        <p className="text-center text-sm text-muted-foreground">
          By continuing you agree to the{" "}
          <Link href="/terms" className="underline">
            Terms
          </Link>{" "}
          and{" "}
          <Link href="/privacy" className="underline">
            Privacy Policy
          </Link>
          .
        </p>
      </div>
      <SiteFooter />
    </div>
  )
}

export default function LoginPage() {
  // useSearchParams requires a Suspense boundary in the App Router.
  return (
    <Suspense fallback={null}>
      <LoginForm />
    </Suspense>
  )
}
