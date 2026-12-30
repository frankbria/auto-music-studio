"use client"

import { useState } from "react"
import { useRouter } from "next/navigation"
import { HugeiconsIcon } from "@hugeicons/react"
import {
  ArrowTurnBackwardIcon,
  MagicWand01Icon,
  SparklesIcon,
} from "@hugeicons/core-free-icons"

import { FieldError } from "@/components/forms/FieldError"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Switch } from "@/components/ui/switch"
import { Textarea } from "@/components/ui/textarea"
import { useAuth } from "@/hooks/use-auth"
import { useGeneration } from "@/hooks/use-generation"
import { useModelSelection } from "@/contexts/model-selection-context"
import { InspirationTags } from "@/components/create/InspirationTags"
import {
  MoreOptionsSection,
  type MoreOptions,
} from "@/components/create/MoreOptionsSection"
import { useUndoableField } from "@/components/create/useUndoableField"
import { CreateActions } from "@/components/create/CreateActions"
import { GenerationProgress } from "@/components/create/GenerationProgress"
import { GenerationError } from "@/components/create/GenerationError"
import { NewClips } from "@/components/create/NewClips"
import {
  AudioInputs,
  EMPTY_AUDIO_INPUTS,
  type AudioInputsValue,
} from "@/components/create/AudioInputs"
import {
  combineStyles,
  submitAdvancedGeneration,
  validateAdvanced,
  type AdvancedField,
  type FieldProblem,
  type AdvancedFormData,
} from "@/lib/generate"
import {
  STYLE_INFLUENCE_DEFAULT,
  VOCAL_LANGUAGES,
  WEIRDNESS_DEFAULT,
} from "@/lib/constants/generation"
import { SELECT_CLASS } from "@/lib/constants/ui"
import { ACE_LYRICS_NEEDED, isAceMusic } from "@/lib/models"

const STUB_NOTICE = "This feature is coming soon."

const initialOptions: MoreOptions = {
  bpmAuto: true,
  bpm: "",
  duration: "",
  weirdness: WEIRDNESS_DEFAULT,
  styleInfluence: STYLE_INFLUENCE_DEFAULT,
  seedRandom: true,
  seed: "",
  key: "",
  timeSignature: "",
  vocalGender: "female",
  excludeStyles: "",
  songTitle: "",
}

/**
 * The Advanced creation form (US-16.2): separate Lyrics and Styles panels plus a
 * collapsible More Options section, giving precise control over every generation
 * parameter the backend accepts. Mirrors SimpleCreationForm's controlled-state,
 * BFF-submit pattern; lyrics and styles each get single-step undo.
 */
export function AdvancedCreationForm({
  onGenerated,
}: { onGenerated?: () => void } = {}) {
  const router = useRouter()
  const { accessToken } = useAuth()
  const { models, selectedModel, isLoading: modelLoading } = useModelSelection()
  const generation = useGeneration({ onComplete: onGenerated })

  const lyricsField = useUndoableField("")
  const stylesField = useUndoableField("")
  const [selectedTags, setSelectedTags] = useState<string[]>([])
  const [lyricsMode, setLyricsMode] = useState<"manual" | "auto">("manual")
  const [vocalLanguage, setVocalLanguage] = useState("")
  const [instrumental, setInstrumental] = useState(false)
  const [options, setOptions] = useState<MoreOptions>(initialOptions)
  // Attached reference audio / voice / inspiration (US-16.8). Tracked here so
  // Clear all resets them and they persist across Simple/Advanced tab switches.
  const [inputs, setInputs] = useState<AudioInputsValue>(EMPTY_AUDIO_INPUTS)
  // Neutral notice (stub features) and pre-submit validation message, both kept
  // separate from the generation state machine.
  const [notice, setNotice] = useState<string | null>(null)
  // #339: a validation problem names its field, so its message shows beside it.
  const [problem, setProblem] = useState<FieldProblem | null>(null)
  const [stylesLeftEmpty, setStylesLeftEmpty] = useState(false)
  const [showEnhance, setShowEnhance] = useState(false)
  const [enhancePrompt, setEnhancePrompt] = useState("")

  const updateOptions = (patch: Partial<MoreOptions>) => {
    setOptions((o) => ({ ...o, ...patch }))
    setProblem((current) =>
      current && current.field in patch ? null : current
    )
  }

  // ACE Music writes no lyrics and takes no vocal language, tempo, key, time signature or seed: with it picked,
  // lyrics are written by hand (or Instrumental is on) and those controls are hidden and never sent.
  const ace = isAceMusic(selectedModel)
  const mode = ace ? "manual" : lyricsMode
  const effectiveStyle = combineStyles(stylesField.value, selectedTags)
  const effectiveLyrics = mode === "manual" ? lyricsField.value : ""
  const needsLyrics =
    ace && !instrumental && effectiveLyrics.trim().length === 0
  // Enabled the moment there's a style or lyrics to build a prompt from; range
  // validation runs on submit so out-of-range values surface a message.
  const canSubmit =
    (effectiveStyle.trim().length > 0 || effectiveLyrics.trim().length > 0) &&
    !needsLyrics
  // Editing the field a message is about retires the message (#339).
  const clearProblem = (field: AdvancedField) =>
    setProblem((current) => (current?.field === field ? null : current))
  const messageFor = (field: AdvancedField) =>
    problem?.field === field ? problem.message : undefined
  const stylesError =
    messageFor("styles") ??
    (stylesLeftEmpty && !canSubmit && !needsLyrics
      ? "Add a style or lyrics to create."
      : undefined)
  const lyricsError = messageFor("lyrics")
  // Fields the controls can't push out of range (the sliders, the key list); kept for completeness.
  const otherError =
    problem && !["styles", "lyrics", "bpm", "duration"].includes(problem.field)
      ? problem.message
      : undefined
  const busy =
    generation.state.phase === "submitting" ||
    generation.state.phase === "polling"
  const modelName = models.find((m) => m.key === selectedModel)?.display_name

  function formData(): AdvancedFormData {
    return {
      lyrics: lyricsField.value,
      lyricsMode: mode,
      vocalLanguage: ace ? "" : vocalLanguage,
      styles: stylesField.value,
      selectedTags,
      instrumental,
      bpmAuto: ace || options.bpmAuto,
      bpm: ace ? "" : options.bpm,
      key: ace ? "" : options.key,
      timeSignature: ace ? "" : options.timeSignature,
      duration: options.duration,
      weirdness: options.weirdness,
      styleInfluence: options.styleInfluence,
      seedRandom: ace || options.seedRandom,
      seed: ace ? "" : options.seed,
      voiceModelId: inputs.voice?.id,
      title: options.songTitle,
    }
  }

  async function handleCreate() {
    if (!canSubmit || busy || modelLoading) return
    if (!accessToken) {
      router.push("/login")
      return
    }
    const data = formData()
    const found = validateAdvanced(data)
    if (found) {
      setProblem(found)
      return
    }
    setProblem(null)
    setNotice(null)
    await generation.submit(
      () => submitAdvancedGeneration(data, accessToken, selectedModel),
      accessToken
    )
  }

  function clearAll() {
    lyricsField.setValue("")
    stylesField.setValue("")
    setSelectedTags([])
    setLyricsMode("manual")
    setVocalLanguage("")
    setInstrumental(false)
    setOptions(initialOptions)
    setInputs(EMPTY_AUDIO_INPUTS)
    setShowEnhance(false)
    setEnhancePrompt("")
    setNotice(null)
    setProblem(null)
    setStylesLeftEmpty(false)
    generation.reset()
  }

  return (
    <div className="flex max-w-2xl flex-col gap-6">
      {/* Lyrics panel */}
      <section className="flex flex-col gap-3" aria-label="Lyrics panel">
        <div className="flex items-center justify-between">
          <Label htmlFor="adv-lyrics">Lyrics</Label>
          <div className="flex gap-1.5">
            {/* ACE Music writes no lyrics, so it has no Auto. */}
            {(ace ? (["manual"] as const) : (["manual", "auto"] as const)).map(
              (m) => (
                <Button
                  key={m}
                  type="button"
                  size="xs"
                  variant={mode === m ? "default" : "outline"}
                  aria-pressed={mode === m}
                  className="capitalize"
                  onClick={() => setLyricsMode(m)}
                >
                  {m}
                </Button>
              )
            )}
          </div>
        </div>
        <Textarea
          id="adv-lyrics"
          rows={6}
          placeholder={"[Verse 1]\nYour lyrics here...\n\n[Chorus]\n..."}
          disabled={mode === "auto"}
          value={lyricsField.value}
          onChange={(e) => {
            lyricsField.setValue(e.target.value)
            clearProblem("lyrics")
          }}
          aria-invalid={!!lyricsError}
          aria-describedby={
            lyricsError
              ? "adv-lyrics-error"
              : needsLyrics
                ? "adv-lyrics-needed"
                : undefined
          }
        />
        <FieldError id="adv-lyrics-error" message={lyricsError} />
        {needsLyrics && !lyricsError && (
          <p id="adv-lyrics-needed" className="text-sm text-muted-foreground">
            {ACE_LYRICS_NEEDED}
          </p>
        )}
        <div className="flex flex-wrap items-center gap-2">
          {!ace && (
            <select
              aria-label="Vocal language"
              className={`${SELECT_CLASS} w-auto`}
              value={vocalLanguage}
              onChange={(e) => setVocalLanguage(e.target.value)}
            >
              <option value="">Auto language</option>
              {VOCAL_LANGUAGES.map((lang) => (
                <option key={lang} value={lang}>
                  {lang}
                </option>
              ))}
            </select>
          )}
          <Button
            type="button"
            variant="outline"
            size="sm"
            aria-pressed={showEnhance}
            onClick={() => setShowEnhance((v) => !v)}
          >
            <HugeiconsIcon icon={SparklesIcon} data-icon="inline-start" />
            Enhance
          </Button>
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={!lyricsField.canUndo}
            onClick={lyricsField.undo}
          >
            <HugeiconsIcon
              icon={ArrowTurnBackwardIcon}
              data-icon="inline-start"
            />
            Undo
          </Button>
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => lyricsField.setValue("")}
          >
            Clear
          </Button>
        </div>
        {showEnhance && (
          <div className="flex items-center gap-2">
            <Input
              aria-label="Enhancement prompt"
              placeholder="Describe how to enhance the lyrics..."
              value={enhancePrompt}
              onChange={(e) => setEnhancePrompt(e.target.value)}
            />
            <Button
              type="button"
              size="sm"
              onClick={() => setNotice(STUB_NOTICE)}
            >
              Apply
            </Button>
          </div>
        )}
      </section>

      {/* Styles panel */}
      <section className="flex flex-col gap-3" aria-label="Styles panel">
        <Label htmlFor="adv-styles">Styles</Label>
        <Textarea
          id="adv-styles"
          rows={2}
          placeholder="Enter styles separated by commas (e.g., cinematic, epic, orchestral)"
          value={stylesField.value}
          onChange={(e) => {
            stylesField.setValue(e.target.value)
            clearProblem("styles")
          }}
          onBlur={() => setStylesLeftEmpty(!canSubmit)}
          aria-invalid={!!stylesError}
          aria-describedby={stylesError ? "adv-styles-error" : undefined}
        />
        <FieldError id="adv-styles-error" message={stylesError} />
        <InspirationTags
          selectedTags={selectedTags}
          onChange={(next) => setSelectedTags(next)}
        />
        <AudioInputs
          value={inputs}
          onChange={(patch) => setInputs((v) => ({ ...v, ...patch }))}
          disabled={busy}
        />
        <div className="flex flex-wrap items-center gap-2">
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => setNotice(STUB_NOTICE)}
          >
            <HugeiconsIcon icon={MagicWand01Icon} data-icon="inline-start" />
            Magic wand
          </Button>
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={!stylesField.canUndo}
            onClick={stylesField.undo}
          >
            <HugeiconsIcon
              icon={ArrowTurnBackwardIcon}
              data-icon="inline-start"
            />
            Undo
          </Button>
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => stylesField.setValue("")}
          >
            Clear
          </Button>
          <div className="ml-auto flex items-center gap-2">
            <Switch
              id="adv-instrumental"
              checked={instrumental}
              onCheckedChange={setInstrumental}
            />
            <Label htmlFor="adv-instrumental">Instrumental</Label>
          </div>
        </div>
      </section>

      <MoreOptionsSection
        value={options}
        onChange={updateOptions}
        errors={{ bpm: messageFor("bpm"), duration: messageFor("duration") }}
        musicControls={!ace}
      />

      {notice && (
        <p role="status" className="text-sm text-muted-foreground">
          {notice}
        </p>
      )}
      {otherError && (
        <p role="alert" className="text-sm text-destructive">
          {otherError}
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
            stylesError
              ? "adv-styles-error"
              : needsLyrics
                ? "adv-lyrics-needed"
                : undefined
          }
          onClick={handleCreate}
        >
          {busy ? "Creating..." : "Create"}
        </Button>
        {/* ponytail: inline Clear all — resets every Advanced field to its default. */}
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
