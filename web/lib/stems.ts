/**
 * Stem separation through the same-origin proxy (`app/api/clips/[id]/stems`): split a song into vocals, drums, bass
 * and the other instruments, as four clips of their own. A song that already has its stems returns them at no charge.
 */

import type { EditSubmitResult } from "@/lib/editing"
import { classifyEditResponse } from "@/lib/editing"

export const STEM_ORDER = ["vocals", "drums", "bass", "other"] as const

export type Stem = { id: string; label: string }

export type StemsLookup =
  | { status: "found"; stems: Stem[] }
  | { status: "none" }
  | { status: "unauthorized" }
  | { status: "error" }

const COULDNT_START =
  "Something went wrong starting this. Please try again — you won't be charged twice for the same stems."
const NOT_FOUND = "This song couldn't be found. It may have been deleted."

const stemsPath = (clipId: string) =>
  `/api/clips/${encodeURIComponent(clipId)}/stems`

function orderedStems(body: unknown): Stem[] {
  const { stem_clip_ids: ids, labels } = (body ?? {}) as {
    stem_clip_ids?: unknown
    labels?: unknown
  }
  if (!Array.isArray(ids) || !Array.isArray(labels)) return []
  const stems = ids.map((id, i) => ({
    id: String(id),
    label: String(labels[i] ?? ""),
  }))
  const rank = (label: string) => {
    const index = STEM_ORDER.indexOf(label as (typeof STEM_ORDER)[number])
    return index === -1 ? STEM_ORDER.length : index
  }
  return stems.sort((a, b) => rank(a.label) - rank(b.label))
}

/** The song's stems if it has all four (`GET`), else `none`. */
export async function fetchStems(
  clipId: string,
  accessToken: string
): Promise<StemsLookup> {
  let res: Response
  try {
    res = await fetch(stemsPath(clipId), {
      headers: { authorization: `Bearer ${accessToken}` },
    })
  } catch {
    return { status: "error" }
  }
  if (res.status === 404) return { status: "none" }
  if (res.status === 401) return { status: "unauthorized" }
  if (!res.ok) return { status: "error" }
  const stems = orderedStems(await res.json().catch(() => ({})))
  return stems.length > 0 ? { status: "found", stems } : { status: "error" }
}

/** Start separating the song (`POST`): a job to poll, or its stems at once when they were made meanwhile. */
export async function submitStems(
  clipId: string,
  accessToken: string
): Promise<EditSubmitResult> {
  let res: Response
  try {
    res = await fetch(stemsPath(clipId), {
      method: "POST",
      headers: { authorization: `Bearer ${accessToken}` },
    })
  } catch {
    return { status: "error", detail: COULDNT_START }
  }
  if (res.status === 200) {
    const stems = orderedStems(await res.json().catch(() => ({})))
    return { status: "done", clipIds: stems.map((stem) => stem.id) }
  }
  if (res.status === 403) {
    const body = await res.json().catch(() => ({}))
    const message = (body as { detail?: { message?: unknown } }).detail?.message
    return {
      status: "error",
      detail: typeof message === "string" ? message : "Stems is a Pro feature.",
    }
  }
  if (res.status === 404) return { status: "error", detail: NOT_FOUND }
  const result = await classifyEditResponse(res)
  // 402 (credits), 422 (format) and 503 (not switched on) carry the server's own plain sentence; anything else doesn't.
  if (result.status === "error" && res.status !== 503) {
    return { status: "error", detail: COULDNT_START }
  }
  return result
}
