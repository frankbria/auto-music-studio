"use client"

import { useState, type FormEvent } from "react"
import { HugeiconsIcon } from "@hugeicons/react"
import { Loading03Icon, Mail01Icon } from "@hugeicons/core-free-icons"

import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"

type Step = "email" | "code"

/** The backend's own words when it gives them (wait times, a suspended account), else `fallback`. */
async function reason(res: Response, fallback: string): Promise<string> {
  const { detail } = (await res.json().catch(() => ({}))) as {
    detail?: unknown
  }
  return typeof detail === "string" && detail ? detail : fallback
}

/**
 * Sign in with a one-time code sent by email: the address first, then the code, in this browser.
 * `onSignedIn` runs once the session cookie is set.
 */
export function EmailCodeForm({
  disabled = false,
  onSignedIn,
  source = null,
}: {
  disabled?: boolean
  onSignedIn: () => void
  /** The ad tags of the link that brought this browser (lib/signup-source), recorded on a new account. */
  source?: string | null
}) {
  const [step, setStep] = useState<Step>("email")
  const [email, setEmail] = useState("")
  const [code, setCode] = useState("")
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)

  async function sendCode(): Promise<boolean> {
    setError(null)
    setNotice(null)
    setBusy(true)
    try {
      const res = await fetch("/api/auth/email/start", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ email: email.trim() }),
      })
      if (!res.ok) {
        setError(
          await reason(res, "We couldn't send a code. Please try again.")
        )
        return false
      }
      return true
    } catch {
      setError("We couldn't send a code. Please try again.")
      return false
    } finally {
      setBusy(false)
    }
  }

  async function handleEmail(event: FormEvent) {
    event.preventDefault()
    if (await sendCode()) {
      setCode("")
      setStep("code")
    }
  }

  async function handleResend() {
    if (await sendCode()) {
      setCode("")
      setNotice("We sent a new code. Only the newest one works.")
    }
  }

  async function handleCode(event: FormEvent) {
    event.preventDefault()
    setError(null)
    setNotice(null)
    setBusy(true)
    try {
      const res = await fetch("/api/auth/email/verify", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          email: email.trim(),
          code,
          ...(source ? { source } : {}),
        }),
      })
      if (!res.ok) {
        setError(
          await reason(res, "Sign-in could not be completed. Please try again.")
        )
        setBusy(false)
        return
      }
      onSignedIn() // navigates away; stay busy until it does
    } catch {
      setError("Sign-in could not be completed. Please try again.")
      setBusy(false)
    }
  }

  if (step === "email") {
    return (
      <form className="flex flex-col gap-2" onSubmit={handleEmail}>
        <Label htmlFor="signin-email">Email</Label>
        <Input
          id="signin-email"
          type="email"
          autoComplete="email"
          required
          maxLength={320}
          value={email}
          onChange={(e) => setEmail(e.target.value)}
          disabled={disabled || busy}
        />
        <Button
          type="submit"
          variant="outline"
          size="lg"
          className="w-full justify-center"
          disabled={disabled || busy || !email.trim()}
        >
          <HugeiconsIcon
            icon={busy ? Loading03Icon : Mail01Icon}
            size={18}
            className={busy ? "animate-spin" : undefined}
          />
          Email me a sign-in code
        </Button>
        {error && (
          <p role="alert" className="text-center text-sm text-destructive">
            {error}
          </p>
        )}
      </form>
    )
  }

  return (
    <form className="flex flex-col gap-2" onSubmit={handleCode}>
      <p className="text-sm text-muted-foreground">
        We sent a 6-digit code to{" "}
        <span className="font-medium">{email.trim()}</span>. It works for 10
        minutes, in this browser.
      </p>
      <Label htmlFor="signin-code">Code</Label>
      <Input
        id="signin-code"
        inputMode="numeric"
        autoComplete="one-time-code"
        required
        maxLength={12}
        value={code}
        onChange={(e) => setCode(e.target.value)}
        disabled={disabled || busy}
      />
      <Button
        type="submit"
        size="lg"
        className="w-full justify-center"
        disabled={disabled || busy || !code.trim()}
      >
        {busy && (
          <HugeiconsIcon
            icon={Loading03Icon}
            size={18}
            className="animate-spin"
          />
        )}
        Sign in
      </Button>
      {error && (
        <p role="alert" className="text-center text-sm text-destructive">
          {error}
        </p>
      )}
      {notice && (
        <p role="status" className="text-center text-sm text-muted-foreground">
          {notice}
        </p>
      )}
      <div className="flex justify-between text-sm">
        <button
          type="button"
          className="underline disabled:opacity-50"
          disabled={disabled || busy}
          onClick={handleResend}
        >
          Send a new code
        </button>
        <button
          type="button"
          className="underline disabled:opacity-50"
          disabled={busy}
          onClick={() => {
            setStep("email")
            setCode("")
            setError(null)
            setNotice(null)
          }}
        >
          Use a different email
        </button>
      </div>
    </form>
  )
}
