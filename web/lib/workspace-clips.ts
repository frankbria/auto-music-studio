// Types + client helpers for the workspace clip-library panel (US-16.5).
//
// Mirrors the backend ClipResponse/WorkspaceResponse shapes
// (src/acemusic/api/routers/clips.py, workspaces.py). Search, sort, and
// pagination are server-driven; the Liked/Public/Uploads filters are applied
// client-side (see applyClientFilters) because the backend GET /clips endpoint
// has no query params for them yet.

export type SortOrder = "newest" | "oldest"

/** Tri-state clip visibility (US-20.7). Mirrors the backend enum. */
export type Visibility = "private" | "unlisted" | "public"

/** A clip as returned by GET /api/v1/clips (ClipResponse). No `updated_at`. */
export type Clip = {
  id: string
  /**
   * Null only on the public read (US-20.0) when the viewer isn't the owner —
   * the authed reads always carry it. Owner-only flows (e.g. Mashup) may rely
   * on it, since they're hidden for non-owners.
   */
  workspace_id: string | null
  title: string | null
  format: string | null
  duration: number | null
  bpm: number | null
  key: string | null
  style_tags: string[]
  lyrics: string | null
  vocal_language: string | null
  model: string | null
  seed: number | null
  inference_steps: number | null
  parent_clip_ids: string[]
  generation_mode: string | null
  is_public: boolean
  /**
   * Tri-state visibility (US-20.7). Optional: older reads/mocks may omit it,
   * so derive with `visibilityOf` rather than reading this directly — it
   * falls back to `is_public` and keeps the two fields in sync.
   */
  visibility?: Visibility
  created_at: string
  /**
   * The owner's public name (#735): display name, else handle; null when they set neither.
   * Optional because mocks and older reads omit it.
   */
  artist?: string | null
  /**
   * Server-computed viewer ownership, present only on the public read (US-20.0)
   * and the similar-clips read (#535); the owner-scoped reads omit it because
   * everything they return is already the caller's. Undefined therefore means
   * "not from those reads": gate owner-only UI on `=== true` and stranger-only UI
   * (e.g. Report) on `=== false`, so an absent value shows neither.
   */
  is_owner?: boolean
  /**
   * Plays and likes (#656), on the public reads only; owner-scoped reads omit them, so gate on presence. Shares are
   * counted too but admin-only, so a public read never carries `share_count`.
   */
  play_count?: number
  like_count?: number
  share_count?: number
  /** Whether the signed-in viewer liked this clip (#656); public reads only. */
  viewer_liked?: boolean
  /** The prompt an admin published with a staff pick (#802); public reads only. */
  staff_pick_prompt?: string | null
  /**
   * Set by a moderator's "flag" action (US-27.3): the clip stays up with a
   * listener-visible label. Optional because mock/older reads omit it.
   */
  content_warning?: boolean
  /**
   * Naive UTC ISO timestamp of the latest "flag" action (#543), restamped by a
   * re-flag. Null for clips flagged before it existed.
   */
  flagged_at?: string | null
  /**
   * Naive UTC ISO timestamp set by a moderator's "remove" action (US-27.3),
   * null otherwise. Optional because mock/older reads omit it — use
   * `clip.removed_at != null` to check, never destructure a default.
   */
  removed_at?: string | null
}

/**
 * Single source of truth for a clip's visibility (US-20.7). Prefers the
 * `visibility` field; falls back to `is_public` for reads that predate it.
 */
export function visibilityOf(
  clip: Pick<Clip, "visibility" | "is_public">
): Visibility {
  return clip.visibility ?? (clip.is_public ? "public" : "private")
}

/** A workspace as returned by GET /api/v1/workspaces (WorkspaceResponse). */
export type Workspace = {
  id: string
  name: string
  clip_count: number
  is_default: boolean
  created_at: string
  updated_at: string | null
}

export type ClipListResponse = {
  clips: Clip[]
  total: number
  page: number
  per_page: number
  total_pages: number
}

export type WorkspaceListResponse = {
  workspaces: Workspace[]
  total: number
}

/** The three filter toggles in the panel header. */
export type ClipFilters = {
  liked: boolean
  public: boolean
  uploads: boolean
}

export const EMPTY_FILTERS: ClipFilters = {
  liked: false,
  public: false,
  uploads: false,
}

/** Server-supported query parameters for GET /api/clips. */
export type ClipSearchParams = {
  workspace_id?: string
  search?: string
  sort?: SortOrder
  page?: number
  per_page?: number
}

/** Build the query string for GET /api/clips from server-supported params. */
export function buildClipQuery(params: ClipSearchParams): string {
  const q = new URLSearchParams()
  if (params.workspace_id) q.set("workspace_id", params.workspace_id)
  const search = params.search?.trim()
  if (search) q.set("search", search)
  if (params.sort) q.set("sort", params.sort)
  if (params.page) q.set("page", String(params.page))
  if (params.per_page) q.set("per_page", String(params.per_page))
  return q.toString()
}

/** Number of active filter toggles, for the Filters button badge. */
export function activeFilterCount(filters: ClipFilters): number {
  return (
    Number(filters.liked) + Number(filters.public) + Number(filters.uploads)
  )
}

/**
 * Apply the Liked/Public/Uploads toggles client-side.
 *
 * ponytail: backend GET /clips has no liked/public/uploads params, so these
 * narrow the *fetched page* in the browser — server-side filtering is a backend
 * follow-up. `liked` is sourced from the player's localStorage-backed likedIds
 * set (the only place "liked" exists today). Enabled toggles are AND-combined.
 */
export function applyClientFilters(
  clips: Clip[],
  filters: ClipFilters,
  likedIds: readonly string[]
): Clip[] {
  const liked = new Set(likedIds)
  return clips.filter((c) => {
    if (filters.liked && !liked.has(c.id)) return false
    if (filters.public && !c.is_public) return false
    if (filters.uploads && c.generation_mode !== "upload") return false
    return true
  })
}
