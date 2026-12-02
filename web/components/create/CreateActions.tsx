import type { ReactNode } from "react"

/** A creation form's buttons. On a phone they stay in view at the bottom while the form scrolls under them (#810). */
export function CreateActions({ children }: { children: ReactNode }) {
  return (
    <div className="flex items-center gap-2 max-md:sticky max-md:-bottom-4 max-md:z-10 max-md:-mx-4 max-md:-mb-4 max-md:border-t max-md:border-border max-md:bg-background max-md:px-4 max-md:py-2">
      {children}
    </div>
  )
}
