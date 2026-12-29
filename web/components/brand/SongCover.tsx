import { cn } from "@/lib/utils"

function hash(text: string): number {
  let h = 2166136261
  for (let i = 0; i < text.length; i++) {
    h ^= text.charCodeAt(i)
    h = Math.imul(h, 16777619)
  }
  return h >>> 0
}

/**
 * A cover for a song that has no artwork: a gradient and a row of bars, the same for the same song every time,
 * worked out from its id. Made here, with no image service.
 */
export function SongCover({
  seed,
  className,
}: {
  seed: string
  className?: string
}) {
  const h = hash(seed)
  const hue = h % 360
  const second = (hue + 40 + ((h >>> 9) % 80)) % 360
  const bars = Array.from(
    { length: 7 },
    (_, i) => 20 + ((h >>> (i * 3)) % 9) * 7
  )
  return (
    <svg
      viewBox="0 0 100 100"
      aria-hidden
      className={cn("shrink-0 rounded-md", className)}
    >
      <defs>
        <linearGradient id={`cover-${h}`} x1="0" y1="0" x2="1" y2="1">
          <stop offset="0" stopColor={`hsl(${hue} 70% 45%)`} />
          <stop offset="1" stopColor={`hsl(${second} 75% 25%)`} />
        </linearGradient>
      </defs>
      <rect width="100" height="100" fill={`url(#cover-${h})`} />
      {bars.map((height, i) => (
        <rect
          key={i}
          x={14 + i * 11}
          y={(100 - height) / 2}
          width={6}
          height={height}
          rx={3}
          fill="white"
          opacity={0.55}
        />
      ))}
    </svg>
  )
}
