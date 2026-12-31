import { BACKEND_URL } from "@/lib/auth-server"

const LIVE_TOOLS_TIMEOUT_MS = 3000

/**
 * The tools the API lists as running (`GET /api/v1/editing/modes`: its editing modes and its `extraction`), read on
 * the server for pages that render there, as the song menus read them through `/api/editing-modes`. Empty when the
 * list can't be read, so a page shows a tool only once the API says it runs.
 */
export async function fetchLiveTools(): Promise<ReadonlySet<string>> {
  try {
    const res = await fetch(`${BACKEND_URL}/api/v1/editing/modes`, {
      headers: { accept: "application/json" },
      signal: AbortSignal.timeout(LIVE_TOOLS_TIMEOUT_MS),
    })
    if (!res.ok) return new Set()
    const body: { modes?: unknown; extraction?: unknown } = await res.json()
    const names = (list: unknown) =>
      Array.isArray(list)
        ? list.filter((m): m is string => typeof m === "string")
        : []
    return new Set([...names(body.modes), ...names(body.extraction)])
  } catch {
    return new Set()
  }
}
