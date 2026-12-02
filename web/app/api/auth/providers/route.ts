import { NextResponse, type NextRequest } from "next/server"

import { BACKEND_URL } from "@/lib/auth-server"
import { clientIpHeaders, fetchWithTimeout } from "@/lib/proxy-fetch"

// Same-origin proxy for the anonymous GET /api/v1/auth/providers (#803): the sign-in providers this deployment has
// configured, so the login page offers no button that can't work.

export async function GET(request: NextRequest): Promise<NextResponse> {
  let res: Response
  try {
    res = await fetchWithTimeout(`${BACKEND_URL}/api/v1/auth/providers`, {
      headers: { accept: "application/json", ...clientIpHeaders(request) },
      cache: "no-store",
    })
  } catch {
    return NextResponse.json(
      { detail: "Sign-in service is unavailable." },
      { status: 502 }
    )
  }
  const body = await res.json().catch(() => ({}))
  return NextResponse.json(body, { status: res.status })
}
