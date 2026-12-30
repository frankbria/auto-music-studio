"use client"

import { useRef, useState } from "react"
import { useRouter } from "next/navigation"
import { HugeiconsIcon } from "@hugeicons/react"
import { Add01Icon } from "@hugeicons/core-free-icons"

import { FieldError } from "@/components/forms/FieldError"
import { Button } from "@/components/ui/button"
import { Label } from "@/components/ui/label"
import { Switch } from "@/components/ui/switch"
import { Textarea } from "@/components/ui/textarea"
import { useAuth } from "@/hooks/use-auth"
import { useGeneration } from "@/hooks/use-generation"
import { useModelSelection } from "@/contexts/model-selection-context"
import { submitGeneration } from "@/lib/generate"
import { ACE_LYRICS_NEEDED, isAceMusic } from "@/lib/models"
import { InspirationTags } from "@/components/create/InspirationTags"
import { CreateActions } from "@/components/create/CreateActions"
import { ExamplePrompts } from "@/components/create/ExamplePrompts"
import { GenerationProgress } from "@/components/create/GenerationProgress"
import { GenerationError } from "@/components/create/GenerationError"
import { NewClips } from "@/components/create/NewClips"
import {
  AudioInputs,
  EMPTY_AUDIO_INPUTS,
  type AudioInputsValue,
} from "@/components/create/AudioInputs"
import type { InspirationSelection } from "@/lib/audio-inputs"

/**
 * The Simple creation form (US-16.1): describe a song in plain language and go.
 * A controlled form whose Create button enables as soon as there's a description
 * or lyrics, then drives the full generation lifecycle (US-16.7) via useGeneration:
 * submit → poll → progress/estimate → clips. `onGenerated` fires once clips exist
 * so the Create page can refresh the workspace panel.
 */
const MISSING_TEXT = "Describe the song, or add lyrics, to create it."

export function SimpleCreationForm({
  onGenerated,
  initialInspiration,
  initialDescription,
}: {
  onGenerated?: () => void
  /** A prompt carried in from the home page (`/create?prompt=`). */
  initialDescription?: string
  /** Pre-attached inspiration (US-20.3 "Use as Inspiration" deep link → chip). */
  initialInspiration?: InspirationSelection
} = {}) {
  const router = useRouter()
  const { accessToken } = useAuth()
  const { models, selectedModel, isLoading: modelLoading } = useModelSelection()
  const generation = useGeneration({ onComplete: onGenerated })

  const [description, setDescription] = useState(initialDescription ?? "")
  const descriptionRef = useRef<HTMLTextAreaElement>(null)
  const [instrumental, setInstrumental] = useState(false)
  const [lyrics, setLyrics] = useState("")
  const [showLyrics, setShowLyrics] = useState(false)
  const [selectedTags, setSelectedTags] = useState<string[]>([])
  // Attached reference audio / voice / inspiration (US-16.8). Tracked here so
  // Clear all resets them and they persist across Simple/Advanced tab switches.
  const [inputs, setInputs] = useState<AudioInputsValue>(
    initialInspiration
      ? { ...EMPTY_AUDIO_INPUTS, inspiration: initialInspiration }
      : EMPTY_AUDIO_INPUTS
  )
  // Neutral notice for non-generation messages, kept separate from the
  // generation state machine.
  const [notice, setNotice] = useState<string | null>(null)

  // ACE Music writes no lyrics: with it picked the lyrics field is always open, and a song with vocals needs them.
  const ace = isAceMusic(selectedModel)
  const lyricsOpen = showLyrics || ace
  // Lyrics only count when the field is open — hiding it shouldn't keep Create
  // enabled (and then submit an empty prompt). Use this one value everywhere.
  const effectiveLyrics = lyricsOpen ? lyrics : ""
  const needsLyrics =
    ace && !instrumental && effectiveLyrics.trim().length === 0

  // Enabled the moment either text field has content — tags and the instrumental
  // toggle don't gate submission (per the acceptance criteria). ACE Music also needs lyrics or Instrumental.
  const canSubmit =
    (description.trim().length > 0 || effectiveLyrics.trim().length > 0) &&
    !needsLyrics
  // #339: say why Create is off once the description was left empty, not only grey the button.
  const [leftEmpty, setLeftEmpty] = useState(false)
  const missingText = leftEmpty && !canSubmit && !needsLyrics
  const busy =
    generation.state.phase === "submitting" ||
    generation.state.phase === "polling"
  const modelName = models.find((m) => m.key === selectedModel)?.display_name

  async function handleCreate() {
    // Block until the model context settles so a saved default isn't missed.
    if (!canSubmit || busy || modelLoading) return
    if (!accessToken) {
      router.push("/login")
      return
    }
    setNotice(null)
    await generation.submit(
      () =>
        submitGeneration(
          {
            description,
            lyrics: effectiveLyrics,
            instrumental,
            selectedTags,
            voiceModelId: inputs.voice?.id,
          },
          accessToken,
          selectedModel
        ),
      accessToken
    )
  }

  function clearAll() {
    setDescription("")
    setLeftEmpty(false)
    setInstrumental(false)
    setLyrics("")
    setShowLyrics(false)
    setSelectedTags([])
    setInputs(EMPTY_AUDIO_INPUTS)
    setNotice(null)
    generation.reset()
  }

  return (
    <div className="flex max-w-2xl flex-col gap-5">
      <div className="flex flex-col gap-2">
        <Label htmlFor="song-description">Song description</Label>
        <Textarea
          id="song-description"
          ref={descriptionRef}
          rows={4}
          placeholder="Describe the song you want to create..."
          value={description}
          onChange={(e) => setDescription(e.target.value)}
          onBlur={() => setLeftEmpty(!canSubmit)}
          aria-invalid={missingText}
          aria-describedby={missingText ? "song-description-error" : undefined}
        />
        <FieldError
          id="song-description-error"
          message={missingText ? MISSING_TEXT : null}
        />
        {description === "" && (
          <ExamplePrompts
            onPick={(prompt) => {
              setDescription(prompt)
              // The chips go once the box is filled, so focus moves to the text to edit.
              descriptionRef.current?.focus()
            }}
          />
        )}
      </div>

      {lyricsOpen && (
        <div className="flex flex-col gap-2">
          <Label htmlFor="song-lyrics">Lyrics</Label>
          <Textarea
            id="song-lyrics"
            rows={4}
            placeholder="Write your lyrics here..."
            value={lyrics}
            onChange={(e) => setLyrics(e.target.value)}
            aria-describedby={needsLyrics ? "song-lyrics-needed" : undefined}
          />
          {needsLyrics && (
            <p
              id="song-lyrics-needed"
              className="text-sm text-muted-foreground"
            >
              {ACE_LYRICS_NEEDED}
            </p>
          )}
        </div>
      )}

      <div className="flex flex-wrap items-center gap-2">
        <AudioInputs
          value={inputs}
          onChange={(patch) => setInputs((v) => ({ ...v, ...patch }))}
          disabled={busy}
        />
        {!ace && (
          <Button
            type="button"
            variant="outline"
            size="sm"
            aria-pressed={showLyrics}
            onClick={() => setShowLyrics((v) => !v)}
          >
            <HugeiconsIcon icon={Add01Icon} data-icon="inline-start" />
            Lyrics
          </Button>
        )}
        <div className="ml-auto flex items-center gap-2">
          <Switch
            id="instrumental"
            checked={instrumental}
            onCheckedChange={setInstrumental}
          />
          <Label htmlFor="instrumental">Instrumental</Label>
        </div>
      </div>

      <InspirationTags selectedTags={selectedTags} onChange={setSelectedTags} />

      {notice && (
        <p role="status" className="text-sm text-muted-foreground">
          {notice}
        </p>
      )}
      {generation.state.phase === "polling" && (
        <GenerationProgress
          estimatedSeconds={generation.state.estimatedSeconds}
          modelName={modelName}
          progress={generation.state.progress}
          startedAt={generation.state.startedAt}
        />
      )}
      {generation.state.phase === "success" && (
        <NewClips clipIds={generation.state.clipIds} />
      )}
      {generation.state.phase === "error" && (
        <GenerationError
          message={generation.state.message}
          onRetry={generation.retry}
          onDismiss={generation.reset}
          stillRunning={generation.state.stillRunning}
        />
      )}

      <CreateActions>
        <Button
          variant="brand"
          type="button"
          className="w-fit"
          disabled={!canSubmit || busy || modelLoading}
          aria-describedby={
            missingText
              ? "song-description-error"
              : needsLyrics
                ? "song-lyrics-needed"
                : undefined
          }
          onClick={handleCreate}
        >
          {busy ? "Creating..." : "Create"}
        </Button>
        {/* ponytail: inline Clear all — a one-line reset, no component needed. */}
        <Button
          type="button"
          variant="ghost"
          size="sm"
          disabled={busy}
          onClick={clearAll}
        >
          Clear all
        </Button>
      </CreateActions>
    </div>
  )
}
