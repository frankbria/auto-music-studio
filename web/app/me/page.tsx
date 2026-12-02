import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { VoiceLibrary } from "@/components/voices/VoiceLibrary"
import { RequireAuth } from "@/components/workspace/RequireAuth"
import { WorkspacePanel } from "@/components/workspace/WorkspacePanel"

export default async function MePage({
  searchParams,
}: {
  searchParams: Promise<{ tab?: string }>
}) {
  const tab = (await searchParams).tab === "voices" ? "voices" : "songs"

  return (
    <RequireAuth>
      <div className="p-4 sm:p-8">
        <h1 className="text-2xl font-semibold">Library</h1>

        {/* Keyed so a voice notice opened from this page switches tabs: defaultValue is read on mount only. */}
        <Tabs key={tab} defaultValue={tab} className="mt-6">
          <TabsList>
            <TabsTrigger value="songs">Songs</TabsTrigger>
            <TabsTrigger value="voices">Voices</TabsTrigger>
          </TabsList>

          <TabsContent value="songs" className="mt-4 max-w-3xl">
            <WorkspacePanel allWorkspaces />
          </TabsContent>
          <TabsContent value="voices" className="mt-4">
            <VoiceLibrary />
          </TabsContent>
        </Tabs>
      </div>
    </RequireAuth>
  )
}
