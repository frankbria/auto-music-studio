"use client"

import { useSearchParams } from "next/navigation"

import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { VoiceLibrary } from "@/components/voices/VoiceLibrary"
import { WorkspacePanel } from "@/components/workspace/WorkspacePanel"

/** The open tab is the URL's, so a voice notice (`/me?tab=voices`) opens it from anywhere, this page included. */
export function LibraryTabs() {
  const tab = useSearchParams()?.get("tab") === "voices" ? "voices" : "songs"

  return (
    <Tabs
      value={tab}
      onValueChange={(next) =>
        window.history.replaceState(
          null,
          "",
          next === "voices" ? "/me?tab=voices" : "/me"
        )
      }
      className="mt-6"
    >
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
  )
}
