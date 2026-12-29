import Link from "next/link"

import { cn } from "@/lib/utils"

const BARS = [
  { x: 9.5, h: 18 },
  { x: 21, h: 30 },
  { x: 32.5, h: 42 },
  { x: 44, h: 30 },
  { x: 55.5, h: 18 },
]

/** The Sound peak mark: five bars rising to the middle and falling (the same shape as app/icon.svg). */
export function SoundPeakIcon({
  size = 24,
  className,
}: {
  size?: number
  className?: string
}) {
  return (
    <svg
      viewBox="5 5 54 54"
      width={size}
      height={size}
      aria-hidden
      className={cn("shrink-0 text-primary", className)}
    >
      {BARS.map((bar) => (
        <rect
          key={bar.x}
          x={bar.x - 3.5}
          y={(64 - bar.h) / 2}
          width={7}
          height={bar.h}
          rx={3.5}
          fill="currentColor"
        />
      ))}
    </svg>
  )
}

/** The mark, and the name beside it unless `compact`, linking home. */
export function BrandLink({
  compact = false,
  className,
}: {
  compact?: boolean
  className?: string
}) {
  return (
    <Link
      href="/"
      aria-label="Auto Music Studio home"
      className={cn(
        "flex min-h-10 items-center gap-2 rounded-md font-semibold tracking-tight",
        compact && "justify-center",
        className
      )}
    >
      <SoundPeakIcon size={compact ? 26 : 24} />
      {!compact && (
        <span aria-hidden className="truncate text-base">
          Auto Music Studio
        </span>
      )}
    </Link>
  )
}
