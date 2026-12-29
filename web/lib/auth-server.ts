// Server-only auth helpers for the BFF route handlers. Imports next/server, so
// never pull this into a client component.
import type { NextRequest, NextResponse } from "next/server"

import { OAUTH_STATE_PREFIX } from "./auth"

/** Backend base URL the BFF proxies to. Server-side only, so not NEXT_PUBLIC_. */
export const BACKEND_URL = process.env.API_BASE_URL ?? "http://localhost:8000"

/** Matches the backend's 10-minute OAuth state TTL. */
export const STATE_MAX_AGE = 10 * 60
/** Matches the backend's 7-day refresh-token TTL. */
export const REFRESH_MAX_AGE = 7 * 24 * 60 * 60

/** Where the BFF keeps the email sign-in challenge cookie: only the two email routes need it. */
export const EMAIL_CHALLENGE_PATH = "/api/auth/email"

/** Standard cookie options. Path `/` so middleware can read the session cookie. */
export function cookieOptions(maxAge: number) {
  return {
    httpOnly: true,
    sameSite: "lax" as const,
    secure: process.env.NODE_ENV === "production",
    path: "/",
    maxAge,
  }
}

/**
 * Marks a browser in which an account with the free credits was opened lately, so a second new account there gets
 * none (abuse prevention; the backend's `free_credits.BROWSER_COOKIE`). Its value is only when it runs out (Unix
 * seconds), so a later sign-in can tell whether it would lengthen the mark or shorten it; it is used for nothing
 * else. Scoped to the sign-in handlers, the only routes that read it.
 */
export const FREE_CLAIMED_COOKIE = "ams_free_claimed"
const FREE_CLAIMED_PATH = "/api/auth"

/** When this browser's mark runs out, in Unix seconds, or null when it has none (or an unreadable one). */
function freeClaimedUntil(request: NextRequest): number | null {
  const value = request.cookies.get(FREE_CLAIMED_COOKIE)?.value
  if (!value || !/^\d+$/.test(value)) return null
  return Number(value)
}

/** The mark as a cookie pair for the backend, or "" when this browser has none that is still running. */
export function freeClaimedCookie(request: NextRequest): string {
  const until = freeClaimedUntil(request)
  return until !== null && until > Date.now() / 1000
    ? `${FREE_CLAIMED_COOKIE}=1`
    : ""
}

/**
 * Set the mark for as long as the backend says (`free_credits_browser_mark`, seconds); nothing when it says none.
 * Never shortens a mark already there: signing in to an older account, with less of its 30 days left, leaves a
 * longer mark from a newer one as it is.
 */
export function markFreeClaimed(
  request: NextRequest,
  response: NextResponse,
  seconds: unknown
) {
  if (typeof seconds !== "number" || !Number.isFinite(seconds) || seconds <= 0)
    return
  const maxAge = Math.floor(seconds)
  const until = Math.floor(Date.now() / 1000) + maxAge
  const current = freeClaimedUntil(request)
  if (current !== null && current >= until) return
  response.cookies.set(FREE_CLAIMED_COOKIE, String(until), {
    ...cookieOptions(maxAge),
    path: FREE_CLAIMED_PATH,
  })
}

/** Join cookie pairs into one header value, leaving out empty ones. */
export function joinCookies(...pairs: string[]): string {
  return pairs.filter(Boolean).join("; ")
}

/** Fallback access-cookie lifetime (15 min) when the backend omits `expires_in`. */
const ACCESS_COOKIE_FALLBACK_MAX_AGE = 15 * 60

/**
 * Cookie options for the access token, scoped to `/api/clips` so the token is
 * only sent on clip media requests (the `<audio>` stream proxy) rather than
 * every request to the app. `maxAge` mirrors the token's `expires_in`.
 */
export function accessCookieOptions(maxAge: number | undefined) {
  // A finite number (including 0, used to clear the cookie) is honoured as-is;
  // only a missing/malformed `expires_in` falls back to the default lifetime.
  const resolved =
    typeof maxAge === "number" && Number.isFinite(maxAge)
      ? maxAge
      : ACCESS_COOKIE_FALLBACK_MAX_AGE
  return { ...cookieOptions(resolved), path: "/api/clips" }
}

/** Build a `Cookie` header of the `oauth_state_*` cookies to forward to the backend. */
export function collectStateCookies(request: NextRequest): string {
  return request.cookies
    .getAll()
    .filter((c) => c.name.startsWith(OAUTH_STATE_PREFIX))
    .map((c) => `${c.name}=${c.value}`)
    .join("; ")
}

/** Expire any `oauth_state_*` cookies on the response once the flow is consumed. */
export function clearStateCookies(
  request: NextRequest,
  response: NextResponse
) {
  for (const c of request.cookies.getAll()) {
    if (c.name.startsWith(OAUTH_STATE_PREFIX)) {
      response.cookies.set(c.name, "", cookieOptions(0))
    }
  }
}
