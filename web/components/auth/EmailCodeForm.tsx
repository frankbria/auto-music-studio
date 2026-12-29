"use client"

import { useEffect, useState, type FormEvent } from "react"
import { HugeiconsIcon } from "@hugeicons/react"
import { Loading03Icon, Mail01Icon } from "@hugeicons/core-free-icons"

import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"

type Step = "email" | "code"

/**
 * What asking for a code came to. On "sent too recently" the API says which case it is: this browser holds a code it
 * can still use (`already_sent`), or it holds none (`not_usable_here`). Any other refusal (`other`) says nothing about
 * this browser's code, so the form claims nothing about it.
 */
type SendResult =
  | { ok: true }
  | { ok: false; reason: "already_sent" | "not_usable_here" | "other" }

const REASON_FOR_CODE: Record<string, "already_sent" | "not_usable_here"> = {
  code_already_sent: "already_sent",
  code_not_usable_here: "not_usable_here",
}

function retryAfterSeconds(res: Response): number {
  const seconds = Number.parseInt(res.headers.get("retry-after") ?? "", 10)
  return Number.isFinite(seconds) && seconds > 0 ? seconds : 60
}

function formatWait(seconds: number): string {
  if (seconds < 60) return `${seconds} second${seconds === 1 ? "" : "s"}`
  const minutes = Math.ceil(seconds / 60)
  return `${minutes} minute${minutes === 1 ? "" : "s"}`
}

/** The backend's own words when it gives them (wait times, a suspended account), else `fallback`. */
async function reason(res: Response, fallback: string): Promise<string> {
  const { detail } = (await res.json().catch(() => ({}))) as {
    detail?: unknown
  }
  return typeof detail === "string" && detail ? detail : fallback
}

/**
 * A countdown to when a new code may be asked for: the seconds left (0 with none), `start(seconds)` and `clear()`.
 * It ticks each second while running.
 */
function useWait() {
  const [until, setUntil] = useState<number | null>(null)
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    if (until === null) return
    const timer = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(timer)
  }, [until])
  const secondsLeft =
    until === null ? 0 : Math.max(0, Math.ceil((until - now) / 1000))
  return {
    secondsLeft,
    start(seconds: number) {
      const at = Date.now()
      setNow(at)
      setUntil(at + seconds * 1000)
    },
    clear() {
      setUntil(null)
    },
  }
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
  // After "sent too recently": when a new code may be asked for, and whether this browser holds a usable one.
  const wait = useWait()
  const [alreadySent, setAlreadySent] = useState(false)
  const secondsLeft = wait.secondsLeft
  const waiting = secondsLeft > 0

  async function sendCode(): Promise<SendResult> {
    setError(null)
    setNotice(null)
    setBusy(true)
    try {
      const res = await fetch("/api/auth/email/start", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ email: email.trim() }),
      })
      if (res.ok) {
        wait.clear()
        return { ok: true }
      }
      if (res.status === 429) {
        const body = (await res.json().catch(() => ({}))) as {
          code?: unknown
          detail?: unknown
        }
        wait.start(retryAfterSeconds(res))
        const known =
          typeof body.code === "string" ? REASON_FOR_CODE[body.code] : undefined
        if (known) return { ok: false, reason: known }
        setError(
          typeof body.detail === "string" && body.detail
            ? body.detail
            : "Too many requests. Please wait, then try again."
        )
        return { ok: false, reason: "other" }
      }
      setError(await reason(res, "We couldn't send a code. Please try again."))
      return { ok: false, reason: "other" }
    } catch {
      setError("We couldn't send a code. Please try again.")
      return { ok: false, reason: "other" }
    } finally {
      setBusy(false)
    }
  }

  async function handleEmail(event: FormEvent) {
    event.preventDefault()
    const result = await sendCode()
    if (result.ok || result.reason === "already_sent") {
      setAlreadySent(!result.ok)
      setCode("")
      setStep("code")
    } else if (result.reason === "not_usable_here") {
      setError(
        "A code was sent to this address recently, maybe from another browser or device. A code only works in the browser that asked for it."
      )
    }
  }

  async function handleResend() {
    const result = await sendCode()
    if (result.ok) {
      setAlreadySent(false)
      setCode("")
      setNotice("We sent a new code. Only the newest one works.")
    } else if (result.reason === "not_usable_here") {
      setError(
        "This browser's code no longer works. Wait, then ask for a new one."
      )
    }
  }

  const waitLine = waiting && (
    <p role="status" className="text-center text-sm text-muted-foreground">
      You can ask for a new code in {formatWait(secondsLeft)}.
    </p>
  )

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
          onChange={(e) => {
            setEmail(e.target.value)
            wait.clear()
            setError(null)
          }}
          disabled={disabled || busy}
        />
        <Button
          type="submit"
          variant="outline"
          size="lg"
          className="w-full justify-center"
          disabled={disabled || busy || waiting || !email.trim()}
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
        {waitLine}
      </form>
    )
  }

  return (
    <form className="flex flex-col gap-2" onSubmit={handleCode}>
      <p className="text-sm text-muted-foreground">
        {alreadySent ? "We already sent" : "We sent"} a 6-digit code to{" "}
        <span className="font-medium">{email.trim()}</span>.{" "}
        {alreadySent
          ? "Enter it here: it works for 10 minutes from when it was sent, in this browser."
          : "It works for 10 minutes, in this browser."}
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
      {waitLine}
      <div className="flex justify-between text-sm">
        <button
          type="button"
          className="underline disabled:opacity-50"
          disabled={disabled || busy || waiting}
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
            wait.clear()
            setAlreadySent(false)
          }}
        >
          Use a different email
        </button>
      </div>
    </form>
  )
}
