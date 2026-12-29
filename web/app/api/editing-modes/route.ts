import { NextResponse } from "next/server"

import { BACKEND_URL } from "@/lib/auth-server"

// Same-origin proxy for the public list of editing tools switched on. The backend endpoint
// requires no auth (which tools exist is not sensitive), so this route forwards no
// Authorization header — it just keeps the backend URL server-side. Backend
// status/body pass through verbatim.

const TARGET = `${BACKEND_URL}/api/v1/editing/modes`

// Cache the proxied response briefly, so not every Create page visit costs a
// backend round-trip. Briefly, because the list follows the
// API's ACEMUSIC_API_EDITING_MODES: changing that setting and recreating the
// api service should reach the song menus within a minute, not an hour.
export const revalidate = 60

export async function GET(): Promise<NextResponse> {
  let res: Response
  try {
    // Bound the upstream call so a hung backend can't block this route
    // indefinitely — the catch returns the 502 fallback promptly.
    res = await fetch(TARGET, {
      headers: { accept: "application/json" },
      signal: AbortSignal.timeout(5000),
    })
  } catch {
    return NextResponse.json(
      { detail: "Editing tools list is unavailable." },
      { status: 502 }
    )
  }
  const body = await res.json().catch(() => ({}))
  return NextResponse.json(body, { status: res.status })
}
