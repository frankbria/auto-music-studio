import { NextResponse, type NextRequest } from "next/server"

import {
  ACCESS_COOKIE,
  EMAIL_CHALLENGE_COOKIE,
  REFRESH_COOKIE,
} from "@/lib/auth"
import {
  BACKEND_URL,
  EMAIL_CHALLENGE_PATH,
  REFRESH_MAX_AGE,
  accessCookieOptions,
  cookieOptions,
  freeClaimedCookie,
  joinCookies,
  markFreeClaimed,
} from "@/lib/auth-server"
import {
  bodyTooLarge,
  clientIpHeaders,
  fetchWithTimeout,
  parseJsonObject,
  readBodyCapped,
} from "@/lib/proxy-fetch"
import { isSourceValue } from "@/lib/signup-source"

// Check an emailed sign-in code in the browser that asked for it: forward the challenge cookie, the
// visitor's IP and the code to the backend, then keep the session the same way the OAuth callback does.
export async function POST(request: NextRequest): Promise<NextResponse> {
  const raw = await readBodyCapped(request)
  if (raw === null) return bodyTooLarge()
  const { email, code, source } = parseJsonObject(raw)
  if (typeof email !== "string" || typeof code !== "string" || !code.trim()) {
    return NextResponse.json(
      { detail: "Enter the code from the email." },
      { status: 400 }
    )
  }

  const challenge = request.cookies.get(EMAIL_CHALLENGE_COOKIE)?.value
  const cookieHeader = joinCookies(
    challenge ? `${EMAIL_CHALLENGE_COOKIE}=${challenge}` : "",
    freeClaimedCookie(request)
  )
  let res: Response
  try {
    res = await fetchWithTimeout(`${BACKEND_URL}/api/v1/auth/email/verify`, {
      method: "POST",
      headers: {
        "content-type": "application/json",
        ...clientIpHeaders(request),
        ...(cookieHeader ? { cookie: cookieHeader } : {}),
      },
      body: JSON.stringify({
        email,
        code,
        ...(isSourceValue(source) ? { source } : {}),
      }),
    })
  } catch {
    return NextResponse.json(
      { detail: "Sign-in service is unavailable." },
      { status: 502 }
    )
  }
  const body = await res.json().catch(() => ({}))
  if (!res.ok) {
    const out = NextResponse.json(body, { status: res.status })
    const retryAfter = res.headers.get("retry-after")
    if (retryAfter) out.headers.set("retry-after", retryAfter)
    return out
  }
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
  // The code is spent: drop the challenge.
  out.cookies.set(EMAIL_CHALLENGE_COOKIE, "", {
    ...cookieOptions(0),
    path: EMAIL_CHALLENGE_PATH,
  })
  return out
}
