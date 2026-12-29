import { NextResponse, type NextRequest } from "next/server"

import { ACCESS_COOKIE, REFRESH_COOKIE, isSupportedProvider } from "@/lib/auth"
import {
  BACKEND_URL,
  REFRESH_MAX_AGE,
  accessCookieOptions,
  clearStateCookies,
  collectStateCookies,
  cookieOptions,
  freeClaimedCookie,
  joinCookies,
  markFreeClaimed,
} from "@/lib/auth-server"
import {
  bodyTooLarge,
  clientIpHeaders,
  parseJsonObject,
  readBodyCapped,
} from "@/lib/proxy-fetch"
import { isSourceValue } from "@/lib/signup-source"

// Finish an OAuth flow: forward the state cookie + code to the backend, then
// keep the refresh token in an httpOnly cookie and hand the access token back.
export async function POST(
  request: NextRequest,
  ctx: { params: Promise<{ provider: string }> }
) {
  const { provider } = await ctx.params
  if (!isSupportedProvider(provider)) {
    return NextResponse.json({ detail: "Unknown provider." }, { status: 400 })
  }
  const raw = await readBodyCapped(request)
  if (raw === null) return bodyTooLarge()
  const { code, state, source } = parseJsonObject(raw) as {
    code?: string
    state?: string
    source?: unknown
  }
  if (!code || !state) {
    return NextResponse.json(
      { detail: "Missing code or state." },
      { status: 400 }
    )
  }

  const cookieHeader = joinCookies(
    collectStateCookies(request),
    freeClaimedCookie(request)
  )
  const res = await fetch(`${BACKEND_URL}/api/v1/auth/callback/${provider}`, {
    method: "POST",
    headers: {
      "content-type": "application/json",
      ...(cookieHeader ? { cookie: cookieHeader } : {}),
      // The backend counts new accounts per visitor IP (free-credit rules).
      ...clientIpHeaders(request),
    },
    body: JSON.stringify({
      code,
      state,
      ...(isSourceValue(source) ? { source } : {}),
    }),
  })
  const body = await res.json().catch(() => ({}))
  if (!res.ok) return NextResponse.json(body, { status: res.status })
  if (!body.access_token || !body.refresh_token) {
    return NextResponse.json(
      { detail: "Malformed token response from backend." },
      { status: 502 }
    )
  }

  const out = NextResponse.json({
    access_token: body.access_token,
    expires_in: body.expires_in,
  })
  out.cookies.set(
    REFRESH_COOKIE,
    body.refresh_token,
    cookieOptions(REFRESH_MAX_AGE)
  )
  // Clip-scoped access cookie so <audio> can stream private clips (issue #282).
  out.cookies.set(
    ACCESS_COOKIE,
    body.access_token,
    accessCookieOptions(body.expires_in)
  )
  markFreeClaimed(request, out, body.free_credits_browser_mark)
  clearStateCookies(request, out)
  return out
}
