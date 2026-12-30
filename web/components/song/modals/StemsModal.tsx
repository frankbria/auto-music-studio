"use client"

import { useEffect, useState } from "react"
import { useRouter } from "next/navigation"
import { HugeiconsIcon } from "@hugeicons/react"
import { Download01Icon, Loading03Icon } from "@hugeicons/core-free-icons"

import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { useAuth } from "@/hooks/use-auth"
import { useClipEdit } from "@/hooks/use-clip-edit"
import { downloadClipAudio } from "@/lib/clips"
import { fetchStems, submitStems, type Stem } from "@/lib/stems"
import type { Clip } from "@/lib/workspace-clips"

const STEM_NAMES: Record<string, string> = {
  vocals: "Vocals",
  drums: "Drums",
  bass: "Bass",
  other: "Other instruments",
}

type Lookup =
  | { phase: "checking" }
  | { phase: "found"; stems: Stem[] }
  | { phase: "none" }
  | { phase: "error" }

/** Download > Stems: split the song into four tracks, then download each one. A song that has them shows them free. */
export function StemsModal({
  clip,
  open,
  onClose,
}: {
  clip: Clip
  open: boolean
  onClose: () => void
}) {
  const router = useRouter()
  const { accessToken } = useAuth()
  const edit = useClipEdit()
  const [lookup, setLookup] = useState<Lookup>({ phase: "checking" })
  const [failedDownload, setFailedDownload] = useState<string | null>(null)
  const [lookupAttempt, setLookupAttempt] = useState(0)

  const separated = edit.state.phase === "success"

  useEffect(() => {
    if (!open || !accessToken) return
    let current = true
    void fetchStems(clip.id, accessToken).then((result) => {
      if (!current) return
      if (result.status === "unauthorized") router.push("/login")
      else if (result.status === "found")
        setLookup({ phase: "found", stems: result.stems })
      else if (result.status === "none" && !separated)
        setLookup({ phase: "none" })
      else setLookup({ phase: "error" })
    })
    return () => {
      current = false
    }
  }, [open, accessToken, clip.id, separated, router, lookupAttempt])

  function retryLookup() {
    setLookup({ phase: "checking" })
    setLookupAttempt((n) => n + 1)
  }

  function separate() {
    if (!accessToken) return
    void edit.submit(() => submitStems(clip.id, accessToken), accessToken)
  }

  async function download(stem: Stem) {
    if (!accessToken) return
    setFailedDownload(null)
    const name = STEM_NAMES[stem.label] ?? stem.label
    const ok = await downloadClipAudio(
      stem.id,
      "wav",
      accessToken,
      clip.title ? `${clip.title} - ${name}` : name
    )
    if (!ok) setFailedDownload(stem.id)
  }

  function handleOpenChange(next: boolean) {
    if (!next) {
      edit.reset()
      setLookup({ phase: "checking" })
      setFailedDownload(null)
      onClose()
    }
  }

  const busy =
    edit.state.phase === "submitting" ||
    edit.state.phase === "polling" ||
    (lookup.phase === "checking" && edit.state.phase !== "error")

  return (
    <Dialog open={open} onOpenChange={handleOpenChange}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>Stems</DialogTitle>
          <DialogDescription>
            Split this song into four tracks: vocals, drums, bass and other
            instruments.
          </DialogDescription>
        </DialogHeader>

        {lookup.phase === "found" ? (
          <div role="status" className="flex flex-col gap-3 text-sm">
            <p>Your stems are ready.</p>
            <ul className="flex flex-col gap-2">
              {lookup.stems.map((stem) => (
                <li
                  key={stem.id}
                  className="flex items-center justify-between gap-2"
                >
                  <span>{STEM_NAMES[stem.label] ?? stem.label}</span>
                  <Button
                    variant="outline"
                    size="sm"
                    aria-label={`Download ${STEM_NAMES[stem.label] ?? stem.label}`}
                    onClick={() => void download(stem)}
                  >
                    <HugeiconsIcon
                      icon={Download01Icon}
                      data-icon="inline-start"
                    />
                    Download
                  </Button>
                </li>
              ))}
            </ul>
            {failedDownload && (
              <p role="alert" className="text-destructive">
                Couldn&apos;t download this stem. Please try again.
              </p>
            )}
          </div>
        ) : busy ? (
          <div
            role="status"
            className="flex items-center gap-2 py-4 text-sm text-muted-foreground"
          >
            <HugeiconsIcon
              icon={Loading03Icon}
              className="animate-spin"
              data-icon="inline-start"
            />
            <span>
              {edit.state.phase === "submitting" ||
              edit.state.phase === "polling"
                ? "Separating… this can take a couple of minutes."
                : "Checking for stems…"}
            </span>
          </div>
        ) : null}

        {edit.state.phase === "error" ? (
          <p role="alert" className="text-sm text-destructive">
            {edit.state.jobFailed
              ? "Couldn't separate this song. Your credit has been refunded. Please try again."
              : edit.state.message}
          </p>
        ) : lookup.phase === "error" ? (
          <p role="alert" className="text-sm text-destructive">
            Couldn&apos;t load the stems. Please try again.
          </p>
        ) : null}

        <DialogFooter>
          {lookup.phase === "found" ? (
            <Button variant="ghost" onClick={() => handleOpenChange(false)}>
              Close
            </Button>
          ) : lookup.phase === "error" ? (
            <>
              <Button variant="ghost" onClick={() => handleOpenChange(false)}>
                Cancel
              </Button>
              <Button onClick={retryLookup}>Try again</Button>
            </>
          ) : (
            <>
              {!busy && (
                <span className="mr-auto self-center text-xs text-muted-foreground">
                  Uses 1 credit. Refunded if it fails.
                </span>
              )}
              <Button variant="ghost" onClick={() => handleOpenChange(false)}>
                Cancel
              </Button>
              <Button onClick={separate} disabled={busy || !accessToken}>
                {edit.state.phase === "error" ? "Try again" : "Separate stems"}
              </Button>
            </>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
