import { Badge } from "@/components/ui/badge"

const EXAMPLES = [
  "Upbeat synth-pop about a summer road trip, female vocals",
  "Slow acoustic ballad about moving away from home, warm male vocals",
  "Lo-fi hip-hop beat for a rainy night, soft piano and vinyl crackle",
]

/** Whole descriptions to start from, for someone facing an empty box (#811). */
export function ExamplePrompts({
  onPick,
}: {
  onPick: (prompt: string) => void
}) {
  return (
    <div
      role="group"
      aria-label="Example descriptions"
      className="flex flex-wrap items-center gap-1.5"
    >
      <span className="text-xs text-muted-foreground">Try one:</span>
      {EXAMPLES.map((prompt) => (
        <Badge
          key={prompt}
          variant="outline"
          asChild
          className="shrink text-left whitespace-normal pointer-coarse:min-h-11"
        >
          <button
            type="button"
            // Pressing must not blur the empty box: its error would push the chips out from under the pointer.
            onMouseDown={(e) => e.preventDefault()}
            onClick={() => onPick(prompt)}
          >
            {prompt}
          </button>
        </Badge>
      ))}
    </div>
  )
}
