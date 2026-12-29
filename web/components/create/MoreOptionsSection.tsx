"use client"

import { useId, useState } from "react"
import { HugeiconsIcon } from "@hugeicons/react"
import { ArrowDown01Icon, ArrowRight01Icon } from "@hugeicons/core-free-icons"

import { FieldError } from "@/components/forms/FieldError"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Switch } from "@/components/ui/switch"
import { cn } from "@/lib/utils"
import { SELECT_CLASS } from "@/lib/constants/ui"
import {
  BPM_MAX,
  BPM_MIN,
  DURATION_MAX,
  DURATION_MIN,
  DURATION_PRESETS,
  KEY_OPTIONS,
  VALID_TIME_SIGNATURES,
  WEIRDNESS_MAX,
  WEIRDNESS_MIN,
} from "@/lib/constants/generation"

/** The generation parameters owned by the collapsible "More Options" section. */
export type MoreOptions = {
  bpmAuto: boolean
  bpm: string
  duration: string
  weirdness: number
  styleInfluence: number
  seedRandom: boolean
  seed: string
  key: string
  timeSignature: string
  /** UI-only — not sent to the API. */
  vocalGender: "male" | "female"
  /** UI-only — not sent to the API. */
  excludeStyles: string
  /** UI-only — reserved for post-generation clip rename. */
  songTitle: string
}

/**
 * A labelled control row. When `htmlFor` is given the visible label is a real
 * `<label>` so clicking it (and voice-control "click X") focuses the input;
 * fields with multiple/zero focusable controls (sliders, the gender toggle) omit
 * it and rely on each control's own `aria-label`.
 */
function Field({
  label,
  htmlFor,
  children,
}: {
  label: string
  htmlFor?: string
  children: React.ReactNode
}) {
  return (
    <div className="flex flex-col gap-1.5">
      {htmlFor ? (
        <label htmlFor={htmlFor} className="text-sm font-medium">
          {label}
        </label>
      ) : (
        <span className="text-sm font-medium">{label}</span>
      )}
      {children}
    </div>
  )
}

/**
 * The collapsible "More Options" section (US-16.2): every remaining generation
 * parameter from spec section 4.4. Collapsed by default. Uses native `<select>`
 * and range inputs (accessible, no extra dependencies). UI-only fields (vocal
 * gender, exclude styles) are held for completeness but never sent.
 */
export function MoreOptionsSection({
  value,
  onChange,
  errors = {},
  musicControls = true,
}: {
  value: MoreOptions
  onChange: (patch: Partial<MoreOptions>) => void
  /** Whether the model takes a set tempo, key, time signature and seed; ACE Music takes none, so they're hidden. */
  musicControls?: boolean
  /** #339: messages shown beside their field; the section opens to show them. */
  errors?: Partial<Record<"bpm" | "duration", string>>
}) {
  const [open, setOpen] = useState(false)
  const base = useId()
  const id = (name: string) => `${base}-${name}`
  const panelId = id("panel")
  // An error inside opens the section, and the toggle says so (#339).
  const expanded = open || !!errors.bpm || !!errors.duration

  return (
    <div className="flex flex-col gap-3 border-t pt-4">
      <button
        type="button"
        aria-expanded={expanded}
        aria-controls={panelId}
        onClick={() => setOpen(!expanded)}
        className="flex w-fit items-center gap-1.5 text-sm font-medium"
      >
        <HugeiconsIcon
          icon={expanded ? ArrowDown01Icon : ArrowRight01Icon}
          className="size-4"
        />
        More Options
      </button>

      {/* Always rendered (hidden when collapsed) so aria-controls always resolves. */}
      <div
        id={panelId}
        hidden={!expanded}
        className="grid grid-cols-1 gap-4 sm:grid-cols-2"
      >
        {musicControls && (
          <Field label="BPM" htmlFor={id("bpm")}>
            <div className="flex items-center gap-2">
              <Input
                id={id("bpm")}
                type="number"
                min={BPM_MIN}
                max={BPM_MAX}
                disabled={value.bpmAuto}
                value={value.bpm}
                onChange={(e) => onChange({ bpm: e.target.value })}
                aria-invalid={!!errors.bpm}
                aria-describedby={errors.bpm ? id("bpm-error") : undefined}
              />
              <div className="flex shrink-0 items-center gap-1.5">
                <Switch
                  id={id("bpm-auto")}
                  checked={value.bpmAuto}
                  onCheckedChange={(c) => onChange({ bpmAuto: c })}
                />
                <Label htmlFor={id("bpm-auto")}>Auto</Label>
              </div>
            </div>
            <FieldError id={id("bpm-error")} message={errors.bpm} />
          </Field>
        )}

        <Field label="Duration (seconds)" htmlFor={id("duration")}>
          <div className="flex flex-col gap-1.5">
            <Input
              id={id("duration")}
              type="number"
              min={DURATION_MIN}
              max={DURATION_MAX}
              placeholder="Auto"
              value={value.duration}
              onChange={(e) => onChange({ duration: e.target.value })}
              aria-invalid={!!errors.duration}
              aria-describedby={
                errors.duration ? id("duration-error") : undefined
              }
            />
            <div className="flex flex-wrap gap-1.5">
              {DURATION_PRESETS.map((preset) => (
                <Button
                  key={preset}
                  type="button"
                  variant="outline"
                  size="xs"
                  onClick={() => onChange({ duration: String(preset) })}
                >
                  {preset}s
                </Button>
              ))}
            </div>
          </div>
          <FieldError id={id("duration-error")} message={errors.duration} />
        </Field>

        <Field label={`Weirdness: ${value.weirdness}`}>
          <input
            type="range"
            min={WEIRDNESS_MIN}
            max={WEIRDNESS_MAX}
            aria-label={`Weirdness: ${value.weirdness}`}
            value={value.weirdness}
            onChange={(e) => onChange({ weirdness: Number(e.target.value) })}
            className="w-full"
          />
        </Field>

        {/* No style-influence slider: the song engine's turbo model has no matching
            setting (its guidance control is non-turbo only), so it would do nothing. */}

        {musicControls && (
          <>
            <Field label="Key" htmlFor={id("key")}>
              <select
                id={id("key")}
                className={SELECT_CLASS}
                value={value.key}
                onChange={(e) => onChange({ key: e.target.value })}
              >
                <option value="">Any</option>
                {KEY_OPTIONS.map((k) => (
                  <option key={k} value={k}>
                    {k}
                  </option>
                ))}
              </select>
            </Field>

            <Field label="Time signature" htmlFor={id("time-signature")}>
              <select
                id={id("time-signature")}
                className={SELECT_CLASS}
                value={value.timeSignature}
                onChange={(e) => onChange({ timeSignature: e.target.value })}
              >
                <option value="">Any</option>
                {VALID_TIME_SIGNATURES.map((ts) => (
                  <option key={ts} value={ts}>
                    {ts}
                  </option>
                ))}
              </select>
            </Field>
          </>
        )}

        <Field label="Vocal gender">
          <div className="flex gap-1.5">
            {(["female", "male"] as const).map((gender) => (
              <Button
                key={gender}
                type="button"
                size="sm"
                variant={value.vocalGender === gender ? "default" : "outline"}
                aria-pressed={value.vocalGender === gender}
                className="capitalize"
                onClick={() => onChange({ vocalGender: gender })}
              >
                {gender}
              </Button>
            ))}
          </div>
        </Field>

        {musicControls && (
          <Field label="Seed" htmlFor={id("seed")}>
            <div className="flex items-center gap-2">
              <Input
                id={id("seed")}
                type="number"
                placeholder="Random"
                disabled={value.seedRandom}
                value={value.seed}
                onChange={(e) => onChange({ seed: e.target.value })}
              />
              <div className="flex shrink-0 items-center gap-1.5">
                <Switch
                  id={id("seed-random")}
                  checked={value.seedRandom}
                  onCheckedChange={(c) => onChange({ seedRandom: c })}
                />
                <Label htmlFor={id("seed-random")}>Random</Label>
              </div>
            </div>
          </Field>
        )}

        <Field label="Exclude styles" htmlFor={id("exclude")}>
          <Input
            id={id("exclude")}
            placeholder="Styles to avoid"
            value={value.excludeStyles}
            onChange={(e) => onChange({ excludeStyles: e.target.value })}
          />
        </Field>

        <Field label="Song title" htmlFor={id("title")}>
          <Input
            id={id("title")}
            placeholder="Named from your styles if left blank"
            maxLength={200}
            value={value.songTitle}
            onChange={(e) => onChange({ songTitle: e.target.value })}
          />
        </Field>

        {/* No frontend proxy for GET /api/v1/workspaces yet (US-16.2 stub). */}
        <Field label="Save to workspace" htmlFor={id("workspace")}>
          <select
            id={id("workspace")}
            className={cn(SELECT_CLASS, "opacity-50")}
            disabled
          >
            <option>Coming soon</option>
          </select>
        </Field>
      </div>
    </div>
  )
}
