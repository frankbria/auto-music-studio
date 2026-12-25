import { NextResponse, type NextRequest } from "next/server"

import { EMAIL_CHALLENGE_COOKIE, setCookieValue } from "@/lib/auth"
import {
  BACKEND_URL,
  EMAIL_CHALLENGE_PATH,
  STATE_MAX_AGE,
  cookieOptions,
} from "@/lib/auth-server"
import {
  bodyTooLarge,
  clientIpHeaders,
  fetchWithTimeout,
  parseJsonObject,
  readBodyCapped,
} from "@/lib/proxy-fetch"

// Ask the backend to email a sign-in code. The visitor's IP goes along so the backend's per-network
// limits count each visitor, and the browser's earlier challenge cookie goes along so asking again
// retires this browser's earlier code. The backend's new challenge cookie is kept under the email
// routes' own path, where the verify route reads it back.
export async function POST(request: NextRequest): Promise<NextResponse> {
  const raw = await readBodyCapped(request)
  if (raw === null) return bodyTooLarge()
  const { email } = parseJsonObject(raw)
  if (typeof email !== "string" || !email.trim()) {
    return NextResponse.json(
      { detail: "Enter your email address." },
      { status: 400 }
    )
  }

  const previous = request.cookies.get(EMAIL_CHALLENGE_COOKIE)?.value
  let res: Response
  try {
    res = await fetchWithTimeout(
      `${BACKEND_URL}/api/v1/auth/email/start`,
      {
        method: "POST",
        headers: {
          "content-type": "application/json",
          ...clientIpHeaders(request),
          ...(previous
            ? { cookie: `${EMAIL_CHALLENGE_COOKIE}=${previous}` }
            : {}),
        },
        body: JSON.stringify({ email }),
      },
      // Sending the email happens inside the request.
      20_000
    )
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

  const challenge = setCookieValue(
    res.headers.getSetCookie(),
    EMAIL_CHALLENGE_COOKIE
  )
  if (!challenge) {
    return NextResponse.json(
      { detail: "Malformed sign-in response from backend." },
      { status: 502 }
    )
  }
  const out = NextResponse.json({ expires_in: body.expires_in })
  out.cookies.set(EMAIL_CHALLENGE_COOKIE, challenge, {
    ...cookieOptions(STATE_MAX_AGE),
    path: EMAIL_CHALLENGE_PATH,
  })
  return out
}
