"use client"

import { useMemo, useState } from "react"

import { ClipList } from "@/components/workspace/ClipList"
import { ClipSearchInput } from "@/components/workspace/ClipSearchInput"
import { FullSongWizardModal } from "@/components/song/full-song/FullSongWizardModal"
import { FiltersButton } from "@/components/workspace/FiltersButton"
import { PaginationControls } from "@/components/workspace/PaginationControls"
import { SortDropdown } from "@/components/workspace/SortDropdown"
import { WorkspaceBreadcrumb } from "@/components/workspace/WorkspaceBreadcrumb"
import { usePlayer } from "@/contexts/player-context"
import { useAuth } from "@/hooks/use-auth"
import { useClips } from "@/hooks/use-clips"
import { useDebouncedValue } from "@/hooks/use-debounced-value"
import { useMyAppeals } from "@/hooks/use-my-appeals"
import { useSubscriptionTier } from "@/hooks/use-subscription-tier"
import { useWorkspaces } from "@/hooks/use-workspaces"
import {
  activeFilterCount,
  applyClientFilters,
  EMPTY_FILTERS,
  type Clip,
  type ClipFilters,
  type SortOrder,
} from "@/lib/workspace-clips"

const PER_PAGE = 20

/**
 * Right-side clip library for the Create page (US-16.5). Owns search/filter/
 * sort/page state; search and sort drive the server query (via useClips) while
 * the Liked/Public/Uploads filters are applied client-side over the fetched page
 * (the backend has no params for them — see applyClientFilters). Has its own
 * scroll container so it scrolls independently of the creation form.
 */
export function WorkspacePanel({
  onNavigateWorkspaces,
  refreshKey,
  allWorkspaces = false,
}: {
  onNavigateWorkspaces?: () => void
  /** Bumped by the Create page on a completed generation to refetch clips (US-16.7). */
  refreshKey?: number
  /** List every workspace's clips, not only the default one's (the Library page, #801). */
  allWorkspaces?: boolean
}) {
  const [search, setSearch] = useState("")
  const [filters, setFilters] = useState<ClipFilters>(EMPTY_FILTERS)
  const [sort, setSort] = useState<SortOrder>("newest")
  const [page, setPage] = useState(1)
  // The clip whose Get Full Song wizard is open, if any (US-17.4).
  const [fullSongClip, setFullSongClip] = useState<Clip | null>(null)
  // Bumped on a context-menu delete to refetch and drop the removed card (US-17.5).
  const [deleteBump, setDeleteBump] = useState(0)

  const debouncedSearch = useDebouncedValue(search, 300)

  // A new search term or sort order restarts paging from the first page (reset
  // in the handlers rather than an effect to avoid a cascading render).
  const onSearchChange = (value: string) => {
    setSearch(value)
    setPage(1)
  }
  const onSortChange = (value: SortOrder) => {
    setSort(value)
    setPage(1)
  }
  // Filters run client-side over the fetched page, so jump back to the first
  // page when one changes (mirrors search/sort) — otherwise a filter toggled on
  // a later page would narrow an unrelated slice of clips.
  const onFiltersChange = (next: ClipFilters) => {
    setFilters(next)
    setPage(1)
  }

  const { defaultWorkspace, loading: workspacesLoading } = useWorkspaces()
  // Defer the clip fetch until a workspace is resolved, so a scoped panel never
  // fetches unscoped clips (across all workspaces). Gating on `defaultWorkspace` also
  // covers the workspace-fetch-error and zero-workspace cases, where
  // `workspacesLoading` is false but the id is still unknown.
  const {
    data,
    loading: clipsLoading,
    error: clipsError,
  } = useClips(
    {
      workspace_id: allWorkspaces ? undefined : defaultWorkspace?.id,
      search: debouncedSearch,
      sort,
      page,
      per_page: PER_PAGE,
    },
    {
      enabled: allWorkspaces || defaultWorkspace !== null,
      // Combine the parent's generation refresh with local delete bumps so both
      // force a refetch through the same channel.
      refreshKey: (refreshKey ?? 0) + deleteBump,
    }
  )

  const { isFreeTier } = useSubscriptionTier()
  const { accessToken } = useAuth()
  const { byClip: appealsByClip } = useMyAppeals(accessToken)
  const { state } = usePlayer()
  const visibleClips = useMemo(
    () => applyClientFilters(data?.clips ?? [], filters, state.likedIds),
    [data, filters, state.likedIds]
  )

  const loading = (!allWorkspaces && workspacesLoading) || clipsLoading
  const totalPages = data?.total_pages ?? 1
  // Use the live search term (not the debounced one) for the empty-state copy so
  // the wording is right immediately while a new search is still debouncing.
  const narrowed = activeFilterCount(filters) > 0 || search.length > 0

  return (
    <div data-testid="workspace-panel" className="flex h-full flex-col gap-3">
      {!allWorkspaces && (
        <WorkspaceBreadcrumb
          workspace={defaultWorkspace}
          onNavigate={onNavigateWorkspaces}
        />
      )}
      <ClipSearchInput value={search} onChange={onSearchChange} />
      <div className="flex items-center justify-between gap-2">
        <FiltersButton filters={filters} onFiltersChange={onFiltersChange} />
        <SortDropdown value={sort} onChange={onSortChange} />
      </div>

      <div className="-mr-1 flex-1 overflow-y-auto pr-1">
        <ClipList
          clips={visibleClips}
          loading={loading}
          isFreeTier={isFreeTier}
          appealsByClip={appealsByClip}
          onDeleted={() => setDeleteBump((n) => n + 1)}
          onGetFullSong={(id) => {
            const seed = visibleClips.find((c) => c.id === id)
            if (seed) setFullSongClip(seed)
          }}
          emptyMessage={
            // A failed load shouldn't masquerade as an empty library. Filters
            // run client-side over the fetched page (the backend has no params
            // for them yet), so scope that wording to this page rather than
            // implying the whole library is empty.
            clipsError
              ? "Couldn't load clips. Please try again."
              : narrowed
                ? "No clips on this page match your filters."
                : "No clips yet."
          }
        />
      </div>

      <PaginationControls
        page={page}
        totalPages={totalPages}
        onPageChange={setPage}
      />

      {fullSongClip && (
        <FullSongWizardModal
          clip={fullSongClip}
          open
          onClose={() => setFullSongClip(null)}
          onFolded={() => setDeleteBump((n) => n + 1)}
        />
      )}
    </div>
  )
}
