import { clipEditRoute } from "@/lib/edit-proxy"

// Same-origin proxy for POST /api/v1/clips/{id}/full-song-steps: the Get Full Song wizard folds its sections under the finished song.
export const POST = clipEditRoute("full-song-steps")
