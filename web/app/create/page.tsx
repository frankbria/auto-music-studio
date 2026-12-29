"use client"

import { Suspense, useCallback, useState } from "react"
import { useRouter, useSearchParams } from "next/navigation"

import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { useRequireAuth } from "@/hooks/use-require-auth"
import { SimpleCreationForm } from "@/components/create/SimpleCreationForm"
import { AdvancedCreationForm } from "@/components/create/AdvancedCreationForm"
import { SoundsCreationForm } from "@/components/create/SoundsCreationForm"
import { FirstRunHint } from "@/components/create/FirstRunHint"
import { SongsComingSoon } from "@/components/billing/SongsComingSoon"
import { ModelSelector } from "@/components/create/ModelSelector"
import { WorkspacePanel } from "@/components/workspace/WorkspacePanel"
import { ModelSelectionProvider } from "@/contexts/model-selection-context"
import type { InspirationSelection } from "@/lib/audio-inputs"

// useSearchParams() requires a Suspense boundary in the App Router, so the page
// body renders inside one (mirrors the Search page).
export default function CreatePage() {
  return (
    <Suspense>
      <CreatePageBody />
    </Suspense>
  )
}

const MAX_CARRIED_PROMPT = 1000

function CreatePageBody() {
  const { isLoading, isAuthenticated } = useRequireAuth()
  const router = useRouter()
  const searchParams = useSearchParams()

  // "Use as Inspiration" deep link (US-20.3): /create?inspiration=<id>&inspirationName=<name>
  // pre-attaches the playlist as an inspiration chip on the Simple form.
  const inspirationId = searchParams?.get("inspiration")
  const initialInspiration: InspirationSelection | undefined = inspirationId
    ? {
        id: inspirationId,
        name: searchParams?.get("inspirationName") ?? "Playlist",
      }
    : undefined

  // The home page's prompt box sends visitors here with ?prompt=, through sign-in if needed.
  const initialDescription =
    searchParams?.get("prompt")?.trim().slice(0, MAX_CARRIED_PROMPT) ||
    undefined

  // Bumped whenever a creation form finishes a generation, so the workspace panel
  // refetches and the new clips appear (US-16.7). Stable callback so it doesn't
  // re-create the forms' generation hooks each render.
  const [refreshKey, setRefreshKey] = useState(0)
  const onGenerated = useCallback(() => setRefreshKey((k) => k + 1), [])

  // ponytail: render nothing until authed — useRequireAuth redirects otherwise,
  // and this avoids flashing protected content during the check.
  if (isLoading || !isAuthenticated) return null

  return (
    // The provider wraps the tabs so the selected model persists across tab
    // switches (US-16.4); the selector sits in the header, outside the Tabs.
    <ModelSelectionProvider>
      <div className="flex h-full">
        <div className="min-w-0 flex-1 scroll-pb-20 overflow-y-auto p-4 md:p-8">
          <div className="mb-4 flex flex-col items-start gap-3 md:mb-6 md:flex-row md:items-center md:justify-between md:gap-4">
            <div className="flex flex-col gap-1">
              <h1 className="text-2xl font-bold tracking-tight md:text-4xl">
                What are we making?
              </h1>
              <p className="text-sm text-muted-foreground">
                Describe a song, pick a vibe, and hit Create.
              </p>
            </div>
            <ModelSelector />
          </div>
          <SongsComingSoon className="mb-4" />
          <FirstRunHint refreshKey={refreshKey} />
          <Tabs defaultValue="simple">
            <TabsList>
              <TabsTrigger value="simple">Simple</TabsTrigger>
              <TabsTrigger value="advanced">Advanced</TabsTrigger>
              <TabsTrigger value="sounds">Sounds</TabsTrigger>
            </TabsList>
            <TabsContent value="simple">
              <SimpleCreationForm
                onGenerated={onGenerated}
                initialInspiration={initialInspiration}
                initialDescription={initialDescription}
              />
            </TabsContent>
            <TabsContent value="advanced">
              <AdvancedCreationForm onGenerated={onGenerated} />
            </TabsContent>
            <TabsContent value="sounds">
              <SoundsCreationForm onGenerated={onGenerated} />
            </TabsContent>
          </Tabs>
        </div>
        {/* Clip library (US-16.5). Hidden below lg to keep the form usable at
            the minimum supported width, mirroring the app shell's RightPanel. */}
        <aside
          aria-label="Clip library"
          className="hidden w-80 shrink-0 flex-col border-l border-border p-4 lg:flex"
        >
          <WorkspacePanel
            onNavigateWorkspaces={() => router.push("/studio")}
            refreshKey={refreshKey}
          />
        </aside>
      </div>
    </ModelSelectionProvider>
  )
}
